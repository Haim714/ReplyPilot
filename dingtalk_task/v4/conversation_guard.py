"""Read-only turn checks, also run inside the executor's final write lock."""
import json
import sqlite3

import dingtalk_send_adapter as adapters
import reply_policy

REVISION = 5
LABELS = {
    'turn_duplicate': '这批消息已处理，不会重复发送',
    'turn_busy': '上一轮正在发送，等待本机回执',
    'turn_unconfirmed': '上次发送无法核实，请核对钉钉',
    'turn_loop': '连续重复对话，已暂停本条以防互回',
    'turn_limit': '达到全局小时或每日回复上限，本条不补发',
    'turn_invalid': '对话顺序或回执证据不完整，暂停发送',
    'turn_prior_review': '上一条待人工审核，本条不补发',
}


def _ids(raw):
    seq = json.loads(raw)
    if not isinstance(seq, list) or any(type(x) is not int or x <= 0 for x in seq):
        raise ValueError('invalid trigger ids')
    return seq


def check(db, room, person, ids, now, *, task=''):
    try:
        return _check(db, room, person, ids, now, task)
    except (sqlite3.Error, ValueError, TypeError, KeyError, OverflowError):
        return 'turn_invalid'


def verify_confirmed_receipt_echo(db, *, room_id, self_event_id, trigger_tail=None, receipt_id=None, task_id=None):
    """P1-01: Single authoritative verifier for confirmed real-send self echoes.
    Supports BOTH official platform message IDs (`platform_message_key = events.message_key != ''`)
    AND verified local native AX echoes (`platform_message_key = ''` + `local-ax:{room}:{event_id}`
    with body_hash, saved snapshot link, and unique non-simulated receipt ownership).
    NEVER pretends a local AX key is an official platform ID."""
    if not room_id or not self_event_id:
        return {'ok': False, 'mode': 'invalid_args'}
    clauses = [
        "r.room_id=?", "r.self_event_id=?", "r.is_simulated=0",
        "r.anomaly=0", "r.needs_manual_check=0",
        "r.final_status IN ('CONFIRMED_LOCAL','DELIVERED')",
        "e.room=r.room_id", "e.id=r.self_event_id", "e.direction='self'",
    ]
    params = [int(room_id), int(self_event_id)]
    if receipt_id is not None:
        clauses.append("r.id=?")
        params.append(int(receipt_id))
    if task_id:
        clauses.append("r.task_id=?")
        params.append(str(task_id))
    if trigger_tail is not None:
        clauses.append("json_extract(r.trigger_event_ids_json,'$[#-1]')=?")
        params.append(int(trigger_tail))
    rows = db.execute(
        f"""SELECT r.id, r.platform_message_key, r.body_hash, e.message_key, e.body, e.source, e.position,
                   json_extract(r.trigger_event_ids_json,'$[#-1]')
            FROM real_send_receipts r
            JOIN context_events e ON e.room=r.room_id AND e.id=r.self_event_id
            WHERE {' AND '.join(clauses)}
            LIMIT 2""",
        tuple(params),
    ).fetchall()
    if len(rows) != 1:
        return {'ok': False, 'mode': 'not_unique'}
    rid_pk, pkey, bhash, ekey, ebody, esrc, epos, ttail = rows[0]
    if adapters.message_text_hash(ebody or '') != str(bhash or ''):
        return {'ok': False, 'mode': 'body_hash_mismatch'}
    dup = db.execute(
        "SELECT 1 FROM real_send_receipts WHERE id!=? AND is_simulated=0 AND self_event_id=? LIMIT 1",
        (int(rid_pk), int(self_event_id)),
    ).fetchone()
    if dup:
        return {'ok': False, 'mode': 'duplicate_receipt_owner'}
    pkey_s = str(pkey or '')
    ekey_s = str(ekey or '')
    if pkey_s and pkey_s == ekey_s:
        return {'ok': True, 'mode': 'platform_key', 'receipt_pk': int(rid_pk), 'body': ebody}
    expected_local = f'local-ax:{int(room_id)}:{int(self_event_id)}'
    if pkey_s == '' and ekey_s == expected_local and esrc == 'snapshot':
        if ttail is not None:
            linked = db.execute(
                """SELECT 1 FROM capture_links x
                   JOIN capture_links y ON y.snapshot_id=x.snapshot_id
                   JOIN snapshots s ON s.id=x.snapshot_id AND s.room=? AND s.status='saved'
                   WHERE x.event_id=? AND y.event_id=? AND x.row_index<y.row_index LIMIT 1""",
                (int(room_id), int(ttail), int(self_event_id)),
            ).fetchone()
            if not linked:
                return {'ok': False, 'mode': 'native_snapshot_link_missing'}
        return {'ok': True, 'mode': 'local_ax_echo', 'receipt_pk': int(rid_pk), 'body': ebody}
    return {'ok': False, 'mode': 'key_mismatch'}


def _native_echo(db, room, person, owner, event, triggers, incoming):
    # Native AX has no platform ID. Require the consumed claim and a saved
    # transcript containing the trigger immediately followed by its self echo.
    if not triggers or not owner or not event:
        return None
    import account_guard as _ag
    acct = _ag.resolve_db_account_id(db)
    rows = db.execute('''SELECT e.body FROM real_send_receipts r
        JOIN ack_claims a ON a.task=r.task_id AND a.tail=? AND a.grant_id=r.context_version
        JOIN inbox_draft_jobs j ON j.tail=a.tail AND j.room=r.room_id
        JOIN context_events t ON t.room=j.room AND t.id=a.tail AND t.direction='other'
        JOIN identities i ON i.id=t.author AND i.room=t.room AND i.sender_type='human' AND i.person=r.person_id
        JOIN context_events e ON e.room=t.room AND e.id=r.self_event_id AND e.direction='self'
        JOIN context_events n ON n.room=e.room AND n.id=? AND n.direction='other' AND n.author=t.author
        WHERE r.room_id=? AND r.person_id=? AND r.task_id=? AND r.self_event_id=?
          AND r.platform='dingtalk' AND r.account_id=? AND r.room_kind='direct'
          AND r.is_simulated=0 AND r.reply_kind='scoped_ack' AND r.platform_message_key=''
          AND r.anomaly=0 AND r.needs_manual_check=0 AND r.final_status IN ('CONFIRMED_LOCAL','DELIVERED')
          AND a.outcome IN ('CONFIRMED_LOCAL','DELIVERED') AND json(j.event_ids)=json(r.trigger_event_ids_json)
          AND r.pre_max_event_id=t.id AND r.pre_max_position=t.position AND e.position=t.position+1
          AND n.position>e.position AND t.source='snapshot' AND e.source='snapshot'
          AND e.message_key=printf('local-ax:%d:%d',e.room,e.id)
          AND t.message_key=printf('local-ax:%d:%d',t.room,t.id)
          AND EXISTS (SELECT 1 FROM capture_links x JOIN capture_links y ON y.snapshot_id=x.snapshot_id
            JOIN snapshots s ON s.id=x.snapshot_id AND s.room=e.room AND s.status='saved'
            WHERE x.event_id=t.id AND y.event_id=e.id AND x.row_index<y.row_index)
          AND NOT EXISTS (SELECT 1 FROM real_send_receipts other WHERE other.id!=r.id
            AND other.is_simulated=0 AND other.self_event_id=e.id)
        LIMIT 2''', (triggers[-1],incoming,room,person,owner,event,acct)).fetchall()
    return rows[0] if len(rows)==1 else None


def _check(db, room, person, ids, now, task):
    if not ids or len(set(ids)) != len(ids):
        return 'turn_invalid'
    # Claims survive restart and re-grant. Include the whole merged burst, not just its tail.
    for tail, owner, outcome, raw in db.execute('''SELECT a.tail,a.task,a.outcome,j.event_ids
            FROM ack_claims a LEFT JOIN inbox_draft_jobs j ON j.tail=a.tail
            WHERE j.room=? OR j.room IS NULL''', (room,)):
        claimed = _ids(raw) if raw else [tail]
        if tail in ids or set(ids).intersection(claimed):
            if not (task and owner == task and outcome == 'claimed' and claimed == ids and tail == ids[-1]):
                return 'turn_duplicate'

    latest = None
    recent = []
    for row in db.execute('''SELECT task_id,final_status,needs_manual_check,trigger_event_ids_json,
            person_id,submitted_at_ts,reply_kind,self_event_id,platform_message_key,body_hash,anomaly
            FROM real_send_receipts WHERE room_id=? AND is_simulated=0 ORDER BY id DESC''', (room,)):
        owner, state, manual, raw, peer, submitted, kind, event, key, digest, anomaly = row
        if manual or state in ('OUTCOME_UNKNOWN','MANUAL_ACTION_REQUIRED'):
            return 'turn_unconfirmed'
        triggers = _ids(raw)
        if state in ('CONFIRMED','PREPARING','PREPARED','SUBMITTING'):
            if task and owner == task and peer == person and triggers == ids and not anomaly:
                continue
            return 'turn_busy'
        if set(ids).intersection(triggers):
            return 'turn_duplicate'
        if state in ('BLOCKED','CANCELLED'):
            continue
        if state not in ('CONFIRMED_LOCAL','DELIVERED'):
            return 'turn_unconfirmed'
        if latest is None:
            proof = db.execute('''SELECT e.body FROM context_events e JOIN context_events n ON n.room=e.room
                WHERE e.room=? AND e.id=? AND e.direction='self' AND e.message_key=? AND e.message_key!=''
                AND n.id=? AND n.direction='other' AND n.position>e.position''',
                (room,event,key,ids[0])).fetchone()
            if not proof and key=='' and kind=='scoped_ack' and peer==person and not anomaly:
                proof = _native_echo(db,room,person,owner,event,triggers,ids[0])
            if (not proof or peer != person or anomaly or adapters.message_text_hash(proof[0]) != digest
                    or (kind == 'scoped_ack' and (not submitted or not triggers))):
                return 'turn_unconfirmed'
            latest = event
        if submitted and submitted > now:
            return 'turn_invalid'
        if kind == 'scoped_ack' and submitted and now-submitted < 120 and len(recent)<2:
            recent.append((submitted,event,triggers))

    # Two consecutive completed exchanges plus the same incoming burst a third time.
    # One repeated phrase on its own is never a duplicate.
    if len(recent) >= 2 and now-recent[1][0] < 120:
        newest, older = recent[:2]
        sequence = older[2]+[older[1]]+newest[2]+[newest[1]]+ids
        rows = db.execute('''SELECT id,body FROM context_events WHERE room=? AND position IS NOT NULL
            ORDER BY position DESC,id DESC LIMIT ?''', (room,len(sequence))).fetchall()[::-1]
        if [r[0] for r in rows] == sequence:
            bodies = dict(rows)
            def signature(batch):
                return tuple(bodies[i].strip() for i in batch)
            if signature(ids) == signature(newest[2]) == signature(older[2]):
                return 'turn_loop'

    limits = reply_policy.get_global_execution_policy(db)['rate_limits']
    hourly, daily = db.execute('''SELECT count(CASE WHEN submitted_at_ts>? THEN 1 END),count(*)
        FROM real_send_receipts WHERE is_simulated=0 AND submitted_at_ts>?
        AND final_status IN ('CONFIRMED_LOCAL','DELIVERED','OUTCOME_UNKNOWN','SUBMITTING','MANUAL_ACTION_REQUIRED')
        AND NOT (task_id=? AND final_status='SUBMITTING')''', (now-3600,now-86400,task)).fetchone()
    if hourly >= int(limits['global_hour_max']) or daily >= int(limits['global_day_max']):
        return 'turn_limit'
    return ''

"""Read-only turn checks, also run inside the executor's final write lock."""
import json
import sqlite3

import dingtalk_send_adapter as adapters
import reply_policy

REVISION = 3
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

"""Record fresh, keyed AX observations of an unchanged, opted-in direct chat."""
import hashlib
import json
import sqlite3
import time

import config
import draft_session
import listener_service
import scoped_reply
from sync import digest_rows


def _window(h, scope, expected_acct):
    return (h.get('active_room_id') == scope[0] and h.get('draft_access') == 'ready'
            and h.get('window_mode_7') in scoped_reply.BG_MODES and h.get('window_number')
            and h.get('account_id') == expected_acct and h.get('chat_window_count') == 1
            and all(h.get(k) for k in ('session_verified', 'live_account_verified', 'window_bound',
                                       'bottom_evidence_trusted', 'storage_ok', 'dingtalk_pid'))
            and not any(h.get(k) for k in ('in_history_browse_mode', 'auto_sync_paused',
                                            'user_typing', 'ime_composing', 'failures'))
            and h.get('visible_tail_event_id') == h.get('latest_db_event_id')
            and 0 <= time.time()-h.get('heartbeat', 0) < 5)


def _prior(db, scope, h):
    import account_guard as _ag
    rid,person,grant,_,expiry = scope
    if (not _window(h, scope, _ag.resolve_db_account_id(db)) or time.time() >= expiry or listener_service.STOP.exists()
            or draft_session.binding(db) != scope or not scoped_reply.inbox.complete(db,rid)):
        return None
    pin = scoped_reply._pin(db,rid,person,grant,scoped_reply.executor.get_real_send_policy(db))
    if not pin or pin[3] != h['dingtalk_pid'] or pin[6] is None:
        return None
    row = db.execute('''SELECT s.id,s.status,unixepoch()-unixepoch(s.captured_at),
            (SELECT event_id FROM capture_links WHERE snapshot_id=s.id ORDER BY row_index DESC LIMIT 1),
            unixepoch(s.captured_at)>=g.granted FROM snapshots s JOIN ack_grants g ON g.room=s.room
            WHERE s.room=? AND g.grant_id=? ORDER BY s.id DESC LIMIT 1''',(rid,grant)).fetchone()
    if (not row or row[1]!='saved' or row[2] is None or row[2]<0 or (row[4] and row[2]<45)
            or row[3]!=h['visible_tail_event_id']):
        return None
    # Once the original pair has scrolled away, only a confirmed exchange in
    # this grant can relay the anchor. Never change the persisted identity pin.
    relay = db.execute('''SELECT t.id,e.id,e.body,r.body_hash FROM real_send_receipts r
        JOIN context_events e ON e.room=r.room_id AND e.id=r.self_event_id AND e.direction='self'
        JOIN context_events t ON t.room=e.room AND t.id=json_extract(r.trigger_event_ids_json,'$[#-1]')
        JOIN capture_links l ON l.event_id=e.id JOIN capture_links a ON a.snapshot_id=l.snapshot_id
        JOIN ack_claims k ON k.tail=t.id AND k.task=r.task_id AND k.grant_id=r.context_version
        WHERE r.room_id=? AND r.person_id=? AND r.context_version=? AND r.reply_kind='scoped_ack'
          AND r.is_simulated=0 AND r.needs_manual_check=0 AND r.anomaly=0 AND r.submitted_at_ts IS NOT NULL
          AND r.final_status IN ('CONFIRMED_LOCAL','DELIVERED') AND k.outcome IN ('CONFIRMED_LOCAL','DELIVERED')
          AND (
            (r.platform_message_key!='' AND r.platform_message_key=e.message_key)
            OR (r.platform_message_key='' AND e.message_key=printf('local-ax:%d:%d',e.room,e.id)
                AND e.source='snapshot' AND t.source='snapshot'
                AND NOT EXISTS(SELECT 1 FROM real_send_receipts o WHERE o.id!=r.id AND o.is_simulated=0 AND o.self_event_id=e.id))
          )
          AND e.id=? AND e.position=t.position+1
          AND t.direction='other' AND t.author=? AND t.id>? AND a.event_id=t.id AND l.snapshot_id=?
          AND a.row_index<l.row_index LIMIT 1''',(rid,person,grant,row[3],pin[1],pin[6],row[0])).fetchone()
    if relay and scoped_reply.adapters.message_text_hash(relay[2])==relay[3]:
        return row[0],list(relay[:2])
    return row[0],json.loads(pin[4])


def capture(db, scope, reader):
    """Only the real reader supplies rows. Never ingest new messages or schedule work here."""
    h = listener_service.read_health()
    if not scope or db.in_transaction:
        return 'inactive'
    prior = _prior(db,scope,h)
    if not prior:
        return 'not_due_or_unverified'
    rid = scope[0]
    first = None
    started = time.time_ns()
    for _ in range(2):
        if reader.scrolling() or not reader.same_passive_window(h,background_only=True,single_chat=True):
            return 'window_changed'
        meta = {}
        title,rows = reader.read(meta)
        observed = time.time_ns()
        if first is not None and first != (title,rows):
            return 'page_changed'
        first = title,rows
        bottom = reader.verify_visible_chat_bottom(db,rid,rows,scroll_cursor=meta.get('scroll_cursor'),
                                                   is_scrolling=reader.scrolling())
        if (not bottom['bottom_evidence_trusted'] or bottom['visible_tail_event_id'] != h['visible_tail_event_id']
                or not scoped_reply._matches_history(db,rid,title,rows,prior[1])):
            return 'tail_changed'
    if not reader.same_passive_window(h,background_only=True,single_chat=True):
        return 'window_changed'
    with db:
        db.execute('BEGIN IMMEDIATE')
        now = listener_service.read_health()
        if (not 0 < observed-started < 5_000_000_000 or not 0 <= time.time_ns()-observed < 2_000_000_000
                or any(h.get(k)!=now.get(k) for k in ('pid','window_number','dingtalk_pid','visible_tail_event_id'))
                or _prior(db,scope,now)!=prior):
            return 'stale'
        # The content digest still identifies the original page. Each separate
        # observation includes its actual acquisition time and window provenance.
        content = digest_rows(rows)
        original = db.execute('''SELECT id,batch FROM snapshots WHERE room=? AND digest=?
            AND status='saved' ''',(rid,content)).fetchone()
        if not original or json.loads(original[1])!=rows:
            return 'await_ingest'
        links = []
        for idx,row in enumerate(rows):
            if row[1]=='time':
                continue
            if row[1] not in ('self','other') or not row[0]:
                return 'unkeyed'
            event = db.execute('''SELECT e.id FROM context_events e JOIN capture_links l ON l.event_id=e.id
                WHERE l.snapshot_id=? AND l.row_index=? AND e.room=? AND e.message_key=?
                AND e.direction=? AND e.body=? AND (SELECT count(*) FROM events WHERE message_key=e.message_key)=1''',
                (original[0],idx,rid,row[0],row[1],row[3])).fetchone()
            if not event:
                return 'unverified_link'
            links.append((event[0],idx))
        tail = db.execute('SELECT id FROM context_events WHERE room=? ORDER BY position DESC,id DESC LIMIT ?',
                          (rid,len(links))).fetchall()
        if len(links)<2 or [x[0] for x in links]!=[x[0] for x in tail[::-1]]:
            return 'sequence_changed'
        note = json.dumps(dict(version='ax_observation_v1',page_digest=content,page_id=original[0],
                               started_ns=started,observed_ns=observed,window=h['window_number'],
                               pid=h['dingtalk_pid']),sort_keys=True)
        digest = hashlib.sha256(note.encode()).hexdigest()
        sid = db.execute('''INSERT INTO snapshots(room,digest,batch,source,status,captured_at,resolved_at,note)
            VALUES(?,?,?,'passive_ax_recheck','saved',datetime(?,'unixepoch'),current_timestamp,?)''',
            (rid,digest,json.dumps(rows,ensure_ascii=False),observed//1_000_000_000,note)).lastrowid
        db.executemany('''INSERT INTO capture_links(snapshot_id,event_id,row_index,method)
            VALUES(?,?,?,'observed')''',[(sid,eid,idx) for eid,idx in links])
    return 'observed'


if __name__ == '__main__':
    import background_sync as reader
    db = config.open_unified_db(config.db_path(), readonly=False, timeout=1.0)
    try:
        scope = draft_session.binding(db)
        h = listener_service.read_health()
        # Short-lived companion for an already running worker; stop at the
        # first change, grant expiry, user stop or listener restart.
        deadline = time.monotonic()+300
        while scope and time.monotonic()<deadline and time.time()<scope[-1]:
            now = listener_service.read_health()
            if (not _window(now,scope) or draft_session.binding(db)!=scope or listener_service.STOP.exists()
                    or any(now.get(k)!=h.get(k) for k in ('pid','window_number','latest_db_event_id'))):
                break
            status = capture(db,scope,reader)
            if status not in ('observed','not_due_or_unverified'):
                print(status,flush=True)
                break
            if status=='observed':
                print(status,flush=True)
            time.sleep(5)
    finally:
        db.close()

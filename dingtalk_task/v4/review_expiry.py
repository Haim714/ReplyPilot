"""Retire superseded sync-only greeting holds. Never approve, generate or replay a reply."""
import json
import sqlite3
import time

import personal_rules as dm


_SYNC_CODES = {'manual_only', 'room_identity_unconfirmed', 'historical_message_not_live_trigger',
               'decision_risk_r2', 'unverified_contact_identity', 'historical_boundary_gap_present',
               'sync_incomplete_or_gap'}


def _resolved_sync_hold(db, room, person, eid, decision, draft, style):
    import ai_assistant as ai
    row = db.execute('''SELECT a.original_text,a.risk_codes_json,a.trigger_body_digest
        FROM message_decisions m JOIN ai_reply_drafts a ON a.room_id=m.room_id AND a.person_id=m.person_id
        WHERE m.id=? AND m.room_id=? AND m.person_id=? AND a.id=? AND m.has_work_item=0
          AND m.validity_state='superseded' AND m.risk_level='R2' AND m.decision_status='SUPERSEDED'
          AND a.user_edited=0 AND a.is_mock=0 AND a.original_text=a.edited_text
          AND m.trigger_event_ids_json=? AND a.trigger_event_ids_json=m.trigger_event_ids_json''',
        (decision,room,person,draft,json.dumps([eid]))).fetchone()
    risks = db.execute('SELECT risk_code FROM decision_risks WHERE decision_id=?',(decision,)).fetchall()
    return bool(row and [r[0] for r in risks]==['sync_incomplete_or_gap']
                and set(json.loads(row[1]))==_SYNC_CODES
                and row[2]==ai._compute_events_digest(db,[eid])
                and dm.permits(dm.bodies(db,room,[eid]),row[0],style))


def _expired(db, room, person, author, now):
    import decision_engine as de
    import scoped_reply as sr
    import draft_session
    rule=dm.get(db,room)
    scope=draft_session.binding(db)
    if (not rule or not scope or scope[:2]!=(room,person) or rule['author']!=author
            or rule['mode']!='natural' or rule['grant_id']!=scope[2] or not sr.inbox.complete(db,room)):
        return []
    cols={r[1] for r in db.execute('PRAGMA table_info(session_sync_batches)')}
    if de.blocking_sync_batch(db,room,cols,'batch_state'):
        return []
    holds=db.execute('''SELECT tail,reason,opened FROM inbox_review WHERE room=? AND handled IS NULL
        ORDER BY opened,tail''',(room,)).fetchall()
    if not 2<=len(holds)<=6 or holds[0][1]!='output' or any(h[1]!='prior' for h in holds[1:]):
        return []
    ids=[h[0] for h in holds]
    if not sr.inbox.current(db,room,ids) or sr.inbox._direct_peer(db,room,ids)!=person:
        return []
    first_position=None
    for n,(eid,reason,opened) in enumerate(holds):
        if now-opened<=90 or not dm.valid(db,room,person,[eid],rule,now):
            return []
        parts=dm.bodies(db,room,[eid])
        if dm.intent(parts) not in ('hello','ping') or dm.risk(parts):
            return []
        job=db.execute('''SELECT j.decision_id,j.draft_id,e.position FROM inbox_draft_jobs j
            JOIN context_events e ON e.id=j.tail AND e.room=j.room AND e.author=? AND e.source='snapshot'
            WHERE j.tail=? AND j.room=? AND j.status='manual_review' AND j.source='current'
              AND j.event_ids=? AND j.consent_epoch=? AND j.created<=? AND unixepoch(e.captured_at)<=?
              AND NOT EXISTS(SELECT 1 FROM ack_claims WHERE tail=e.id)
              AND NOT EXISTS(SELECT 1 FROM revisions WHERE event_id=e.id)
              AND EXISTS(SELECT 1 FROM session_sync_batches b WHERE b.room_id=e.room
                  AND b.superseded_by_batch_id IS NULL AND b.history_isolated=0 AND b.has_gap=0
                  AND b.batch_state='completed' AND b.integrity_status='complete_verified'
                  AND b.baseline_bridge_verified=1 AND b.tail_preview_matched=1
                  AND b.verified_incoming_count=1 AND b.fetched_self_count=0
                  AND b.baseline_position+1=e.position AND b.latest_preview_text=e.body)''',
            (author,eid,room,json.dumps([eid]),scope[3],opened,now-90)).fetchone()
        if not job:
            return []
        if n==0:
            first_position=job[2]
            if not _resolved_sync_hold(db,room,person,eid,job[0],job[1],rule['style']):
                return []
        elif (job[0] or job[1] or job[2]!=first_position+n or not db.execute('''SELECT 1 FROM message_decisions m
                WHERE m.room_id=? AND m.person_id=? AND m.trigger_event_ids_json=? AND m.risk_level='R1'
                  AND m.require_manual_review=0 AND m.has_work_item=0 AND m.validity_state IN ('valid','superseded')
                  AND NOT EXISTS(SELECT 1 FROM decision_risks WHERE decision_id=m.id)''',
                (room,person,json.dumps([eid]))).fetchone()):
            return []
    return holds


def archive_expired(db,room,person,author):
    if db.in_transaction:
        return 0
    with db:
        db.execute('BEGIN IMMEDIATE')
        now=time.time()
        holds=_expired(db,room,person,author,now)
        if not holds:
            return 0
        db.execute('''CREATE TABLE IF NOT EXISTS inbox_review_expirations(
            tail INTEGER PRIMARY KEY,room INTEGER NOT NULL,original_reason TEXT NOT NULL,
            opened REAL NOT NULL,expired_at REAL NOT NULL,disposition TEXT NOT NULL)''')
        for eid,reason,opened in holds:
            db.execute("INSERT INTO inbox_review_expirations VALUES(?,?,?,?,?,'expired_unsent')",
                       (eid,room,reason,opened,now))
            # handled is the existing queue's close time, not a grant or user approval.
            changed=db.execute('''UPDATE inbox_review SET handled=?,reason='expired_unsent'
                WHERE tail=? AND room=? AND reason=? AND handled IS NULL''',(now,eid,room,reason)).rowcount
            if changed!=1:
                raise sqlite3.IntegrityError('review changed')
            try:
                import message_ledger as ml
                ml.mark_review_handled(db, room, eid, terminal_state='已取消', terminal_reason='expired_unsent', now_ts=now)
            except Exception:
                pass
    return len(holds)

"""A short-lived direct-chat acknowledgement grant, separate from manual sends."""
import json
from contextlib import nullcontext
import os
from pathlib import Path
import sqlite3
import threading
import time
import uuid

import ai_assistant as ai
import decision_engine as de
import dingtalk_send_adapter as adapters
import inbox_pipeline as inbox
import real_send_executor as executor
import reply_policy
import personal_rules as dm
import conversation_guard as turns

BG_MODES = ('background_visible', 'background_occluded')
ACK_TEXTS = ('收到', '收到。', '谢谢，收到。', '收到，谢谢。')


def _db_acct(db):
    import account_guard as _ag
    return _ag.resolve_db_account_id(db)


def _authorized(db, room, person, policy):
    if (not policy['real_manual_send_enabled'] or policy['real_send_emergency_stop']
            or policy['boot_session_id'] in ('', 'boot-default', None)
            or room not in policy['real_send_authorized_rooms']
            or person not in policy['real_send_authorized_contacts']):
        return False
    aid = _db_acct(db)
    peers = db.execute('''SELECT i.person, p.identity_status, i.auto_link_blocked, l.person_id
        FROM conversations c JOIN identities i ON i.room=c.id
        LEFT JOIN identity_links l ON l.identity_id=i.id
        LEFT JOIN people p ON p.id=i.person AND p.platform=c.platform AND p.account_id=c.account_id
        WHERE c.id=? AND c.platform='dingtalk' AND c.account_id=? AND c.kind='direct'
          AND c.identity_status='confirmed' AND i.sender_type='human' ''', (room, aid)).fetchall()
    return len(peers) == 1 and tuple(peers[0]) == (person, 'confirmed', 0, person)


def _test_pair(db, room, person, receipt, policy):
    """Bind the user's choice to a consumed real test and its matching self bubble, never a name alone."""
    if (not policy['real_manual_send_enabled'] or policy['real_send_emergency_stop']
            or policy['boot_session_id'] in ('', 'boot-default', None)
            or room not in policy['real_send_authorized_rooms']
            or not executor._check_homonymous_ambiguity(db, room, person)['ok']):
        return None
    aid = _db_acct(db)
    rows = db.execute('''SELECT i.id,e.id,e.body,r.body_hash FROM real_send_receipts r
        JOIN real_send_authorizations a ON a.confirmation_id=r.confirmation_id AND a.consumed_task_id=r.task_id
        JOIN context_events e ON e.id=r.self_event_id AND e.room=r.room_id AND e.direction='self'
        JOIN conversations c ON c.id=r.room_id AND c.platform=r.platform AND c.account_id=r.account_id
        JOIN identities i ON i.room=c.id AND i.sender_type='human'
        JOIN people p ON p.id=i.person AND p.platform=c.platform AND p.account_id=c.account_id
        JOIN identity_links l ON l.identity_id=i.id AND l.person_id=p.id
        WHERE r.id=? AND r.room_id=? AND r.person_id=? AND r.room_kind='direct'
          AND r.platform='dingtalk' AND r.account_id=? AND r.is_simulated=0
          AND r.reply_kind='single_test' AND r.final_status IN ('CONFIRMED_LOCAL','DELIVERED')
          AND r.anomaly=0 AND r.needs_manual_check=0 AND r.platform_message_key!=''
          AND e.message_key=r.platform_message_key AND r.body_hash=a.body_hash
          AND a.status='consumed' AND a.mode='single_test' AND a.use_count=1 AND a.max_uses=1
          AND a.room_id=r.room_id AND a.person_id=r.person_id AND a.platform=r.platform AND a.account_id=r.account_id
          AND c.kind='direct' AND c.identity_status IN ('confirmed','inferred') AND c.title!=''
          AND p.id=r.person_id AND p.kind='human' AND p.identity_status IN ('confirmed','unverified')
          AND i.label=c.title AND p.display_name=c.title AND i.auto_link_blocked=0
          AND (SELECT count(*) FROM identities WHERE room=c.id AND sender_type!='self')=1
          AND (SELECT count(*) FROM conversations WHERE title=c.title AND account_id=c.account_id AND platform=c.platform)=1
          AND NOT EXISTS (SELECT 1 FROM context_events x WHERE x.room=c.id AND x.direction='other' AND x.author IS NOT i.id)
        ''', (receipt,room,person,aid)).fetchall()
    if len(rows)!=1 or adapters.message_text_hash(rows[0][2])!=rows[0][3]:
        return None
    return tuple(rows[0][:2])


def _pin(db, room, person, grant, policy):
    if not grant.startswith('test-'):
        return None
    pin = db.execute('''SELECT receipt,author,self_event,dt_pid,anchor,anchor_digest,baseline
        FROM ack_test_pairs WHERE grant_id=? AND room=? AND person=?''', (grant,room,person)).fetchone()
    if (not pin or _test_pair(db,room,person,pin[0],policy)!=tuple(pin[1:3])
            or ai._compute_events_digest(db,json.loads(pin[4]))!=pin[5]):
        return None
    return pin


def configure(db, room, person, *, minutes=0, confirmed=False, test_receipt=None, dingtalk_pid=None, not_after=None,
              natural_author=None, style='natural', gap=5, confirm_natural=False, persistent=False, hours=('', ''), _locked=False):
    if not dm.schedule_ok(*hours):return 'invalid_hours'
    if persistent and (persistent is not True or not natural_author or not_after is not None):return 'explicit_natural_grant_required'
    if db.in_transaction!=_locked or type(minutes) is not int or not 0 <= minutes <= 1440:
        return 'invalid_request'
    if minutes and confirmed is not True:
        return 'explicit_grant_required'
    natural=natural_author is not None
    if natural and (confirm_natural is not True or not minutes or style not in dm.STYLES or gap not in dm.GAPS):
        return 'explicit_natural_grant_required'
    with nullcontext() if _locked else db:
        if not _locked:db.execute('BEGIN IMMEDIATE')
        db.execute('''CREATE TABLE IF NOT EXISTS ack_grants(
            room INTEGER PRIMARY KEY, person INTEGER NOT NULL, grant_id TEXT UNIQUE NOT NULL,
            boot TEXT NOT NULL, version INTEGER NOT NULL, epoch REAL NOT NULL,
            floor INTEGER NOT NULL, granted REAL NOT NULL, expires REAL NOT NULL)''')
        db.execute('''CREATE TABLE IF NOT EXISTS ack_claims(
            tail INTEGER PRIMARY KEY, grant_id TEXT NOT NULL, task TEXT UNIQUE NOT NULL,
            created REAL NOT NULL, outcome TEXT NOT NULL)''')
        if not minutes:
            db.execute('DELETE FROM ack_grants WHERE room=? AND person=?', (room, person))
            return 'revoked'
        policy = executor.get_real_send_policy(db)
        pair = None
        if test_receipt is not None:
            if type(dingtalk_pid) is not int or dingtalk_pid<=0:
                return 'missing_app_binding'
            pair = _test_pair(db, room, person, test_receipt, policy)
            if not pair:
                return 'test_binding_unverified'
        elif not _authorized(db, room, person, policy):
            return 'verified_authorized_pair_required'
        if natural:
            if (room,person,natural_author) not in [tuple(r[:3]) for r in dm.contacts(db)] or (pair and pair[0]!=natural_author):
                return 'contact_changed'
            if not executor._check_homonymous_ambiguity(db,room,person)['ok']:
                return 'contact_changed'
        elif dm.get(db,room):
            return 'personal_settings_required'
        consent = db.execute('''SELECT c.epoch FROM inbox_draft_consent c JOIN inbox_draft_grants g
            ON g.epoch=c.epoch WHERE c.id=1 AND c.enabled=1 AND g.revoked_at IS NULL''').fetchone()
        if not consent:
            return 'draft_consent_required'
        now = time.time()
        expiry = dm.UNTIL_REVOKED if persistent else now+minutes*60
        if not_after is not None:
            if not now < not_after <= expiry:
                return 'invalid_deadline'
            expiry = not_after
        grant = ('nl-' if natural else '') + uuid.uuid4().hex
        if pair:
            # A local contact selection expires with this grant. Never promote the
            # identity globally or change the permanent contact allowlist.
            anchors = [r[0] for r in db.execute('''SELECT id FROM context_events WHERE room=?
                AND position IS NOT NULL AND message_key!='' ORDER BY position DESC,id DESC LIMIT 2''',(room,))]
            if len(anchors)!=2:
                return 'missing_history_anchor'
            grant = 'test-' + grant
            db.execute('''CREATE TABLE IF NOT EXISTS ack_test_pairs(
                grant_id TEXT PRIMARY KEY, room INTEGER, person INTEGER, receipt INTEGER, author INTEGER,
                self_event INTEGER, dt_pid INTEGER, anchor TEXT, anchor_digest TEXT, baseline INTEGER)''')
            db.execute('INSERT INTO ack_test_pairs VALUES(?,?,?,?,?,?,?,?,?,NULL)',
                (grant,room,person,test_receipt,*pair,dingtalk_pid,json.dumps(anchors),ai._compute_events_digest(db,anchors)))
        if natural:
            dm.write_locked(db,room,person,natural_author,'natural',style,gap,grant)
            db.execute('CREATE TABLE IF NOT EXISTS dm_schedule(room INTEGER PRIMARY KEY, grant_id TEXT UNIQUE, persistent INTEGER, start TEXT, end TEXT)')
            db.execute('INSERT OR REPLACE INTO dm_schedule VALUES(?,?,?,?,?)',(room,grant,int(persistent),*hours))
        db.execute('''INSERT OR REPLACE INTO ack_grants VALUES(?,?,?,?,?,?,
            (SELECT coalesce(max(id),0) FROM events),?,?)''',
            (room, person, grant, policy['boot_session_id'], policy['version_no'],
             consent[0], now, expiry))
    return 'enabled_future_only'


def active(db):
    has_dm = False
    aid = _db_acct(db)
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ack_grants'").fetchone():
        has_dm = bool(db.execute('''SELECT 1 FROM ack_grants g JOIN real_send_policies p
            ON p.boot_session_id=g.boot AND p.version_no=g.version
            JOIN inbox_draft_consent c ON c.epoch=g.epoch AND c.enabled=1
            JOIN inbox_draft_grants d ON d.epoch=c.epoch AND d.revoked_at IS NULL
            WHERE p.platform='dingtalk' AND p.account_id=? AND g.expires>? LIMIT 1''',
            (aid, time.time())).fetchone())
    if has_dm:
        return True
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='group_auto_rules'").fetchone():
        return bool(db.execute('''SELECT 1 FROM group_auto_rules g
            JOIN inbox_group_grants ig ON ig.room=g.room
            JOIN inbox_draft_consent c ON c.epoch=ig.epoch AND c.enabled=1
            JOIN inbox_draft_grants d ON d.epoch=c.epoch AND d.revoked_at IS NULL
            WHERE g.mode IN ('at_auto','all_auto') AND g.grant_id IS NOT NULL LIMIT 1''').fetchone())
    return False


def _matches_history(db, room, title, rows, required):
    visible = [r for r in rows if r[1] in ('self','other')]
    if len(visible)<2:
        return False
    history = db.execute('''SELECT e.id,e.message_key,e.direction,e.body FROM context_events e
        JOIN conversations c ON c.id=e.room WHERE e.room=? AND c.title=? AND e.position IS NOT NULL
        ORDER BY e.position DESC,e.id DESC LIMIT ?''',(room,title,len(visible))).fetchall()
    if not set(required).issubset({r[0] for r in history}):
        return False
    n = max([2]+[index+1 for index,r in enumerate(history) if r[0] in required])
    if len(history)<n:
        return False
    for row, event in zip(visible[::-1][:n],history[:n]):
        if (not row[0] or (row[0],row[1],row[3])!=tuple(event[1:])
                or db.execute('SELECT count(*) FROM events WHERE message_key=?',(row[0],)).fetchone()[0]!=1):
            return False
    return True


def _confirmed_overlap(db,room,person,grant,author,title,rows):
    # A previous, verified exchange on this exact persistent grant can scroll the original pin offscreen.
    if not grant.startswith('test-nl-') or not db.execute("SELECT 1 FROM sqlite_master WHERE name='capture_links'").fetchone():return False
    pair=db.execute('''SELECT t.id,e.id,e.body,r.body_hash FROM real_send_receipts r
        JOIN ack_claims k ON k.task=r.task_id AND k.grant_id=r.context_version
        JOIN context_events e ON e.room=r.room_id AND e.id=r.self_event_id AND e.direction='self'
        JOIN context_events t ON t.room=e.room AND t.id=k.tail AND t.direction='other' AND t.author=?
        JOIN dm_schedule d ON d.room=e.room AND d.grant_id=k.grant_id AND d.persistent=1
        JOIN capture_links a ON a.event_id=t.id JOIN capture_links b ON b.event_id=e.id AND b.snapshot_id=a.snapshot_id
        JOIN snapshots s ON s.id=a.snapshot_id AND s.status='saved' AND s.room=e.room
        WHERE r.room_id=? AND r.person_id=? AND r.context_version=? AND r.reply_kind='scoped_ack'
          AND r.is_simulated=0 AND r.needs_manual_check=0 AND r.anomaly=0 AND r.submitted_at_ts IS NOT NULL
          AND r.final_status IN ('CONFIRMED_LOCAL','DELIVERED') AND k.outcome IN ('CONFIRMED_LOCAL','DELIVERED')
          AND t.id=json_extract(r.trigger_event_ids_json,'$[#-1]')
          AND (
            (r.platform_message_key!='' AND r.platform_message_key=e.message_key)
            OR (r.platform_message_key='' AND e.message_key=printf('local-ax:%d:%d',e.room,e.id)
                AND e.source='snapshot' AND t.source='snapshot'
                AND NOT EXISTS(SELECT 1 FROM real_send_receipts o WHERE o.id!=r.id AND o.is_simulated=0 AND o.self_event_id=e.id))
          )
          AND e.position=t.position+1 AND a.row_index<b.row_index ORDER BY r.id DESC LIMIT 1''',
        (author,room,person,grant)).fetchone()
    return bool(pair and adapters.message_text_hash(pair[2])==pair[3] and _matches_history(db,room,title,rows,pair[:2]))


def _pid_alive(pid):
    try:
        pid = int(pid or 0)
        if pid <= 0:
            return False
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _verified_chain_overlap(db, room, person, grant, author, self_event_id, anchor_ids, title, rows):
    """P0-02 (Build 4047): Recover persistent grant baseline when original anchor scrolled offscreen.

    Requires strict unbroken verification:
    - Persistent `test-nl-*` grant on the same confirmed account/contact/receipt.
    - Visible live window matches at least 2 contiguous keyed DB tail events (including peer `author`).
    - Zero missing positions AND unbroken saved-snapshot overlap chain (`_check_snapshot_bridge`)
      from the verified anchor / original receipt self_event / latest confirmed scoped_ack receipt
      all the way to the current live tail.
    NEVER trusts nickname alone and NEVER bypasses identity checks.
    """
    if not grant.startswith('test-nl-') or not db.execute("SELECT 1 FROM sqlite_master WHERE name='capture_links'").fetchone():
        return False
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='dm_schedule'").fetchone():
        return False
    if not db.execute("SELECT 1 FROM dm_schedule WHERE room=? AND grant_id=? AND persistent=1", (room, grant)).fetchone():
        return False
    import dm_modes
    if not dm_modes.verified(db, room, person, author):
        return False
    tail_rows = db.execute(
        """SELECT id, position, direction, author, message_key FROM context_events
           WHERE room=? AND position IS NOT NULL AND coalesce(message_key,'')!=''
           ORDER BY position DESC, id DESC LIMIT 4""",
        (room,),
    ).fetchall()
    if len(tail_rows) < 2:
        return False
    tail_ids = [r[0] for r in tail_rows[:2]]
    if not any(r[2] == 'other' and r[3] == author for r in tail_rows):
        return False
    if not _matches_history(db, room, title, rows, tail_ids):
        return False
    # Choose the strongest verified historical seed: latest confirmed scoped_ack receipt on this grant,
    # else original anchor max event, else original single_test receipt self_event_id.
    seed_ids = []
    rec_row = db.execute(
        """SELECT r.self_event_id FROM real_send_receipts r
           WHERE r.room_id=? AND r.person_id=? AND r.context_version=? AND r.reply_kind='scoped_ack'
             AND r.is_simulated=0 AND r.anomaly=0 AND r.needs_manual_check=0
             AND r.final_status IN ('CONFIRMED_LOCAL','DELIVERED') AND r.self_event_id IS NOT NULL
           ORDER BY r.id DESC LIMIT 1""",
        (room, person, grant),
    ).fetchone()
    if rec_row and rec_row[0]:
        seed_ids.append(int(rec_row[0]))
    for aid in sorted([int(x) for x in (anchor_ids or []) if x], reverse=True):
        if aid not in seed_ids:
            seed_ids.append(aid)
    if self_event_id and int(self_event_id) not in seed_ids:
        seed_ids.append(int(self_event_id))
    tail_pos = int(tail_rows[0][1])
    import auto_sync
    for sid in seed_ids:
        srow = db.execute(
            "SELECT id, position, message_key FROM context_events WHERE room=? AND id=? AND position IS NOT NULL",
            (room, sid),
        ).fetchone()
        if not srow:
            continue
        seed_id, seed_pos, seed_key = int(srow[0]), int(srow[1]), srow[2]
        if seed_pos >= tail_pos:
            continue
        fwd = db.execute(
            "SELECT id, position FROM context_events WHERE room=? AND position>? AND position<=? ORDER BY position ASC, id ASC",
            (room, seed_pos, tail_pos),
        ).fetchall()
        if not fwd:
            continue
        # Ensure zero missing positions between seed_pos and tail_pos
        pos_set = {int(r[0]) for r in db.execute(
            "SELECT position FROM events WHERE room=? AND position BETWEEN ? AND ?",
            (room, seed_pos, tail_pos),
        ).fetchall()}
        if any(p not in pos_set for p in range(seed_pos, tail_pos + 1)):
            continue
        fwd_ids = [int(r[0]) for r in fwd]
        ok_bridge, _ = auto_sync._check_snapshot_bridge(
            db, room, seed_pos, fwd_ids, base_id=seed_id, base_key=seed_key
        )
        if ok_bridge is True:
            return True
    return False


def observe_baseline(db, h, title, rows, *, baseline_cap_event_id=None):
    # First verified page after opening is only a baseline, never a reply trigger.
    if db.in_transaction or not active(db):
        return
    room = h.get('active_room_id')
    if (not room or not h.get('live_account_verified') or h.get('account_id')!=_db_acct(db)
            or not h.get('session_verified') or not h.get('bottom_evidence_trusted')
            or not h.get('window_bound') or h.get('chat_window_count')!=1 or h.get('in_history_browse_mode')
            or not h.get('visible_tail_event_id') or h['visible_tail_event_id']!=h.get('latest_db_event_id')):
        return
    g = db.execute("SELECT person,grant_id,floor FROM ack_grants WHERE room=? AND grant_id LIKE 'test-%' AND expires>?",
                   (room,time.time())).fetchone()
    if not g:
        return
    import dm_rename
    rule=dm.get(db,room)
    if rule and dm_rename.pending(db,room,g[0],rule['author']):
        dm_rename.reconcile(db,h,title,rows,room,g[0],g[1])
        return
    pin = _pin(db,room,g[0],g[1],executor.get_real_send_policy(db))
    if not pin or not inbox.complete(db,room):
        return
    new_pid = h.get('dingtalk_pid')
    pid_rebind = False
    is_persistent = bool(
        g[1].startswith('test-nl-')
        and db.execute("SELECT 1 FROM sqlite_master WHERE name='dm_schedule'").fetchone()
        and db.execute("SELECT 1 FROM dm_schedule WHERE room=? AND grant_id=? AND persistent=1", (room, g[1])).fetchone()
    )
    if pin[3] != new_pid:
        # Non-persistent grants strictly require the original DingTalk PID.
        # Persistent test-nl-* grants may re-verify a restarted DingTalk process ONLY when
        # the old PID is dead and strict message-chain overlap proves the exact same conversation.
        if not (is_persistent and new_pid and int(new_pid) > 0 and not _pid_alive(pin[3])):
            return
        pid_rebind = True
    elif pin[6] is not None:
        return
    anchor_ids = json.loads(pin[4])
    overlap_ok = (
        _matches_history(db, room, title, rows, anchor_ids)
        or _confirmed_overlap(db, room, g[0], g[1], pin[1], title, rows)
        or _verified_chain_overlap(db, room, g[0], g[1], pin[1], pin[2], anchor_ids, title, rows)
    )
    if not overlap_ok:
        return
    max_ev = int(db.execute("SELECT coalesce(max(id),0) FROM events").fetchone()[0] or 0)
    target_baseline = max_ev
    if is_persistent and baseline_cap_event_id is not None:
        grant_floor = int(g[2] or 0)
        cap_id = int(baseline_cap_event_id)
        if cap_id >= grant_floor and cap_id < max_ev:
            target_baseline = cap_id
    with db:
        if pid_rebind:
            db.execute(
                "UPDATE ack_test_pairs SET dt_pid=?, baseline=? WHERE grant_id=?",
                (int(new_pid), target_baseline, g[1]),
            )
        else:
            db.execute(
                "UPDATE ack_test_pairs SET baseline=? WHERE grant_id=? AND baseline IS NULL",
                (target_baseline, g[1]),
            )


def rooms_needing_baseline(db, now_ts=None):
    """Build 4053 #2: List persistent `test-nl-*` rooms whose `ack_test_pairs.baseline` is NULL after restart."""
    if db.in_transaction or not active(db):
        return []
    if not (db.execute("SELECT 1 FROM sqlite_master WHERE name='ack_test_pairs'").fetchone()
            and db.execute("SELECT 1 FROM sqlite_master WHERE name='dm_schedule'").fetchone()):
        return []
    ts = float(now_ts if now_ts is not None else time.time())
    pol = executor.get_real_send_policy(db)
    rows = db.execute(
        """SELECT g.room, g.person, g.grant_id, g.floor, t.dt_pid, t.author, t.self_event, t.anchor, t.anchor_digest, c.title
           FROM ack_grants g
           JOIN dm_schedule s ON s.room=g.room AND s.grant_id=g.grant_id AND s.persistent=1
           JOIN dm_preferences d ON d.room=g.room AND d.person=g.person AND d.grant_id=g.grant_id AND d.mode='natural'
           JOIN ack_test_pairs t ON t.grant_id=g.grant_id AND t.room=g.room AND t.person=g.person
           JOIN conversations c ON c.id=g.room AND c.kind='direct'
           WHERE g.grant_id LIKE 'test-nl-%' AND g.boot=? AND g.version=? AND g.expires>? AND t.baseline IS NULL
           ORDER BY g.room""",
        (pol['boot_session_id'], pol['version_no'], ts),
    ).fetchall()
    return [
        {
            'room_id': int(r[0]), 'person_id': int(r[1]), 'grant_id': str(r[2]), 'floor': int(r[3] or 0),
            'dt_pid': int(r[4] or 0), 'author': int(r[5] or 0), 'self_event': int(r[6] or 0),
            'anchor_ids': json.loads(r[7] or '[]'), 'anchor_digest': str(r[8] or ''), 'title': str(r[9] or ''),
        }
        for r in rows
    ]


def recover_same_pid_baselines(db, *, live_dt_pid=None, now_ts=None):
    """Build 4053 #2: Automatically recover `ack_test_pairs.baseline` on background worker restart
    when DingTalk itself did NOT restart (`live_dt_pid == ack_test_pairs.dt_pid` & alive),
    WITHOUT stealing focus or switching the user's current DingTalk chat!

    Requires strict cryptographic & structural continuity in DB:
    1. Persistent `test-nl-*` grant matching current boot & policy version.
    2. Original DingTalk PID is STILL alive and matches `live_dt_pid`.
    3. `inbox.complete(db, room)` is True (zero open gaps / incomplete batches / pending).
    4. `dm_modes.verified(db, room, person, author)` is True (no rename/homonym ambiguity).
    5. Stored `anchor_digest == ai._compute_events_digest(db, anchor_ids)` (anchor immutable).
    6. Zero missing positions between anchor and current DB room tail.
    """
    if db.in_transaction or not active(db):
        return []
    need = rooms_needing_baseline(db, now_ts=now_ts)
    if not need:
        return []
    import dm_modes
    import auto_sync
    recovered = []
    pol = executor.get_real_send_policy(db)
    for item in need:
        room = item['room_id']
        person = item['person_id']
        gid = item['grant_id']
        dt_pid = item['dt_pid']
        if not dt_pid or not _pid_alive(dt_pid):
            continue
        if live_dt_pid is not None and int(live_dt_pid) != dt_pid:
            continue
        pin = _pin(db, room, person, gid, pol)
        if not pin or pin[6] is not None:
            continue
        if not inbox.complete(db, room) or not dm_modes.verified(db, room, person, item['author']):
            continue
        anchor_ids = [int(x) for x in item['anchor_ids'] if int(x) > 0]
        if len(anchor_ids) < 2 or ai._compute_events_digest(db, anchor_ids) != item['anchor_digest']:
            continue
        # Verify unbroken position chain from anchor max position to current DB tail position
        tail_row = db.execute(
            "SELECT id, position FROM context_events WHERE room=? AND position IS NOT NULL ORDER BY position DESC, id DESC LIMIT 1",
            (room,),
        ).fetchone()
        anc_pos_row = db.execute(
            f"SELECT max(position) FROM context_events WHERE room=? AND id IN ({','.join('?' for _ in anchor_ids)}) AND position IS NOT NULL",
            (room, *anchor_ids),
        ).fetchone()
        if not tail_row or not anc_pos_row or anc_pos_row[0] is None:
            continue
        anc_pos, tail_pos = int(anc_pos_row[0]), int(tail_row[1])
        if tail_pos < anc_pos:
            continue
        pos_set = {
            int(r[0]) for r in db.execute(
                "SELECT position FROM events WHERE room=? AND position BETWEEN ? AND ?",
                (room, anc_pos, tail_pos),
            ).fetchall()
        }
        if any(p not in pos_set for p in range(anc_pos, tail_pos + 1)):
            continue
        # If there are newer events after anchor, verify snapshot overlap bridge or confirmed receipt continuity
        if tail_pos > anc_pos:
            anc_max_id = max(anchor_ids)
            anc_key_row = db.execute("SELECT message_key FROM context_events WHERE id=?", (anc_max_id,)).fetchone()
            fwd_ids = [
                int(r[0]) for r in db.execute(
                    "SELECT id FROM context_events WHERE room=? AND position>? AND position<=? ORDER BY position ASC, id ASC",
                    (room, anc_pos, tail_pos),
                ).fetchall()
            ]
            ok_bridge, _ = auto_sync._check_snapshot_bridge(
                db, room, anc_pos, fwd_ids, base_id=anc_max_id, base_key=(anc_key_row[0] if anc_key_row else None),
            )
            if ok_bridge is not True:
                continue
        max_ev = int(db.execute("SELECT coalesce(max(id),0) FROM events").fetchone()[0] or 0)
        target_baseline = max(int(item['floor']), max_ev)
        with db:
            cur = db.execute(
                "UPDATE ack_test_pairs SET baseline=? WHERE grant_id=? AND baseline IS NULL",
                (target_baseline, gid),
            )
        if cur.rowcount:
            recovered.append({'room_id': room, 'person_id': person, 'grant_id': gid, 'baseline': target_baseline})
    return recovered


def verified_receipt_request(db, room, person, eid, text, now):
    """Session-local proof only: one new request, two consecutive overlapping captures."""
    if text not in ACK_TEXTS or not active(db):
        return False
    policy = executor.get_real_send_policy(db)
    row = db.execute('''SELECT g.grant_id,g.granted,g.floor,j.created,j.consent_epoch,e.body,e.author,
                    e.captured_at,e.position,j.event_ids
        FROM ack_grants g JOIN inbox_draft_jobs j ON j.room=g.room AND j.consent_epoch=g.epoch
        JOIN context_events e ON e.room=g.room AND e.id=j.tail
        JOIN message_decisions m ON m.id=j.decision_id AND m.room_id=g.room AND m.person_id=g.person
        WHERE g.room=? AND g.person=? AND g.boot=? AND g.version=? AND g.expires>?
          AND j.tail=? AND j.source='current' AND j.status IN ('generating','draft_ready')
          AND e.direction='other' AND e.source='snapshot' AND e.message_key!=''
          AND m.risk_level='R1' AND m.auto_reply_candidate=1 AND m.require_manual_review=0
          AND m.has_work_item=0 AND m.validity_state='valid' AND m.needs_reply=1 AND m.allow_draft=1
          AND m.allow_cloud_analysis=1''',(room,person,policy['boot_session_id'],policy['version_no'],now,eid)).fetchone()
    if not row:
        return False
    grant,start,floor,created,epoch,body,author,captured,pos,raw = row
    pin = _pin(db,room,person,grant,policy)
    cap = de._parse_captured_epoch(captured)
    if (not pin or pin[6] is None or eid<=max(pin[6],floor) or author!=pin[1] or json.loads(raw)!=[eid]
            or not cap or not start<=cap<=now or not start<=created<=now or now-cap>90 or now-created>90
            or not de.RECEIPT_REQUEST_RE.fullmatch(body.strip()) or not inbox.current(db,room,[eid])
            or not inbox._grant_covers_job(db,epoch,created,[eid]) or inbox._direct_peer(db,room,[eid])!=person):
        return False
    previous = db.execute('''SELECT id FROM context_events WHERE room=? AND position<?
        ORDER BY position DESC,id DESC LIMIT 1''',(room,pos)).fetchone()
    if not previous:
        return False
    pages = db.execute('''SELECT s.id,s.captured_at,s.status,
          EXISTS(SELECT 1 FROM capture_links WHERE snapshot_id=s.id AND event_id=?),
          EXISTS(SELECT 1 FROM capture_links WHERE snapshot_id=s.id AND event_id=?)
        FROM snapshots s WHERE s.room=? AND s.id<=(SELECT min(snapshot_id) FROM capture_links WHERE event_id=?)
        ORDER BY s.id DESC LIMIT 2''',(previous[0],eid,room,eid)).fetchall()
    if len(pages)!=2 or tuple(pages[0][2:])!=('saved',1,1) or tuple(pages[1][2:])!=('saved',1,0):
        return False
    prior = de._parse_captured_epoch(pages[1][1])
    if not prior or prior>cap:
        return False
    events = de._fetch_room_context_events(db,room,limit=30)
    if not events or events[-1]['event_id']!=eid:
        return False
    live = de.assess_message_live_eligibility(events[-1],db=db,room_id=room,room_events=events,
        baseline_event_id=max(pin[6],floor),now_ts=now,ttl_sec=90)
    return live['status']=='LIVE_CONFIRMED' and live['auto_send_eligible']


def verified_natural(db,room,person,ids,text,now):
    """Prove every message in this exact live suffix, including multi-row snapshots."""
    if not ids or len(ids)>6 or not active(db) or not dm.in_hours(db,room,now):return False
    rule=dm.get(db,room)
    if not rule or rule['mode']!='natural' or not dm.valid(db,room,person,ids,rule,now):return False
    grant=rule['grant_id']
    _prior_blk = dm.blocking_uncertain_review(db,room,ids[-1]) if inbox.draft_all_risks_enabled(db) else dm.prior_review(db,room,ids[-1])
    if not grant or not dm.is_natural(grant) or _prior_blk:return False
    policy=executor.get_real_send_policy(db)
    dialogue=bool(dm.expanded(db,room,person,ids))
    row=db.execute('''SELECT g.granted,g.floor,g.epoch,j.created,j.event_ids,m.trigger_event_ids_json,m.risk_level,m.has_work_item,m.id
        FROM ack_grants g JOIN inbox_draft_jobs j ON j.room=g.room AND j.consent_epoch=g.epoch
        JOIN message_decisions m ON m.id=j.decision_id AND m.room_id=g.room AND m.person_id=g.person
        WHERE g.room=? AND g.person=? AND g.grant_id=? AND g.boot=? AND g.version=? AND g.expires>?
        AND j.source='current' AND j.tail=? AND j.status IN ('generating','draft_ready')
        AND m.risk_level IN ('R0','R1','R2') AND m.auto_reply_candidate=1 AND m.require_manual_review=0
        AND m.validity_state='valid' AND m.needs_reply=1 AND m.allow_draft=1 AND m.allow_cloud_analysis=1''',
        (room,person,grant,policy['boot_session_id'],policy['version_no'],now,ids[-1])).fetchone()
    if not row:return False
    start,floor,epoch,created,raw,decids,level,work,did=row
    if not dialogue and (level!='R1' or work):return False
    if level=='R2' and not dm.discussion_decision(db,room,person,ids,did):return False
    if (ids!=sorted(set(ids)) or json.loads(raw)!=ids or json.loads(decids)!=ids or not start<=created<=now
            or now-created>90 or not inbox.current(db,room,ids) or inbox._direct_peer(db,room,ids)!=person
            or not inbox._grant_covers_job(db,epoch,created,ids)
            or not dm.permits(dm.bodies(db,room,ids),text,rule['style'],dialogue=dialogue)):return False
    pinned=grant.startswith('test-')
    if pinned:
        pin=_pin(db,room,person,grant,policy)
        if not pin or pin[6] is None or pin[1]!=rule['author']:return False
        floor=max(floor,pin[6])
    elif not _authorized(db,room,person,policy):return False
    events=de._fetch_room_context_events(db,room,limit=30)
    if min(ids)<=floor or [e['event_id'] for e in events[-len(ids):]]!=ids:return False
    previous_page=None
    for i,event in enumerate(events[-len(ids):]):
        cap=de._parse_captured_epoch(event['captured_at'])
        if not cap or not start<=cap<=now or now-cap>90:return False
        live=de.assess_message_live_eligibility(event,db=db,room_id=room,room_events=events,
            baseline_event_id=floor,now_ts=now,ttl_sec=90)
        if live['status']!='LIVE_CONFIRMED' or not live['auto_send_eligible']:return False
        if not pinned and event['source']=='live':continue
        if event['source']!='snapshot' or len(events)<=len(ids):return False
        prev_idx = len(events) - len(ids) + i - 1
        prev = events[prev_idx]['event_id']
        # Native AXTextArea snapshots skip non-text media bubbles ([图片]/[表情]/[语音]) and unkeyed
        # legacy orphan fragments (0 capture_links); walk back past those ONLY so real text-anchor
        # continuity across two consecutive saved snapshots is verified cleanly!
        import background_sync as _bg_nt
        while prev_idx > 0:
            pe = events[prev_idx]
            p_has_links = bool(db.execute("SELECT 1 FROM capture_links WHERE event_id=? LIMIT 1", (int(pe['event_id']),)).fetchone())
            if _bg_nt._is_native_nontext_row(pe.get('body'), message_key=pe.get('message_key'), has_links=p_has_links):
                prev_idx -= 1
                prev = events[prev_idx]['event_id']
            else:
                break
        pages=db.execute('''SELECT s.id,s.captured_at,s.status,
              EXISTS(SELECT 1 FROM capture_links WHERE snapshot_id=s.id AND event_id=?),
              EXISTS(SELECT 1 FROM capture_links WHERE snapshot_id=s.id AND event_id=?)
            FROM snapshots s WHERE s.room=? AND s.id<=(SELECT min(snapshot_id) FROM capture_links WHERE event_id=?)
            ORDER BY s.id DESC LIMIT 2''',(prev,ids[i],room,ids[i])).fetchall()
        if len(pages)!=2 or tuple(pages[0][2:])!=('saved',1,1):return False
        if pages[0][0]!=previous_page:
            if tuple(pages[1][2:])!=('saved',1,0):return False
            prior=de._parse_captured_epoch(pages[1][1])
            if not prior or prior>cap:return False
            previous_page=pages[0][0]
    return True


AUTO_SEND_BLOCKED_RISK_CODES = frozenset({
    'manual_only', 'manual_review_only', 'unverified_evidence', 'high_risk', 'critical',
    'finance', 'legal', 'confidential',
    'promise', 'complaint', 'custom_high', 'payment', 'transfer', 'contract',
    'room_identity_unconfirmed', 'unverified_contact_identity',
    'historical_message_not_live_trigger', 'historical_boundary_gap_present',
    'prompt_injection', 'policy_blocked',
})


def _draft_risk_blocks_auto_send(draft_risk_level, risk_codes_json):
    """Build 4052 #1: High/critical drafts and manual-only/unverified risk codes NEVER enter auto-send,
    even when `draft_all_risks` is enabled for human-review draft generation!"""
    if str(draft_risk_level or '').strip().lower() in ('high', 'critical'):
        return True
    try:
        codes = json.loads(risk_codes_json or '[]') if isinstance(risk_codes_json, str) else list(risk_codes_json or [])
    except (ValueError, TypeError):
        return True
    return any(str(c or '').strip().lower() in AUTO_SEND_BLOCKED_RISK_CODES for c in codes)


def group_candidate(db, room, now, *, submitting_task=''):
    """Safe, rate-limited auto-reply candidate for an explicitly authorized DingTalk group chat."""
    import group_rules as gr
    grule = gr.get(db, room)
    if not grule or grule['mode'] not in ('at_auto', 'all_auto') or not grule.get('grant_id'):
        return None
    _grp_prior_blk = dm.blocking_uncertain_review(db, room, -1) if inbox.draft_all_risks_enabled(db) else dm.prior_review(db, room, -1)
    if not inbox.complete(db, room) or _grp_prior_blk:
        return None
    policy = executor.get_real_send_policy(db)
    if policy.get('real_send_emergency_stop'):
        return None
    gpol = reply_policy.get_global_execution_policy(db)
    if gpol.get('emergency_stop_active') or not gpol.get('allow_group_processing', True):
        return None
    if room not in (policy.get('real_send_authorized_rooms') or []):
        return None
    live_ttl = 180
    grant = grule['grant_id']
    start = float(grule['changed'])
    floor = int(grule['floor'])
    # Build 4052 #1 & #2: UNCONDITIONALLY enforce manual-review & auto-send decision boundaries!
    # `draft_all_risks` NEVER relaxes auto-send gates!
    dec_clause = (
        "AND m.validity_state='valid' AND m.needs_reply=1 AND m.allow_draft=1 AND m.allow_cloud_analysis=1 "
        "AND m.require_manual_review=0 AND m.auto_reply_candidate=1 AND m.risk_level IN ('R0','R1','R2')"
    )
    row = db.execute(f'''SELECT j.tail,j.event_ids,j.created,j.consent_epoch,j.decision_id,a.id,
            a.original_text,a.person_id,a.trigger_event_ids_json,
            m.trigger_event_ids_json,a.trigger_body_digest,m.risk_level,a.risk_level,a.risk_codes_json
        FROM inbox_draft_jobs j JOIN ai_reply_drafts a ON a.id=j.draft_id AND a.room_id=j.room
        JOIN message_decisions m ON m.id=j.decision_id AND m.room_id=j.room AND m.person_id=a.person_id
        JOIN inbox_group_grants ig ON ig.room=j.room AND ig.epoch=j.consent_epoch
        JOIN inbox_draft_consent c ON c.enabled=1 AND c.epoch=ig.epoch AND c.model=a.model_name AND c.endpoint=a.base_url
        WHERE j.room=? AND j.source='current' AND j.status='draft_ready'
          {dec_clause}
          AND a.is_mock=0 AND a.user_edited=0 AND a.validity_state='valid' AND a.risk_level IN ('low','medium')
          AND a.edited_text=a.original_text AND a.request_key!=''
          AND EXISTS (SELECT 1 FROM ai_cost_usage u WHERE u.request_key=a.request_key AND u.is_mock=0
            AND u.room_id=j.room AND u.person_id=a.person_id AND u.status='ok' AND u.op_type='analyze_and_draft')
        ORDER BY j.tail DESC LIMIT 1''', (room,)).fetchone()
    if not row:
        return None
    tail, raw, created, epoch, decision, draft, text, person, drids, decids, digest, level, output, codes = row
    ids = json.loads(raw)
    if (not ids or ids[-1] != tail or ids != sorted(set(ids)) or ids != json.loads(drids) or ids != json.loads(decids)
            or min(ids) <= floor or not start <= created <= now or now - created > live_ttl
            or not inbox._grant_covers_job(db, epoch, created, ids)
            or not inbox.current(db, room, ids)
            or not gr.verified_group_speaker(db, room, ids, person, grule['mode'])
            or not digest or digest != ai._compute_events_digest(db, ids)):
        return None
    if dm.risk([text], db=db) or dm.risk(dm.bodies(db, room, ids), db=db) or _draft_risk_blocks_auto_send(output, codes):
        return None
    events = de._fetch_room_context_events(db, room, limit=max(30, len(ids) + 1))
    if [e['event_id'] for e in events[-len(ids):]] != ids:
        return None
    for event in events[-len(ids):]:
        if ai.HIGH_STAKES_RE.search(event['body']) or ai.PROMPT_INJECTION_RE.search(event['body']):
            return None
        captured = de._parse_captured_epoch(event['captured_at'])
        if not captured or not int(start) <= captured <= now + 1 or now - captured > live_ttl or event['source'] not in ('live', 'snapshot'):
            return None
        live = de.assess_message_live_eligibility(event, db=db, room_id=room, room_events=events,
            baseline_event_id=floor, now_ts=now, ttl_sec=live_ttl)
        if live['status'] != 'LIVE_CONFIRMED' or not live['auto_send_eligible']:
            return None
    gate = reply_policy.evaluate_authorization(db, room_id=room, person_id=person, room_kind='group',
        risk_level=level, eligibility_status='LIVE_CONFIRMED', now_ts=now,
        decision=dict(decision_id=decision, auto_reply_candidate=True, require_manual_review=False,
                      allow_draft=True, allow_cloud_analysis=True, validity_state='valid'))
    if gate['blocked'] or gate['require_manual_review'] or not gate['allow_auto_candidate']:
        return None
    # Strict group rate limit: explicit @self (`at_auto`) supports multi-turn Q&A with a safe
    # anti-loop cooldown (10s) and bounded 10m cap, while `all_auto` keeps conservative room limits.
    rl = gpol.get('rate_limits') or {}
    if grule['mode'] == 'at_auto':
        min_int = max(8, min(15, int(rl.get('room_min_interval_sec') or 15)))
        grp_10m = max(10, int(rl.get('group_10m_max') or 10))
    else:
        min_int = max(15, int(rl.get('room_min_interval_sec') or 60))
        grp_10m = max(1, int(rl.get('group_10m_max') or 2))
    if db.execute('''SELECT 1 FROM real_send_receipts WHERE room_id=? AND is_simulated=0
            AND NOT (task_id=? AND final_status='SUBMITTING')
            AND (final_status IN ('OUTCOME_UNKNOWN','MANUAL_ACTION_REQUIRED','SUBMITTING') OR submitted_at_ts>?) LIMIT 1''',
            (room, submitting_task, now - min_int)).fetchone():
        return None
    sent_10m = db.execute('''SELECT count(*) FROM real_send_receipts WHERE room_id=? AND is_simulated=0
            AND final_status IN ('CONFIRMED_LOCAL','DELIVERED') AND submitted_at_ts>?''',
            (room, now - 600)).fetchone()[0]
    if sent_10m >= grp_10m:
        return None
    return dict(room_id=room, person_id=person, trigger_event_ids=ids, decision_id=decision,
                draft_id=str(draft), body=text, context_version=grant)


def candidate(db, room, now, *, submitting_task=''):
    ck = db.execute("SELECT kind FROM conversations WHERE id=?", (room,)).fetchone()
    if ck and ck[0] == 'group':
        return group_candidate(db, room, now, submitting_task=submitting_task)
    policy = executor.get_real_send_policy(db)
    live_ttl = 180
    # Build 4052 #1 & #2: STRICT separation of draft generation (`draft_all_risks`) from real auto-send!
    # Unconditionally enforce decision manual-review / auto-candidate / non-high-risk boundaries.
    dm_dec_clause = (
        "AND m.validity_state='valid' AND m.needs_reply=1 AND m.allow_draft=1 AND m.allow_cloud_analysis=1 "
        "AND m.require_manual_review=0 AND m.auto_reply_candidate=1 AND m.risk_level IN ('R0','R1','R2')"
    )
    row = db.execute(f'''SELECT j.tail,j.event_ids,j.created,j.consent_epoch,j.decision_id,a.id,
            a.original_text,a.person_id,g.grant_id,g.granted,g.floor,a.trigger_event_ids_json,
            m.trigger_event_ids_json,a.trigger_body_digest,m.risk_level,m.has_work_item,a.risk_level,a.risk_codes_json
        FROM inbox_draft_jobs j JOIN ai_reply_drafts a ON a.id=j.draft_id AND a.room_id=j.room
        JOIN message_decisions m ON m.id=j.decision_id AND m.room_id=j.room AND m.person_id=a.person_id
        JOIN ack_grants g ON g.room=j.room AND g.person=a.person_id AND g.epoch=j.consent_epoch
        JOIN inbox_draft_consent c ON c.enabled=1 AND c.epoch=g.epoch AND c.model=a.model_name AND c.endpoint=a.base_url
        WHERE j.room=? AND j.source='current' AND j.status='draft_ready' AND g.expires>?
          AND g.boot=? AND g.version=? {dm_dec_clause}
          AND a.is_mock=0 AND a.user_edited=0 AND a.validity_state='valid' AND a.risk_level IN ('low','medium')
          AND a.edited_text=a.original_text AND a.request_key!=''
          AND EXISTS (SELECT 1 FROM ai_cost_usage u WHERE u.request_key=a.request_key AND u.is_mock=0
            AND u.room_id=j.room AND u.person_id=a.person_id AND u.status='ok' AND u.op_type='analyze_and_draft')
        ORDER BY j.tail DESC LIMIT 1''', (room, now, policy['boot_session_id'], policy['version_no'])).fetchone()
    if not row:
        return None
    tail, raw, created, epoch, decision, draft, text, person, grant, start, floor, drids, decids, digest,level,work,output,codes = row
    ids = json.loads(raw)
    natural=dm.is_natural(grant)
    if _draft_risk_blocks_auto_send(output, codes) or dm.risk([text], db=db) or dm.risk(dm.bodies(db, room, ids), db=db):
        return None
    if (level!='R1' or work) and not (natural and dm.expanded(db,room,person,ids)):return None
    if not dm.draft_allowed(db,room,person,ids,decision,level,output,codes):return None
    if natural:
        if not verified_natural(db,room,person,ids,text,now):return None
        if not db.execute('''SELECT 1 FROM ai_reply_drafts a JOIN dm_preferences p ON p.room=a.room_id
            WHERE a.id=? AND a.style_code=p.style AND p.grant_id=?''',(draft,grant)).fetchone():return None
    elif dm.get(db,room):return None
    if grant.startswith('test-'):
        pin = _pin(db,room,person,grant,policy)
        if not pin or pin[6] is None or (not natural and (ids!=[tail] or not verified_receipt_request(db,room,person,tail,text,now))):
            return None
        floor = max(floor,pin[6])
    elif not _authorized(db, room, person, policy):
        return None
    if ((not natural and text not in ACK_TEXTS) or not ids or ids[-1] != tail
            or ids != sorted(set(ids)) or ids != json.loads(drids) or ids != json.loads(decids)
            or min(ids) <= floor or not start <= created <= now or now-created > live_ttl
            or not inbox._grant_covers_job(db, epoch, created, ids)
            or not inbox.current(db, room, ids) or inbox._direct_peer(db, room, ids) != person
            or not digest or digest != ai._compute_events_digest(db, ids)):
        return None
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='multichannel_candidates'").fetchone():
        if db.execute(f'''SELECT 1 FROM multichannel_candidates mc WHERE mc.room_id=? AND mc.detected_at<?
            AND mc.channel IN ('notification_banner','session_list') AND (mc.matched_event_id IN ({','.join('?'*len(ids))})
              OR (mc.matched_event_id IS NULL AND mc.status!='IGNORED' AND (mc.unread_hint>0 OR mc.channel='notification_banner')
                AND mc.baseline_max_position IS (SELECT max(position) FROM context_events WHERE room=?
                  AND position<(SELECT position FROM context_events WHERE id=?))
                AND NOT EXISTS(
                  SELECT 1 FROM context_events se
                  WHERE se.room=mc.room_id AND se.direction='self'
                    AND (mc.baseline_max_position IS NULL OR se.position<=mc.baseline_max_position)
                    AND replace(replace(coalesce(se.body,''),' ',''),char(10),'') = replace(replace(coalesce(mc.preview_text,''),' ',''),char(10),'')
                ))) LIMIT 1''',
            (room, start, *ids, room, ids[0])).fetchone():
            return None
    events = de._fetch_room_context_events(db, room, limit=max(30, len(ids)+1))
    if [e['event_id'] for e in events[-len(ids):]] != ids:
        return None
    for event in events[-len(ids):]:
        if ai.HIGH_STAKES_RE.search(event['body']) or ai.PROMPT_INJECTION_RE.search(event['body']):
            return None
        captured = de._parse_captured_epoch(event['captured_at'])
        if not captured or not start <= captured <= now or now-captured > live_ttl or event['source'] not in ('live','snapshot'):
            return None
        live = de.assess_message_live_eligibility(event, db=db, room_id=room, room_events=events,
            baseline_event_id=floor, now_ts=now, ttl_sec=live_ttl)
        if live['status'] != 'LIVE_CONFIRMED' or not live['auto_send_eligible']:
            return None
    gate = reply_policy.evaluate_authorization(db, room_id=room, person_id=person, room_kind='direct',
        risk_level=level, eligibility_status='LIVE_CONFIRMED', now_ts=now,
        decision=dict(decision_id=decision,dialogue_ids=ids,auto_reply_candidate=True, require_manual_review=False, allow_draft=True,
                      allow_cloud_analysis=True, validity_state='valid'))
    if gate['blocked'] or gate['require_manual_review'] or not gate['allow_auto_candidate']:
        return None
    if natural:
        if turns.check(db,room,person,ids,now,task=submitting_task):
            return None
    elif db.execute('''SELECT 1 FROM real_send_receipts WHERE room_id=? AND is_simulated=0
            AND NOT (task_id=? AND final_status='SUBMITTING') AND
            (final_status IN ('OUTCOME_UNKNOWN','MANUAL_ACTION_REQUIRED','SUBMITTING') OR submitted_at_ts>?) LIMIT 1''',
            (room, submitting_task, now-300)).fetchone():
        return None
    return dict(room_id=room, person_id=person, trigger_event_ids=ids, decision_id=decision,
                draft_id=str(draft), body=text, context_version=grant)


def bound(db, conf, body, task):
    if not db.in_transaction or conf['confirmed_by'] != 'scoped_reply':
        return False
    item = candidate(db, conf['room_id'], time.time(), submitting_task=task)
    return bool(item and item['body'] == body and all(item[k] == conf[k] for k in item if k != 'body')
        and db.execute('''SELECT 1 FROM ack_claims WHERE task=? AND grant_id=? AND tail=?
            AND outcome='claimed' ''', (task, item['context_version'], item['trigger_event_ids'][-1])).fetchone())


def _refresh_health_with_live_window_probe(base_h, *, allow_idle_foreground=False):
    """Build 4053 #3: Re-probe the REAL live OS window state right before sending!
    NEVER fabricate `window_probe_ts` from a cached health dict if the live probe fails."""
    import background_sync as sync
    out = dict(base_h or {})
    try:
        ws = sync.window_state()
    except Exception:
        ws = {'ok': False, 'state': 'probe_error', 'window_mode_7': 'unknown'}
    if not isinstance(ws, dict) or not ws.get('ok'):
        out['window_bound'] = False
        out['window_state'] = str((ws or {}).get('state') or 'probe_failed')
        out['window_mode_7'] = str((ws or {}).get('window_mode_7') or (ws or {}).get('state') or 'unknown')
        out['input_box_verified'] = False
        return out
    now_t = time.time()
    out['window_probe_ts'] = now_t
    if allow_idle_foreground or (0 <= now_t - float(out.get('heartbeat') or 0) < 25.0):
        out['heartbeat'] = now_t
    if ws.get('dingtalk_pid'):
        out['dingtalk_pid'] = int(ws['dingtalk_pid'])
    out['window_state'] = ws.get('state')
    out['window_mode_7'] = ws.get('window_mode_7') or ws.get('state')
    out['window_active'] = ws.get('active')
    out['window_occluded'] = ws.get('occluded')
    out['window_onscreen'] = ws.get('onscreen')
    out['window_fully_covered'] = ws.get('fully_covered')
    out['window_covered_ratio'] = ws.get('covered_ratio')
    # 4080: never lose the unattended-session flags when refreshing live window health.
    out['screen_locked'] = bool(ws.get('screen_locked'))
    out['display_asleep'] = bool(ws.get('display_asleep'))
    out['unattended_session'] = bool(ws.get('unattended_session')
                                    or ws.get('screen_locked') or ws.get('display_asleep'))
    if ws.get('number') is not None:
        out['window_number'] = ws.get('number')
    if ws.get('window_count') is not None:
        out['window_count'] = ws.get('window_count')
    if ws.get('chat_window_count') is not None:
        out['chat_window_count'] = ws.get('chat_window_count')
    out['window_bound'] = bool(ws.get('window_bound')) if 'window_bound' in ws else bool(out.get('window_bound'))
    out['input_state'] = ws.get('input_state') or 'unknown'
    out['ime_composing'] = bool(ws.get('ime_composing', False))
    out['user_typing'] = bool(ws.get('user_typing', False))
    if ws.get('input_box_verified') and (ws.get('window_bound') is not False):
        out['input_box_verified'] = True
        out['input_box_empty'] = bool(ws.get('input_box_empty'))
        out['input_box_not_empty'] = not bool(ws.get('input_box_empty'))
    else:
        out['input_box_verified'] = False
        out.pop('input_box_empty', None)
        out.pop('input_box_not_empty', None)
    return out


class _LiveAdapter(adapters.DingTalkRealSendAdapter):
    def __init__(self, db, item, *, allow_idle_foreground=False, health_dict=None):
        super().__init__(db=db, health_dict=(dict(health_dict) if (allow_idle_foreground and isinstance(health_dict, dict)) else None), allow_enter_fallback=False)
        self.item = item
        self.allow_idle_foreground = bool(allow_idle_foreground)
        self._ax_binding = (0,0)
        # 4077: Per-phase short-TTL memoization eliminates back-to-back duplicate window_probe /
        # validate_target subprocesses within the SAME pre-write step (<0.35s/0.6s), while ALWAYS
        # invalidating completely before post-write `confirm_submission()`!
        self._cached_live_health = None   # (monotonic_ts, dict)
        self._cached_valid_target = None  # (monotonic_ts, spec_key, result_dict)

    def _invalidate_live_caches(self):
        self._cached_live_health = None
        self._cached_valid_target = None

    def _get_live_health(self):
        now_m = time.monotonic()
        if self._cached_live_health and (now_m - self._cached_live_health[0]) <= 0.35:
            return dict(self._cached_live_health[1])
        base = self.health_dict if (self.allow_idle_foreground and isinstance(self.health_dict, dict)) else super()._get_live_health()
        fresh = _refresh_health_with_live_window_probe(base, allow_idle_foreground=self.allow_idle_foreground)
        self._cached_live_health = (now_m, dict(fresh))
        return fresh

    def _run_bridge_inspect(self, window_number=None):
        pid, win = self._ax_binding
        if not pid or not win or window_number not in (None,win):
            return dict(ok=False,code='background_ax_unverified')
        cmd = ['--inspect','--window-number',str(win),'--scoped-ax-pid',str(pid)]
        if self.allow_idle_foreground:
            cmd.append('--allow-foreground')
        b = super()._run_bridge_cmd(cmd)
        if b.get('ok') and (not b.get('direct_ax') or b.get('occluded')
                or (not self.allow_idle_foreground and b.get('active'))
                or b.get('window_number')!=win or b.get('dingtalk_pid')!=pid):
            return dict(
                ok=False, code='background_ax_unverified',
                reason=f"dax={b.get('direct_ax')},occ={b.get('occluded')},act={b.get('active')},wn={b.get('window_number')}!={win},pid={b.get('dingtalk_pid')}!={pid}",
            )
        return b

    def _run_bridge_cmd(self, args):
        pid, win = self._ax_binding
        if (not pid or not win or '--allow-enter-fallback' in args or '--window-number' not in args
                or args.index('--window-number')+1>=len(args)
                or args[args.index('--window-number')+1]!=str(win)):
            return dict(ok=False,code='background_ax_unverified')
        extra = ['--scoped-ax-pid', str(pid)] + (['--allow-foreground'] if self.allow_idle_foreground else [])
        return super()._run_bridge_cmd([*args, *extra])

    def _matches(self, spec, *, post_write=False):
        import background_sync as sync
        self._last_match_reason = ''
        try:
            if sync.STOP.exists():
                self._last_match_reason = 'sync_stop'
                return False
            room = self.item['room_id']
            tail = self.item['trigger_event_ids'][-1]
            meta = {}
            from native_reply import reread
            title, rows = reread(self.db,room,meta)
            # Reuse fresh live window_probe within 350ms (post-write always invalidates first!)
            now_m = time.monotonic()
            if self._cached_live_health and (now_m - self._cached_live_health[0]) <= 0.35 and self._cached_live_health[1].get('window_number'):
                _ch = self._cached_live_health[1]
                w = {
                    'ok': True, 'window_bound': _ch.get('window_bound'), 'number': _ch.get('window_number'),
                    'dingtalk_pid': _ch.get('dingtalk_pid'), 'ime_composing': _ch.get('ime_composing', False),
                    'user_typing': _ch.get('user_typing', False), 'window_mode_7': _ch.get('window_mode_7'),
                }
            else:
                w = sync.window_state()
            allowed_modes = (*BG_MODES, 'foreground_visible') if self.allow_idle_foreground else BG_MODES
            if (not w.get('ok') or not w.get('window_bound') or w.get('number') != spec['expected_window_number']
                    or w.get('dingtalk_pid') != spec['expected_dingtalk_pid'] or w.get('ime_composing',True)
                    or (not post_write and w.get('user_typing',True)) or sync.scrolling() or w.get('window_mode_7') not in allowed_modes):
                self._last_match_reason = f"win(ok={w.get('ok')},wb={w.get('window_bound')},wn={w.get('number')}!={spec.get('expected_window_number')},pid={w.get('dingtalk_pid')},ime={w.get('ime_composing')},ut={w.get('user_typing')},scr={sync.scrolling()},m7={w.get('window_mode_7')})"
                return False
            expected_acct = _db_acct(self.db)
            acct = sync.resolve_real_account_evidence(self.db, observed_self_label=meta.get('self_label'),
                observed_dingtalk_pid=w['dingtalk_pid'])
            if not acct['live_account_verified'] or acct['account_id']!=expected_acct:
                self._last_match_reason = f"acct({acct.get('live_account_verified')},{acct.get('account_id')})"
                return False
            # 4077: `reread()` already ran `ntObserve()` and proved native scrollbar >=0.9999 + doc bottom geometry;
            # pass that independent bottom evidence directly instead of spawning a redundant `bottom_geometry_probe`!
            _ib = (
                {'independent_bottom_evidence': True, 'room': title, 'jump_hint': False,
                 'has_content_geometry': True, 'at_bottom_geometry': True}
                if (meta.get('reader_path') == 'native_table' and meta.get('read_only') and meta.get('native_bottom'))
                else None
            )
            bot = sync.verify_visible_chat_bottom(self.db, room, rows, scroll_cursor=meta.get('scroll_cursor'), independent_bottom=_ib)
            if self.item['context_version'].startswith('test-'):
                pin = _pin(self.db,room,self.item['person_id'],self.item['context_version'],
                           executor.get_real_send_policy(self.db))
                if (not pin or pin[3]!=w['dingtalk_pid'] or pin[6] is None
                        or not _matches_history(self.db,room,title,rows,self.item['trigger_event_ids'])):
                    self._last_match_reason = f"pin_hist(pin={bool(pin)},pid_ok={bool(pin and pin[3]==w['dingtalk_pid'])},base={pin[6] if pin else None},title={title})"
                    return False
            last = [r for r in rows if r[1] in ('self','other')][-1]
            ok_tail = bool(bot['bottom_evidence_trusted'] and bot['matched_by_key'] and bot['visible_tail_event_id']==tail
                and last[1]=='other' and self.db.execute('''SELECT 1 FROM context_events e JOIN conversations c ON c.id=e.room
                    WHERE e.id=? AND c.id=? AND c.title=? AND e.message_key=? AND e.body=?''',
                    (tail,room,title,last[0],last[3])).fetchone())
            if not ok_tail:
                self._last_match_reason = f"tail(bot={bot.get('bottom_evidence_trusted')},mbk={bot.get('matched_by_key')},vtail={bot.get('visible_tail_event_id')}!={tail},lastdir={last[1]})"
            return ok_tail
        except Exception as _me:
            self._last_match_reason = 'exc:' + type(_me).__name__
            return False

    def validate_target(self, target_spec):
        binding = (target_spec.get('expected_dingtalk_pid'),target_spec.get('expected_window_number'))
        if not all(binding) or self._ax_binding not in ((0,0),binding):
            return dict(ok=False,code='background_ax_unverified',reason='binding_missing')
        self._ax_binding = binding
        expected_acct = _db_acct(self.db)
        spec_key = (int(target_spec.get('room_id') or 0), str(target_spec.get('room_kind') or ''),
                    str(target_spec.get('account_id') or expected_acct), binding)
        now_m = time.monotonic()
        if (self._cached_valid_target and self._cached_valid_target[1] == spec_key
                and (now_m - self._cached_valid_target[0]) <= 0.65):
            return dict(self._cached_valid_target[2])
        self._cached_live_health = None
        result = super().validate_target(target_spec)
        if result.get('ok') and not self._matches(target_spec):
            return dict(ok=False, code='live_target_changed', reason=getattr(self, '_last_match_reason', ''))
        if result.get('ok'):
            self._cached_valid_target = (time.monotonic(), spec_key, dict(result))
        return result

    def confirm_submission(self, target_spec, body, confirmation):
        # 4077: ALWAYS invalidate ALL pre-write caches before post-write submission verification
        # so emergency stop, auth revoke, new peer message, self reply, or window/composer changes
        # are ALWAYS caught fresh right before submit_once()!
        self._invalidate_live_caches()
        result = super().confirm_submission(target_spec, body, confirmation)
        # Only repeat read-only checks, never prepare, submit or replay a claim.
        if result.get('code') == 'real_account_unverified':
            self._invalidate_live_caches()
            result = self._recheck_before_submit(result, target_spec, body, confirmation)
        if result.get('ok') and (not self._matches(target_spec, post_write=True) or time.time() >= confirmation['expires_at_ts']
                or candidate(self.db, target_spec['room_id'], time.time(), submitting_task=target_spec['task_id']) != self.item):
            return dict(ok=False, code='live_authorization_changed')
        return result

    def _recheck_before_submit(self, failure, spec, body, confirmation):
        import background_sync as bg
        pid, win = self._ax_binding
        room = self.item['room_id']
        tail = self.item['trigger_event_ids'][-1]
        expected_acct = _db_acct(self.db)
        if (not pid or not win or (pid, win) != (spec.get('expected_dingtalk_pid'), spec.get('expected_window_number'))
                or room != spec.get('room_id') or spec.get('account_id', expected_acct) != expected_acct):
            return failure
        for delay in (0.2, 0.45, 0.65, 0.8):
            if bg.STOP.exists() or time.time()+delay+1 >= confirmation['expires_at_ts']:
                return failure
            time.sleep(delay)
            # Read the listener again, not the worker's original snapshot.
            from reply_execution import _load_freshest_health_dict
            h = _load_freshest_health_dict() or {}
            now = time.time()
            if (h.get('reader_path') != 'native_table' or h.get('state') not in ('native_listening','native_history')
                    or not h.get('storage_ok') or h.get('db_identity') != 'ok' or h.get('failures')
                    or not 0 <= now-float(h.get('heartbeat') or 0) < 10
                    or h.get('dingtalk_pid') != pid or h.get('window_number') != win
                    or h.get('active_room_id') not in (None,room) or h.get('visible_tail_event_id') != tail
                    or h.get('account_id') != expected_acct or h.get('auto_sync_paused') or h.get('in_history_browse_mode')
                    or (h.get('account_evidence_source') not in ('user_reconfirmed_binding','user_confirmed_binding','auto_reverified_after_restart')
                        and not (h.get('account_evidence_source') == 'native_read_only' and h.get('transient_probe_status')))
                    or bg.STOP.exists() or bg.scrolling()):
                return failure
            if not (h.get('session_verified') and h.get('account_verified') and h.get('live_account_verified')
                    and h.get('window_bound') and h.get('bottom_evidence_trusted') and h.get('active_room_id') == room
                    and h.get('chat_window_count') == 1 and h.get('window_count') == 1
                    and 0 <= now-float(h.get('_live_account_read_at') or 0) < 6):
                continue
            if not self._matches(spec, post_write=True):
                return failure
            if self.allow_idle_foreground:
                self.health_dict = dict(h)
            return super().confirm_submission(spec, body, confirmation)
        return failure


_sender = None
_last_dispatch_outcome = ''
_last_dispatch_detail = ''


def busy():
    return _sender is not None and _sender.is_alive()


def last_dispatch_outcome():
    return _last_dispatch_outcome


def last_dispatch_detail():
    return _last_dispatch_detail


def _dispatch(db, h, item, *, allow_idle_foreground=False):
    # The listener must remain free to capture the outgoing bubble during verification.
    global _sender, _last_dispatch_outcome
    if busy():
        return 'send_in_progress'
    path = db.execute('PRAGMA database_list').fetchone()[2]
    if not path:
        return 'missing_live_store'
    health = dict(h)
    _last_dispatch_outcome = 'in_progress'
    def run():
        global _last_dispatch_outcome
        con = None
        try:
            import config as _cfg
            con = _cfg.open_unified_db(path, readonly=False, timeout=3.0, attach_context=True, require_verified=True)
            _last_dispatch_outcome = str(tick(con, health, expected=item, allow_idle_foreground=allow_idle_foreground) or '')
        except Exception as exc:
            # Never retry a claimed submission. Receipts remain authoritative.
            _last_dispatch_outcome = 'error:' + type(exc).__name__
            h['scoped_worker_error'] = type(exc).__name__
        finally:
            if con is not None:
                con.close()
    _sender = threading.Thread(target=run, name='scoped-ack', daemon=True)
    _sender.start()
    return 'send_in_progress'


def tick(db, h, *, dispatch=False, expected=None, allow_idle_foreground=False):
    global _last_dispatch_detail
    if db.in_transaction or not active(db):
        return 'inactive'
    try:
        import autopilot as _ap
        if _ap.is_autopilot_paused(db)[0]:
            return 'paused_by_user'
    except Exception:
        pass
    expected_acct = _db_acct(db)
    allowed_modes = (*BG_MODES, 'foreground_visible') if allow_idle_foreground else BG_MODES
    if (not all(h.get(k) for k in ('session_verified','window_bound','live_account_verified','storage_ok',
            'bottom_evidence_trusted','window_number','dingtalk_pid','active_room_id'))
            or h.get('account_id')!=expected_acct or h.get('chat_window_count')!=1 or h.get('in_history_browse_mode')
            or h.get('user_typing',True) or h.get('ime_composing',True) or h.get('auto_sync_paused')
            or h.get('window_mode_7') not in allowed_modes or not 0<=time.time()-h.get('_live_account_read_at',0)<6):
        return 'waiting_verified_window'
    room = h['active_room_id']
    ck = db.execute("SELECT kind FROM conversations WHERE id=?", (room,)).fetchone()
    is_group = bool(ck and ck[0] == 'group')
    if is_group:
        import group_rules as gr
        if not gr.is_active_auto(db, room):
            return 'not_granted_room'
    else:
        grant = db.execute('SELECT person,grant_id FROM ack_grants WHERE room=?',(room,)).fetchone()
        if not grant:
            return 'not_granted_room'
        if grant[1].startswith('test-'):
            pin = _pin(db,room,*grant,executor.get_real_send_policy(db))
            if not pin or pin[3]!=h['dingtalk_pid'] or pin[6] is None:
                return 'waiting_verified_test_pair'
    item = candidate(db, room, time.time())
    if not item:
        return 'no_eligible_draft'
    tail = item['trigger_event_ids'][-1]
    if h.get('visible_tail_event_id')!=tail or h.get('latest_db_event_id')!=tail:
        return 'waiting_visible_tail'
    if expected is not None and expected!=item:
        return 'authorization_changed'
    if not ai.check_draft_validity(db, item['draft_id'], current_room_id=room, persist=False)['valid']:
        return 'draft_invalid'
    if dispatch:
        if db.execute('SELECT 1 FROM ack_claims WHERE tail=?',(tail,)).fetchone():
            return 'already_claimed'
        return _dispatch(db,h,item,allow_idle_foreground=allow_idle_foreground)
    task = f'ack-{room}-{tail}'
    # Wait out temporary overlays before consuming a one-shot claim. Never replay a claim.
    if db.execute('SELECT 1 FROM ack_claims WHERE tail=?',(tail,)).fetchone():
        return 'already_claimed'
    adapter = _LiveAdapter(db,item,allow_idle_foreground=True,health_dict=h) if allow_idle_foreground else _LiveAdapter(db,item)
    if not adapter.is_simulator:
        check=adapter.validate_target(dict(room_id=room,room_kind=('group' if is_group else 'direct'),account_id=expected_acct,
            expected_window_number=h['window_number'],expected_dingtalk_pid=h['dingtalk_pid']))
        if not check.get('ok'):
            detail = f"validate:{check.get('code') or 'unknown'}|{check.get('reason') or check.get('reason_zh') or ''}"
            _last_dispatch_detail = detail
            h['scoped_worker_error'] = detail
            return 'waiting_safe_target'

    with db:
        db.execute('BEGIN IMMEDIATE')
        if candidate(db, room, time.time()) != item or not db.in_transaction:
            return 'authorization_changed'
        if not db.execute('INSERT OR IGNORE INTO ack_claims VALUES(?,?,?,?,?)',
                (tail,item['context_version'],task,time.time(),'claimed')).rowcount:
            return 'already_claimed'
    issued = executor._issue_send_token(db, **item, mode='scoped_ack', actor='scoped_reply', is_ai_reply=True,
        bound_window_number=h['window_number'], bound_dingtalk_pid=h['dingtalk_pid'], ttl_sec=20)
    outcome = 'blocked'
    receipt_id = ''
    if issued.get('ok'):
        result = executor.execute_confirmed_real_send(db, confirmation_id=issued['confirmation']['confirmation_id'],
            body=item['body'], adapter=adapter, task_id=task, require_decision=True, actor='scoped_reply')
        outcome = result.get('final_status','unknown')
        receipt_id = str(result.get('receipt_id') or '')
    with db:
        db.execute('UPDATE ack_claims SET outcome=? WHERE task=?', (outcome,task))
        try:
            import message_ledger as ml
            if outcome in ('CONFIRMED_LOCAL', 'DELIVERED'):
                ml.sync_from_inbox_job(db, tail, 'auto_replied', reason=outcome, receipt_id=receipt_id)
                # 逻辑增量 4073: close the draft job once the real send is confirmed. Leaving it
                # `draft_ready` made the workbench keep listing an already-sent draft as
                # “待审核的 GPT 草稿 · 未发送” and inflated pending-draft counts indefinitely.
                db.execute(
                    "UPDATE inbox_draft_jobs SET status='auto_replied' WHERE room=? AND tail=? AND status='draft_ready'",
                    (room, tail),
                )
            elif outcome in ('CANCELLED', 'BLOCKED') and receipt_id:
                ml.record_stopped_send(db, tail, receipt_id)
            elif outcome in ('OUTCOME_UNKNOWN', 'MANUAL_ACTION_REQUIRED'):
                ml.sync_from_inbox_job(db, tail, 'send_uncertain', reason=outcome, receipt_id=receipt_id)
                db.execute(
                    "INSERT OR IGNORE INTO inbox_review(tail,room,reason,opened) VALUES(?,?,?,?)",
                    (tail, room, 'send_uncertain', time.time()),
                )
        except Exception:
            pass
    if outcome in ('CONFIRMED_LOCAL', 'DELIVERED') and not adapter.is_simulator:
        if not allow_idle_foreground:
            try:
                _mark_dingtalk_read_if_idle(int(h.get('window_number') or 0))
            except Exception:
                pass
    return outcome


def pending_auto_send_rooms(db, now_ts=None):
    """Build 4052 #4: Find authorized rooms that already have an unclaimed, valid `draft_ready` candidate
    waiting to be sent (e.g., when a non-active room finished GPT after user activity interrupted idle sync)."""
    if db.in_transaction or not active(db):
        return []
    ts = float(now_ts if now_ts is not None else time.time())
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_draft_jobs'").fetchone():
        return []
    has_claims = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='ack_claims'").fetchone())
    out = []
    seen_rooms = set()
    if has_claims:
        rows = db.execute(
            """SELECT j.room, j.tail, c.title FROM inbox_draft_jobs j
               JOIN conversations c ON c.id=j.room
               WHERE j.status='draft_ready' AND j.source='current' AND j.created>=?
                 AND NOT EXISTS (SELECT 1 FROM ack_claims a WHERE a.tail=j.tail)
               ORDER BY j.tail DESC""",
            (ts - 180.0,),
        ).fetchall()
    else:
        rows = db.execute(
            """SELECT j.room, j.tail, c.title FROM inbox_draft_jobs j
               JOIN conversations c ON c.id=j.room
               WHERE j.status='draft_ready' AND j.source='current' AND j.created>=?
               ORDER BY j.tail DESC""",
            (ts - 180.0,),
        ).fetchall()
    for rid, tail, title in rows:
        rid = int(rid)
        if rid in seen_rooms:
            continue
        if has_claims and db.execute("SELECT 1 FROM ack_claims WHERE tail=?", (int(tail),)).fetchone():
            continue
        item = candidate(db, rid, ts)
        if item and int(item['trigger_event_ids'][-1]) == int(tail):
            seen_rooms.add(rid)
            out.append({'room_id': rid, 'tail': int(tail), 'title': str(title or ''), 'item': item})
    return out


def _mark_dingtalk_read_if_idle(window_number):
    """After a silent background AX auto-reply, DingTalk keeps the incoming message '未读'
    until its window briefly receives focus. Wait for a brief idle pause (>=1.2s), actually
    activate DingTalk via `open -b com.alibaba.DingTalkMac` for 650ms so DingTalk fires
    windowDidBecomeKey & sends its read receipt (clearing unread!), then restore the user's
    previous frontmost app immediately. Never steals focus while user is actively typing."""
    try:
        import subprocess
        import auto_sync
        import background_ops as ops
        if not window_number:
            return False
        deadline = time.time() + 6.0
        while time.time() < deadline:
            cap = ops.run_bg_ops_bridge(['--probe-capabilities', '--window-number', str(window_number)])
            if not cap.get('ok'):
                return False
            if cap.get('dingtalk_active'):
                return True
            prev_bundle = str(cap.get('frontmost_bundle') or '').strip()
            idle_s = float(cap.get('user_idle_sec') or 0.0)
            if idle_s >= 1.2 and prev_bundle and prev_bundle != 'com.alibaba.DingTalkMac':
                subprocess.run(
                    ['/usr/bin/open', '-b', 'com.alibaba.DingTalkMac'],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3,
                )
                time.sleep(0.65)
                auto_sync.default_restore_app(prev_bundle)
                return True
            time.sleep(0.4)
    except Exception:
        pass
    return False

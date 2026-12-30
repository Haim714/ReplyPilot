"""Zero-interference native Cocoa DingTalk multi-contact & group chat coordinator.

Uses `native_sidebar --scan` (100% read-only AXList scan) and `native_sidebar --switch`
(pure background AXPress with zero mouse movement and zero focus steal) so multiple
authorized contacts and group chats can be read, analyzed in parallel (4-worker GPT pool),
and replied to without blocking one another or interrupting the user.
"""
from collections import OrderedDict
import hashlib
import json
from pathlib import Path
import re
import subprocess
import time

HERE = Path(__file__).resolve().parent
SIDEBAR_BIN = HERE / 'native_sidebar'

# Per-worker runtime state (strictly in-memory, reset cleanly on restart)
_last_scan_at = 0.0
_last_scan_data = None
_last_pid = 0
_last_seen_previews = {}   # room_id -> multi-signal dict (4074 P1-04), was (preview_norm, identifier)
_pending_queue = OrderedDict()  # room_id -> {'room_id', 'title', 'kind', 'reason', 'detected_at', 'attempts'}
_origin_room_title = ''
_assistant_active_title = ''   # 4074 P1-03: room the assistant itself switched to
_identity_drift = set()       # 4074 P0-02: rooms whose stable sidebar identifier changed
_last_switch_at = 0.0
_last_worker_poke_at = 0.0
_yield_until_ts = 0.0         # 4075 P1-1: immediate yield cooldown when user interacts with DingTalk
_room_cooldowns = {}       # room_id -> retry_after_ts


def reset_state():
    global _last_scan_at, _last_scan_data, _last_pid, _origin_room_title, _assistant_active_title
    global _last_switch_at, _last_worker_poke_at, _yield_until_ts
    _last_scan_at = 0.0
    _last_scan_data = None
    _last_pid = 0
    _last_seen_previews.clear()
    _pending_queue.clear()
    _origin_room_title = ''
    _assistant_active_title = ''
    _identity_drift.clear()
    _last_switch_at = 0.0
    _last_worker_poke_at = 0.0
    _yield_until_ts = 0.0
    _room_cooldowns.clear()


def hash_identifier(ident):
    s = str(ident or '').strip()
    return hashlib.sha256(s.encode('utf-8')).hexdigest() if s else ''


def install_stable_identifiers(db):
    """4075 P0-4: Durable per-room hashed AXIdentifier binding table (survives worker restarts,
    stores SHA-256 hashes only — zero raw platform conversation tokens)."""
    sql = """CREATE TABLE IF NOT EXISTS room_stable_identifiers(
        room_id INTEGER PRIMARY KEY,
        ident_hash TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'direct',
        first_verified_at REAL NOT NULL,
        last_verified_at REAL NOT NULL,
        source TEXT NOT NULL DEFAULT 'verified_sidebar_scan'
    )"""
    if db.in_transaction:
        db.execute(sql)
    else:
        with db:
            db.execute(sql)


def verify_stable_identifier(db, room_id, ident):
    """Compare live sidebar `AXIdentifier` against persisted SHA-256 hash for `room_id`.
    Returns `{'ok': False, 'reason': 'stable_identifier_mismatch'}` if drifted across restarts."""
    hval = hash_identifier(ident)
    if not hval:
        return {'ok': True, 'has_stored': False, 'ident_hash': ''}
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='room_stable_identifiers'").fetchone():
        return {'ok': True, 'has_stored': False, 'ident_hash': hval}
    row = db.execute("SELECT ident_hash FROM room_stable_identifiers WHERE room_id=?", (int(room_id),)).fetchone()
    if not row or not row[0]:
        return {'ok': True, 'has_stored': False, 'ident_hash': hval}
    if str(row[0]) != hval:
        return {'ok': False, 'has_stored': True, 'reason': 'stable_identifier_mismatch', 'ident_hash': hval}
    return {'ok': True, 'has_stored': True, 'ident_hash': hval}


def record_stable_identifier(db, room_id, ident, *, kind='direct', source='verified_sidebar_scan', now_ts=None):
    """Persist hashed `AXIdentifier` on first verified observation; NEVER silently overwrite a mismatch."""
    hval = hash_identifier(ident)
    if not hval:
        return {'ok': False, 'reason': 'empty_identifier'}
    now = float(now_ts if now_ts is not None else time.time())
    install_stable_identifiers(db)
    chk = verify_stable_identifier(db, room_id, ident)
    if not chk.get('ok'):
        return chk
    if chk.get('has_stored'):
        def _upd():
            db.execute("UPDATE room_stable_identifiers SET last_verified_at=? WHERE room_id=?", (now, int(room_id)))
        if db.in_transaction:
            _upd()
        else:
            with db:
                _upd()
        return {'ok': True, 'matched': True, 'created': False, 'ident_hash': hval}
    def _ins():
        db.execute(
            """INSERT OR IGNORE INTO room_stable_identifiers(
                room_id, ident_hash, kind, first_verified_at, last_verified_at, source
            ) VALUES(?,?,?,?,?,?)""",
            (int(room_id), hval, str(kind or 'direct'), now, now, str(source or 'verified_sidebar_scan')),
        )
    if db.in_transaction:
        _ins()
    else:
        with db:
            _ins()
    return {'ok': True, 'matched': True, 'created': True, 'ident_hash': hval}


def _cancel_restore(reason):
    """4074 P1-03: forget the assistant's origin room; never yank the user's page back."""
    global _origin_room_title, _assistant_active_title
    _origin_room_title = ''
    _assistant_active_title = ''
    return {'ok': True, 'action': reason, 'queue_len': len(_pending_queue)}


def last_scan_data():
    return _last_scan_data


def _norm_preview(text):
    s = re.sub(r'\s+', ' ', str(text or '')).strip()
    return s


def _strip_group_prefix(preview):
    s = _norm_preview(preview)
    m = re.match(r'^[^:：\n]{1,24}[:：]\s*(.+)$', s)
    return m.group(1).strip() if m else s


def _sidebar_signals(row):
    """4074 P1-04: collect every available new-message signal from one AXList row.

    Preview text alone is NOT sufficient: a contact repeating the exact same text, or
    repeating text identical to our own last message, leaves the preview unchanged.
    Unread badge, list order (index), newest-message time, the banner channel and the
    stable identifier all corroborate a genuinely new inbound turn.
    """
    def _num(v):
        try:
            if v is None or v == '':
                return None
            return float(v)
        except (TypeError, ValueError):
            return None
    preview = _norm_preview(row.get('preview'))
    unread = _num(row.get('unread') if row.get('unread') is not None else row.get('badge'))
    if unread is None:
        # DingTalk's AXList value encodes the badge as a leading [未读]/[已读]/[N条] token.
        m = re.match(r'^\[(未读|已读|(\d+)\s*条(?:未读)?)\]', preview)
        if m:
            if m.group(1) == '未读':
                unread = 1.0
            elif m.group(1) == '已读':
                unread = 0.0
            else:
                unread = float(m.group(2))
    tm = str(row.get('time') or row.get('timestamp') or row.get('latest_time') or '')
    if not tm:
        # Long previews (notification banners / digest rows) carry the newest message time.
        m = re.search(r'(?:20\d{2}-\d{2}-\d{2}\s+)?([01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?', preview)
        if m:
            tm = m.group(0)
    return {
        'preview': preview,
        'identifier': str(row.get('identifier') or ''),
        'index': _num(row.get('index')),
        'unread': unread,
        'time': tm,
        'y': _num(row.get('y')),
        'selected': bool(row.get('selected')),
    }


def _new_message_reasons(cur, prev):
    """Return all independent signals that a new inbound turn arrived since `prev`."""
    out = []
    if cur['preview'] and cur['preview'] != prev.get('preview'):
        out.append('sidebar_preview_changed')
    pu, cu = prev.get('unread'), cur['unread']
    if cu is not None and cu > (pu if pu is not None else 0):
        out.append('sidebar_unread_increased')
    pi, ci = prev.get('index'), cur['index']
    if ci is not None and pi is not None and ci < pi - 0.5:
        out.append('sidebar_order_moved')
    if cur['time'] and cur['time'] != prev.get('time'):
        out.append('sidebar_timestamp_changed')
    return out


def authorized_rooms(db, *, now_ts=None):
    """Return all explicitly authorized DingTalk direct & group rooms (natural/draft/at_auto/all_auto)."""
    import account_guard as _ag
    acct = _ag.resolve_db_account_id(db)
    now = float(now_ts if now_ts is not None else time.time())
    rooms = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='dm_preferences'").fetchone():
        has_grants = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='ack_grants'").fetchone())
        for rid, title, mode in db.execute(
            """SELECT p.room, c.title, p.mode
               FROM dm_preferences p
               JOIN conversations c ON c.id=p.room AND c.platform='dingtalk' AND c.account_id=? AND c.kind='direct'
               WHERE p.mode IN ('natural','draft') AND coalesce(c.title,'')!=''""",
            (acct,),
        ).fetchall():
            rid = int(rid)
            if mode == 'natural' and has_grants:
                g = db.execute("SELECT 1 FROM ack_grants WHERE room=? AND expires>? LIMIT 1", (rid, now)).fetchone()
                if not g:
                    continue
            rooms[rid] = {'room_id': rid, 'title': str(title), 'kind': 'direct', 'mode': str(mode)}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='group_auto_rules'").fetchone():
        for rid, title, mode, gid in db.execute(
            """SELECT g.room, c.title, g.mode, g.grant_id
               FROM group_auto_rules g
               JOIN conversations c ON c.id=g.room AND c.platform='dingtalk' AND c.account_id=? AND c.kind='group'
               WHERE g.mode IN ('at_auto','all_auto','draft') AND coalesce(c.title,'')!=''""",
            (acct,),
        ).fetchall():
            rid = int(rid)
            if mode in ('at_auto', 'all_auto') and not gid:
                continue
            rooms[rid] = {'room_id': rid, 'title': str(title), 'kind': 'group', 'mode': str(mode)}
    return rooms


def scan_sidebar(*, max_rows=100, expected_pid=0, expected_room_title=''):
    if not SIDEBAR_BIN.is_file():
        return {'ok': False, 'reason': 'sidebar_binary_missing'}
    cmd = [str(SIDEBAR_BIN), '--scan', '--max-rows', str(int(max_rows))]
    if expected_pid:
        cmd.extend(['--expected-pid', str(int(expected_pid))])
    # 4074: with several real chat windows, --scan verifies the target conversation instead of refusing.
    if expected_room_title:
        cmd.extend(['--expected-room-title', str(expected_room_title)])
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=6)
        raw = (p.stdout or '').strip().splitlines()
        return json.loads(raw[-1]) if raw else {'ok': False, 'reason': 'empty_scan_output'}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {'ok': False, 'reason': 'scan_error:' + type(exc).__name__}


def switch_to_room(title, *, expected_pid=0, expected_draft_sha256='', expected_identifier=''):
    if not SIDEBAR_BIN.is_file() or not str(title or '').strip():
        return {'ok': False, 'reason': 'invalid_switch_request'}
    cmd = [str(SIDEBAR_BIN), '--switch', str(title)]
    if expected_pid:
        cmd.extend(['--expected-pid', str(int(expected_pid))])
    if expected_draft_sha256 and len(str(expected_draft_sha256)) == 64:
        cmd.extend(['--expected-draft-sha256', str(expected_draft_sha256)])
    if expected_identifier:
        cmd.extend(['--expected-identifier', str(expected_identifier)])
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=6)
        raw = (p.stdout or '').strip().splitlines()
        return json.loads(raw[-1]) if raw else {'ok': False, 'reason': 'empty_switch_output'}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {'ok': False, 'reason': 'switch_error:' + type(exc).__name__}


def current_review_draft_sha(db, room_id):
    """If our assistant pre-filled an unmodified high-risk review draft in `room_id`,
    return its SHA-256 so `native_sidebar --switch` safely switches to serve other contacts
    while immediately refusing if the user typed even 1 character."""
    if not room_id or not db.execute("SELECT 1 FROM sqlite_master WHERE name='review_handoffs'").fetchone():
        return ''
    row = db.execute(
        """SELECT h.filled_body FROM review_handoffs h
           JOIN inbox_review r ON r.room=h.room AND r.tail=h.tail AND r.handled IS NULL
           WHERE h.room=? AND h.state='filled' AND coalesce(h.filled_body,'')!=''
           ORDER BY h.created DESC LIMIT 1""",
        (int(room_id),),
    ).fetchone()
    if not row or not row[0]:
        return ''
    txt = str(row[0]).strip()
    return hashlib.sha256(txt.encode('utf-8')).hexdigest() if txt else ''


def _latest_db_event(db, room_id):
    return db.execute(
        "SELECT id, direction, body FROM context_events WHERE room=? AND position IS NOT NULL ORDER BY position DESC, id DESC LIMIT 1",
        (int(room_id),),
    ).fetchone()


def _room_ready_draft_created(db, room_id, now_ts):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_draft_jobs'").fetchone():
        return None
    row = db.execute(
        """SELECT j.tail, j.created FROM inbox_draft_jobs j
           WHERE j.room=? AND j.source='current' AND j.status='draft_ready'
             AND NOT EXISTS (SELECT 1 FROM ack_claims a WHERE a.tail=j.tail)
           ORDER BY j.tail DESC LIMIT 1""",
        (int(room_id),),
    ).fetchone()
    if not row:
        return None
    created = float(row[1] or 0.0)
    return created if 0.0 <= (float(now_ts) - created) <= 170.0 else None


def _room_has_ready_draft(db, room_id, now_ts):
    return _room_ready_draft_created(db, room_id, now_ts) is not None


def _room_has_unfilled_fresh_review(db, room_id, started_ts, now_ts):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_review'").fetchone():
        return False
    has_rh = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='review_handoffs'").fetchone())
    row = db.execute(
        """SELECT r.tail, r.opened FROM inbox_review r
           WHERE r.room=? AND r.handled IS NULL AND r.opened>=?
             AND r.reason NOT IN ('changed','identity','prior','interrupted','send_uncertain')
           ORDER BY r.opened DESC LIMIT 1""",
        (int(room_id), max(0.0, float(started_ts or 0.0) - 60.0)),
    ).fetchone()
    if not row:
        return False
    if (float(now_ts) - float(row[1] or 0.0)) > 240.0:
        return False
    if has_rh and db.execute("SELECT 1 FROM review_handoffs WHERE room=? AND tail=? LIMIT 1", (int(room_id), int(row[0]))).fetchone():
        return False
    return True


def _room_has_inflight_job(db, room_id, now_ts, *, max_age=18.0):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_draft_jobs'").fetchone():
        return False
    row = db.execute(
        "SELECT created FROM inbox_draft_jobs WHERE room=? AND status IN ('pending_analysis','waiting_batch','generating') ORDER BY tail DESC LIMIT 1",
        (int(room_id),),
    ).fetchone()
    return bool(row and 0.0 <= (float(now_ts) - float(row[0] or 0.0)) <= float(max_age))


def detect_pending_rooms(db, h, *, active_room_id, active_title, scan_data, now_ts=None,
                          identity_gate_ok=True):
    """Detect all authorized non-active rooms needing reading, sending, or review handoff.
    Populates the fair FIFO `_pending_queue` without dropping or starving any room."""
    now = float(now_ts if now_ts is not None else time.time())
    started = float((h or {}).get('started') or 0.0)
    auth = authorized_rooms(db, now_ts=now)
    if not auth:
        return []

    by_title = {}
    if isinstance(scan_data, dict) and scan_data.get('ok'):
        for row in (scan_data.get('rows') or []):
            t = str(row.get('title') or '').strip()
            if t:
                by_title.setdefault(t, []).append(row)

    # 1) 4074 P1-04: multi-signal detection for all uniquely matched authorized rooms.
    #    P0-02: a stable sidebar identifier is mandatory; a drift under the SAME title
    #    blocks switching until identity is reverified (never cross-account read/switch).
    for rid, info in auth.items():
        title = info['title']
        hits = by_title.get(title) or []
        if len(hits) != 1:
            continue
        cur = _sidebar_signals(hits[0])
        # 4075 P0-4: Cross-check live AXIdentifier against durable DB binding (survives restarts!)
        if cur['identifier']:
            dur_chk = verify_stable_identifier(db, rid, cur['identifier'])
            if not dur_chk.get('ok'):
                _identity_drift.add(rid)
                _last_seen_previews[rid] = cur
                _pending_queue.pop(rid, None)
                continue
            if identity_gate_ok and rid == active_room_id and not dur_chk.get('has_stored'):
                try:
                    record_stable_identifier(db, rid, cur['identifier'], kind=info['kind'], source='verified_active_scan', now_ts=now)
                except Exception:
                    pass
        if rid == active_room_id:
            _last_seen_previews[rid] = cur
            continue
        prev = _last_seen_previews.get(rid)
        if not isinstance(prev, dict):
            # First observation since worker start: seed baseline without false backfill!
            _last_seen_previews[rid] = cur
            continue
        if prev.get('identifier') and cur['identifier'] and prev['identifier'] != cur['identifier']:
            _identity_drift.add(rid)
            _last_seen_previews[rid] = cur
            _pending_queue.pop(rid, None)
            continue
        if rid in _identity_drift:
            # Only a verified, stable identity matching durable DB (if stored) clears drift.
            dur_ok = (not cur['identifier']) or verify_stable_identifier(db, rid, cur['identifier']).get('ok')
            if identity_gate_ok and dur_ok and prev.get('identifier') == cur['identifier'] and cur['identifier']:
                _identity_drift.discard(rid)
            else:
                _last_seen_previews[rid] = cur
                continue
        reasons = _new_message_reasons(cur, prev)
        if not reasons:
            _last_seen_previews[rid] = cur
            continue
        _last_seen_previews[rid] = cur
        # Ignore a PURE self-echo preview matching our latest `self` message in DB, but
        # NEVER suppress a repeated inbound turn corroborated by unread/order/timestamp.
        latest = _latest_db_event(db, rid)
        latest_body = _norm_preview(latest[2]) if latest else ''
        stripped = _strip_group_prefix(cur['preview'])
        is_self_echo = bool(
            latest and latest[1] == 'self' and latest_body
            and (cur['preview'] == latest_body or stripped == latest_body or cur['preview'].startswith(('我:', '我：')))
        )
        corroborated = any(r != 'sidebar_preview_changed' for r in reasons)
        if (not is_self_echo or corroborated) and rid not in _pending_queue:
            _pending_queue[rid] = {
                'room_id': rid, 'title': title, 'kind': info['kind'],
                'reason': reasons[0], 'signals': reasons, 'detected_at': now, 'attempts': 0,
            }

    # 2) Fresh unmatched notification banners (Channel A -> Native Multi-Room wake!)
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='multichannel_candidates'").fetchone():
        for mrid, mtitle, mdet in db.execute(
            """SELECT room_id, room_candidate, detected_at FROM multichannel_candidates
               WHERE channel='notification_banner' AND matched_event_id IS NULL
                 AND status NOT IN ('MERGED','IGNORED','AMBIGUOUS')
                 AND detected_at >= ?
               ORDER BY detected_at ASC LIMIT 12""",
            (max(now - 120.0, started - 5.0),),
        ).fetchall():
            target_rid = int(mrid) if mrid else None
            if target_rid is None and mtitle:
                m_hits = [r for r, inf in auth.items() if inf['title'] == str(mtitle).strip()]
                if len(m_hits) == 1:
                    target_rid = m_hits[0]
            if target_rid and target_rid in auth and target_rid != active_room_id and target_rid not in _pending_queue:
                inf = auth[target_rid]
                _pending_queue[target_rid] = {
                    'room_id': target_rid, 'title': inf['title'], 'kind': inf['kind'],
                    'reason': 'notification_banner', 'detected_at': float(mdet or now), 'attempts': 0,
                }

    # 3) Non-active rooms that ALREADY have a `draft_ready` (auto-send modes, FIFO by created_ts!) or fresh unfilled review
    ready_auto = []
    for rid, info in auth.items():
        if rid == active_room_id:
            continue
        if info['mode'] in ('natural', 'at_auto', 'all_auto'):
            rc = _room_ready_draft_created(db, rid, now)
            if rc is not None:
                ready_auto.append((rc, rid, info))
                continue
        if _room_has_unfilled_fresh_review(db, rid, started, now):
            if rid not in _pending_queue:
                _pending_queue[rid] = {
                    'room_id': rid, 'title': info['title'], 'kind': info['kind'],
                    'reason': 'review_draft_fill', 'detected_at': now, 'attempts': 0,
                }
    for rc, rid, info in sorted(ready_auto, key=lambda x: (x[0], x[1])):
        if rid not in _pending_queue:
            _pending_queue[rid] = {
                'room_id': rid, 'title': info['title'], 'kind': info['kind'],
                'reason': 'draft_ready_to_send', 'detected_at': rc, 'draft_created_at': rc, 'attempts': 0,
            }
        else:
            _pending_queue[rid]['reason'] = 'draft_ready_to_send'
            _pending_queue[rid]['draft_created_at'] = rc

    # Drop any room from queue that is currently active or no longer authorized
    for qrid in list(_pending_queue.keys()):
        if qrid == active_room_id or qrid not in auth:
            _pending_queue.pop(qrid, None)

    return list(_pending_queue.values())


def tick(db, h, *, active_room_id, active_title, pid, now_ts=None, scan_fn=None, switch_fn=None,
         account_verified=None):
    """Run one safe, zero-interference multi-room coordination step in native Cocoa mode.

    4074: `account_verified` is supplied by the scheduler on EVERY tick. When it is
    explicitly False (or the health dict says the session/account is unverified), no
    AX switch is ever requested — title alone is never sufficient to pick a target.
    """
    global _last_scan_at, _last_scan_data, _last_pid, _origin_room_title, _assistant_active_title
    global _last_switch_at, _last_worker_poke_at, _yield_until_ts
    now = float(now_ts if now_ts is not None else time.time())
    if pid and _last_pid and int(pid) != int(_last_pid):
        reset_state()
    if pid:
        _last_pid = int(pid)
    scan_call = scan_fn or scan_sidebar
    switch_call = switch_fn or switch_to_room

    # Never interfere during user activity, scrolling, active sending, pause, or emergency stop
    import autopilot as _ap
    import real_send_executor as _rse
    import reply_policy as _rp
    import scoped_reply as _sr
    if _sr.busy():
        return {'ok': True, 'action': 'busy_sending', 'queue_len': len(_pending_queue)}
    if _ap.is_autopilot_paused(db, now_ts=now)[0]:
        return {'ok': True, 'action': 'paused', 'queue_len': len(_pending_queue)}
    if _rse.get_real_send_policy(db).get('real_send_emergency_stop') or _rp.get_global_execution_policy(db).get('emergency_stop_active'):
        return {'ok': True, 'action': 'emergency_stop', 'queue_len': len(_pending_queue)}
    if now < _yield_until_ts:
        return {'ok': True, 'action': 'yielded_to_user', 'queue_len': len(_pending_queue)}
    if (not pid or h.get('user_typing') or h.get('ime_composing')
            or h.get('window_mode_7') not in ('foreground_visible', 'background_visible', 'background_occluded')):
        # 4074/4075 P1-1: user typing always wins; cancel any pending assistant restore and yield!
        if h.get('user_typing') or h.get('ime_composing'):
            _yield_until_ts = now + 5.0
            if _origin_room_title:
                return _cancel_restore('restore_cancelled_user_activity')
        return {'ok': True, 'action': 'window_not_ready', 'queue_len': len(_pending_queue)}
    # 4075 P1-1: If DingTalk is frontmost AND user has typed non-assistant unsent text, yield immediately!
    if h.get('window_active') and h.get('input_box_not_empty') and not current_review_draft_sha(db, active_room_id):
        _yield_until_ts = now + 5.0
        if _origin_room_title:
            return _cancel_restore('restore_cancelled_user_activity')
        return {'ok': True, 'action': 'yielded_to_user', 'reason': 'user_unsent_draft_active', 'queue_len': len(_pending_queue)}
    # 4074 P0-01 + 4075 P0-1: auxiliary windows never disable coordination; and staying parked on an
    # UNAUTHORIZED contact (`active_room_id is None` or not in `auth`) MUST NOT block other authorized
    # contacts when the DingTalk ACCOUNT itself is verified!
    auth = authorized_rooms(db, now_ts=now)
    acct_ok = account_verified if account_verified is not None else h.get('account_verified')
    account_gate = bool(
        acct_ok is not False
        and h.get('live_account_verified') is not False
        and h.get('account_verified') is not False
    )
    on_authorized_room = bool(active_room_id is not None and int(active_room_id) in auth)
    session_gate = (h.get('session_verified') is not False) if on_authorized_room else True
    identity_gate = bool(account_gate and session_gate)
    if not identity_gate:
        return {'ok': True, 'action': 'account_or_session_unverified', 'queue_len': len(_pending_queue)}

    # 4075 P0-2: Keep parallel GPT worker pool active (<=4 concurrent) even when parked on an unauthorized room!
    if (now - _last_worker_poke_at) >= 2.0 and db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_draft_jobs'").fetchone():
        try:
            if db.execute("SELECT 1 FROM inbox_draft_jobs WHERE status IN ('pending_analysis','waiting_batch') LIMIT 1").fetchone():
                import inbox_pipeline as _inb_poke
                _inb_poke.start_worker(db)
            _last_worker_poke_at = now
        except Exception:
            pass

    # 4074 P1-03: if the user opened a different chat (or typed) after the assistant's
    # temporary switch, abandon the restore entirely. User navigation always wins.
    expect_title = _assistant_active_title or _origin_room_title
    if _origin_room_title and str(active_title or '') != expect_title:
        return _cancel_restore('restore_cancelled_user_changed_room')

    # Scan native AXList at most every 2.5s (fast <500ms for top 100 rows);
    # 4077: Bypass scan throttle immediately when a fresh draft just became ready!
    _fresh_wake = False
    try:
        import inbox_pipeline as _inb_w
        _fresh_wake = bool(_inb_w.has_fresh_draft_ready_wake(max_age=3.0))
    except Exception:
        pass
    if (now - _last_scan_at >= 2.5) or _last_scan_data is None or (_fresh_wake and (now - _last_scan_at >= 0.4)):
        _last_scan_data = scan_call(max_rows=100, expected_pid=pid,
                                   expected_room_title=str(active_title or ''))
        _last_scan_at = now

    pending = detect_pending_rooms(
        db, h, active_room_id=active_room_id, active_title=active_title,
        scan_data=_last_scan_data, now_ts=now, identity_gate_ok=identity_gate,
    )

    # Give the currently active room a brief dwell (>=1.8s) to ingest;
    # 4077: Shorten dwell to 0.4s when a ready-to-send draft is waiting in another room!
    _has_ready_pending = any(it.get('reason') == 'draft_ready_to_send' for it in pending)
    _min_dwell = 0.4 if (_has_ready_pending and not (active_room_id and _room_has_ready_draft(db, active_room_id, now))) else 1.8
    if (now - _last_switch_at) < _min_dwell:
        return {'ok': True, 'action': 'dwelling', 'queue_len': len(pending)}
    # 4075 P0-2: Only hold on active room's ready draft for auto-send modes, and cap dwell at 18s
    # when other rooms are waiting so a blocked/rate-limited room never starves the queue!
    if (active_room_id and int(active_room_id) in auth
            and auth[int(active_room_id)]['mode'] in ('natural', 'at_auto', 'all_auto')
            and _room_has_ready_draft(db, active_room_id, now)
            and (not pending or (now - _last_switch_at) < 18.0)):
        return {'ok': True, 'action': 'active_room_draft_ready', 'queue_len': len(pending)}

    # Pick next eligible room (prefer `draft_ready_to_send` in strict FIFO order, then round-robin FIFO reads)
    chosen = None
    ready_cands = [
        item for item in pending
        if item['reason'] == 'draft_ready_to_send' and now >= float(_room_cooldowns.get(item['room_id']) or 0.0)
    ]
    if ready_cands:
        ready_cands.sort(key=lambda x: (float(x.get('draft_created_at') or x.get('detected_at') or 0.0), int(x['room_id'])))
        chosen = ready_cands[0]
    if chosen is None:
        for item in pending:
            if now >= float(_room_cooldowns.get(item['room_id']) or 0.0):
                chosen = item
                break

    if chosen is not None:
        # 4074/4075 P0-4: re-verify BOTH the live & persisted stable sidebar identifier before every AX switch!
        if chosen['room_id'] in _identity_drift:
            return {'ok': False, 'action': 'identity_drift_blocked',
                    'target_room_id': chosen['room_id'], 'queue_len': len(_pending_queue)}
        scan_rows = (_last_scan_data or {}).get('rows') or []
        target_hits = [r for r in scan_rows if str(r.get('title') or '').strip() == chosen['title']]
        baseline = _last_seen_previews.get(chosen['room_id'])
        target_ident = ''
        if len(target_hits) == 1:
            cur_ident = str(target_hits[0].get('identifier') or '')
            dur_chk = verify_stable_identifier(db, chosen['room_id'], cur_ident) if cur_ident else {'ok': False}
            if (not cur_ident or not dur_chk.get('ok')
                    or (isinstance(baseline, dict) and baseline.get('identifier') and baseline['identifier'] != cur_ident)):
                _identity_drift.add(chosen['room_id'])
                return {'ok': False, 'action': 'stable_identifier_unverified',
                        'target_room_id': chosen['room_id'], 'queue_len': len(_pending_queue)}
            target_ident = cur_ident
        elif len(target_hits) > 1:
            return {'ok': False, 'action': 'target_not_unique',
                    'target_room_id': chosen['room_id'], 'queue_len': len(_pending_queue)}
        elif str(chosen.get('reason') or '').startswith('sidebar_'):
            return {'ok': False, 'action': 'stable_identifier_unverified',
                    'target_room_id': chosen['room_id'], 'queue_len': len(_pending_queue)}
        else:
            crow = db.execute(
                "SELECT platform_conversation_id, identity_status, source_key FROM conversations WHERE id=?",
                (int(chosen['room_id']),),
            ).fetchone()
            stable_id = str(crow[0] or '') if crow else ''
            status = str(crow[1] or '') if crow else ''
            src = str(crow[2] or '') if crow else ''
            if not (stable_id or status == 'confirmed' or src.startswith('native:')):
                return {'ok': False, 'action': 'stable_identifier_unverified',
                        'target_room_id': chosen['room_id'], 'queue_len': len(_pending_queue)}
        if not _origin_room_title and active_title:
            _origin_room_title = str(active_title)
        draft_sha = current_review_draft_sha(db, active_room_id)
        try:
            sw = switch_call(chosen['title'], expected_pid=pid, expected_draft_sha256=draft_sha, expected_identifier=target_ident)
        except TypeError:
            sw = switch_call(chosen['title'], expected_pid=pid, expected_draft_sha256=draft_sha)
        if sw.get('ok'):
            _assistant_active_title = str(chosen['title'])
            _last_switch_at = now
            _pending_queue.pop(chosen['room_id'], None)
            _room_cooldowns[chosen['room_id']] = now + 2.0
            return {
                'ok': True, 'action': 'switched', 'target_room_id': chosen['room_id'],
                'reason': chosen['reason'], 'method': sw.get('method', ''),
                'active_after': sw.get('active_after'), 'queue_len': len(_pending_queue),
            }
        # 4075 P1-1: Immediate yield if user is actively typing/clicking/editing in DingTalk!
        sw_why = str(sw.get('reason') or 'switch_failed')
        if sw_why in ('user_typing_in_dingtalk', 'user_active_in_dingtalk', 'unsent_user_draft_present', 'modal_active'):
            _yield_until_ts = now + 5.0
            if _origin_room_title and _assistant_active_title:
                _cancel_restore('restore_cancelled_user_activity')
            return {'ok': False, 'action': 'yielded_to_user', 'target_room_id': chosen['room_id'],
                    'reason': sw_why, 'queue_len': len(_pending_queue)}
        # Switch declined (other transient reason) -> rotate to back & cool down briefly
        chosen['attempts'] = int(chosen.get('attempts') or 0) + 1
        _room_cooldowns[chosen['room_id']] = now + min(20.0, 4.0 * chosen['attempts'])
        if chosen['room_id'] in _pending_queue:
            _pending_queue.move_to_end(chosen['room_id'])
        return {
            'ok': False, 'action': 'switch_deferred', 'target_room_id': chosen['room_id'],
            'reason': sw_why, 'queue_len': len(_pending_queue),
        }

    # No other rooms pending: if we temporarily switched away from `_origin_room_title`, restore cleanly
    # once current room has finished generating/sending!
    if _origin_room_title and active_title and _origin_room_title != str(active_title):
        if active_room_id and _room_has_inflight_job(db, active_room_id, now, max_age=18.0):
            return {'ok': True, 'action': 'waiting_active_gpt', 'queue_len': 0}
        draft_sha = current_review_draft_sha(db, active_room_id)
        sw = switch_call(_origin_room_title, expected_pid=pid, expected_draft_sha256=draft_sha)
        if sw.get('ok'):
            _last_switch_at = now
            _origin_room_title = ''
            _assistant_active_title = ''
            return {'ok': True, 'action': 'restored_origin', 'method': sw.get('method', ''), 'queue_len': 0}
        sw_why = str(sw.get('reason') or '')
        if sw_why in ('user_typing_in_dingtalk', 'user_active_in_dingtalk', 'unsent_user_draft_present', 'modal_active'):
            _yield_until_ts = now + 5.0
            return _cancel_restore('restore_cancelled_user_activity')
        return {'ok': False, 'action': 'restore_deferred', 'reason': sw_why, 'queue_len': 0}

    _sc_ok = bool((_last_scan_data or {}).get('ok'))
    _res_idle = {'ok': True, 'action': 'idle', 'queue_len': 0, 'scan_ok': _sc_ok}
    if not _sc_ok and isinstance(_last_scan_data, dict) and _last_scan_data.get('reason'):
        _res_idle['scan_reason'] = str(_last_scan_data.get('reason'))
    return _res_idle

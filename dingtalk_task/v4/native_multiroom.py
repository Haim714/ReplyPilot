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
_last_seen_previews = {}   # room_id -> (preview_norm, identifier)
_pending_queue = OrderedDict()  # room_id -> {'room_id', 'title', 'kind', 'reason', 'detected_at', 'attempts'}
_origin_room_title = ''
_last_switch_at = 0.0
_room_cooldowns = {}       # room_id -> retry_after_ts


def reset_state():
    global _last_scan_at, _last_scan_data, _last_pid, _origin_room_title, _last_switch_at
    _last_scan_at = 0.0
    _last_scan_data = None
    _last_pid = 0
    _last_seen_previews.clear()
    _pending_queue.clear()
    _origin_room_title = ''
    _last_switch_at = 0.0
    _room_cooldowns.clear()


def last_scan_data():
    return _last_scan_data


def _norm_preview(text):
    s = re.sub(r'\s+', ' ', str(text or '')).strip()
    return s


def _strip_group_prefix(preview):
    s = _norm_preview(preview)
    m = re.match(r'^[^:：\n]{1,24}[:：]\s*(.+)$', s)
    return m.group(1).strip() if m else s


def authorized_rooms(db, *, now_ts=None):
    """Return all explicitly authorized DingTalk direct & group rooms (natural/draft/at_auto/all_auto)."""
    now = float(now_ts if now_ts is not None else time.time())
    rooms = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='dm_preferences'").fetchone():
        has_grants = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='ack_grants'").fetchone())
        for rid, title, mode in db.execute(
            """SELECT p.room, c.title, p.mode
               FROM dm_preferences p
               JOIN conversations c ON c.id=p.room AND c.platform='dingtalk' AND c.account_id='default' AND c.kind='direct'
               WHERE p.mode IN ('natural','draft') AND coalesce(c.title,'')!=''"""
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
               JOIN conversations c ON c.id=g.room AND c.platform='dingtalk' AND c.account_id='default' AND c.kind='group'
               WHERE g.mode IN ('at_auto','all_auto','draft') AND coalesce(c.title,'')!=''"""
        ).fetchall():
            rid = int(rid)
            if mode in ('at_auto', 'all_auto') and not gid:
                continue
            rooms[rid] = {'room_id': rid, 'title': str(title), 'kind': 'group', 'mode': str(mode)}
    return rooms


def scan_sidebar(*, max_rows=100, expected_pid=0):
    if not SIDEBAR_BIN.is_file():
        return {'ok': False, 'reason': 'sidebar_binary_missing'}
    cmd = [str(SIDEBAR_BIN), '--scan', '--max-rows', str(int(max_rows))]
    if expected_pid:
        cmd.extend(['--expected-pid', str(int(expected_pid))])
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=6)
        raw = (p.stdout or '').strip().splitlines()
        return json.loads(raw[-1]) if raw else {'ok': False, 'reason': 'empty_scan_output'}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {'ok': False, 'reason': 'scan_error:' + type(exc).__name__}


def switch_to_room(title, *, expected_pid=0, expected_draft_sha256=''):
    if not SIDEBAR_BIN.is_file() or not str(title or '').strip():
        return {'ok': False, 'reason': 'invalid_switch_request'}
    cmd = [str(SIDEBAR_BIN), '--switch', str(title)]
    if expected_pid:
        cmd.extend(['--expected-pid', str(int(expected_pid))])
    if expected_draft_sha256 and len(str(expected_draft_sha256)) == 64:
        cmd.extend(['--expected-draft-sha256', str(expected_draft_sha256)])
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


def _room_has_ready_draft(db, room_id, now_ts):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_draft_jobs'").fetchone():
        return False
    row = db.execute(
        """SELECT j.tail, j.created FROM inbox_draft_jobs j
           WHERE j.room=? AND j.source='current' AND j.status='draft_ready'
             AND NOT EXISTS (SELECT 1 FROM ack_claims a WHERE a.tail=j.tail)
           ORDER BY j.tail DESC LIMIT 1""",
        (int(room_id),),
    ).fetchone()
    if not row:
        return False
    return 0.0 <= (float(now_ts) - float(row[1] or 0.0)) <= 170.0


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


def detect_pending_rooms(db, h, *, active_room_id, active_title, scan_data, now_ts=None):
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

    # 1) Sidebar preview-change detection for all uniquely matched authorized rooms
    for rid, info in auth.items():
        title = info['title']
        hits = by_title.get(title) or []
        if len(hits) != 1:
            continue
        row = hits[0]
        cur_prev = _norm_preview(row.get('preview'))
        cur_ident = str(row.get('identifier') or '')
        if rid == active_room_id:
            _last_seen_previews[rid] = (cur_prev, cur_ident)
            continue
        if rid not in _last_seen_previews:
            # First observation since worker start: seed baseline without false backfill!
            _last_seen_previews[rid] = (cur_prev, cur_ident)
            continue
        prev_seen, _prev_id = _last_seen_previews[rid]
        if cur_prev and cur_prev != prev_seen:
            _last_seen_previews[rid] = (cur_prev, cur_ident)
            # Ignore pure self-echo preview that already matches our latest `self` message in DB
            latest = _latest_db_event(db, rid)
            latest_body = _norm_preview(latest[2]) if latest else ''
            stripped = _strip_group_prefix(cur_prev)
            is_self_echo = bool(
                latest and latest[1] == 'self' and latest_body
                and (cur_prev == latest_body or stripped == latest_body or cur_prev.startswith(('我:', '我：')))
            )
            if not is_self_echo and rid not in _pending_queue:
                _pending_queue[rid] = {
                    'room_id': rid, 'title': title, 'kind': info['kind'],
                    'reason': 'sidebar_preview_changed', 'detected_at': now, 'attempts': 0,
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

    # 3) Non-active rooms that ALREADY have a `draft_ready` (ready to send!) or fresh unfilled review
    for rid, info in auth.items():
        if rid == active_room_id:
            continue
        if _room_has_ready_draft(db, rid, now):
            # Prioritize ready-to-send drafts ahead of unread reads, while keeping FIFO among drafts!
            if rid not in _pending_queue:
                _pending_queue[rid] = {
                    'room_id': rid, 'title': info['title'], 'kind': info['kind'],
                    'reason': 'draft_ready_to_send', 'detected_at': now, 'attempts': 0,
                }
            else:
                _pending_queue[rid]['reason'] = 'draft_ready_to_send'
        elif _room_has_unfilled_fresh_review(db, rid, started, now):
            if rid not in _pending_queue:
                _pending_queue[rid] = {
                    'room_id': rid, 'title': info['title'], 'kind': info['kind'],
                    'reason': 'review_draft_fill', 'detected_at': now, 'attempts': 0,
                }

    # Drop any room from queue that is currently active or no longer authorized
    for qrid in list(_pending_queue.keys()):
        if qrid == active_room_id or qrid not in auth:
            _pending_queue.pop(qrid, None)

    return list(_pending_queue.values())


def tick(db, h, *, active_room_id, active_title, pid, now_ts=None, scan_fn=None, switch_fn=None):
    """Run one safe, zero-interference multi-room coordination step in native Cocoa mode."""
    global _last_scan_at, _last_scan_data, _last_pid, _origin_room_title, _last_switch_at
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
    if (not pid or h.get('window_count') != 1 or h.get('user_typing') or h.get('ime_composing')
            or h.get('window_mode_7') not in ('foreground_visible', 'background_visible', 'background_occluded')):
        return {'ok': True, 'action': 'window_not_ready', 'queue_len': len(_pending_queue)}

    # Scan native AXList at most every 2.5s (fast <500ms for top 100 rows)
    if (now - _last_scan_at >= 2.5) or _last_scan_data is None:
        _last_scan_data = scan_call(max_rows=100, expected_pid=pid)
        _last_scan_at = now

    pending = detect_pending_rooms(
        db, h, active_room_id=active_room_id, active_title=active_title,
        scan_data=_last_scan_data, now_ts=now,
    )

    # Give the currently active room a brief dwell (>=1.8s) to ingest & dispatch any ready draft
    if (now - _last_switch_at) < 1.8:
        return {'ok': True, 'action': 'dwelling', 'queue_len': len(pending)}
    if active_room_id and _room_has_ready_draft(db, active_room_id, now):
        return {'ok': True, 'action': 'active_room_draft_ready', 'queue_len': len(pending)}

    # Pick next eligible room (prefer `draft_ready_to_send` first, then round-robin FIFO)
    chosen = None
    for item in pending:
        if item['reason'] == 'draft_ready_to_send' and now >= float(_room_cooldowns.get(item['room_id']) or 0.0):
            chosen = item
            break
    if chosen is None:
        for item in pending:
            if now >= float(_room_cooldowns.get(item['room_id']) or 0.0):
                chosen = item
                break

    if chosen is not None:
        if not _origin_room_title and active_title:
            _origin_room_title = str(active_title)
        draft_sha = current_review_draft_sha(db, active_room_id)
        sw = switch_call(chosen['title'], expected_pid=pid, expected_draft_sha256=draft_sha)
        if sw.get('ok'):
            _last_switch_at = now
            _pending_queue.pop(chosen['room_id'], None)
            _room_cooldowns[chosen['room_id']] = now + 2.0
            return {
                'ok': True, 'action': 'switched', 'target_room_id': chosen['room_id'],
                'reason': chosen['reason'], 'method': sw.get('method', ''),
                'active_after': sw.get('active_after'), 'queue_len': len(_pending_queue),
            }
        # Switch declined (e.g. user typing or unsent user draft) -> rotate to back & cool down briefly
        chosen['attempts'] = int(chosen.get('attempts') or 0) + 1
        _room_cooldowns[chosen['room_id']] = now + min(20.0, 4.0 * chosen['attempts'])
        if chosen['room_id'] in _pending_queue:
            _pending_queue.move_to_end(chosen['room_id'])
        return {
            'ok': False, 'action': 'switch_deferred', 'target_room_id': chosen['room_id'],
            'reason': sw.get('reason', 'switch_failed'), 'queue_len': len(_pending_queue),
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
            restored = _origin_room_title
            _origin_room_title = ''
            return {'ok': True, 'action': 'restored_origin', 'method': sw.get('method', ''), 'queue_len': 0}
        return {'ok': False, 'action': 'restore_deferred', 'reason': sw.get('reason', ''), 'queue_len': 0}

    return {'ok': True, 'action': 'idle', 'queue_len': 0}

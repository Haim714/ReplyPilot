#!/usr/bin/env python3
"""Authorized A+B capture: Notification banners (A) trigger a strictly guarded,
short-lived foreground chat read (B) with full restore.

Authorization model:
  - B is OFF by default. It runs ONLY when background_op_policies.allow_activate_dingtalk=1
    AND allow_move_mouse=1 AND allow_use_clipboard=0 (clipboard stays forbidden), and
    background_mode == 'foreground_assisted', with unread consent and sync not paused.
  - Even when authorized, B executes ONLY when:
      * a real unmatched notification candidate (Channel A) or explicit target exists;
      * user idle >= 120s (keyboard, mouse click/move, scroll all idle);
      * no unsent draft, no IME composing, no modal/call/file dialog, no extra chat window;
      * screen unlocked, DingTalk window readable (not minimized/hidden/other_space);
      * current chat title and original frontmost bundle are verified;
      * cooldown/rate limit satisfied.
  - B NEVER sends a message, NEVER calls a paid API, NEVER touches the clipboard,
    NEVER writes notification preview text into `events` as if it were a full body.
  - Restoration is attempted only while still authorized, then separately verified.
"""

import ctypes
import ctypes.util
import hashlib
import json
import subprocess
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SWITCH_BIN = HERE / 'session_switch'
BRIDGE_BIN = HERE / 'bg_ops_bridge'
READER_BIN = HERE / 'passive_reader'
IDLE_BIN = HERE / 'idle_seconds'

MIN_IDLE_SEC = 120.0
COOLDOWN_SEC = 600.0
MAX_RUNS_PER_HOUR = 2
CANDIDATE_MAX_AGE_SEC = 1800.0
DINGTALK_BUNDLE = 'com.alibaba.DingTalkMac'


def _run(exe, args=(), timeout=8):
    if not Path(exe).is_file():
        return {'ok': False, 'reason': 'binary_missing', '_rc': 127}
    try:
        p = subprocess.run([str(exe), *[str(a) for a in args]], capture_output=True,
                           text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        return {'ok': False, 'reason': 'exec_error:' + type(e).__name__, '_rc': 127}
    out = (p.stdout or '').strip().splitlines()
    if not out:
        return {'ok': False, 'reason': 'empty_output', '_rc': p.returncode}
    try:
        d = json.loads(out[-1])
    except (ValueError, TypeError):
        return {'ok': False, 'reason': 'invalid_json', '_rc': p.returncode}
    d['_rc'] = p.returncode
    return d


def screen_locked():
    try:
        cg = ctypes.CDLL(ctypes.util.find_library('ApplicationServices'))
        cf = ctypes.CDLL(ctypes.util.find_library('CoreFoundation'))
        cg.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p
        cf.CFDictionaryGetValue.restype = ctypes.c_void_p
        cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFBooleanGetValue.restype = ctypes.c_ubyte
        cf.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
        d = cg.CGSessionCopyCurrentDictionary()
        if not d:
            return False
        k = cf.CFStringCreateWithCString(None, b'CGSSessionScreenIsLocked', 0)
        v = cf.CFDictionaryGetValue(ctypes.c_void_p(d), ctypes.c_void_p(k))
        return bool(v and cf.CFBooleanGetValue(ctypes.c_void_p(v)))
    except Exception:
        return False


def install_audit_table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS foreground_capture_runs(
        id INTEGER PRIMARY KEY,
        started_at REAL NOT NULL,
        finished_at REAL,
        target_title TEXT NOT NULL DEFAULT '',
        origin_title TEXT NOT NULL DEFAULT '',
        origin_front_bundle TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        idle_seconds REAL,
        keyboard_idle_seconds REAL,
        target_rows INTEGER NOT NULL DEFAULT 0,
        new_event_ids TEXT NOT NULL DEFAULT '[]',
        restore_verified INTEGER NOT NULL DEFAULT 0,
        zero_interference_before INTEGER NOT NULL DEFAULT 0,
        digest_before TEXT NOT NULL DEFAULT '',
        digest_after TEXT NOT NULL DEFAULT ''
    )""")
    db.commit()


def policy_gate(db, *, min_idle_sec=MIN_IDLE_SEC):
    try:
        row = db.execute(
            "SELECT background_mode, idle_threshold_sec, allow_activate_dingtalk, "
            "allow_move_mouse, allow_use_clipboard, allow_change_unread FROM background_op_policies WHERE id=1"
        ).fetchone()
    except Exception:
        row = None
    if not row:
        return {'ok': False, 'reason': 'policy_missing'}
    mode, policy_idle, aad, amm, auc, may_read = row
    if not bool(aad) or not bool(amm):
        return {'ok': False, 'reason': 'foreground_capture_not_authorized'}
    if bool(auc):
        return {'ok': False, 'reason': 'clipboard_authorization_forbidden'}
    if str(mode) == 'listen_suggest_only':
        return {'ok': False, 'reason': 'blocked_by_listen_suggest_only_mode'}
    if mode != 'foreground_assisted' or not may_read:
        return {'ok': False, 'reason': 'passive_only'}
    import auto_sync
    if auto_sync.get_sync_config(db).get('paused'):
        return {'ok':False,'reason':'paused_by_user'}
    return {'ok': True, 'min_idle_sec': max(float(min_idle_sec), float(policy_idle or 0))}


def rate_limit(db, now_ts):
    try:
        last = db.execute('SELECT max(started_at) FROM foreground_capture_runs').fetchone()[0]
        if last and now_ts - float(last) < COOLDOWN_SEC:
            return False, 'cooldown_active', round(COOLDOWN_SEC - (now_ts - float(last)), 1)
        cnt = db.execute('SELECT count(*) FROM foreground_capture_runs WHERE started_at>=?',
                         (now_ts - 3600.0,)).fetchone()[0]
        if cnt >= MAX_RUNS_PER_HOUR:
            return False, 'hourly_limit_reached', cnt
    except Exception:
        pass
    return True, 'ok', 0


def pending_notification_targets(db, now_ts, *, origin_title):
    """Channel A -> Channel B trigger: only real, unmatched, unambiguous DingTalk banners."""
    import notification_watcher as NW
    try:
        rows = db.execute(
            """SELECT room_id, room_candidate, sender_candidate, preview_text, detected_at, status
               FROM multichannel_candidates
               WHERE channel='notification_banner'
                 AND matched_event_id IS NULL
                 AND status NOT IN ('MERGED','IGNORED','AMBIGUOUS')
                 AND detected_at >= ?
               ORDER BY detected_at DESC LIMIT 12""",
            (now_ts - CANDIDATE_MAX_AGE_SEC,),
        ).fetchall()
    except Exception:
        return []
    out = []
    seen = set()
    for rid, rc, sc, preview, ts, status in rows:
        title = ''
        if rid:
            r = db.execute('SELECT title FROM conversations WHERE id=?', (rid,)).fetchone()
            title = r[0] if r else ''
        elif rc:
            r = db.execute('SELECT id, title FROM conversations WHERE title=?', (rc,)).fetchall()
            if len(r) == 1:
                title = r[0][1]
        if not title or title == origin_title or title in seen:
            continue
        # Candidate must have real preview evidence; hidden/empty banner cannot justify a switch.
        parsed = NW.parse_raw_notification({'platform': 'dingtalk',
                                            'notification_title': rc or title,
                                            'preview_text': preview or ''})
        if not parsed or not parsed.get('notification_title') or parsed.get('body_unavailable'):
            continue
        seen.add(title)
        out.append({'title': title, 'room_id': rid, 'detected_at': float(ts or now_ts),
                    'status': status, 'sender_candidate': sc or ''})
    return out


def _digest(rows):
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


def _snapshot_env():
    cap = _run(BRIDGE_BIN, ['--probe-capabilities'], timeout=6)
    insp = _run(SWITCH_BIN, ['--inspect'], timeout=6)
    return {'cap': cap, 'insp': insp}


def _read_body():
    meta = {}
    try:
        p = subprocess.run([str(READER_BIN)], capture_output=True, timeout=15)
        if p.returncode != 0:
            return {'ok': False, 'reason': 'reader_exit_' + str(p.returncode)}
        out = json.loads(p.stdout)
        room, rows = out[0], out[1]
        if len(out) > 4 and isinstance(out[4], dict):
            meta.update(out[4])
        return {'ok': bool(room and rows), 'room': room, 'rows': rows,
                'meta': meta, 'digest': _digest(rows)}
    except Exception as e:
        return {'ok': False, 'reason': 'reader_error:' + type(e).__name__}


def evaluate_guards(db, *, now_ts=None, target_title=None, min_idle_sec=MIN_IDLE_SEC):
    """100% read-only eligibility check. Safe to call at any time."""
    ts = float(now_ts if now_ts is not None else time.time())
    rep = {'ok': False, 'ts': round(ts, 1), 'checked': []}
    gate = policy_gate(db, min_idle_sec=min_idle_sec)
    rep['policy'] = gate
    if not gate['ok']:
        rep['reason'] = gate['reason']
        return rep
    min_idle = gate['min_idle_sec']
    rep['min_idle_sec'] = min_idle
    ok, lr, detail = rate_limit(db, ts)
    rep['rate_limit'] = {'ok': ok, 'reason': lr, 'detail': detail}
    if not ok:
        rep['reason'] = lr
        return rep
    if screen_locked():
        rep['reason'] = 'screen_locked'
        return rep
    env = _snapshot_env()
    cap, insp = env['cap'], env['insp']
    rep['env'] = {
        'frontmost_bundle': cap.get('frontmost_bundle'),
        'window_mode_7': cap.get('window_mode_7'),
        'covered_ratio': cap.get('covered_ratio'),
        'idle_seconds': insp.get('idle_seconds'),
        'keyboard_idle_seconds': insp.get('keyboard_idle_seconds'),
        'mouse_click_idle_seconds': insp.get('mouse_click_idle_seconds'),
        'mouse_move_idle_seconds': insp.get('mouse_move_idle_seconds'),
        'scroll_idle_seconds': insp.get('scroll_idle_seconds'),
        'input_has_draft': insp.get('input_has_draft'),
        'modal_active': insp.get('modal_active'),
        'call_or_file_dialog_active': insp.get('call_or_file_dialog_active'),
        'extra_chat_windows': insp.get('extra_chat_windows'),
        'safe_for_idle_switch': insp.get('safe_for_idle_switch'),
    }
    if not cap.get('ok') or not insp.get('ok'):
        rep['reason'] = 'environment_probe_failed'
        return rep
    m7 = str(cap.get('window_mode_7') or '')
    if m7 not in ('foreground_visible', 'background_visible', 'background_occluded'):
        rep['reason'] = 'window_unreadable_in_' + (m7 or 'unknown')
        return rep
    if not cap.get('zero_interference_confirmed'):
        rep['reason'] = 'precondition_interference_detected'
        return rep
    if bool(insp.get('input_has_draft')) or bool(insp.get('modal_active')) or bool(insp.get('call_or_file_dialog_active')):
        rep['reason'] = 'draft_modal_or_call_active'
        return rep
    if int(insp.get('extra_chat_windows') or 0) != 0:
        rep['reason'] = 'extra_chat_windows_present'
        return rep
    for key in ('idle_seconds', 'keyboard_idle_seconds', 'mouse_click_idle_seconds',
                'mouse_move_idle_seconds', 'scroll_idle_seconds', 'right_click_idle_seconds'):
        try:
            if float(insp.get(key) or 0) < min_idle:
                rep['reason'] = 'user_not_idle_' + key
                return rep
        except (TypeError, ValueError):
            rep['reason'] = 'invalid_idle_' + key
            return rep
    origin = cap.get('flat_chat_header_title') or ''
    if not origin or origin != cap.get('session_list_flat_selected_title'):
        rep['reason'] = 'origin_chat_title_unverified'
        return rep
    origin_front = cap.get('frontmost_bundle') or ''
    if not origin_front:
        rep['reason'] = 'frontmost_bundle_unverified'
        return rep
    rep['origin_title'] = origin
    rep['origin_front_bundle'] = origin_front
    rep['mouse'] = [insp.get('mouse_x'), insp.get('mouse_y')]
    if target_title:
        if target_title == origin:
            rep['reason'] = 'target_equals_origin'
            return rep
        rep['target'] = {'title': target_title, 'source': 'explicit'}
    else:
        cands = pending_notification_targets(db, ts, origin_title=origin)
        rep['candidate_count'] = len(cands)
        if not cands:
            rep['reason'] = 'no_pending_notification_candidate'
            return rep
        rep['target'] = cands[0]
    rep['ok'] = True
    rep['reason'] = 'ready'
    return rep


def run_foreground_capture_tick(db, health_dict, *, store=None, now_ts=None,
                                target_title=None, min_idle_sec=MIN_IDLE_SEC, dry_run=False):
    """Authorized controlled foreground read + full restore.
    dry_run=True performs ONLY read-only eligibility checks (never activates/clicks/writes)."""
    ts = float(now_ts if now_ts is not None else time.time())
    install_audit_table(db)
    guard = evaluate_guards(db, now_ts=ts, target_title=target_title, min_idle_sec=min_idle_sec)
    status = {'ok': bool(guard.get('ok')), 'reason': guard.get('reason'),
              'dry_run': bool(dry_run), 'tick_at': round(ts, 1),
              'policy': guard.get('policy'), 'env': guard.get('env'),
              'origin_title': guard.get('origin_title'),
              'origin_front_bundle': guard.get('origin_front_bundle'),
              'target': guard.get('target')}
    health_dict['_last_foreground_capture_at'] = ts
    health_dict['foreground_capture_status'] = status
    if not guard.get('ok') or dry_run:
        return status

    origin = guard['origin_title']
    origin_front = guard['origin_front_bundle']
    target = guard['target']['title']
    mx, my = guard['mouse']
    before = _read_body()
    status['origin_before_digest'] = before.get('digest', '')
    status['origin_before_room'] = before.get('room', '')
    if not before.get('ok') or before.get('room') != origin:
        status.update(ok=False, reason='origin_body_unverified_before_switch')
        return status

    def still_authorized():
        live=policy_gate(db,min_idle_sec=min_idle_sec)
        return live.get('ok') and live['min_idle_sec']==guard['min_idle_sec'] and not screen_locked()

    if not still_authorized():
        status.update(ok=False, reason='foreground_authorization_changed')
        return status

    start = ts
    activated = False
    switched = False
    new_ids = []
    target_rows = 0
    restore_verified = False
    final_reason = ''
    try:
        sel = _run(SWITCH_BIN, ['--select-title', target, guard['min_idle_sec']], timeout=10)
        status['select'] = sel
        if not sel.get('ok'):
            final_reason = 'select_failed:' + str(sel.get('reason', 'unknown'))
            # /usr/bin/open -b may have activated DingTalk even if the click was refused.
            activated = bool(sel.get('reason') not in ('user_not_idle', 'unsent_draft_present',
                                                       'modal_or_call_active', 'target_row_not_visible_in_sidebar',
                                                       'ambiguous_duplicate_sidebar_title'))
        else:
            activated = True
            switched = True
            body = _read_body()
            status['target_read'] = {'ok': body.get('ok'), 'room': body.get('room'),
                                     'rows': len(body.get('rows') or []), 'digest': body.get('digest')}
            if not body.get('ok') or body.get('room') != target:
                final_reason = 'target_body_not_verified'
            else:
                target_rows = len(body['rows'])
                before_max = db.execute('SELECT coalesce(max(id),0) FROM events').fetchone()[0]
                import background_sync as BS
                eff_store = store
                if eff_store is None:
                    from unified import Store
                    from config import DB_ROOT
                    eff_store = Store(DB_ROOT, '个人')
                    owned = True
                else:
                    owned = False
                try:
                    BS.reconcile(eff_store, target, body['rows'],
                                 body.get('meta', {}).get('sender_evidence'),
                                 body.get('meta', {}).get('room_meta'))
                    new_ids = [r[0] for r in db.execute('SELECT id FROM events WHERE id>? ORDER BY id',
                                                        (before_max,)).fetchall()]
                finally:
                    if owned:
                        eff_store.close()
                import notification_watcher as NW
                rid = guard['target'].get('room_id')
                if rid is None:
                    r = db.execute('SELECT id FROM conversations WHERE title=?', (target,)).fetchall()
                    rid = r[0][0] if len(r) == 1 else None
                if rid:
                    NW.reconcile_multichannel_with_events(db, int(rid))
                final_reason = 'ok'
    except Exception as e:
        final_reason = 'capture_error:' + type(e).__name__
    finally:
        # Revocation takes priority over automatic restoration.
        restore_steps = []
        if switched:
            try:
                if not still_authorized():
                    raise PermissionError('foreground_authorization_changed')
                back = _run(SWITCH_BIN, ['--select-title', origin, guard['min_idle_sec'],
                                         '--after-synthetic', mx, my, guard['min_idle_sec']], timeout=10)
                restore_steps.append({'step': 'origin_chat', **back})
            except Exception as e:
                restore_steps.append({'step': 'origin_chat', 'ok': False,
                                      'reason': 'error:' + type(e).__name__})
        if activated or switched:
            try:
                if not still_authorized():
                    raise PermissionError('foreground_authorization_changed')
                front = _run(SWITCH_BIN, ['--restore-app', origin_front, mx, my,
                                          guard['min_idle_sec']], timeout=10)
                restore_steps.append({'step': 'origin_front', **front})
            except Exception as e:
                restore_steps.append({'step': 'origin_front', 'ok': False,
                                      'reason': 'error:' + type(e).__name__})
        status['restore_steps'] = restore_steps
        after = _read_body()
        cap1 = _run(BRIDGE_BIN, ['--probe-capabilities'], timeout=6)
        mouse_ok = True
        try:
            insp1 = _run(SWITCH_BIN, ['--inspect'], timeout=6)
            mouse_ok = abs(float(insp1.get('mouse_x') or 0) - float(mx or 0)) <= 10.0 and \
                       abs(float(insp1.get('mouse_y') or 0) - float(my or 0)) <= 10.0
        except Exception:
            mouse_ok = False
        restore_verified = bool(
            after.get('ok') and after.get('room') == origin
            and after.get('digest') == before.get('digest')
            and cap1.get('frontmost_bundle') == origin_front
            and all(step.get('ok') for step in restore_steps) and mouse_ok
        )
        status['restore_verified'] = restore_verified
        status['origin_after_digest'] = after.get('digest', '')
        status['origin_after_room'] = after.get('room', '')
        status['frontmost_after'] = cap1.get('frontmost_bundle')
        status['clipboard_accessed'] = False
        status['mouse_restored'] = bool(mouse_ok)
        if not restore_verified and final_reason == 'ok':
            final_reason = 'restore_unverified'
        status['ok'] = bool(final_reason == 'ok' and restore_verified)
        status['reason'] = final_reason
        try:
            with db:
                db.execute(
                    """INSERT INTO foreground_capture_runs(
                        started_at,finished_at,target_title,origin_title,origin_front_bundle,
                        status,reason,idle_seconds,keyboard_idle_seconds,target_rows,
                        new_event_ids,restore_verified,zero_interference_before,digest_before,digest_after)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (start, time.time(), target, origin, origin_front,
                     'ok' if status['ok'] else 'failed', final_reason,
                     guard['env'].get('idle_seconds'), guard['env'].get('keyboard_idle_seconds'),
                     target_rows, json.dumps(new_ids), int(restore_verified),
                     int(bool(cap1.get('zero_interference_confirmed'))),
                     before.get('digest', ''), after.get('digest', '')))
        except Exception:
            pass
    return status

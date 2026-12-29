#!/usr/bin/env python3
"""Phase 6 P0-01: Guarded restore of a minimized DingTalk window.

Only runs when background_op_policies grants foreground_assisted activation
(allow_activate_dingtalk=1, allow_move_mouse=1, allow_use_clipboard=0) AND every
idle / screen-lock / draft / modal / cooldown guard passes. Restores the original
frontmost app afterwards so the user is not left interrupted.
"""
import ctypes
import ctypes.util
import json
import subprocess
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
RESTORE_BIN = HERE / 'window_recovery'
BRIDGE_BIN = HERE / 'bg_ops_bridge'
SWITCH_BIN = HERE / 'session_switch'
IDLE_BIN = HERE / 'idle_seconds'
DINGTALK_BUNDLE = 'com.alibaba.DingTalkMac'
COOLDOWN_SEC = 120.0
MAX_RUNS_PER_HOUR = 4


def _run(exe, args=(), timeout=8):
    exe = Path(exe)
    if not exe.is_file():
        return {'ok': False, 'reason': 'binary_missing', '_rc': 127}
    try:
        p = subprocess.run([str(exe), *[str(a) for a in args]], capture_output=True,
                           text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return {'ok': False, 'reason': 'exec_error:' + type(exc).__name__, '_rc': 127}
    lines = (p.stdout or '').strip().splitlines()
    if not lines:
        return {'ok': False, 'reason': 'empty_output', '_rc': p.returncode}
    try:
        d = json.loads(lines[-1])
    except (ValueError, TypeError):
        d = {'ok': False, 'reason': 'invalid_json'}
    if not isinstance(d, dict):
        d = {'ok': True, '_raw': lines[-1]}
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
    db.execute("""CREATE TABLE IF NOT EXISTS window_recovery_runs(
        id INTEGER PRIMARY KEY,
        started_at REAL NOT NULL,
        finished_at REAL,
        reason TEXT NOT NULL DEFAULT '',
        idle_seconds REAL,
        minimized_before INTEGER NOT NULL DEFAULT 0,
        minimized_after INTEGER NOT NULL DEFAULT 0,
        method TEXT NOT NULL DEFAULT '',
        restored INTEGER NOT NULL DEFAULT 0,
        frontmost_before TEXT NOT NULL DEFAULT '',
        frontmost_after TEXT NOT NULL DEFAULT '',
        frontmost_restored INTEGER NOT NULL DEFAULT 0,
        zero_interference_after INTEGER NOT NULL DEFAULT 0
    )""")
    db.commit()


def policy_gate(db):
    try:
        row = db.execute(
            "SELECT background_mode, idle_threshold_sec, allow_activate_dingtalk, "
            "allow_move_mouse, allow_use_clipboard FROM background_op_policies WHERE id=1"
        ).fetchone()
    except Exception:
        row = None
    if not row:
        return {'ok': False, 'reason': 'policy_missing'}
    mode, policy_idle, aad, amm, auc = row
    if not bool(aad) or not bool(amm):
        return {'ok': False, 'reason': 'window_restore_not_authorized'}
    if bool(auc):
        return {'ok': False, 'reason': 'clipboard_authorization_forbidden'}
    if str(mode) not in ('user_idle', 'foreground_assisted'):
        return {'ok': False, 'reason': 'passive_only'}
    return {'ok': True, 'mode': str(mode),
            'min_idle_sec': max(30.0, float(policy_idle or 0))}


def rate_limit(db, now_ts):
    try:
        last = db.execute('SELECT max(started_at) FROM window_recovery_runs').fetchone()[0]
        if last and now_ts - float(last) < COOLDOWN_SEC:
            return False, 'cooldown_active', round(COOLDOWN_SEC - (now_ts - float(last)), 1)
        cnt = db.execute('SELECT count(*) FROM window_recovery_runs WHERE started_at>=?',
                         (now_ts - 3600.0,)).fetchone()[0]
        if cnt >= MAX_RUNS_PER_HOUR:
            return False, 'hourly_limit_reached', cnt
    except Exception:
        pass
    return True, 'ok', 0


def _snapshot_env():
    cap = _run(BRIDGE_BIN, ['--probe-capabilities'], timeout=6)
    insp = _run(SWITCH_BIN, ['--inspect'], timeout=6)
    wall = _run(IDLE_BIN, [], timeout=4)
    idle = None
    try:
        idle = float((wall.get('_raw') or '').strip()) if wall.get('_raw') else None
    except (TypeError, ValueError):
        idle = None
    return {'cap': cap, 'insp': insp, 'idle': idle}


def evaluate_guards(db, *, now_ts=None, health=None, only_if_minimized=True):
    ts = float(now_ts if now_ts is not None else time.time())
    out = {'ok': False, 'reason': 'not_evaluated', 'policy': None, 'env': None}
    gate = policy_gate(db)
    out['policy'] = gate
    if not gate['ok']:
        out['reason'] = gate['reason']
        return out
    rl_ok, rl_reason, rl_wait = rate_limit(db, ts)
    if not rl_ok:
        out['reason'] = rl_reason
        out['wait_sec'] = rl_wait
        return out
    if screen_locked():
        out['reason'] = 'screen_locked'
        return out
    env = _snapshot_env()
    cap, insp = env['cap'], env['insp']
    out['env'] = {
        'window_mode_7': cap.get('window_mode_7'),
        'frontmost_bundle': cap.get('frontmost_bundle'),
        'zero_interference_confirmed': cap.get('zero_interference_confirmed'),
        'idle_seconds': insp.get('idle_seconds'),
        'keyboard_idle_seconds': insp.get('keyboard_idle_seconds'),
        'mouse_click_idle_seconds': insp.get('mouse_click_idle_seconds'),
        'mouse_move_idle_seconds': insp.get('mouse_move_idle_seconds'),
        'scroll_idle_seconds': insp.get('scroll_idle_seconds'),
        'right_click_idle_seconds': insp.get('right_click_idle_seconds'),
        'input_has_draft': insp.get('input_has_draft'),
        'modal_active': insp.get('modal_active'),
        'call_or_file_dialog_active': insp.get('call_or_file_dialog_active'),
        'extra_chat_windows': insp.get('extra_chat_windows'),
    }
    if not cap.get('ok') or not insp.get('ok'):
        out['reason'] = 'environment_probe_failed'
        return out
    mode7 = str(cap.get('window_mode_7') or '')
    if only_if_minimized and mode7 != 'window_minimized':
        out['reason'] = 'window_not_minimized'
        return out
    if mode7 not in ('window_minimized', 'other_space', 'app_hidden', 'background_occluded',
                     'background_visible', 'foreground_visible'):
        out['reason'] = 'window_unreadable_in_' + (mode7 or 'unknown')
        return out
    if not cap.get('zero_interference_confirmed'):
        out['reason'] = 'precondition_interference_detected'
        return out
    if bool(insp.get('input_has_draft')) or bool(insp.get('modal_active')) or bool(insp.get('call_or_file_dialog_active')):
        out['reason'] = 'draft_modal_or_call_active'
        return out
    if int(insp.get('extra_chat_windows') or 0) != 0:
        out['reason'] = 'extra_chat_windows_present'
        return out
    for key in ('idle_seconds', 'keyboard_idle_seconds', 'mouse_click_idle_seconds',
                'mouse_move_idle_seconds', 'scroll_idle_seconds', 'right_click_idle_seconds'):
        try:
            if float(insp.get(key) or 0) < gate['min_idle_sec']:
                out['reason'] = 'user_not_idle_' + key
                return out
        except (TypeError, ValueError):
            out['reason'] = 'invalid_idle_' + key
            return out
    out['frontmost_before'] = cap.get('frontmost_bundle') or ''
    if not out['frontmost_before']:
        out['reason'] = 'frontmost_bundle_unverified'
        return out
    out['ok'] = True
    out['reason'] = 'ready'
    return out


def _restore_frontmost(bundle):
    if not bundle or bundle == DINGTALK_BUNDLE or bundle == 'com.apple.loginwindow':
        return True
    try:
        subprocess.run(['/usr/bin/open', '-b', bundle], capture_output=True, text=True, timeout=4)
    except OSError:
        return False
    for _ in range(8):
        cap = _run(BRIDGE_BIN, ['--probe-capabilities'], timeout=5)
        if cap.get('frontmost_bundle') == bundle:
            return True
        time.sleep(0.12)
    return False


def attempt_restore(db, *, now_ts=None, health=None, dry_run=False):
    ts = float(now_ts if now_ts is not None else time.time())
    install_audit_table(db)
    guard = evaluate_guards(db, now_ts=ts, health=health)
    rep = {'ok': False, 'reason': guard['reason'], 'restored': False,
           'dry_run': bool(dry_run), 'policy': guard.get('policy'), 'env': guard.get('env'),
           'started_at': ts, 'finished_at': ts}
    if not guard['ok'] or dry_run:
        return rep
    before_bundle = guard.get('frontmost_before') or ''
    probe0 = _run(RESTORE_BIN, [], timeout=6)
    res = _run(RESTORE_BIN, ['--restore'], timeout=10)
    rep['restore_call'] = res
    rep['minimized_before'] = int(res.get('minimized_before') or (probe0.get('minimized_count') or 0))
    rep['minimized_after'] = int(res.get('minimized_after') or 0)
    rep['method'] = str(res.get('method') or '')
    front_ok = _restore_frontmost(before_bundle)
    rep['frontmost_before'] = before_bundle
    rep['frontmost_restored'] = bool(front_ok)
    cap_after = _run(BRIDGE_BIN, ['--probe-capabilities'], timeout=6)
    rep['frontmost_after'] = cap_after.get('frontmost_bundle') or ''
    rep['zero_interference_after'] = bool(cap_after.get('zero_interference_confirmed'))
    mode_after = str(cap_after.get('window_mode_7') or '')
    rep['window_mode_after'] = mode_after
    # Build 4059 P0-03: Strict restore truth — NEVER report restored=True when 0 windows exist,
    # when mode_after is window_not_found / app_hidden / other_space / unknown, or when cap_after fails!
    win_after = int(
        res.get('window_count_after') if res.get('window_count_after') is not None
        else (res.get('window_count') if res.get('window_count') is not None
              else (1 if res.get('restored') else 0))
    )
    vis_after = int(
        res.get('visible_non_minimized_after') if res.get('visible_non_minimized_after') is not None
        else (win_after if res.get('restored') else 0)
    )
    rep['window_count_after'] = win_after
    rep['visible_non_minimized_after'] = vis_after
    cap_ok = bool(cap_after.get('ok'))
    mode_visible_ok = mode_after in ('background_visible', 'background_occluded', 'foreground_visible')
    chat_readable_ok = True
    if 'web_area_readable' in cap_after or 'has_chat_title' in cap_after:
        chat_readable_ok = bool(cap_after.get('web_area_readable') or cap_after.get('has_chat_title'))
    rep['restored'] = bool(
        res.get('ok', True)
        and res.get('restored')
        and win_after > 0
        and vis_after > 0
        and cap_ok
        and mode_visible_ok
        and chat_readable_ok
        and rep['zero_interference_after']
    )
    rep['ok'] = rep['restored']
    if rep['ok']:
        rep['reason'] = 'window_restored'
    elif res.get('reason') == 'window_not_found' or win_after <= 0 or mode_after in ('window_not_found', 'app_not_running'):
        rep['reason'] = 'window_not_found'
    elif not mode_visible_ok:
        rep['reason'] = 'restore_mode_' + (mode_after or 'unknown')
    elif not chat_readable_ok:
        rep['reason'] = 'restore_chat_area_unreadable'
    else:
        rep['reason'] = str(res.get('reason') or 'restore_unverified')
    rep['finished_at'] = time.time()
    try:
        with db:
            db.execute(
                """INSERT INTO window_recovery_runs
                   (started_at,finished_at,reason,idle_seconds,minimized_before,minimized_after,
                    method,restored,frontmost_before,frontmost_after,frontmost_restored,zero_interference_after)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (rep['started_at'], rep['finished_at'], rep['reason'],
                 (guard.get('env') or {}).get('idle_seconds'),
                 rep['minimized_before'], rep['minimized_after'], rep['method'],
                 int(rep['restored']), rep['frontmost_before'], rep['frontmost_after'],
                 int(rep['frontmost_restored']), int(rep['zero_interference_after'])),
            )
    except Exception as exc:
        rep['audit_error'] = type(exc).__name__
    if health is not None:
        health['window_recovery_status'] = {k: v for k, v in rep.items()
                                            if k not in ('env', 'restore_call')}
        if rep['ok']:
            health['_force_bottom_reverify'] = True
    return rep


def refresh_post_restore_evidence(
    db, health, *, room_id=None, window_state_fn=None, read_fn=None, verify_bottom_fn=None, now_ts=None
):
    """Build 4058 P1-03: Immediately after restoring a minimized window, re-probe live window state,
    re-read the visible chat page, and re-verify chat bottom position honestly against the database.
    NEVER fabricates `bottom_evidence_trusted=True` when the fresh bottom check does not prove it!"""
    if health is None:
        return {'ok': False, 'reason': 'missing_health'}
    import background_sync as bsync
    ts = float(now_ts if now_ts is not None else time.time())
    w_fn = window_state_fn or bsync.window_state
    r_fn = read_fn or bsync.read
    vb_fn = verify_bottom_fn or bsync.verify_visible_chat_bottom

    ws = w_fn()
    if not isinstance(ws, dict) or not ws.get('ok'):
        health['window_bound'] = False
        health['bottom_evidence_trusted'] = False
        return {'ok': False, 'reason': 'post_restore_window_probe_failed', 'window_state': ws}
    ws_mode = str(ws.get('window_mode_7') or ws.get('state') or '')
    ws_wcnt = ws.get('window_count')
    if ws_mode in ('window_not_found', 'window_minimized', 'app_not_running', 'app_hidden', 'other_space') or (
        ws_wcnt is not None and int(ws_wcnt) <= 0
    ):
        health['window_state'] = ws.get('state') or ws_mode
        health['window_mode_7'] = ws_mode
        health['window_bound'] = False
        health['bottom_evidence_trusted'] = False
        return {'ok': False, 'reason': 'post_restore_window_unavailable:' + (ws_mode or 'zero_windows'), 'window_state': ws}

    health['window_probe_ts'] = ts
    health['heartbeat'] = ts
    if ws.get('dingtalk_pid'):
        health['dingtalk_pid'] = int(ws['dingtalk_pid'])
    health['window_state'] = ws.get('state')
    health['window_mode_7'] = ws.get('window_mode_7') or ws.get('state')
    health['window_active'] = ws.get('active')
    health['window_occluded'] = ws.get('occluded')
    health['window_onscreen'] = ws.get('onscreen')
    health['window_number'] = ws.get('number') if ws.get('number') is not None else health.get('window_number')
    health['chat_window_count'] = ws.get('chat_window_count') if ws.get('chat_window_count') is not None else health.get('chat_window_count')
    health['window_bound'] = bool(ws.get('window_bound')) if 'window_bound' in ws else bool(health.get('window_bound'))
    health['input_state'] = ws.get('input_state') or 'unknown'
    health['ime_composing'] = bool(ws.get('ime_composing', False))
    health['user_typing'] = bool(ws.get('user_typing', False))
    if ws.get('input_box_verified') and (ws.get('window_bound') is not False):
        health['input_box_verified'] = True
        health['input_box_empty'] = bool(ws.get('input_box_empty'))
        health['input_box_not_empty'] = not bool(ws.get('input_box_empty'))
    else:
        health['input_box_verified'] = False
        health.pop('input_box_empty', None)
        health.pop('input_box_not_empty', None)

    meta = {}
    try:
        page = r_fn(meta)
    except Exception as exc:
        health['bottom_evidence_trusted'] = False
        return {'ok': False, 'reason': 'post_restore_read_failed:' + type(exc).__name__}
    if not page or not page[1]:
        health['bottom_evidence_trusted'] = False
        return {'ok': False, 'reason': 'post_restore_empty_page'}

    eff_rid = room_id if room_id is not None else health.get('active_room_id')
    page_title = str(page[0] or '').strip()
    if eff_rid is not None and page_title:
        # Build 4059 P0-03: Verify restored visible chat title actually belongs to `eff_rid`!
        # Never evaluate Room A's visible messages against Room B's latest_db_event_id.
        try:
            crow = db.execute("SELECT title, former_titles FROM conversations WHERE id=?", (int(eff_rid),)).fetchone()
        except Exception:
            crow = None
        if crow:
            valid_titles = {str(crow[0] or '').strip()}
            try:
                for ft in json.loads(crow[1] or '[]'):
                    if str(ft or '').strip():
                        valid_titles.add(str(ft).strip())
            except Exception:
                pass
            if page_title not in valid_titles:
                if room_id is not None:
                    health['bottom_evidence_trusted'] = False
                    health['bottom_evidence_reason'] = 'post_restore_room_title_mismatch'
                    return {'ok': False, 'reason': 'post_restore_room_title_mismatch', 'expected_room_id': int(room_id)}
                # Stale health['active_room_id']: re-resolve uniquely from live page title
                eff_rid = None
    if eff_rid is None and page_title:
        try:
            rrow = db.execute("SELECT id FROM conversations WHERE title=? AND platform='dingtalk'", (page_title,)).fetchall()
            if len(rrow) == 1:
                eff_rid = int(rrow[0][0])
        except Exception:
            eff_rid = None
    if eff_rid is None:
        health['bottom_evidence_trusted'] = False
        return {'ok': False, 'reason': 'post_restore_room_unknown'}

    bot = vb_fn(db, int(eff_rid), page[1], scroll_cursor=meta.get('scroll_cursor'), is_scrolling=False)
    health['active_room_id'] = int(eff_rid)
    health['session_verified'] = True
    health['last_ok_read'] = ts
    health['bottom_evidence_trusted'] = bool(bot.get('bottom_evidence_trusted'))
    health['in_history_browse_mode'] = bool(bot.get('in_history_browse_mode'))
    health['visible_tail_event_id'] = bot.get('visible_tail_event_id')
    health['latest_db_event_id'] = bot.get('latest_db_event_id')
    health['bottom_verified_at'] = bot.get('bottom_verified_at')
    health['bottom_evidence_reason'] = bot.get('bottom_evidence_reason')
    health['scroll_cursor'] = bot.get('scroll_cursor')
    health['_force_bottom_reverify'] = not bool(bot.get('bottom_evidence_trusted'))
    return {'ok': bool(bot.get('bottom_evidence_trusted')), 'room_id': int(eff_rid), 'bottom': bot, 'window_mode_7': health['window_mode_7']}

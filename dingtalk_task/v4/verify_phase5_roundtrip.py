#!/usr/bin/env python3
"""Build 4036 real zero-interference round-trip verification.

Only runs when the DingTalk chat window is readable, the user is idle >= policy
threshold, and the target session has unread=0. Sequence:
  1. read origin chat title + body (passive_reader, read-only)
  2. pure-AX switch to a different unread=0 session; verify right-side title AND body changed
  3. pure-AX restore origin; verify right-side title AND body returned
  4. verify frontmost app, pointer position and clipboard did not change
Never sends a message, never writes to the database, never activates DingTalk,
never moves the mouse, never touches the clipboard.
"""
import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import background_ops as ops
import discover_sessions as discovery
import config

DB_PATH = config.db_path('个人')


def run(exe, args=(), timeout=20):
    p = subprocess.run([os.path.join(HERE, exe), *args], capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def mouse_position():
    """Absolute pointer location via CGEventCreate(NULL) - read-only, no CGWarp."""
    try:
        import ctypes
        import ctypes.util
        cg = ctypes.CDLL(ctypes.util.find_library('ApplicationServices'))
        cg.CGEventCreate.restype = ctypes.c_void_p
        cg.CGEventGetLocation.restype = ctypes.c_double  # replaced below by struct return
        ev = cg.CGEventCreate(None)
        if not ev:
            return None
        class CGPoint(ctypes.Structure):
            _fields_ = [('x', ctypes.c_double), ('y', ctypes.c_double)]
        cg.CGEventGetLocation.restype = CGPoint
        cg.CGEventGetLocation.argtypes = [ctypes.c_void_p]
        p = cg.CGEventGetLocation(ctypes.c_void_p(ev))
        cg.CFRelease.argtypes = [ctypes.c_void_p]
        cg.CFRelease(ctypes.c_void_p(ev))
        return [round(p.x, 1), round(p.y, 1)]
    except Exception:
        return None


def snapshot():
    rc, out, err = run('passive_reader')
    if rc != 0 or not out:
        return {'ok': False, 'rc': rc, 'reason': err.splitlines()[0] if err else 'empty_reader_output'}
    try:
        room, rows, ys, cursor, meta = json.loads(out)
    except Exception as exc:
        return {'ok': False, 'reason': 'invalid_reader_json:' + type(exc).__name__}
    keys = [r[0] for r in rows if r[0]]
    return {'ok': True, 'room': room, 'rows': len(rows), 'keys': keys[:8],
            'key_count': len(keys), 'digest': hashlib.sha256(repr(rows).encode()).hexdigest()[:16],
            'reader_version': meta.get('reader_version')}


def env_snapshot():
    rc, out, _ = run('bg_ops_bridge', ['--probe-capabilities'])
    try:
        d = json.loads(out) if rc == 0 and out else {}
    except Exception:
        d = {}
    rc2, clip, _ = run('idle_seconds')
    return {'probe': d, 'idle_sec': float(clip.strip()) if rc2 == 0 and clip.strip().replace('.', '', 1).isdigit() else None,
            'mouse': mouse_position(),
            'clipboard': subprocess.run(['pbpaste'], capture_output=True, text=True).stdout if sys.platform == 'darwin' else ''}


def choose_target(origin, specified=None):
    # parse_sessions takes exactly one argument: the read-only session_probe payload.
    payload = discovery.probe()
    sessions = discovery.parse_sessions(payload) if payload.get('ok') else {}
    items = sessions.get('sessions') or []
    candidates = []
    for it in items:
        title = (it.get('title') or '').strip()
        if not title or title == origin or '未核实' in title:
            continue
        if specified and title != specified:
            continue
        if int(it.get('unread') or 0) > 0:
            continue
        candidates.append(title)
    return candidates[0] if candidates else None, len(candidates)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--target-title', default='')
    ap.add_argument('--min-idle', type=float, default=60.0)
    args = ap.parse_args()

    report = {'started': time.strftime('%Y-%m-%d %H:%M:%S'), 'ok': False}
    env0 = env_snapshot()
    probe = env0['probe']
    report['idle_sec'] = env0['idle_sec']
    report['window_mode_7'] = probe.get('window_mode_7')
    report['frontmost_bundle'] = probe.get('frontmost_bundle')
    report['flat_selected_title_before'] = probe.get('session_list_flat_selected_title')
    report['flat_selected_matches_chat_before'] = probe.get('session_list_selected_matches_chat')
    if env0['idle_sec'] is None or env0['idle_sec'] < args.min_idle:
        report['reason'] = 'user_not_idle'
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 2
    if probe.get('window_mode_7') not in ('background_visible', 'background_occluded', 'foreground_visible'):
        report['reason'] = 'window_not_readable'
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 3
    before = snapshot()
    report['origin'] = before
    if not before.get('ok'):
        report['reason'] = 'origin_unreadable'
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 4
    origin = before['room']
    target, count = choose_target(origin, args.target_title.strip() or None)
    report['candidate_count'] = count
    if not target:
        report['reason'] = 'no_unread_zero_target_session'
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 5
    report['target'] = target

    # select_session_zero_interference writes capability status through its db
    # handle. Use a throwaway in-memory db so the verification stays strictly
    # read-only against the production store while still exercising the real AX
    # switch path (the bridge itself never writes to any database).
    db = sqlite3.connect(':memory:')
    es = {'window_mode_7': probe.get('window_mode_7'),
          'frontmost_bundle': probe.get('frontmost_bundle') or '',
          'user_idle_sec': env0['idle_sec'],
          'user_typing': bool(probe.get('user_typing')),
          'ime_composing': bool(probe.get('ime_composing')),
          'dingtalk_pid': probe.get('dingtalk_pid'),
          'expected_origin': origin}
    wn = int(probe.get('window_number') or 0)
    try:
        first = ops.select_session_zero_interference(
            db, room_id=None, room_title=target, window_number=wn,
            origin_room_title=origin, restore_origin=False,
            env_state=dict(es, expected_origin=origin), may_change_unread=False)
        report['switch'] = {k: first.get(k) for k in ('ok', 'reason', 'method', 'degraded', 'origin_restored',
                                                      'zero_interference_confirmed', 'focus_stole',
                                                      'mouse_moved', 'clipboard_touched')}
        if not first.get('ok'):
            # Honest platform limitation: the pure-AX switch may only change the
            # sidebar highlight. Even then, prove the ORIGIN chat/body/selection
            # and the whole environment were fully restored (real round-trip of
            # the attempt, not a claim of a successful background switch).
            after_fail = snapshot()
            env_fail = env_snapshot()
            report['origin_read_after_failed_switch'] = after_fail
            report['flat_selected_title_after_failed_switch'] = env_fail['probe'].get('session_list_flat_selected_title')
            report['origin_unchanged_after_failed_switch'] = bool(
                after_fail.get('ok') and after_fail.get('room') == origin
                and after_fail.get('digest') == before.get('digest')
                and env_fail['probe'].get('session_list_flat_selected_title') == origin
                and env_fail['probe'].get('frontmost_bundle') == probe.get('frontmost_bundle')
                and env0['mouse'] == env_fail['mouse']
                and env0['clipboard'] == env_fail['clipboard'])
            report['reason'] = ('platform_limited_' + str(first.get('reason'))
                                if first.get('reason') else 'platform_limited_switch_failed')
            report['platform_limited'] = True
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 6
        mid = snapshot()
        mid_env = env_snapshot()
        report['target_read'] = mid
        report['flat_selected_title_on_target'] = mid_env['probe'].get('session_list_flat_selected_title')
        report['flat_selected_matches_chat_on_target'] = mid_env['probe'].get('session_list_selected_matches_chat')
        body_changed = bool(mid.get('ok') and mid.get('digest') and mid['digest'] != before.get('digest'))
        report['target_body_changed'] = body_changed
        target_verified = (bool(mid.get('ok')) and mid.get('room') == target
                           and bool(mid.get('keys')) and body_changed
                           and mid_env['probe'].get('session_list_flat_selected_title') == target
                           and bool(mid_env['probe'].get('session_list_selected_matches_chat')))
        report['target_verified'] = target_verified
        if not target_verified:
            report['reason'] = 'target_body_not_verified'
            # Always try to restore before exiting.
            ops.select_session_zero_interference(
                db, room_id=None, room_title=origin, window_number=wn,
                origin_room_title=target, restore_origin=False,
                env_state=dict(es, expected_origin=target), may_change_unread=False)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 7
        back = ops.select_session_zero_interference(
            db, room_id=None, room_title=origin, window_number=wn,
            origin_room_title=target, restore_origin=False,
            env_state=dict(es, expected_origin=target), may_change_unread=False)
        report['restore'] = {k: back.get(k) for k in ('ok', 'reason', 'method', 'degraded', 'origin_restored',
                                                      'zero_interference_confirmed', 'focus_stole',
                                                      'mouse_moved', 'clipboard_touched')}
        after = snapshot()
        report['origin_restored_read'] = after
        env1 = env_snapshot()
        report['idle_sec_after'] = env1['idle_sec']
        report['flat_selected_title_after'] = env1['probe'].get('session_list_flat_selected_title')
        report['flat_selected_matches_chat_after'] = env1['probe'].get('session_list_selected_matches_chat')
        mouse_unchanged = (env0['mouse'] is not None and env0['mouse'] == env1['mouse'])
        zero = (all(not x.get('focus_stole') and not x.get('mouse_moved') and not x.get('clipboard_touched')
                    and x.get('zero_interference_confirmed') for x in (first, back))
                and probe.get('frontmost_bundle') == env1['probe'].get('frontmost_bundle')
                and mouse_unchanged
                and env0['clipboard'] == env1['clipboard'])
        report['mouse_unchanged'] = mouse_unchanged
        report['mouse_before'], report['mouse_after'] = env0['mouse'], env1['mouse']
        report['zero_interference_confirmed'] = bool(zero)
        body_restored = bool(after.get('ok') and after.get('room') == origin
                             and after.get('digest') == before.get('digest'))
        report['origin_body_restored'] = body_restored
        report['ok'] = bool(back.get('ok') and target_verified and body_restored and zero
                            and env1['probe'].get('session_list_flat_selected_title') == origin
                            and bool(env1['probe'].get('session_list_selected_matches_chat')))
        report['reason'] = 'ok' if report['ok'] else 'roundtrip_verification_failed'
    finally:
        db.close()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report['ok'] else 8


if __name__ == '__main__':
    sys.exit(main())

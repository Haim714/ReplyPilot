#!/usr/bin/env python3
"""
Phase 5 Round 2 (Build 4032 · P0-10, P0-11, P0-12, P0-13, P1-01, P1-02, P1-03):
Zero-Interference Background Operations Engine, 4 Background Work Modes,
6-State Honest Capability Registry, 4 Default-OFF Interference Safety Switches,
and Multi-Session Per-Window Serial Task Queue.

HARD SAFETY INVARIANTS:
  - Default background mode is `zero_interference`.
  - All 4 interference switches default to OFF:
      allow_change_unread = False
      allow_activate_dingtalk = False
      allow_move_mouse = False
      allow_use_clipboard = False
  - NEVER silently falls back to activating DingTalk, warping/clicking the mouse,
    sending simulated keyboard shortcuts, or modifying the clipboard.
  - NEVER pretends an unsupported platform capability succeeded: records honest
    6-state capability status (`verified`, `partial`, `unsupported`, `untested`,
    `degraded`, `permission_missing`).
  - Multiple sessions on the SAME (platform, account_id, window_number) execute
    strictly serially via a durable queue lease; independent windows do not block
    each other.
"""

import argparse
import base64
import datetime
import json
import os
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

import build_version as BV

V4_DIR = Path(__file__).resolve().parent
if str(V4_DIR) not in sys.path:
    sys.path.insert(0, str(V4_DIR))

import config

BG_OPS_BRIDGE_BIN = V4_DIR / 'bg_ops_bridge'

# ── P1-01: 4 Background Work Modes ──
BACKGROUND_MODES = {
    'zero_interference': '零干扰后台模式（默认 · 绝不抢焦点/不移鼠标/不改剪贴板）',
    'user_idle': '用户空闲后台模式（仅在用户空闲超过阈值时执行）',
    'foreground_assisted': '前台协助模式（允许按明确授权受控切窗）',
    'listen_suggest_only': '仅监听与建议模式（只读监听与通知，不切换不翻页不发送）',
}

ALLOWED_IDLE_THRESHOLDS = (15, 20, 30, 60, 180, 300)

ACK_ONLY_PREVIEWS = frozenset({
    '收到', '好的', '好', '嗯', '嗯嗯', 'ok', 'OK', 'Ok', '知道了', '了解',
    '明白', '谢谢', '感谢', '辛苦了', '[表情]', '[赞]', '👍',
})

HISTORY_BACKFILL_SCOPES = {
    'new_only': '仅采集新消息',
    'recent_10': '自动补录最近 10 条',
    'recent_30': '自动补录最近 30 条',
    'recent_50': '自动补录最近 50 条',
    'recent_100': '自动补录最近 100 条',
    'smart': '按联系人重要度智能补录',
}

# ── P0-10: 7 Distinct DingTalk Window States ──
WINDOW_MODES_7 = (
    'foreground_visible',
    'background_visible',
    'background_occluded',
    'other_space',
    'app_hidden',
    'window_minimized',
    'app_not_running',
)

# ── P1-02: 6-State Honest Capability Registry ──
CAPABILITY_KEYS = (
    'supports_background_read',
    'supports_background_select',
    'supports_background_scroll',
    'supports_background_write',
    'supports_background_send',
)

CAPABILITY_LABELS = {
    'supports_background_read': '后台读取当前/遮挡会话',
    'supports_background_select': '后台零干扰切换联系人',
    'supports_background_scroll': '后台零干扰翻页补历史',
    'supports_background_write': '后台无焦点写入输入框',
    'supports_background_send': '后台无焦点真实发送',
}

CAPABILITY_STATUSES = (
    'verified',
    'controls_detected',
    'partial',
    'temporarily_unavailable',
    'awaiting_user_authorization',
    'unsupported',
    'untested',
    'degraded',
    'permission_missing',
)

CAPABILITY_STATUS_ZH = {
    'verified': '已实机执行成功',
    'controls_detected': '已检测到控件（待实机执行验证）',
    'partial': '部分条件支持',
    'temporarily_unavailable': '当前窗口态暂不可用',
    'awaiting_user_authorization': '已检测到控件（等待人工授权确认）',
    'unsupported': '当前平台不支持（已诚实降级）',
    'untested': '等待实机验证',
    'degraded': '已降级为通知/等待自然打开',
    'permission_missing': '缺少系统辅助功能权限',
}

QUEUE_STATES = (
    'QUEUED',
    'RUNNING',
    'DONE',
    'PAUSED_USER_ACTIVE',
    'PAUSED_UNREADABLE',
    'DEGRADED_UNSUPPORTED',
    'FAILED',
    'CANCELLED',
)


def _now_iso():
    return time.strftime('%Y-%m-%dT%H:%M:%S')


def install_background_ops_tables(db):
    """Additive-only schema installation for Build 4032 background ops & serial queue."""
    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS background_op_policies(
                id INTEGER PRIMARY KEY CHECK(id=1),
                background_mode TEXT NOT NULL DEFAULT 'zero_interference',
                idle_threshold_sec INTEGER NOT NULL DEFAULT 60,
                history_backfill_scope TEXT NOT NULL DEFAULT 'smart',
                allow_change_unread INTEGER NOT NULL DEFAULT 0,
                allow_activate_dingtalk INTEGER NOT NULL DEFAULT 0,
                allow_move_mouse INTEGER NOT NULL DEFAULT 0,
                allow_use_clipboard INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
        """)
        db.execute("""
            INSERT OR IGNORE INTO background_op_policies(
                id, background_mode, idle_threshold_sec, history_backfill_scope,
                allow_change_unread, allow_activate_dingtalk, allow_move_mouse, allow_use_clipboard,
                updated_at
            ) VALUES(1, 'zero_interference', 60, 'smart', 0, 0, 0, 0, ?)
        """, (_now_iso(),))
        db.execute("""
            CREATE TABLE IF NOT EXISTS background_capabilities(
                capability_key TEXT PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'untested',
                verified_by TEXT NOT NULL DEFAULT '',
                window_mode_7 TEXT NOT NULL DEFAULT 'unknown',
                detail_zh TEXT NOT NULL DEFAULT '',
                tested_at TEXT NOT NULL DEFAULT ''
            )
        """)
        for k in CAPABILITY_KEYS:
            db.execute("""
                INSERT OR IGNORE INTO background_capabilities(
                    capability_key, status, verified_by, window_mode_7, detail_zh, tested_at
                ) VALUES(?, 'untested', '', 'unknown', '尚未完成实机探测', '')
            """, (k,))
        db.execute("""
            CREATE TABLE IF NOT EXISTS background_task_queue(
                task_id TEXT PRIMARY KEY,
                platform TEXT NOT NULL DEFAULT 'dingtalk',
                account_id TEXT NOT NULL DEFAULT 'default',
                window_number INTEGER NOT NULL DEFAULT 0,
                room_id INTEGER,
                room_title TEXT NOT NULL DEFAULT '',
                task_type TEXT NOT NULL DEFAULT 'read_current',
                priority INTEGER NOT NULL DEFAULT 50,
                state TEXT NOT NULL DEFAULT 'QUEUED',
                reason TEXT NOT NULL DEFAULT '',
                lease_owner TEXT NOT NULL DEFAULT '',
                payload_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_bg_queue_window_state
            ON background_task_queue(platform, account_id, window_number, state, priority, created_at)
        """)
        # Build 4034: Unread Red-Dot Compensation Ledger ("助手已后台代读 · 待你处理")
        db.execute("""
            CREATE TABLE IF NOT EXISTS assistant_read_records(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL DEFAULT 'dingtalk',
                account_id TEXT NOT NULL DEFAULT 'default',
                room_id INTEGER NOT NULL,
                room_title TEXT NOT NULL DEFAULT '',
                unread_before INTEGER NOT NULL DEFAULT 0,
                new_events_fetched INTEGER NOT NULL DEFAULT 0,
                first_new_event_id INTEGER,
                last_new_event_id INTEGER,
                switch_method TEXT NOT NULL DEFAULT 'ax_selected',
                focus_stole INTEGER NOT NULL DEFAULT 0,
                mouse_moved INTEGER NOT NULL DEFAULT 0,
                user_acknowledged INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                acknowledged_at TEXT NOT NULL DEFAULT ''
            )
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_arr_ack_room
            ON assistant_read_records(user_acknowledged, room_id, created_at)
        """)
        # Build 4034 11-step pipeline trace & GPT handoff columns (additive!)
        for col, ddl in (
            ('decision_id', "INTEGER"),
            ('draft_id', "TEXT NOT NULL DEFAULT ''"),
            ('gpt_status', "TEXT NOT NULL DEFAULT 'pending_analysis'"),
            ('pipeline_steps_json', "TEXT NOT NULL DEFAULT '[]'"),
        ):
            cols_arr = {r[1] for r in db.execute("PRAGMA table_info(assistant_read_records)").fetchall()}
            if col not in cols_arr:
                db.execute(f"ALTER TABLE assistant_read_records ADD COLUMN {col} {ddl}")


def get_background_policy(db):
    try:
        install_background_ops_tables(db)
    except sqlite3.OperationalError:
        pass
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='background_op_policies'").fetchone():
        row = None
    else:
        row = db.execute("""
        SELECT background_mode, idle_threshold_sec, history_backfill_scope,
               allow_change_unread, allow_activate_dingtalk, allow_move_mouse,
               allow_use_clipboard, updated_at
        FROM background_op_policies WHERE id=1
    """).fetchone()
    if not row:
        return {
            'background_mode': 'zero_interference',
            'background_mode_zh': BACKGROUND_MODES['zero_interference'],
            'idle_threshold_sec': 60,
            'history_backfill_scope': 'smart',
            'history_backfill_scope_zh': HISTORY_BACKFILL_SCOPES['smart'],
            'allow_change_unread': False,
            'allow_activate_dingtalk': False,
            'allow_move_mouse': False,
            'allow_use_clipboard': False,
            'updated_at': '',
        }
    bm = row[0] if row[0] in BACKGROUND_MODES else 'zero_interference'
    sc = row[2] if row[2] in HISTORY_BACKFILL_SCOPES else 'smart'
    return {
        'background_mode': bm,
        'background_mode_zh': BACKGROUND_MODES[bm],
        'idle_threshold_sec': int(row[1] or 60),
        'history_backfill_scope': sc,
        'history_backfill_scope_zh': HISTORY_BACKFILL_SCOPES[sc],
        'allow_change_unread': bool(row[3]),
        'allow_activate_dingtalk': bool(row[4]),
        'allow_move_mouse': bool(row[5]),
        'allow_use_clipboard': bool(row[6]),
        'updated_at': str(row[7] or ''),
    }


def update_background_policy(db, patch):
    install_background_ops_tables(db)
    cur = get_background_policy(db)
    bm = str(patch.get('background_mode', cur['background_mode']))
    if bm not in BACKGROUND_MODES:
        return {'ok': False, 'error': f'unsupported_background_mode:{bm}'}
    idle = int(patch.get('idle_threshold_sec', cur['idle_threshold_sec']))
    if idle not in ALLOWED_IDLE_THRESHOLDS:
        idle = min(ALLOWED_IDLE_THRESHOLDS, key=lambda x: abs(x - idle))
    scope = str(patch.get('history_backfill_scope', cur['history_backfill_scope']))
    if scope not in HISTORY_BACKFILL_SCOPES:
        return {'ok': False, 'error': f'unsupported_history_backfill_scope:{scope}'}
    acu = int(bool(patch.get('allow_change_unread', cur['allow_change_unread'])))
    aad = int(bool(patch.get('allow_activate_dingtalk', cur['allow_activate_dingtalk'])))
    amm = int(bool(patch.get('allow_move_mouse', cur['allow_move_mouse'])))
    auc = int(bool(patch.get('allow_use_clipboard', cur['allow_use_clipboard'])))
    now_s = _now_iso()
    with db:
        db.execute("""
            UPDATE background_op_policies
            SET background_mode=?, idle_threshold_sec=?, history_backfill_scope=?,
                allow_change_unread=?, allow_activate_dingtalk=?, allow_move_mouse=?,
                allow_use_clipboard=?, updated_at=?
            WHERE id=1
        """, (bm, idle, scope, acu, aad, amm, auc, now_s))
    return {'ok': True, 'policy': get_background_policy(db)}


def set_capability_status(db, capability_key, status, *, verified_by='probe', window_mode_7='unknown', detail_zh=''):
    install_background_ops_tables(db)
    if capability_key not in CAPABILITY_KEYS:
        raise ValueError(f'unknown capability_key: {capability_key}')
    if status not in CAPABILITY_STATUSES:
        status = 'untested'
    with db:
        db.execute("""
            INSERT OR REPLACE INTO background_capabilities(
                capability_key, status, verified_by, window_mode_7, detail_zh, tested_at
            ) VALUES(?, ?, ?, ?, ?, ?)
        """, (capability_key, status, str(verified_by or ''), str(window_mode_7 or 'unknown'), str(detail_zh or ''), _now_iso()))


def get_capabilities(db):
    install_background_ops_tables(db)
    rows = db.execute("""
        SELECT capability_key, status, verified_by, window_mode_7, detail_zh, tested_at
        FROM background_capabilities
    """).fetchall()
    by_k = {r[0]: r for r in rows}
    out = {}
    for k in CAPABILITY_KEYS:
        r = by_k.get(k)
        st = r[1] if r else 'untested'
        out[k] = {
            'key': k,
            'label_zh': CAPABILITY_LABELS[k],
            'status': st,
            'status_zh': CAPABILITY_STATUS_ZH.get(st, st),
            'verified_by': r[2] if r else '',
            'window_mode_7': r[3] if r else 'unknown',
            'detail_zh': r[4] if r else '',
            'tested_at': r[5] if r else '',
        }
    return out


# ── P0-10..P0-13: Zero-Interference Guard & Window Classifier ──

def evaluate_interference_guard(
    policy,
    *,
    operation,
    frontmost_bundle='',
    user_idle_sec=999.0,
    user_typing=False,
    ime_composing=False,
    window_mode_7='background_visible',
    may_change_unread=False,
    needs_activate=False,
    needs_mouse=False,
    needs_clipboard=False,
):
    """Evaluate whether a background operation is allowed under the active policy & user activity.
    Strictly protects user focus, mouse, keyboard, IME, clipboard, and unread state."""
    mode = str(policy.get('background_mode') or 'zero_interference')
    idle_req = int(policy.get('idle_threshold_sec') or 60)

    # Mode 4: listen_suggest_only strictly forbids active switching/scrolling/writing/sending
    if mode == 'listen_suggest_only' and operation in ('select', 'scroll', 'write', 'send'):
        return {'allowed': False, 'reason': 'blocked_by_listen_suggest_only_mode', 'degrade_to': 'notification_and_suggest'}

    # User actively typing or IME composing in DingTalk -> immediate pause for ANY mutating/nav op
    in_dingtalk = (str(frontmost_bundle or '') == 'com.alibaba.DingTalkMac')
    if operation in ('select', 'scroll', 'write', 'send'):
        if user_typing or ime_composing:
            return {'allowed': False, 'reason': 'paused_user_typing_or_ime', 'degrade_to': 'wait_user_idle'}
        if in_dingtalk and float(user_idle_sec) < 5.0:
            return {'allowed': False, 'reason': 'paused_user_active_in_dingtalk', 'degrade_to': 'wait_user_idle'}

    # Mode 2: user_idle requires real user idle >= threshold regardless of foreground app
    if mode == 'user_idle' and operation in ('select', 'scroll', 'write', 'send'):
        if float(user_idle_sec) < float(idle_req):
            return {'allowed': False, 'reason': 'waiting_user_idle_threshold', 'degrade_to': 'wait_user_idle'}

    # 7-state window accessibility check (distinguish covered vs minimized vs hidden vs other_space!)
    if window_mode_7 in ('app_not_running', 'window_minimized', 'app_hidden', 'other_space'):
        if operation == 'read':
            return {
                'allowed': False,
                'reason': f'window_unreadable_in_{window_mode_7}',
                'degrade_to': 'notification_banner_channel',
            }
        return {
            'allowed': False,
            'reason': f'window_inaccessible_in_{window_mode_7}',
            'degrade_to': 'notification_banner_channel',
        }

    # Strict 4 default-OFF interference switches
    if needs_activate and not bool(policy.get('allow_activate_dingtalk')):
        return {'allowed': False, 'reason': 'forbidden_activate_dingtalk', 'degrade_to': 'pure_ax_or_wait_natural_open'}
    if needs_mouse and not bool(policy.get('allow_move_mouse')):
        return {'allowed': False, 'reason': 'forbidden_move_mouse', 'degrade_to': 'pure_ax_or_wait_natural_open'}
    if needs_clipboard and not bool(policy.get('allow_use_clipboard')):
        return {'allowed': False, 'reason': 'forbidden_use_clipboard', 'degrade_to': 'pure_ax_only'}
    if may_change_unread and not bool(policy.get('allow_change_unread')):
        return {'allowed': False, 'reason': 'forbidden_change_unread_state', 'degrade_to': 'preview_and_wait_natural_open'}

    # Zero-interference mode NEVER allows activate/mouse/clipboard even if misconfigured unless mode != zero_interference
    if mode == 'zero_interference' and (needs_activate or needs_mouse or needs_clipboard):
        return {'allowed': False, 'reason': 'zero_interference_mode_forbids_focus_mouse_clipboard', 'degrade_to': 'pure_ax_or_wait_natural_open'}
    if operation in ('select','scroll') and mode != 'user_idle':
        return {'allowed': False, 'reason': 'background_navigation_not_enabled', 'degrade_to': 'preview_and_wait_natural_open'}

    return {'allowed': True, 'reason': 'ok', 'degrade_to': ''}


def _idle_navigation_enabled(db, *, selecting=False):
    import auto_sync
    policy=get_background_policy(db)
    return (policy['background_mode']=='user_idle' and (not selecting or policy['allow_change_unread'])
            and not auto_sync.get_sync_config(db).get('paused'))


def _navigation_bridge(db, bridge, args):
    # A read or a capture between calls may outlast permission, even for restore.
    if not _idle_navigation_enabled(db,selecting='--select-session-ax' in args):
        return {'ok':False,'reason':'background_navigation_not_enabled'}
    return bridge(args)


def run_bg_ops_bridge(args, timeout=8.0):
    if not BG_OPS_BRIDGE_BIN.is_file():
        return {'ok': False, 'reason': 'bg_ops_bridge_missing', 'zero_interference_confirmed': True}
    try:
        r = subprocess.run([str(BG_OPS_BRIDGE_BIN), *args], capture_output=True, text=True, timeout=timeout)
        out = (r.stdout or '').strip()
        if out:
            return json.loads(out)
        return {'ok': False, 'reason': f'bridge_exit_{r.returncode}', 'zero_interference_confirmed': True}
    except subprocess.TimeoutExpired:
        return {'ok': False, 'reason': 'bridge_timeout', 'zero_interference_confirmed': True}
    except Exception as exc:
        return {'ok': False, 'reason': f'bridge_error:{type(exc).__name__}', 'zero_interference_confirmed': True}


def probe_and_record_capabilities(db, *, bridge_fn=None, health=None):
    """100% READ-ONLY live capability probe (ZERO clicks, ZERO focus steals, ZERO writes)."""
    install_background_ops_tables(db)
    fn = bridge_fn or run_bg_ops_bridge
    raw = fn(['--probe-capabilities'])
    if not isinstance(raw, dict):
        raw = {'ok': False, 'reason': 'invalid_probe_output'}

    mode7 = str(raw.get('window_mode_7') or 'unknown')
    if raw.get('reason') == 'accessibility_not_trusted':
        # Item #6 (Build 4052): Accessibility TCC belongs to independent listener host (信笺监听服务.app),
        # NOT to the workbench UI app or shell caller. If the live listener is healthy & actively reading AX,
        # NEVER overwrite verified capabilities with a false `permission_missing` alarm!
        h = health
        if h is None and bridge_fn is None:
            try:
                import listener_service as _svc
                h = _svc.read_health()
            except Exception:
                h = {}
        h = h if isinstance(h, dict) else {}
        now_t = time.time()
        listener_ax_ok = bool(
            h
            and 0 <= now_t - float(h.get('heartbeat') or 0) < 25.0
            and str(h.get('state') or '') not in ('permission_missing', 'storage_unavailable', 'write_failed')
            and str(h.get('error') or '') != 'accessibility_not_trusted'
            and (h.get('last_ok_read') or h.get('window_mode_7') or h.get('window_state'))
        )
        if listener_ax_ok:
            return {
                'ok': True,
                'caller_not_listener_host': True,
                'listener_ax_verified': True,
                'probe': dict(raw, reason='caller_not_listener_host', listener_ax_verified=True),
                'capabilities': get_capabilities(db),
                'message': '辅助功能由「信笺监听服务」独立持有且当前正常运行（工作台自身无需重复授权，已保留后台实测能力）',
            }
        for k in CAPABILITY_KEYS:
            set_capability_status(db, k, 'permission_missing', verified_by='live_probe', window_mode_7=mode7, detail_zh='缺少系统辅助功能权限')
        return {'ok': False, 'probe': raw, 'capabilities': get_capabilities(db)}

    if not raw.get('ok'):
        reason = str(raw.get('reason') or 'window_not_found')
        for k in CAPABILITY_KEYS:
            set_capability_status(db, k, 'temporarily_unavailable', verified_by='live_probe', window_mode_7=mode7, detail_zh=f'当前窗口态 ({mode7}/{reason}) 暂不可用，恢复窗口后自动刷新')
        return {'ok': False, 'probe': raw, 'capabilities': get_capabilities(db)}

    # P1-04 (Build 4033): When window is in other_space/minimized/hidden, mark `temporarily_unavailable`
    # instead of falsely claiming permanently unsupported; distinguish `controls_detected` vs `verified`!
    if mode7 in ('other_space', 'window_minimized', 'app_hidden', 'app_not_running'):
        for k in CAPABILITY_KEYS:
            set_capability_status(
                db, k, 'temporarily_unavailable', verified_by='live_probe', window_mode_7=mode7,
                detail_zh=f'当前钉钉位于 {mode7} 暂不可读/不可操作（已保留待办并由通知通道兜底，恢复可见后自动刷新能力）',
            )
        return {'ok': True, 'probe': raw, 'capabilities': get_capabilities(db)}

    # 1. Background Read
    if raw.get('web_area_readable') and raw.get('has_chat_title', True):
        if mode7 in ('background_occluded', 'background_visible'):
            set_capability_status(db, 'supports_background_read', 'verified', verified_by='live_probe', window_mode_7=mode7, detail_zh=f'已在 {mode7} 状态下实机读取 AXWebArea 成功（零焦点抢占）')
        else:
            set_capability_status(db, 'supports_background_read', 'controls_detected', verified_by='live_probe', window_mode_7=mode7, detail_zh=f'当前在 {mode7} 下检测到可读 AXWebArea，待在遮挡/后台态实测')
    else:
        set_capability_status(db, 'supports_background_read', 'temporarily_unavailable', verified_by='live_probe', window_mode_7=mode7, detail_zh=f'当前状态 {mode7} 未确认聊天区域或标题')

    # 2. Background Select (AX-only): controls_detected != executed verified!
    select_controls = bool(raw.get('sidebar_row_axselected_settable') or raw.get('sidebar_selected_rows_settable') or raw.get('flat_session_rows_settable'))
    # Flat AXTable must be proven to represent the currently open chat before claiming controls.
    if raw.get('session_list_axrows') and raw.get('session_list_selected_matches_chat') is False:
        select_controls = False
    if select_controls:
        last=db.execute('''SELECT CASE WHEN reason IN ('saved_on_natural_open','saved_natural_open_banner','saved_independent_chat_window')
            THEN json_extract(payload_json,'$.prior_navigation') ELSE reason END
            FROM background_task_queue WHERE window_number=? AND task_type='select_session'
            AND state IN ('DONE','DEGRADED_UNSUPPORTED') ORDER BY updated_at DESC,rowid DESC LIMIT 1''',
            (raw.get('window_number'),)).fetchone()
        if last and last[0]=='switch_did_not_change_chat_room':
            set_capability_status(db,'supports_background_select','degraded',verified_by='runtime_attempt',window_mode_7=mode7,
                detail_zh='最近一次只选中了列表，聊天正文没有切换。打开该会话后将自动核对并补收。')
        else:
            shape = '扁平AXTable' if raw.get('flat_session_rows_settable') else '侧边栏'
            set_capability_status(db, 'supports_background_select', 'controls_detected', verified_by='live_probe', window_mode_7=mode7,
                detail_zh=f'已检测到{shape}无焦点 AX 选中控件（{raw.get("session_list_axrows") or "?"} 行），仍须核对实际聊天内容')
    else:
        set_capability_status(db, 'supports_background_select', 'unsupported', verified_by='live_probe', window_mode_7=mode7, detail_zh='当前钉钉侧边栏未暴露无焦点 AX 切换属性（已诚实降级，绝不强抢焦点或移动鼠标）')

    # 3. Background Scroll (AX-only)
    if raw.get('chat_scrollbar_found') and raw.get('chat_scrollbar_value_settable'):
        set_capability_status(db, 'supports_background_scroll', 'controls_detected', verified_by='live_probe', window_mode_7=mode7, detail_zh='已检测到可写聊天区 AXVerticalScrollBar（尚未执行真实翻页验证）')
    else:
        set_capability_status(db, 'supports_background_scroll', 'unsupported', verified_by='live_probe', window_mode_7=mode7, detail_zh='当前钉钉聊天区未暴露可写的 AXVerticalScrollBar（已诚实降级，绝不移动鼠标滚轮）')

    # 4. Background Write (AX-only, read-only inspection -> awaiting_user_authorization!)
    if raw.get('composer_unique') and raw.get('composer_value_settable'):
        set_capability_status(db, 'supports_background_write', 'awaiting_user_authorization', verified_by='live_probe', window_mode_7=mode7, detail_zh=f'在 {mode7} 下检测到唯一可写 AXTextArea（未写入正文，等待人工明确授权）')
    else:
        set_capability_status(db, 'supports_background_write', 'unsupported', verified_by='live_probe', window_mode_7=mode7, detail_zh=f'在 {mode7} 下未定位唯一可写 AXTextArea')

    # 5. Background Send (AX-only, read-only inspection -> awaiting_user_authorization!)
    if raw.get('send_button_unique') and raw.get('send_button_axpress'):
        set_capability_status(db, 'supports_background_send', 'awaiting_user_authorization', verified_by='live_probe', window_mode_7=mode7, detail_zh=f'在 {mode7} 下检测到唯一支持 AXPress 的发送按钮（未触发发送，等待人工授权）')
    else:
        set_capability_status(db, 'supports_background_send', 'unsupported', verified_by='live_probe', window_mode_7=mode7, detail_zh=f'在 {mode7} 下未检测到唯一支持 AXPress 的发送按钮')

    return {'ok': True, 'probe': raw, 'capabilities': get_capabilities(db)}


def select_session_zero_interference(
    db,
    *,
    room_id,
    room_title,
    window_number=None,
    bridge_fn=None,
    read_body_fn=None,
    origin_room_title='',
    restore_origin=True,
    env_state=None,
    may_change_unread=False,
):
    """P0-05 (Build 4033): Attempt pure-AX zero-interference session selection, verify target,
    optionally read body, and restore origin session when requested.
    NEVER falls back to activating DingTalk, warping mouse, or clicking coordinates!
    Selection can always change unread state, regardless of the caller's hint."""
    install_background_ops_tables(db)
    policy = get_background_policy(db)
    es = env_state or {}
    guard = evaluate_interference_guard(
        policy,
        operation='select',
        frontmost_bundle=es.get('frontmost_bundle', ''),
        user_idle_sec=float(es.get('user_idle_sec', 999.0)),
        user_typing=bool(es.get('user_typing', False)),
        ime_composing=bool(es.get('ime_composing', False)),
        window_mode_7=str(es.get('window_mode_7') or 'background_visible'),
        may_change_unread=True,
        needs_activate=False,
        needs_mouse=False,
        needs_clipboard=False,
    )
    if not guard['allowed']:
        return {
            'ok': False,
            'degraded': True,
            'reason': guard['reason'],
            'degrade_to': guard['degrade_to'],
            'origin_restored': False,
            'focus_stole': False,
            'mouse_moved': False,
            'clipboard_touched': False,
            'zero_interference_confirmed': True,
        }

    def fn(args):
        return _navigation_bridge(db,bridge_fn or run_bg_ops_bridge,args)
    b64 = base64.b64encode(str(room_title or '').encode('utf-8')).decode('ascii')
    args = ['--select-session-ax', '--title-b64', b64]
    if es.get('expected_origin') and es.get('dingtalk_pid'):
        args += ['--from-title-b64',base64.b64encode(es['expected_origin'].encode()).decode(),
                 '--expected-pid',str(int(es['dingtalk_pid']))]
    if window_number is not None and int(window_number) > 0:
        args += ['--window-number', str(int(window_number))]
    res = fn(args)
    if not isinstance(res, dict):
        res = {'ok': False, 'reason': 'invalid_bridge_response'}

    mode7 = str(res.get('window_mode_7') or es.get('window_mode_7') or 'unknown')
    if res.get('focus_stole') or res.get('mouse_moved') or res.get('clipboard_touched'):
        set_capability_status(db, 'supports_background_select', 'unsupported', verified_by='runtime_guard', window_mode_7=mode7, detail_zh='检测到焦点/鼠标干扰，已禁止后台切换并诚实降级')
        return {
            'ok': False,
            'degraded': True,
            'reason': 'interference_detected_aborted',
            'degrade_to': 'wait_natural_open',
            'origin_restored': False,
            'focus_stole': bool(res.get('focus_stole')),
            'mouse_moved': bool(res.get('mouse_moved')),
            'clipboard_touched': bool(res.get('clipboard_touched')),
            'zero_interference_confirmed': False,
        }

    if not res.get('ok'):
        reason = str(res.get('reason') or 'platform_unsupported_background_select')
        if 'unsupported' in reason or reason == 'switch_did_not_change_chat_room':
            set_capability_status(db, 'supports_background_select', 'unsupported', verified_by='runtime_attempt', window_mode_7=mode7, detail_zh=f'平台不支持无焦点 AX 切换 ({reason})，已安全降级')
        return {
            'ok': False,
            'degraded': True,
            'reason': reason,
            'degrade_to': 'notification_and_wait_natural_open',
            'origin_restored': bool(res.get('highlight_restored')),
            'method': res.get('method','ax'),
            'focus_stole': False,
            'mouse_moved': False,
            'clipboard_touched': False,
            'zero_interference_confirmed': True,
        }

    # Optional target body capture while on target room
    read_result = None
    if read_body_fn is not None:
        read_result = read_body_fn(room_id=room_id, room_title=room_title)
        if isinstance(read_result, dict) and read_result.get('ok') is False:
            # Still attempt origin restore before reporting failure!
            origin_restored = False
            if restore_origin and origin_room_title and origin_room_title != room_title:
                ob64 = base64.b64encode(str(origin_room_title).encode('utf-8')).decode('ascii')
                r_args = ['--select-session-ax', '--title-b64', ob64]
                if window_number is not None and int(window_number) > 0:
                    r_args += ['--window-number', str(int(window_number))]
                r_org = fn(r_args)
                origin_restored = bool(isinstance(r_org, dict) and r_org.get('ok'))
            return {
                'ok': False, 'degraded': True, 'reason': str(read_result.get('reason') or 'read_body_failed'),
                'room_id': room_id, 'read_result': read_result, 'origin_restored': origin_restored,
                'focus_stole': False, 'mouse_moved': False, 'clipboard_touched': False, 'zero_interference_confirmed': True,
            }

    # Optional origin session restoration (verified!)
    origin_restored = True
    if restore_origin and origin_room_title and origin_room_title != room_title:
        ob64 = base64.b64encode(str(origin_room_title).encode('utf-8')).decode('ascii')
        r_args = ['--select-session-ax', '--title-b64', ob64]
        if window_number is not None and int(window_number) > 0:
            r_args += ['--window-number', str(int(window_number))]
        r_org = fn(r_args)
        origin_restored = bool(
            isinstance(r_org, dict) and r_org.get('ok')
            and (not r_org.get('focus_stole')) and (not r_org.get('mouse_moved'))
        )
        if not origin_restored:
            return {
                'ok': False,
                'degraded': True,
                'reason': 'origin_session_restore_failed',
                'room_id': room_id,
                'read_result': read_result,
                'origin_restored': False,
                'focus_stole': bool(isinstance(r_org, dict) and r_org.get('focus_stole')),
                'mouse_moved': bool(isinstance(r_org, dict) and r_org.get('mouse_moved')),
                'clipboard_touched': False,
                'zero_interference_confirmed': not (isinstance(r_org, dict) and (r_org.get('focus_stole') or r_org.get('mouse_moved'))),
            }

    set_capability_status(db, 'supports_background_select', 'verified', verified_by='runtime_attempt', window_mode_7=mode7, detail_zh=f'在 {mode7} 下通过纯 AX ({res.get("method")}) 完成零干扰会话切换并核实目标会话')
    return {
        'ok': True,
        'degraded': False,
        'reason': 'ok',
        'method': res.get('method', 'ax'),
        'room_id': room_id,
        'window_number': res.get('window_number', window_number),
        'read_result': read_result,
        'origin_restored': origin_restored,
        'focus_stole': False,
        'mouse_moved': False,
        'clipboard_touched': False,
        'zero_interference_confirmed': True,
    }


def scroll_history_zero_interference(
    db,
    *,
    room_id,
    delta=-120,
    restore_after=True,
    window_number=None,
    bridge_fn=None,
    capture_history_fn=None,
    env_state=None,
):
    """P0-06 (Build 4033): Pure-AX zero-interference history scroll + actual position-change check +
    ordered history capture & dedup + verified restore!
    NEVER reports ok=True if scroll position did not change OR if restore failed!"""
    install_background_ops_tables(db)
    policy = get_background_policy(db)
    es = env_state or {}
    guard = evaluate_interference_guard(
        policy,
        operation='scroll',
        frontmost_bundle=es.get('frontmost_bundle', ''),
        user_idle_sec=float(es.get('user_idle_sec', 999.0)),
        user_typing=bool(es.get('user_typing', False)),
        ime_composing=bool(es.get('ime_composing', False)),
        window_mode_7=str(es.get('window_mode_7') or 'background_visible'),
    )
    if not guard['allowed']:
        return {
            'ok': False,
            'degraded': True,
            'reason': guard['reason'],
            'degrade_to': guard['degrade_to'],
            'position_changed': False,
            'restored': False,
            'zero_interference_confirmed': True,
        }

    def fn(args):
        return _navigation_bridge(db,bridge_fn or run_bg_ops_bridge,args)
    args = ['--scroll-history-ax', '--delta', str(int(delta))]
    if window_number is not None and int(window_number) > 0:
        args += ['--window-number', str(int(window_number))]
    res = fn(args)
    if not isinstance(res, dict):
        res = {'ok': False, 'reason': 'invalid_bridge_response'}

    mode7 = str(res.get('window_mode_7') or es.get('window_mode_7') or 'unknown')
    if not res.get('ok'):
        reason = str(res.get('reason') or 'platform_unsupported_background_scroll')
        if 'unsupported' in reason:
            set_capability_status(db, 'supports_background_scroll', 'unsupported', verified_by='runtime_attempt', window_mode_7=mode7, detail_zh=f'平台不支持无焦点 AX 滚动 ({reason})，已诚实降级')
        return {
            'ok': False,
            'degraded': True,
            'reason': reason,
            'position_changed': False,
            'restored': False,
            'focus_stole': bool(res.get('focus_stole', False)),
            'mouse_moved': bool(res.get('mouse_moved', False)),
            'clipboard_touched': False,
            'zero_interference_confirmed': not (res.get('focus_stole') or res.get('mouse_moved')),
        }

    # P0-06 Guard 1: Verify scroll position ACTUALLY changed!
    orig_val = res.get('original_scroll_value')
    new_val = res.get('new_scroll_value')
    pos_changed = False
    if orig_val is not None and new_val is not None:
        try:
            pos_changed = abs(float(new_val) - float(orig_val)) > 1e-6
        except (ValueError, TypeError):
            pos_changed = False
    if res.get('position_changed') is False or not pos_changed:
        return {
            'ok': False,
            'degraded': True,
            'reason': 'scroll_position_unchanged',
            'room_id': room_id,
            'original_scroll_value': orig_val,
            'new_scroll_value': new_val,
            'position_changed': False,
            'restored': False,
            'focus_stole': False,
            'mouse_moved': False,
            'clipboard_touched': False,
            'zero_interference_confirmed': True,
        }

    # P0-06 Guard 2: Capture & ingest scrolled history BEFORE restoring scroll position!
    capture_info = None
    capture_failed = False
    if capture_history_fn is not None:
        capture_info = capture_history_fn(room_id=room_id, scroll_value=new_val)
        if isinstance(capture_info, dict) and capture_info.get('ok') is False:
            capture_failed = True

    # P0-06 Guard 3: Restore original position AND verify restoration actually succeeded!
    restored = True
    if restore_after and orig_val is not None:
        r_args = ['--scroll-history-ax', '--restore-value', str(orig_val)]
        if window_number is not None and int(window_number) > 0:
            r_args += ['--window-number', str(int(window_number))]
        r_res = fn(r_args)
        r_ok = bool(isinstance(r_res, dict) and r_res.get('ok') and not r_res.get('focus_stole') and not r_res.get('mouse_moved'))
        r_new = r_res.get('new_scroll_value') if isinstance(r_res, dict) else None
        if r_ok and r_new is not None:
            try:
                r_ok = abs(float(r_new) - float(orig_val)) <= 0.05
            except (ValueError, TypeError):
                r_ok = False
        restored = r_ok
        if not restored:
            return {
                'ok': False,
                'degraded': True,
                'reason': 'scroll_restore_failed',
                'room_id': room_id,
                'original_scroll_value': orig_val,
                'new_scroll_value': new_val,
                'position_changed': True,
                'capture': capture_info,
                'restored': False,
                'focus_stole': bool(isinstance(r_res, dict) and r_res.get('focus_stole')),
                'mouse_moved': bool(isinstance(r_res, dict) and r_res.get('mouse_moved')),
                'clipboard_touched': False,
                'zero_interference_confirmed': not (isinstance(r_res, dict) and (r_res.get('focus_stole') or r_res.get('mouse_moved'))),
            }

    if capture_failed:
        return {
            'ok': False,
            'degraded': True,
            'reason': str((capture_info or {}).get('reason') or 'history_capture_failed'),
            'room_id': room_id,
            'original_scroll_value': orig_val,
            'new_scroll_value': new_val,
            'position_changed': True,
            'capture': capture_info,
            'restored': restored,
            'focus_stole': False,
            'mouse_moved': False,
            'clipboard_touched': False,
            'zero_interference_confirmed': True,
        }

    set_capability_status(db, 'supports_background_scroll', 'verified', verified_by='runtime_attempt', window_mode_7=mode7, detail_zh=f'在 {mode7} 下通过纯 AXScrollBar 零干扰翻页、补录并恢复位置成功')
    return {
        'ok': True,
        'degraded': False,
        'reason': 'ok',
        'room_id': room_id,
        'original_scroll_value': orig_val,
        'new_scroll_value': new_val,
        'position_changed': True,
        'capture': capture_info,
        'restored': restored,
        'focus_stole': False,
        'mouse_moved': False,
        'clipboard_touched': False,
        'zero_interference_confirmed': True,
    }


# ── P1-03: Multi-Session Per-Window Serial Queue ──

def _bgo_acct(db, explicit=None):
    import account_guard as _ag
    return _ag.resolve_db_account_id(db, explicit, allow_legacy_default=False)


def enqueue_background_task(
    db,
    *,
    room_id=None,
    room_title='',
    task_type='read_current',
    priority=50,
    platform='dingtalk',
    account_id=None,
    window_number=0,
    payload=None,
):
    """Enqueue a background session task. Deduplicates active QUEUED/RUNNING task of same (window, room, type)."""
    account_id = _bgo_acct(db, account_id)
    install_background_ops_tables(db)
    wn = int(window_number or 0)
    source_key = (payload or {}).get('source_key')
    if source_key:
        prior = db.execute("""SELECT task_id,state,window_number FROM background_task_queue
            WHERE platform=? AND account_id=? AND task_type=? AND room_id=?
            AND json_extract(payload_json,'$.source_key')=? ORDER BY rowid DESC LIMIT 1""",
            (platform,account_id,task_type,room_id,source_key)).fetchone()
        if prior:
            if wn and wn != prior[2] and prior[1] in ('QUEUED','PAUSED_UNREADABLE'):
                with db:
                    db.execute("UPDATE background_task_queue SET window_number=? WHERE task_id=? AND state=?", (wn,prior[0],prior[1]))
            return {'ok':True,'deduplicated':True,'task_id':prior[0],'state':prior[1]}
    existing = db.execute("""
        SELECT task_id, state FROM background_task_queue
        WHERE platform=? AND account_id=? AND window_number=?
          AND coalesce(room_id,-1)=coalesce(?,-1) AND task_type=?
          AND state IN ('QUEUED','RUNNING','PAUSED_UNREADABLE','PAUSED_USER_ACTIVE')
        ORDER BY created_at DESC LIMIT 1
    """, (platform, account_id, wn, room_id, task_type)).fetchone()
    if existing:
        return {'ok': True, 'deduplicated': True, 'task_id': existing[0], 'state': existing[1]}

    tid = f"BGQ-{uuid.uuid4().hex[:10]}"
    now_s = _now_iso()
    with db:
        db.execute("""
            INSERT INTO background_task_queue(
                task_id, platform, account_id, window_number, room_id, room_title,
                task_type, priority, state, reason, lease_owner, payload_json, created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'QUEUED', '', '', ?, ?, ?)
        """, (
            tid, platform, account_id, wn, room_id, str(room_title or ''),
            task_type, int(priority), json.dumps(payload or {}, ensure_ascii=False), now_s, now_s,
        ))
    return {'ok': True, 'deduplicated': False, 'task_id': tid, 'state': 'QUEUED'}


def claim_next_serial_task(db, *, task_type=None, lease_owner='worker', platform='dingtalk', account_id=None, window_number=0):
    """P1-03: Atomically claim at most ONE task per (platform, account_id, window_number) so
    multi-session operations on the same window execute strictly serially without conflicting."""
    account_id = _bgo_acct(db, account_id)
    install_background_ops_tables(db)
    wn = int(window_number or 0)
    now_s = _now_iso()
    db.execute('BEGIN IMMEDIATE')
    try:
        running = db.execute("""
            SELECT task_id, room_id, task_type, lease_owner FROM background_task_queue
            WHERE platform=? AND account_id=? AND window_number=? AND state='RUNNING'
            LIMIT 1
        """, (platform, account_id, wn)).fetchone()
        if running:
            db.execute('COMMIT')
            return {'ok': False, 'busy': True, 'running_task_id': running[0], 'reason': 'window_serial_lease_held'}

        nxt = db.execute("""
            SELECT task_id, room_id, room_title, task_type, priority, payload_json
            FROM background_task_queue
            WHERE platform=? AND account_id=? AND window_number=? AND state='QUEUED'
            AND (? IS NULL OR task_type=?)
            ORDER BY priority ASC, updated_at ASC, created_at ASC
            LIMIT 1
        """, (platform, account_id, wn, task_type, task_type)).fetchone()
        if not nxt:
            db.execute('COMMIT')
            return {'ok': False, 'busy': False, 'reason': 'queue_empty'}

        db.execute("""
            UPDATE background_task_queue
            SET state='RUNNING', lease_owner=?, updated_at=?
            WHERE task_id=?
        """, (str(lease_owner), now_s, nxt[0]))
        db.execute('COMMIT')
        return {
            'ok': True,
            'busy': False,
            'task': {
                'task_id': nxt[0],
                'room_id': nxt[1],
                'room_title': nxt[2],
                'task_type': nxt[3],
                'priority': int(nxt[4]),
                'window_number': wn,
                'payload': json.loads(nxt[5] or '{}'),
            },
        }
    except Exception:
        try:
            db.execute('ROLLBACK')
        except Exception:
            pass
        raise


def finish_serial_task(db, task_id, *, state='DONE', reason=''):
    install_background_ops_tables(db)
    if state not in QUEUE_STATES:
        state = 'FAILED'
    with db:
        db.execute("""
            UPDATE background_task_queue
            SET state=?, reason=?, lease_owner='', updated_at=?
            WHERE task_id=?
        """, (state, str(reason or ''), _now_iso(), str(task_id)))
    return {'ok': True, 'task_id': task_id, 'state': state}


def recover_background_queue_on_restart(db):
    """P0-04 (Build 4033): Recover any leftover RUNNING tasks after service restart back to QUEUED
    so they remain traceable and resumable without deadlocking the per-window serial lease."""
    install_background_ops_tables(db)
    with db:
        # A crash after AX selection may already have cleared the unread indicator.
        # Preserve the reminder and never replay a navigation of uncertain outcome.
        db.execute("""INSERT INTO assistant_read_records(platform,account_id,room_id,room_title,created_at,gpt_status)
            SELECT platform,account_id,room_id,room_title,?,'switch_uncertain' FROM background_task_queue q
            WHERE state='RUNNING' AND reason='navigation_armed' AND NOT EXISTS
            (SELECT 1 FROM assistant_read_records r WHERE json_extract(r.pipeline_steps_json,'$[1].task_id')=q.task_id)""",(_now_iso(),))
        db.execute("""UPDATE background_task_queue SET state='FAILED',lease_owner='',reason='interrupted_navigation'
            WHERE state='RUNNING' AND reason='navigation_armed'""")
        db.execute("UPDATE assistant_read_records SET gpt_status='restore_failed' WHERE gpt_status='awaiting_restore'")
        c = db.execute("""
            UPDATE background_task_queue
            SET state='QUEUED', lease_owner='', reason='recovered_after_restart', updated_at=?
            WHERE state='RUNNING'
        """, (_now_iso(),))
    return {'ok': True, 'recovered_running': int(c.rowcount or 0)}


def record_assistant_background_read(
    db, *, room_id, room_title='', unread_before=0, new_events_fetched=0,
    first_new_event_id=None, last_new_event_id=None, switch_method='ax_selected',
    focus_stole=False, mouse_moved=False, decision_id=None, draft_id='',
    gpt_status='pending_analysis', pipeline_steps=None,
    platform='dingtalk', account_id=None,
):
    """Build 4034 Unread Red-Dot Compensation + 11-Step Pipeline Audit Ledger:
    persists every room background-viewed by the assistant along with GPT handoff status."""
    account_id = _bgo_acct(db, account_id)
    install_background_ops_tables(db)
    with db:
        cur = db.execute("""
            INSERT INTO assistant_read_records(
                platform, account_id, room_id, room_title, unread_before, new_events_fetched,
                first_new_event_id, last_new_event_id, switch_method, focus_stole, mouse_moved,
                user_acknowledged, created_at, decision_id, draft_id, gpt_status, pipeline_steps_json
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
        """, (
            platform, account_id, int(room_id or 0), str(room_title or ''), int(unread_before or 0),
            int(new_events_fetched or 0), first_new_event_id, last_new_event_id,
            str(switch_method or 'ax_selected'), 1 if focus_stole else 0, 1 if mouse_moved else 0,
            _now_iso(), decision_id, str(draft_id or ''), str(gpt_status or 'pending_analysis'),
            json.dumps(pipeline_steps or [], ensure_ascii=False),
        ))
        rec_id = int(cur.lastrowid)
    return {'ok': True, 'record_id': rec_id}


def update_assistant_read_gpt_status(db, record_id, *, decision_id=None, draft_id='', gpt_status='', pipeline_steps=None):
    """Step 11 (Build 4034): Attach GPT decision / draft handoff outcome onto the assistant_read_records entry."""
    install_background_ops_tables(db)
    with db:
        if pipeline_steps is not None:
            db.execute("""
                UPDATE assistant_read_records
                SET decision_id=coalesce(?, decision_id),
                    draft_id=CASE WHEN ?!='' THEN ? ELSE draft_id END,
                    gpt_status=CASE WHEN ?!='' THEN ? ELSE gpt_status END,
                    pipeline_steps_json=?
                WHERE id=?
            """, (decision_id, str(draft_id or ''), str(draft_id or ''), str(gpt_status or ''), str(gpt_status or ''),
                  json.dumps(pipeline_steps, ensure_ascii=False), int(record_id)))
        else:
            db.execute("""
                UPDATE assistant_read_records
                SET decision_id=coalesce(?, decision_id),
                    draft_id=CASE WHEN ?!='' THEN ? ELSE draft_id END,
                    gpt_status=CASE WHEN ?!='' THEN ? ELSE gpt_status END
                WHERE id=?
            """, (decision_id, str(draft_id or ''), str(draft_id or ''), str(gpt_status or ''), str(gpt_status or ''), int(record_id)))
    return {'ok': True}


def list_unacknowledged_assistant_reads(db, limit=30):
    install_background_ops_tables(db)
    rows = db.execute("""
        SELECT id, room_id, room_title, coalesce(nullif(unread_before,0),
                   (SELECT json_extract(q.payload_json,'$.unread_before') FROM background_task_queue q
                    WHERE q.task_id=json_extract(r.pipeline_steps_json,'$[1].task_id')),0), new_events_fetched,
               first_new_event_id, last_new_event_id, switch_method, focus_stole, mouse_moved,
               created_at, decision_id, draft_id, gpt_status, pipeline_steps_json
        FROM assistant_read_records r
        WHERE user_acknowledged=0 AND NOT (gpt_status='switch_uncertain' AND EXISTS (
            SELECT 1 FROM assistant_read_records newer WHERE newer.id>r.id AND newer.room_id=r.room_id
            AND newer.account_id=r.account_id AND newer.platform=r.platform
            AND json_extract(newer.pipeline_steps_json,'$[1].task_id')=json_extract(r.pipeline_steps_json,'$[1].task_id')))
        ORDER BY id DESC LIMIT ?
    """, (int(limit),)).fetchall()
    return [
        {
            'id': int(r[0]), 'room_id': int(r[1]), 'room_title': str(r[2] or ''),
            'unread_before': int(r[3] or 0), 'new_events_fetched': int(r[4] or 0),
            'first_new_event_id': r[5], 'last_new_event_id': r[6],
            'switch_method': str(r[7] or ''), 'focus_stole': bool(r[8]),
            'mouse_moved': bool(r[9]), 'created_at': str(r[10] or ''),
            'decision_id': r[11], 'draft_id': str(r[12] or ''),
            'gpt_status': str(r[13] or ''),
            'pipeline_steps': json.loads(r[14] or '[]'),
        }
        for r in rows
    ]


def acknowledge_assistant_reads(db, *, room_id=None, record_id=None):
    install_background_ops_tables(db)
    now_s = _now_iso()
    with db:
        if record_id is not None:
            c = db.execute("UPDATE assistant_read_records SET user_acknowledged=1, acknowledged_at=? WHERE id=? AND user_acknowledged=0", (now_s, int(record_id)))
        elif room_id is not None:
            c = db.execute("UPDATE assistant_read_records SET user_acknowledged=1, acknowledged_at=? WHERE room_id=? AND user_acknowledged=0", (now_s, int(room_id)))
        else:
            c = db.execute("UPDATE assistant_read_records SET user_acknowledged=1, acknowledged_at=? WHERE user_acknowledged=0", (now_s,))
    return {'ok': True, 'acknowledged_count': int(c.rowcount or 0)}


def has_real_send_in_flight(db):
    """Mutual-exclusion guard: NEVER switch DingTalk chats while a real send is PREPARING/PREPARED/SUBMITTING!"""
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='real_send_receipts'").fetchone():
            return False
        r = db.execute(
            "SELECT 1 FROM real_send_receipts WHERE final_status IN ('PREPARING','PREPARED','SUBMITTING') LIMIT 1"
        ).fetchone()
        return bool(r)
    except sqlite3.Error:
        return True  # Fail-closed!


def classify_room_priority(db, *, room_id=None, room_kind='unknown', has_at_self=False, preview_text='', is_muted_group=False):
    """Layer 0 Smart Priority Triage (Build 4034):
      - P0 (10): VIP / boss / client / real-send-authorized contacts & DMs
      - P1 (20): Group chat with @me
      - P2 (30): Normal direct messages
      - P3 (60): Normal group chats (ack-only / muted -> defer_low_priority=True, skip switching!)"""
    import personal_rules as dm
    if dm.disabled(db,room_id):return dict(defer=True,priority=99,tier='disabled',reason='contact_disabled')
    p_clean = str(preview_text or '').strip()
    is_ack_only = (p_clean in ACK_ONLY_PREVIEWS)
    is_vip = False
    eff_kind = str(room_kind or 'unknown')
    if room_id is not None:
        try:
            crow = db.execute("SELECT kind FROM conversations WHERE id=?", (int(room_id),)).fetchone()
            if crow and crow[0]:
                eff_kind = str(crow[0])
            # Check VIP / boss / client relation in people/person_profiles
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='people'").fetchone():
                pcols = {r[1] for r in db.execute("PRAGMA table_info(people)").fetchall()}
                sel_parts = [f"coalesce(p.{c},'')" for c in ('job_title', 'department', 'relation_type', 'tags') if c in pcols]
                if sel_parts:
                    prow = db.execute(f"""
                        SELECT {' || " " || '.join(sel_parts)} FROM people p
                        JOIN identities i ON i.person=p.id
                        WHERE i.room=? AND i.sender_type='human'
                        LIMIT 5
                    """, (int(room_id),)).fetchall()
                    for (rl,) in prow:
                        rls = str(rl or '').lower()
                        if any(k in rls for k in ('领导', '老板', '客户', 'vip', '主管', '经理', '总监', '重要')):
                            is_vip = True
                            break
            if not is_vip and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='person_profiles'").fetchone():
                pprow = db.execute("""
                    SELECT coalesce(pp.importance,''), coalesce(pp.category,''), coalesce(pp.business_relation,'')
                    FROM person_profiles pp
                    JOIN identities i ON i.person=pp.person_id
                    WHERE i.room=? AND i.sender_type='human'
                    LIMIT 5
                """, (int(room_id),)).fetchall()
                for imp, cat, rel in pprow:
                    combo = f"{imp} {cat} {rel}".lower()
                    if any(k in combo for k in ('high', 'vip', '领导', '老板', '客户', '重要')):
                        is_vip = True
                        break
            if not is_vip and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='real_send_policies'").fetchone():
                pr = db.execute("SELECT policy_json FROM real_send_policies WHERE platform='dingtalk' AND account_id=?", (_bgo_acct(db),)).fetchone()
                if pr and pr[0]:
                    auth_r = json.loads(pr[0]).get('real_send_authorized_rooms', [])
                    if int(room_id) in set(int(x) for x in auth_r):
                        is_vip = True
        except Exception:
            pass

    if is_vip and eff_kind != 'group':
        return {'tier': 'P0_VIP_DM', 'priority': 10, 'defer': False, 'reason': 'vip_or_authorized_dm'}
    if has_at_self:
        return {'tier': 'P1_GROUP_AT_ME', 'priority': 20, 'defer': False, 'reason': 'group_at_self'}
    if eff_kind == 'direct':
        return {'tier': 'P2_NORMAL_DM', 'priority': 30, 'defer': False, 'reason': 'direct_message'}
    if is_muted_group or is_ack_only:
        return {'tier': 'P3_LOW_PRIORITY_DEFER', 'priority': 80, 'defer': True, 'reason': ('muted_group' if is_muted_group else 'ack_only_group_preview')}
    return {'tier': 'P3_NORMAL_GROUP', 'priority': 60, 'defer': False, 'reason': 'normal_group'}


def record_list_hint(db, rid, title, preview, unread, sid, rev, observed_at=None):
    """One piece of evidence per revision, irrespective of queue dedup or navigation."""
    import discover_sessions as discovery
    import notification_watcher as NW
    raw = str(preview or '').strip()
    sender = discovery._extract_preview_sender(raw)
    if not raw or not rid or sender == 'self' or raw.startswith('[草稿]'):
        return 0
    # A queue refresh may see a new revision caused only by the list clock.
    # Never collapse different unread counts, even for identical messages.
    if (observed_at is None and unread and rev>1
            and 'change_kinds' in {r[1] for r in db.execute('PRAGMA table_info(session_sync_tasks)')}):
        change=db.execute('''SELECT change_kinds FROM session_sync_tasks WHERE id=? AND room_id=?
            AND preview_version=? AND unread=? AND source='session_list' ''',(sid,rid,rev,unread)).fetchone()
        if change and change[0] in ('["time_changed"]','["time_format_refresh"]'):
            base,pos=NW._capture_room_baseline(db,rid)
            if (base and pos is not None and db.execute("SELECT 1 FROM sqlite_master WHERE name='multichannel_candidates'").fetchone()
                    and db.execute('''SELECT 1 FROM multichannel_candidates WHERE platform='dingtalk'
                        AND channel='session_list' AND room_id=? AND preview_text=? AND unread_hint=?
                        AND baseline_max_event_id=? AND baseline_max_position=? AND status='WAITING_FULL_BODY'
                        AND candidate_id LIKE ? AND candidate_id!=? LIMIT 1''',
                        (rid,raw,unread,base,pos,f'MCC-list-{rid}-session:{sid}:%',f'MCC-list-{rid}-session:{sid}:{rev}')).fetchone()):
                return 0
    # The discovery fingerprint is lossy. Keep this revision's actual preview,
    # even if another revision later reuses the same discovery_messages row.
    room = db.execute('SELECT kind FROM conversations WHERE id=?', (rid,)).fetchone()
    if not room or room[0] != 'group' or sender == 'other':
        sender = ''
    hint = NW.record_channel_candidate(db, channel='session_list', room_id=rid,
        room_candidate=title, sender_candidate=sender, preview_text=raw, now_ts=observed_at,
        unread_hint=int(unread or 0), source_key=f'session:{sid}:{rev}')
    return hint.get('inserted', 0)


def _open_batch_id(db, sid, rid):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='session_sync_batches'").fetchone():
        return None
    row = db.execute('''SELECT id FROM session_sync_batches WHERE task_id=? AND room_id=?
        AND superseded_by_batch_id IS NULL AND coalesce(history_isolated,0)=0
        AND integrity_status!='complete_verified' ORDER BY id DESC LIMIT 1''', (sid,rid)).fetchone()
    return row[0] if row else None


def enqueue_from_pending_sources(
    db, *, window_number=0, account_id=None, platform='dingtalk',
    popout_room_titles=None, current_room_title='', enqueue_select_for_notifications=False,
):
    """Step 1 -> Step 2 -> Step 3 (Build 4034):
    - Reads BOTH real production `session_sync_tasks` (`task_state/title/unread/preview_text/awaiting_new_event`)
      AND legacy/test `session_sync_tasks` (`status/room_title/unread_count/last_preview`);
    - STRICTLY filters out old `unread=0, awaiting_new_event=0` historical discovery rows so we NEVER
      randomly click old months-old chats! Only genuinely NEW incoming messages (`unread > 0` OR
      fresh changed preview OR fresh unmerged notification banners) enter the queue!
    - Scores 4-tier priority (P0 VIP > P1 @me > P2 DM > P3 Group), defers ack-only groups, and skips
      current open room & Layer 1 popped-out independent windows!"""
    account_id = _bgo_acct(db, account_id)
    install_background_ops_tables(db)
    enqueued = 0
    source_errors = 0
    deduped = 0
    deferred_low = 0
    covered_popout = 0
    popouts = {str(t or '').strip() for t in (popout_room_titles or []) if str(t or '').strip()}
    cur_rt = str(current_room_title or '').strip()
    wn = int(window_number or 0)
    # 1. Pending notification/multichannel candidates waiting for full body or reconciliation
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='multichannel_candidates'").fetchone():
            rows = db.execute("""
                SELECT DISTINCT m.room_id, coalesce(m.room_candidate, ''), coalesce(m.preview_text, ''),
                       coalesce(n.has_at_self, 0), m.candidate_id
                FROM multichannel_candidates m
                LEFT JOIN notification_events n ON ('MCC-' || n.notification_id) = m.candidate_id
                WHERE m.matched_event_id IS NULL AND m.platform=? AND m.channel='notification_banner'
                  AND (?=0 OR m.detected_at BETWEEN ? AND ?) AND m.room_id IS NOT NULL
                  AND m.status IN ('NOTIFICATION_DETECTED','SESSION_MATCHED','PREVIEW_ONLY','WAITING_FULL_BODY')
                ORDER BY m.detected_at DESC LIMIT 30
            """,(platform,int(enqueue_select_for_notifications),time.time()-300,time.time()+5)).fetchall()
            for rid, rtitle, ptxt, has_at, cid in rows:
                rt = str(rtitle or '').strip()
                if rt and rt in popouts:
                    covered_popout += 1
                    continue
                tri = classify_room_priority(db, room_id=rid, has_at_self=bool(has_at), preview_text=ptxt)
                if tri['defer']:
                    deferred_low += 1
                    continue
                # If notification arrived for a NON-current room and auto-view is active, also schedule select_session!
                ttype = 'select_session' if (enqueue_select_for_notifications and rt and rt != cur_rt and ptxt.strip()) else 'reconcile_notification'
                r = enqueue_background_task(
                    db, room_id=rid, room_title=rt,
                    task_type=ttype,
                    priority=tri['priority'], platform=platform, account_id=account_id, window_number=wn,
                    payload={'source': 'notification_banner', 'source_key':cid, 'tier': tri['tier'], 'triage_reason': tri['reason'], 'unread_before': 1, 'may_change_unread': True},
                )
                if r.get('deduplicated'):
                    deduped += 1
                elif r.get('ok'):
                    enqueued += 1
    except sqlite3.Error:
        source_errors += 1
    # 2. Pending session_sync_tasks from session_list preview discovery (supports BOTH prod & test schemas!)
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_sync_tasks'").fetchone():
            cols = {r[1] for r in db.execute("PRAGMA table_info(session_sync_tasks)").fetchall()}
            st_col = 'task_state' if 'task_state' in cols else ('status' if 'status' in cols else None)
            t_col = 'title' if 'title' in cols else ('room_title' if 'room_title' in cols else None)
            u_col = 'unread' if 'unread' in cols else ('unread_count' if 'unread_count' in cols else None)
            p_col = 'preview_text' if 'preview_text' in cols else ('last_preview' if 'last_preview' in cols else None)
            await_col = 'awaiting_new_event' if 'awaiting_new_event' in cols else None
            if st_col and t_col:
                u_expr = f"coalesce({u_col}, 0)" if u_col else "0"
                p_expr = f"coalesce({p_col}, '')" if p_col else "''"
                a_expr = f"coalesce({await_col}, 0)" if await_col else "0"
                # Only select genuinely incoming/unread/recheck tasks — NEVER historical unread=0 old sessions!
                version = 'preview_version' if 'preview_version' in cols else '1'
                fresh_cond = f'{u_expr} > 0'
                if 'last_changed_at' in cols:
                    preview_change = "change_kinds LIKE '%preview_changed%' AND coalesce(preview_sender,'')!='self'" if {'change_kinds','preview_sender'} <= cols else '0'
                    fresh_cond = f"({u_expr}>0 OR ({a_expr}=1 AND {version}>1 AND {preview_change})) AND last_changed_at BETWEEN datetime('now','-5 minutes') AND datetime('now','+5 seconds')"
                srows = db.execute(f"""
                    SELECT room_id, coalesce({t_col}, ''), {u_expr}, {p_expr}, id, {version}
                    FROM session_sync_tasks
                    WHERE {st_col} IN ('waiting_recheck','awaiting_open','pending')
                      AND room_id IS NOT NULL AND {fresh_cond}
                    ORDER BY id DESC LIMIT 20
                """).fetchall()
                for rid, rtitle, ucnt, lprev, sid, rev in srows:
                    rt = str(rtitle or '').strip()
                    if not rt and rid is not None:
                        cr = db.execute("SELECT title FROM conversations WHERE id=?", (int(rid),)).fetchone()
                        rt = str(cr[0] or '') if cr else ''
                    if not rt:
                        continue
                    record_list_hint(db, rid, rt, lprev, ucnt, sid, rev)
                    if rt == cur_rt:
                        continue
                    if rt in popouts:
                        covered_popout += 1
                        continue
                    has_at = '[有人@你]' in str(lprev or '')
                    tri = classify_room_priority(db, room_id=(int(rid) if rid is not None else None), has_at_self=has_at, preview_text=lprev)
                    if tri['defer']:
                        deferred_low += 1
                        continue
                    r = enqueue_background_task(
                        db, room_id=(int(rid) if rid is not None else None), room_title=rt,
                        task_type='select_session', priority=tri['priority'],
                        platform=platform, account_id=account_id, window_number=wn,
                        payload={'source': 'session_list', 'source_key':f'session:{sid}:{rev}',
                                 'batch_id': _open_batch_id(db,sid,rid), 'tier': tri['tier'],
                                 'unread_before': int(ucnt or 0), 'may_change_unread': True},
                    )
                    if r.get('deduplicated'):
                        deduped += 1
                    elif r.get('ok'):
                        enqueued += 1
    except sqlite3.Error:
        source_errors += 1
    return {'ok': not source_errors, 'source_errors':source_errors, 'enqueued': enqueued, 'deduplicated': deduped, 'deferred_low_priority': deferred_low, 'covered_by_popout': covered_popout}


def run_multi_contact_batch_view(
    db,
    *,
    origin_room_title='',
    window_number=0,
    account_id=None,
    platform='dingtalk',
    max_rooms_per_batch=5,
    bridge_fn=None,
    read_and_ingest_fn=None,
    on_batch_complete_fn=None,
    is_user_active_fn=None,
    env_state=None,
):
    """Build 4034 Complete 11-Step End-to-End Multi-Contact Zero-Interference Pipeline:
      1. New message discovered -> 2. Task queued -> 3. Priority ordered -> 4. User-active & mutex check
      5. Pure-AX zero-interference switch -> 6. Verify actual chat target -> 7. Read full chat body
      8. Confirm messages saved -> 9. Record assistant_read_records -> 10. Restore original chat page
      11. Hand off newly saved rooms to GPT decision & draft generation (`on_batch_complete_fn`)!"""
    account_id = _bgo_acct(db, account_id)
    install_background_ops_tables(db)
    policy = get_background_policy(db)
    es = dict(env_state or {})
    mode7 = str(es.get('window_mode_7') or 'background_occluded')

    # Step 4a: Hard Mutual Exclusion with Real-Send!
    if has_real_send_in_flight(db):
        return {'ok': False, 'reason': 'real_send_in_flight_mutex', 'processed_count': 0, 'processed': [], 'origin_restored': True, 'zero_interference_confirmed': True}

    # Step 4b: Overall batch interference guard (mode, unread consent, idle threshold, window state)
    guard = evaluate_interference_guard(
        policy,
        operation='select',
        frontmost_bundle=es.get('frontmost_bundle', ''),
        user_idle_sec=float(es.get('user_idle_sec', 999.0)),
        user_typing=bool(es.get('user_typing', False)),
        ime_composing=bool(es.get('ime_composing', False)),
        window_mode_7=mode7,
        may_change_unread=True,
    )
    if not guard['allowed']:
        return {'ok': False, 'reason': guard['reason'], 'degrade_to': guard['degrade_to'], 'processed_count': 0, 'processed': [], 'origin_restored': True, 'zero_interference_confirmed': True}
    if not _idle_navigation_enabled(db,selecting=True):
        return {'ok':False,'reason':'background_navigation_not_enabled','processed_count':0,'processed':[],
                'origin_restored':True,'zero_interference_confirmed':True}

    wn = int(window_number or 0)
    processed, records = [], []
    switched, interference, restored = False, False, True
    reason = ''
    handoff = {'called':False, 'results':[]}
    if not origin_room_title:
        return {'ok':False,'processed_count':0,'reason':'missing_origin','origin_restored':False}
    try:
        # Build 4057 #03: Invalid / disabled / stale preflight tasks MUST NOT consume
        # `max_rooms_per_batch` execution slots and starve valid tasks queued behind them!
        valid_attempted = 0
        max_scans = max(50, int(max_rooms_per_batch) * 20)
        for _scan in range(max_scans):
            if valid_attempted >= int(max_rooms_per_batch):
                break
            if has_real_send_in_flight(db):
                reason = 'real_send_started_mid_batch'
                break
            if is_user_active_fn and is_user_active_fn():
                reason = 'user_became_active_mid_batch'
                break
            claim = claim_next_serial_task(db, task_type='select_session', lease_owner=f'batch-{os.getpid()}',
                                           platform=platform, account_id=account_id, window_number=wn)
            if not claim.get('ok'):
                break
            task = claim['task']
            tid, rid, title = task['task_id'], task['room_id'], task['room_title']
            entry = {'task_id':tid,'room_id':rid,'ok':False}
            processed.append(entry)
            steps = [{'step':1,'name':'discover_new_message','ok':True},
                     {'step':2,'name':'create_background_task','ok':True,'task_id':tid},
                     {'step':3,'name':'priority_triage','ok':True,'priority':task['priority']},
                     {'step':4,'name':'check_user_not_active','ok':True}]
            try:
                check = getattr(read_and_ingest_fn, 'preflight', None)
                import personal_rules as dm
                block = 'contact_disabled' if dm.disabled(db,rid) else (check(task) if check else None)
                if block or not rid or not title:
                    entry['reason'] = block or 'target_unknown'
                    if block == 'waiting_newer_unread_evidence':
                        finish_serial_task(db,tid,state='DEGRADED_UNSUPPORTED',reason=block)
                        continue
                    if block in ('window_changed','origin_unverified_or_history'):
                        finish_serial_task(db,tid,state='QUEUED',reason=block)
                        reason=block
                        break
                    finish_serial_task(db,tid,state='CANCELLED',reason=entry['reason'])
                    continue
                valid_attempted += 1
                if hasattr(read_and_ingest_fn,'env'):
                    es = read_and_ingest_fn.env
                method = 'already_open'
                if title != origin_room_title:
                    with db:
                        armed=db.execute("UPDATE background_task_queue SET reason='navigation_armed' WHERE task_id=? AND state='RUNNING'",(tid,)).rowcount
                    if armed!=1:
                        reason='lease_lost'
                        break
                    sel = select_session_zero_interference(db,room_id=rid,room_title=title,window_number=wn,
                        bridge_fn=bridge_fn,restore_origin=False,env_state=es,may_change_unread=True)
                    interference = not sel.get('zero_interference_confirmed',False)
                    if not sel.get('ok') or interference:
                        reason = sel.get('reason') or 'switch_failed'
                        entry['reason'] = reason
                        finish_serial_task(db,tid,state='DEGRADED_UNSUPPORTED',reason=reason)
                        if interference or reason in ('switch_did_not_change_chat_room','bridge_timeout','invalid_bridge_response'):
                            restored = bool(not switched and not interference and sel.get('origin_restored'))
                            steps.append({'step':5,'name':'switch_target_session','ok':False,'reason':reason,
                                          'highlight_restored':restored})
                            record_assistant_background_read(db,room_id=rid,room_title=title,platform=platform,
                                account_id=account_id,gpt_status='read_incomplete' if restored else 'switch_uncertain',
                                unread_before=task['payload'].get('unread_before',0),switch_method=sel.get('method','ax'),
                                pipeline_steps=steps)
                        break
                    switched = True
                    method = sel.get('method') or 'ax_selected'
                steps.append({'step':5,'name':'switch_target_session','ok':True,'method':method})
                try:
                    rr = (read_and_ingest_fn(room_id=rid,room_title=title) if read_and_ingest_fn else {}) or {}
                except Exception as exc:
                    rr = {'reason':'read_error:'+type(exc).__name__}
                ids = rr.get('new_event_ids') or []
                count = int(rr.get('inserted') or 0)
                verified = rr.get('room_id',rid)==rid and rr.get('verified_target',bool(rr.get('ok')))
                incoming_expected = int((task.get('payload') or {}).get('unread_before') or 0)
                # Reject any returned batch that explicitly contains a self echo.
                # LiveInbox already enforces len(fresh)>=unread_before; synthetic callbacks
                # without new_event_ids keep their existing contract.
                ids_are_other = (not ids) or (not db.execute(
                    'SELECT 1 FROM events WHERE id IN (%s) AND direction!=\'other\' LIMIT 1' % ','.join('?'*len(ids)),
                    tuple(ids)).fetchone())
                incoming_ok = ids_are_other
                saved = bool(verified and rr.get('ok') and incoming_ok and (count>0 or rr.get('already_saved')))
                eligible = bool(saved and ids and count>0 and on_batch_complete_fn)
                status = 'awaiting_restore' if eligible else ('saved_only' if saved else 'read_incomplete')
                steps.extend([{'step':6,'name':'verify_chat_target','ok':bool(verified)},
                              {'step':7,'name':'read_full_chat_body','ok':bool(verified and rr.get('ok'))},
                              {'step':8,'name':'confirm_messages_saved','ok':saved,'inserted':count},
                              {'step':9,'name':'record_assistant_read','ok':True}])
                if method!='already_open':
                    rec = record_assistant_background_read(db,room_id=rid,room_title=title,platform=platform,
                        account_id=account_id,unread_before=task['payload'].get('unread_before',0),
                        new_events_fetched=count if saved else 0,first_new_event_id=rr.get('first_event_id') if saved else None,
                        last_new_event_id=rr.get('last_event_id') if saved else None,switch_method=method,
                        gpt_status=status,pipeline_steps=steps)
                    records.append((rec['record_id'],rid,title,ids if eligible else [],steps,status))
                    entry['record_id']=rec['record_id']
                entry.update(ok=saved,new_events=count if saved else 0,reason='saved' if saved else rr.get('reason','save_unverified'))
                finish_serial_task(db,tid,state='DONE' if saved else 'FAILED',reason=entry['reason'])
                if not saved and check:
                    reason=entry['reason']
                    break
            except Exception as exc:
                reason = 'batch_error:'+type(exc).__name__
                finish_serial_task(db,tid,state='FAILED',reason=reason)
                break
    finally:
        if switched and not interference:
            restored = False
            try:
                restore = getattr(read_and_ingest_fn,'restore',None)
                if restore:
                    restored = restore(origin_room_title)
                else:
                    res = select_session_zero_interference(db,room_id=None,room_title=origin_room_title,
                        window_number=wn,bridge_fn=bridge_fn,restore_origin=False,env_state=es,may_change_unread=True)
                    restored = bool(res.get('ok'))
                    interference = not res.get('zero_interference_confirmed',False)
            except Exception:
                restored = False
    for rec_id,rid,title,ids,steps,status in records:
        steps.append({'step':10,'name':'restore_original_chat','ok':restored})
        result = {}
        if not restored:
            status='restore_failed'
        elif ids and not reason and not interference:
            handoff['called']=True
            try:
                result=on_batch_complete_fn(room_id=rid,room_title=title,new_events=len(ids),new_event_ids=ids) or {}
                status=result.get('gpt_status') or 'analysis_skipped'
            except Exception:
                status='handoff_failed'
            handoff['results'].append({'record_id':rec_id,'room_id':rid,**result})
        elif ids:
            status='handoff_paused'
        steps.append({'step':11,'name':'gpt_analyze_and_draft','ok':bool(result.get('draft_id')),'status':status})
        update_assistant_read_gpt_status(db,rec_id,gpt_status=status,pipeline_steps=steps,
            decision_id=result.get('decision_id'),draft_id=result.get('draft_id',''))
    ok = restored and not interference and not reason and all(x['ok'] for x in processed)
    return {'ok':ok,'reason':reason or ('origin_session_restore_failed' if not restored else 'ok' if ok else 'read_incomplete'),
            'processed_count':len(processed),'processed':processed,'origin_restored':restored,
            'gpt_handoff':handoff,'zero_interference_confirmed':not interference}


def mark_passive_wait(db, platform, account, window):
    """Report a passive wait without changing the task's identity or lease."""
    scope = """platform=? AND account_id=? AND window_number=? AND task_type='select_session'
        AND state='QUEUED' AND coalesce(lease_owner,'')='' AND reason IN
        ('','resumed_after_window_readable','recovered_after_restart','origin_unverified_or_history',
         'window_changed','waiting_for_body','waiting_full_body_on_open')
        AND json_extract(payload_json,'$.source') IN ('session_list','notification_banner')"""
    args = (platform,account,window)
    with db:
        db.execute("UPDATE background_task_queue SET reason='waiting_full_body_on_open',updated_at=? WHERE "
                   +scope+" AND reason!='waiting_full_body_on_open'",(_now_iso(),*args))
    refresh_session_bursts(db,platform,account,window)


def refresh_session_bursts(db, platform, account, window):
    """Move an unleased queue item forward only within its original unread wave."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='session_sync_batches'").fetchone():
        return 0
    if 'last_confirmed_event_id' not in {r[1] for r in db.execute('PRAGMA table_info(session_sync_tasks)')}:
        return 0
    with db:
        return db.execute('''UPDATE background_task_queue AS q SET payload_json=json_set(
                json_insert(q.payload_json,'$.prior_sources',json_array(),'$.prior_sources[#]',json_object(
                    'key',json_extract(q.payload_json,'$.source_key'),
                    'unread',json_extract(q.payload_json,'$.unread_before'))),
                '$.source_key','session:'||s.id||':'||s.preview_version,
                '$.batch_id',b.id,'$.unread_before',s.unread),updated_at=?
            FROM session_sync_tasks s JOIN session_sync_batches b ON b.task_id=s.id AND b.room_id=s.room_id
            WHERE q.platform=? AND q.account_id=? AND q.window_number=? AND q.task_type='select_session'
              AND q.state IN ('QUEUED','PAUSED_UNREADABLE','PAUSED_USER_ACTIVE','DEGRADED_UNSUPPORTED')
              AND coalesce(q.lease_owner,'')=''
              AND q.room_id=s.room_id AND q.room_title=s.title AND s.source='session_list'
              AND json_extract(q.payload_json,'$.source')='session_list'
              AND json_extract(q.payload_json,'$.source_key') LIKE 'session:'||s.id||':%'
              AND CAST(substr(json_extract(q.payload_json,'$.source_key'),length('session:'||s.id||':')+1) AS INTEGER) BETWEEN 1 AND s.preview_version
              AND s.task_state='waiting_recheck' AND s.unread>json_extract(q.payload_json,'$.unread_before')
              AND s.preview_hash=b.latest_preview_hash AND s.unread=b.expected_incoming_count
              AND b.superseded_by_batch_id IS NULL AND coalesce(b.history_isolated,0)=0
              AND b.baseline_event_id IS s.last_confirmed_event_id AND b.integrity_status!='complete_verified'
              AND (json_extract(q.payload_json,'$.batch_id')=b.id OR
                  (json_extract(q.payload_json,'$.batch_id') IS NULL AND b.baseline_event_id IS NOT NULL
                   AND b.created_at<=datetime(q.created_at,'utc')))
              AND NOT EXISTS (SELECT 1 FROM session_sync_batches n WHERE n.room_id=s.room_id AND n.id>b.id
                  AND n.superseded_by_batch_id IS NULL AND coalesce(n.history_isolated,0)=0)''',
            (_now_iso(),platform,account,window)).rowcount


def newer_incomplete_batch_exists(db, rid, batch_id):
    """Build 4037: a historical complete_verified batch must NEVER be used to
    close / authorize work when a NEWER non-superseded batch on the same room is
    still incomplete. A later incoming wave can belong to a different task id,
    so the check is room-wide, not task-scoped. Never deletes or rewrites rows.
    """
    if not rid or not batch_id:
        return False
    try:
        row = db.execute("""SELECT id FROM session_sync_batches
            WHERE room_id=? AND id>? AND superseded_by_batch_id IS NULL
              AND coalesce(history_isolated,0)=0
              AND (coalesce(integrity_status,'waiting_evidence')!='complete_verified'
                   OR batch_state IN ('open','syncing','partial_gap','identity_unconfirmed','failed'))
            ORDER BY id DESC LIMIT 1""", (int(rid), int(batch_id))).fetchone()
        return bool(row)
    except Exception:
        return False


_NEWER_INCOMPLETE_SQL = """NOT EXISTS (
        SELECT 1 FROM session_sync_batches nb
        WHERE nb.room_id=s.room_id AND nb.id>b.id AND nb.superseded_by_batch_id IS NULL
          AND coalesce(nb.history_isolated,0)=0
          AND (coalesce(nb.integrity_status,'waiting_evidence')!='complete_verified'
               OR nb.batch_state IN ('open','syncing','partial_gap','identity_unconfirmed','failed')))"""


# Phase 6 P0-03: Full 15-state task lifecycle taxonomy
BACKGROUND_TASK_LIFECYCLE = (
    'DISCOVERED', 'QUEUED', 'WAITING_IDLE', 'SWITCHING', 'VERIFYING_TARGET',
    'READING', 'SAVED', 'WAITING_ANALYSIS', 'GENERATING', 'MANUAL_REVIEW',
    'READY_TO_SEND', 'SENT', 'COMPLETED', 'EXPIRED', 'CANCELLED', 'FAILED',
)


def describe_task_lifecycle(state, reason='', payload=None):
    """Map queue row (state, reason, payload) into the canonical Phase 6 lifecycle phase."""
    st = str(state or '').upper()
    rs = str(reason or '')
    pl = payload if isinstance(payload, dict) else {}
    if st == 'DONE':
        return 'COMPLETED'
    if st == 'FAILED':
        return 'FAILED'
    if st == 'CANCELLED':
        return 'EXPIRED' if ('expired' in rs or 'stale' in rs or 'superseded' in rs) else 'CANCELLED'
    if st == 'RUNNING':
        step = str(pl.get('current_step') or '')
        if step in BACKGROUND_TASK_LIFECYCLE:
            return step
        return 'SWITCHING'
    if st in ('PAUSED_USER_ACTIVE', 'PAUSED_UNREADABLE'):
        return 'WAITING_IDLE'
    if st == 'DEGRADED_UNSUPPORTED':
        return 'WAITING_ANALYSIS' if 'evidence' in rs else 'WAITING_IDLE'
    if st == 'QUEUED':
        return 'WAITING_IDLE' if 'waiting' in rs else 'QUEUED'
    return 'DISCOVERED'


def _incoming_superseded_evidence(db, sid, rid, unread, linked_event_id, *, bound_batch_id=None):
    """Prove that the unread incoming messages of a select_session task were really synced.

    A completed_full_body sync task can legitimately end on a SELF message with
    expected_incoming_count=0. That must NEVER close a queue item created for an
    unread incoming message. Require a complete_verified batch whose OTHER-side
    incoming count covers unread_before AND whose tail bound event is 'other'.
    Also supports verifying the task's own bound batch_id when session_sync_tasks
    subsequently moved forward to a newer self-reply.
    """
    if int(unread or 0) <= 0:
        return True, 'no_incoming_expected'
    if bound_batch_id and rid:
        bb = db.execute("""SELECT id,expected_incoming_count,verified_incoming_count,
            fetched_other_count,tail_preview_matched,baseline_bridge_verified,has_gap
            FROM session_sync_batches WHERE id=? AND room_id=? AND integrity_status='complete_verified'
            AND superseded_by_batch_id IS NULL LIMIT 1""", (int(bound_batch_id), int(rid))).fetchone()
        if bb:
            _bid, expected, verified, fetched_other, tail_match, base_ok, has_gap = bb
            if (not newer_incomplete_batch_exists(db, rid, _bid)
                    and not has_gap and tail_match and base_ok
                    and min(int(expected or 0), int(verified or 0), int(fetched_other or 0)) >= int(unread)):
                return True, 'bound_batch_complete_verified'
    if not sid or not linked_event_id:
        return False, 'missing_linked_event'
    ev = db.execute("SELECT direction,position FROM events WHERE id=? AND room=?",
                    (linked_event_id, rid)).fetchone()
    if not ev or ev[0] != 'other':
        return False, 'linked_event_not_other'
    batch = db.execute("""SELECT id,expected_incoming_count,verified_incoming_count,
        fetched_other_count,tail_preview_matched,baseline_bridge_verified,has_gap
        FROM session_sync_batches WHERE task_id=? AND room_id=? AND integrity_status='complete_verified'
        AND superseded_by_batch_id IS NULL ORDER BY id DESC LIMIT 1""", (sid, rid)).fetchone()
    if not batch:
        return False, 'no_complete_verified_batch'
    _bid, expected, verified, fetched_other, tail_match, base_ok, has_gap = batch
    if newer_incomplete_batch_exists(db, rid, _bid):
        return False, 'newer_incomplete_batch_overrides_historical_complete'
    if has_gap or not tail_match or not base_ok:
        return False, 'batch_anchor_not_verified'
    if min(int(expected or 0), int(verified or 0), int(fetched_other or 0)) < int(unread):
        return False, 'batch_incoming_count_short'
    return True, 'complete_verified_incoming'


def _room_title_changed_or_superseded(db, rid, rtitle):
    """P0-03: Detect when a queued task references an obsolete room title (e.g. '测试旧称' renamed to '测试新称')."""
    if not rid or not rtitle:
        return False, ''
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversations'").fetchone():
            return False, ''
        row = db.execute("SELECT title FROM conversations WHERE id=?", (int(rid),)).fetchone()
        if row and str(row[0] or '').strip() and str(row[0]).strip() != str(rtitle).strip():
            return True, str(row[0]).strip()
    except Exception:
        pass
    return False, ''


def _task_superseded_by_later_self_reply(db, rid, created_ts):
    """P0-03: If the user already sent a manual self reply in this room AFTER the queued task was created
    and there is no currently open incomplete batch, the old queued select_session task is obsolete."""
    if not rid or not created_ts:
        return False
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
            return False
        cols = {r[1] for r in db.execute('PRAGMA table_info(events)').fetchall()}
        if 'captured_at' not in cols:
            return False
        # Check if any self reply was captured strictly after task creation
        srow = db.execute(
            """SELECT id FROM events WHERE room=? AND direction='self'
               AND unixepoch(captured_at) > ? ORDER BY id DESC LIMIT 1""",
            (int(rid), int(created_ts) + 1),
        ).fetchone()
        if not srow:
            return False
        # Ensure no newer open/incomplete batch is still waiting
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_sync_batches'").fetchone():
            open_b = db.execute(
                """SELECT 1 FROM session_sync_batches
                   WHERE room_id=? AND superseded_by_batch_id IS NULL AND coalesce(history_isolated,0)=0
                     AND (coalesce(integrity_status,'waiting_evidence')!='complete_verified'
                          OR batch_state IN ('open','syncing','partial_gap','identity_unconfirmed','failed'))
                   LIMIT 1""",
                (int(rid),),
            ).fetchone()
            if open_b:
                return False
        return True
    except Exception:
        return False


def reconcile_stale_background_tasks(db, *, now_ts=None):
    """P0-03/P0-04: Close obsolete select_session queue entries WITHOUT deleting rows.

    - If the bound session_sync_tasks row or bound batch_id already reached complete_verified,
      the old queue item is superseded (DONE).
    - If the target room was renamed (title mismatch, e.g. BGQ-demo000001 '测试旧称'->'测试新称'),
      mark CANCELLED (`stale_room_title_changed`) so it never lingers forever.
    - If a user manual self-reply already occurred after task creation and no incomplete batch remains,
      mark DONE (`superseded_by_manual_reply`).
    - If unread==0 and only historical evidence is missing (waiting_evidence / awaiting_new_event),
      mark CANCELLED (`waiting_evidence_only_no_incoming`).
    - Never thrash `updated_at` on unchanged held rows; never delete rows; never alter `created_at`.
    """
    install_background_ops_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    report = {'superseded': 0, 'waiting_evidence': 0, 'expired': 0, 'reopened': 0, 'held_incoming': 0, 'renamed_cancelled': 0, 'manual_replied': 0}
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_sync_tasks'").fetchone():
        return report
    # Re-open any queue item that was wrongly closed by a self-message-only sync batch.
    for tid, rid, state, reason, payload_raw in db.execute("""SELECT task_id, room_id, state, reason, payload_json
        FROM background_task_queue WHERE task_type='select_session' AND state='DONE'
          AND reason='superseded_by_completed_full_body' AND coalesce(lease_owner,'')=''""").fetchall():
        try:
            payload = json.loads(payload_raw or '{}')
        except Exception:
            payload = {}
        unread = int(payload.get('unread_before') or 0)
        src = str(payload.get('source_key') or '')
        sid = int(src.split(':')[1]) if src.startswith('session:') and len(src.split(':')) >= 2 and src.split(':')[1].isdigit() else None
        linked = payload.get('superseded_by_event_id')
        if not linked and sid:
            row = db.execute('SELECT linked_event_id FROM session_sync_tasks WHERE id=? AND room_id=?', (sid, rid)).fetchone()
            linked = row[0] if row else None
        ok, why = _incoming_superseded_evidence(db, sid, rid, unread, linked, bound_batch_id=payload.get('batch_id'))
        if unread > 0 and not ok:
            payload['prior_navigation'] = reason
            payload['lifecycle_reopened_from'] = 'DONE/superseded_by_completed_full_body'
            payload['lifecycle_reopen_reason'] = why
            payload['lifecycle_reopened_at'] = _now_iso()
            payload['lifecycle_status'] = 'waiting_incoming_body_evidence'
            payload.pop('superseded_by_event_id', None)
            with db:
                db.execute("""UPDATE background_task_queue SET state='DEGRADED_UNSUPPORTED',
                    reason='waiting_incoming_body_evidence', payload_json=?, updated_at=?
                    WHERE task_id=? AND state='DONE'""",
                    (json.dumps(payload, ensure_ascii=False), _now_iso(), tid))
            report['reopened'] += 1
    rows = db.execute("""SELECT task_id, room_id, room_title, state, reason, created_at, payload_json
        FROM background_task_queue
        WHERE task_type='select_session' AND state IN ('QUEUED','PAUSED_UNREADABLE','DEGRADED_UNSUPPORTED')
          AND coalesce(lease_owner,'')=''""").fetchall()
    for tid, rid, rtitle, state, reason, created_at, payload_raw in rows:
        try:
            payload = json.loads(payload_raw or '{}')
        except Exception:
            payload = {}
        try:
            created_ts = datetime.datetime.fromisoformat(str(created_at).replace('Z', '+00:00')).timestamp()
        except Exception:
            created_ts = ts
        # P0-03: Check obsolete renamed room title (e.g. BGQ-demo000001 '测试旧称' -> '测试新称')
        renamed, cur_title = _room_title_changed_or_superseded(db, rid, rtitle)
        if renamed:
            payload['prior_navigation'] = reason
            payload['lifecycle_status'] = 'stale_room_title_changed'
            payload['current_room_title'] = cur_title
            payload['archived_at'] = _now_iso()
            with db:
                db.execute("""UPDATE background_task_queue SET state='CANCELLED', reason='stale_room_title_changed',
                    payload_json=?, updated_at=? WHERE task_id=? AND state=?""",
                    (json.dumps(payload, ensure_ascii=False), _now_iso(), tid, state))
            report['renamed_cancelled'] += 1
            report['expired'] += 1
            continue
        src = str(payload.get('source_key') or '')
        sid = None
        if src.startswith('session:'):
            parts = src.split(':')
            if len(parts) >= 2 and parts[1].isdigit():
                sid = int(parts[1])
        st = db.execute("""SELECT id,task_state,outcome_category,linked_event_id,unread,awaiting_new_event,last_result
            FROM session_sync_tasks WHERE id=? AND room_id=?""", (sid, rid)).fetchone() if sid else None
        unread = int(payload.get('unread_before') or 0)
        # A stale zero in the queue cannot prove absence of incoming messages.
        if st and int(st[4] or 0) > unread:
            report['held_incoming'] += 1
            continue
        if st and st[1] == 'completed_full_body' and st[3] and st[5] == 0:
            ok, why = _incoming_superseded_evidence(db, sid, rid, unread, st[3], bound_batch_id=payload.get('batch_id'))
            if ok:
                payload['prior_navigation'] = reason
                payload['superseded_by_event_id'] = st[3]
                payload['lifecycle_status'] = 'superseded_by_completed_full_body'
                with db:
                    db.execute("""UPDATE background_task_queue SET state='DONE', reason='superseded_by_completed_full_body',
                        payload_json=?, updated_at=? WHERE task_id=? AND state=?""",
                        (json.dumps(payload, ensure_ascii=False), _now_iso(), tid, state))
                report['superseded'] += 1
                continue
            # If user already replied manually after this task was created and no open batch remains, archive cleanly!
            if _task_superseded_by_later_self_reply(db, rid, created_ts):
                payload['prior_navigation'] = reason
                payload['lifecycle_status'] = 'superseded_by_manual_reply'
                payload['archived_at'] = _now_iso()
                with db:
                    db.execute("""UPDATE background_task_queue SET state='DONE', reason='superseded_by_manual_reply',
                        payload_json=?, updated_at=? WHERE task_id=? AND state=?""",
                        (json.dumps(payload, ensure_ascii=False), _now_iso(), tid, state))
                report['manual_replied'] += 1
                report['superseded'] += 1
                continue
            if unread > 0:
                changed_hold = (
                    payload.get('lifecycle_status') != 'waiting_incoming_body_evidence'
                    or payload.get('lifecycle_hold_reason') != why
                )
                if changed_hold:
                    payload['lifecycle_status'] = 'waiting_incoming_body_evidence'
                    payload['lifecycle_hold_reason'] = why
                    with db:
                        db.execute("""UPDATE background_task_queue SET payload_json=?, updated_at=?
                            WHERE task_id=? AND state=?""",
                            (json.dumps(payload, ensure_ascii=False), _now_iso(), tid, state))
                report['held_incoming'] += 1
                continue
        if unread == 0 and (st is None or st[5] == 1) and reason != 'waiting_evidence_only_no_incoming':
            batch_waiting = db.execute("""SELECT 1 FROM session_sync_batches
                WHERE room_id=? AND integrity_status='waiting_evidence' AND superseded_by_batch_id IS NULL
                ORDER BY id DESC LIMIT 1""", (rid,)).fetchone()
            if batch_waiting or (st and st[5] == 1):
                payload['prior_navigation'] = reason
                payload['lifecycle_status'] = 'waiting_evidence_only_no_incoming'
                payload['evidence_required'] = 1
                with db:
                    db.execute("""UPDATE background_task_queue SET state='CANCELLED', reason='waiting_evidence_only_no_incoming',
                        payload_json=?, updated_at=? WHERE task_id=? AND state=?""",
                        (json.dumps(payload, ensure_ascii=False), _now_iso(), tid, state))
                report['waiting_evidence'] += 1
                continue
        if created_ts > 0 and (ts - created_ts) > 86400 and unread == 0 and (st is None or st[1] != 'waiting_recheck'):
            payload['prior_navigation'] = reason
            payload['lifecycle_status'] = 'stale_task_expired_no_evidence'
            with db:
                db.execute("""UPDATE background_task_queue SET state='CANCELLED', reason='stale_task_expired_no_evidence',
                    payload_json=?, updated_at=? WHERE task_id=? AND state=?""",
                    (json.dumps(payload, ensure_ascii=False), _now_iso(), tid, state))
            report['expired'] += 1
    return report


def run_background_ops_tick(
    db,
    health_dict=None,
    *,
    window_number=0,
    account_id=None,
    platform='dingtalk',
    origin_room_title='',
    popout_room_titles=None,
    env_state=None,
    bridge_fn=None,
    read_body_fn=None,
    capture_history_fn=None,
    on_batch_complete_fn=None,
    is_user_active_fn=None,
    allow_live_window_ops=False,
    passive_only=False,
    now_ts=None,
):
    """P0-04, P1-03 & P1-04 (Build 4033) + 4-Layer Zero-Interference Multi-Contact Batch Viewer (Build 4034)."""
    account_id = _bgo_acct(db, account_id)
    install_background_ops_tables(db)
    ts = float(now_ts if now_ts is not None else time.time())
    h = health_dict if isinstance(health_dict, dict) else {}
    wn = int(window_number or h.get('window_number') or 0)
    es = dict(env_state or {})
    mode7 = str(es.get('window_mode_7') or h.get('window_mode_7') or h.get('window_state') or 'unknown')

    recovered = 0
    if not h.get('_bgq_restart_recovered'):
        rec = recover_background_queue_on_restart(db)
        recovered = int(rec.get('recovered_running', 0))
        h['_bgq_restart_recovered'] = True
    extended = refresh_session_bursts(db, platform, account_id, wn)
    h['stale_task_lifecycle'] = reconcile_stale_background_tasks(db, now_ts=ts)

    # P1-04: Refresh capability statuses automatically when window_mode_7 transitions!
    cap_refreshed = False
    prev_m7 = h.get('_last_cap_window_mode_7')
    prev_pid = h.get('_last_cap_pid')
    cur_pid = int(h.get('dingtalk_pid') or 0)
    pid_changed = bool(cur_pid and prev_pid and cur_pid != int(prev_pid))
    if mode7 and mode7 != 'unknown' and (mode7 != prev_m7 or pid_changed):
        try:
            cap_rep = probe_and_record_capabilities(db, bridge_fn=bridge_fn)
            h['_last_cap_window_mode_7'] = mode7
            h['_last_cap_pid'] = cur_pid or None
            cap_refreshed = True
            # Build 4036: a NEW control shape / PID / window earns ONE bounded retry.
            # Window-state transitions (background_visible <-> background_occluded) must
            # NOT repeatedly clear a proven negative switch guard.
            sel_status = str((cap_rep.get('capabilities') or {}).get('supports_background_select', {}).get('status') or '')
            probe = cap_rep.get('probe') or {}
            sig = [int(h.get('dingtalk_pid') or 0), wn, sel_status,
                   int(probe.get('session_list_axrows') or 0), bool(probe.get('flat_session_rows_settable'))]
            used = h.get('_flat_retry_signatures')
            if not isinstance(used, list):
                used = []
            last_retry_at = float(h.get('_flat_retry_at') or 0.0)
            pair = (sig[0], wn)
            same_binding = (h.get('_highlight_only_window') == pair)
            cooldown_ok = (ts - last_retry_at) > 600
            if (sel_status == 'controls_detected' and sig[0] > 0 and wn > 0
                    and h.get('_highlight_only_window')
                    and sig not in used and (cooldown_ok or not same_binding)):
                used.append(sig)
                h['_flat_retry_signatures'] = used[-8:]
                h['_flat_retry_at'] = ts
                h['_flat_retry_signature'] = sig
                h['_highlight_only_window'] = None
        except Exception:
            pass

    # Resume ONLY genuinely non-stale PAUSED_UNREADABLE tasks once window becomes readable again (P0-03/P1-03)
    if mode7 in ('foreground_visible', 'background_visible', 'background_occluded'):
        paused_rows = db.execute("""
            SELECT task_id, room_id, room_title, created_at FROM background_task_queue
            WHERE platform=? AND account_id=? AND state='PAUSED_UNREADABLE' AND coalesce(lease_owner,'')=''
        """, (platform, account_id)).fetchall()
        for ptid, prid, prtitle, pcreated in paused_rows:
            renamed, _ = _room_title_changed_or_superseded(db, prid, prtitle)
            if renamed:
                continue
            try:
                pts = datetime.datetime.fromisoformat(str(pcreated).replace('Z', '+00:00')).timestamp()
            except Exception:
                pts = ts
            if _task_superseded_by_later_self_reply(db, prid, pts):
                continue
            with db:
                db.execute("""
                    UPDATE background_task_queue
                    SET state='QUEUED', reason='resumed_after_window_readable', updated_at=?
                    WHERE task_id=? AND state='PAUSED_UNREADABLE'
                """, (_now_iso(), ptid))

    policy = get_background_policy(db)
    passive_only = bool(passive_only or policy['background_mode'] in ('zero_interference','listen_suggest_only'))
    allow_live_window_ops = bool(allow_live_window_ops and not passive_only and _idle_navigation_enabled(db,selecting=True))
    enq = enqueue_from_pending_sources(
        db, window_number=wn, account_id=account_id, platform=platform,
        popout_room_titles=popout_room_titles, current_room_title=origin_room_title,
        enqueue_select_for_notifications=bool(allow_live_window_ops and policy.get('allow_change_unread')),
    )
    # Build 4034 Layer 2+3: If user explicitly enabled `allow_change_unread` + `allow_live_window_ops`
    # and we have queued `select_session` tasks in a readable window state, run single-batch pure-AX viewing!
    has_sel_q = bool(db.execute("""
        SELECT 1 FROM background_task_queue
        WHERE platform=? AND account_id=? AND window_number=? AND task_type='select_session' AND state='QUEUED'
        LIMIT 1
    """, (platform, account_id, wn)).fetchone())
    last_action = 'idle'
    b_rep = {}
    # Do not cycle through every unread chat after this window proved that selection
    # only changes the highlight. Keep listening and let exact passive captures close tasks.
    binding=(int(h.get('dingtalk_pid') or 0),wn)
    blocked=bool(binding[0] and h.get('_highlight_only_window')==binding)
    if enq['ok'] and has_sel_q and not blocked and allow_live_window_ops and read_body_fn is not None and policy.get('allow_change_unread') and mode7 in ('foreground_visible', 'background_visible', 'background_occluded'):
        b_rep = run_multi_contact_batch_view(
            db, origin_room_title=origin_room_title, window_number=wn,
            account_id=account_id, platform=platform, max_rooms_per_batch=5,
            bridge_fn=bridge_fn, read_and_ingest_fn=read_body_fn,
            on_batch_complete_fn=on_batch_complete_fn,
            is_user_active_fn=is_user_active_fn, env_state=es,
        )
        last_action = f"batch_view:{b_rep.get('processed_count',0)}:{b_rep.get('reason')}"
        if b_rep.get('reason')=='switch_did_not_change_chat_room' and binding[0]:
            h['_highlight_only_window']=binding
            blocked=True
    else:
        unreadable = mode7 in ('other_space','window_minimized','app_hidden','app_not_running')
        claimed = claim_next_serial_task(db, task_type=None if unreadable else 'reconcile_notification', lease_owner=f'worker-{os.getpid()}', platform=platform, account_id=account_id, window_number=wn)
        if claimed.get('ok'):
            tk = claimed['task']
            tid = tk['task_id']
            ttype = tk['task_type']
            rid = tk['room_id']
            rtitle = tk['room_title']
            try:
                if ttype == 'reconcile_notification' and rid is not None:
                    import notification_watcher as NW
                    m_res = NW.reconcile_multichannel_with_events(db, int(rid), now_ts=ts)
                    cid = tk['payload'].get('source_key')
                    bound = db.execute('SELECT matched_event_id,status FROM multichannel_candidates WHERE candidate_id=? AND room_id=?',(cid,rid)).fetchone()
                    if bound and bound[0]:
                        finish_serial_task(db, tid, state='DONE', reason=f"merged:{m_res['merged']}")
                        last_action = f'reconciled:{tid}'
                    elif not bound or bound[1]=='AMBIGUOUS':
                        finish_serial_task(db,tid,state='CANCELLED',reason='requires_review')
                    elif mode7 in ('other_space', 'window_minimized', 'app_hidden', 'app_not_running'):
                        finish_serial_task(db, tid, state='PAUSED_UNREADABLE', reason=f'window_unreadable:{mode7}')
                        last_action = f'paused_unreadable:{mode7}'
                    else:
                        finish_serial_task(db, tid, state='QUEUED', reason='waiting_chat_body_evidence')
                        last_action = f'waiting_body:{tid}'
                elif mode7 in ('other_space', 'window_minimized', 'app_hidden', 'app_not_running'):
                    finish_serial_task(db, tid, state='PAUSED_UNREADABLE', reason=f'window_unreadable:{mode7}')
                    last_action = f'paused_unreadable:{mode7}'
                else:
                    finish_serial_task(db, tid, state='QUEUED', reason='waiting_for_body')
                    last_action = f'checked:{tid}'
            except Exception as e:
                finish_serial_task(db, tid, state='FAILED', reason=f'error:{type(e).__name__}')
                last_action = f'error:{type(e).__name__}'
        elif claimed.get('busy'):
            last_action = 'serial_lease_busy'

    single_window_wait = bool((blocked or passive_only) and wn and int(h.get('chat_window_count') or 1)==1)
    if (single_window_wait or passive_only) and mode7 in ('background_visible','background_occluded','foreground_visible'):
        mark_passive_wait(db,platform,account_id,wn)
    waiting_rooms = db.execute("""SELECT count(DISTINCT room_id) FROM background_task_queue
        WHERE platform=? AND account_id=? AND task_type='select_session' AND
        ((state='QUEUED' AND reason='waiting_full_body_on_open') OR
         (state='DEGRADED_UNSUPPORTED' AND reason='switch_did_not_change_chat_room'))""",
        (platform,account_id)).fetchone()[0]
    q_sum = get_queue_summary(db, limit=10)
    rep = {
        'ok': b_rep.get('ok',True) and enq['ok'],
        'source_errors':enq['source_errors'],
        'origin_restored': b_rep.get('origin_restored'),
        'tick_at': round(ts, 1),
        'window_mode_7': mode7,
        'recovered_running': recovered,
        'enqueued': int(enq.get('enqueued', 0)),
        'deduplicated': int(enq.get('deduplicated', 0)),
        'capability_refreshed': cap_refreshed,
        'last_action': last_action,
        'selection_highlight_only':blocked,
        'waiting_full_body_rooms':waiting_rooms,
        'single_window_passive':single_window_wait,
        'passive_only':passive_only,
        'bursts_extended':extended,
        'queued': q_sum['queued'],
        'running': q_sum['running'],
        'done': q_sum['done'],
        'degraded': q_sum['degraded'],
        'paused': q_sum['paused'],
        'paused_unreadable': int(q_sum['counts'].get('PAUSED_UNREADABLE', 0)),
    }
    h['background_ops_status'] = rep
    return rep


def get_queue_summary(db, limit=30):
    install_background_ops_tables(db)
    counts = dict(db.execute("SELECT state, count(*) FROM background_task_queue GROUP BY state").fetchall())
    rows = db.execute("""
        SELECT task_id, platform, account_id, window_number, room_id, task_type, priority, state, reason, created_at, updated_at
        FROM background_task_queue
        ORDER BY updated_at DESC LIMIT ?
    """, (int(limit),)).fetchall()
    return {
        'counts': counts,
        'queued': int(counts.get('QUEUED', 0)),
        'running': int(counts.get('RUNNING', 0)),
        'done': int(counts.get('DONE', 0)),
        'degraded': int(counts.get('DEGRADED_UNSUPPORTED', 0)),
        'paused': int(counts.get('PAUSED_USER_ACTIVE', 0)),
        'recent': [
            {
                'task_id': r[0], 'platform': r[1], 'account_id': r[2], 'window_number': int(r[3] or 0),
                'room_id': r[4], 'task_type': r[5], 'priority': int(r[6]), 'state': r[7],
                'reason': r[8], 'created_at': r[9], 'updated_at': r[10],
            }
            for r in rows
        ],
    }


def get_full_status(db):
    install_background_ops_tables(db)
    from inbox_pipeline import consent
    notif_stats = {}
    try:
        import notification_watcher as NW
        s_mc = NW.get_multichannel_summary(db)
        by_st = s_mc.get('by_status') or {}
        notif_stats = {
            'total_dingtalk_notifications': int(s_mc.get('notification_total', 0)),
            'pending_candidates': int(s_mc.get('multichannel_pending', 0)),
            'merged_candidates': int(s_mc.get('multichannel_merged', 0)),
            'ambiguous_candidates': int(by_st.get('AMBIGUOUS', 0)),
            'summary': s_mc,
        }
    except Exception:
        notif_stats = {}
    return {
        'ok': True,
        'build_version': BV.CODE_BUILD_VERSION,
        'policy': get_background_policy(db),
        'capabilities': get_capabilities(db),
        'queue': get_queue_summary(db),
        'notifications': notif_stats,
        'assistant_reads': list_unacknowledged_assistant_reads(db, limit=20),
        'cloud_drafts_enabled':bool(consent(db)[0]),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description='信笺助手 4.0 后台零干扰能力与多通道队列 CLI（Build 4034）')
    ap.add_argument('--db', default='')
    sub = ap.add_subparsers(dest='cmd')
    sub.add_parser('status')
    drafts=sub.add_parser('inbox-drafts')
    drafts.add_argument('mode',choices=('enable','disable'))
    drafts.add_argument('--group-room',type=int,help='仅调整指定群的云端草稿授权；只覆盖授权后首次发现的新来信')
    p_set = sub.add_parser('set-config')
    p_set.add_argument('--json', required=True)
    sub.add_parser('probe-capabilities')
    sub.add_parser('list-queue')
    p_ack = sub.add_parser('ack-assistant-reads')
    p_ack.add_argument('--room-id', type=int, default=None)
    args = ap.parse_args(argv)

    dbp = args.db or str(config.db_path('个人'))
    ro = args.cmd in ('status', 'list-queue')
    con = config.open_unified_db(dbp, readonly=ro, timeout=5.0)
    try:
        if not ro:
            install_background_ops_tables(con)
        if args.cmd == 'inbox-drafts':
            from inbox_pipeline import set_consent,set_group_consent
            if args.group_room is not None:
                res=set_group_consent(con,args.group_room,args.mode=='enable')
            else:
                res=set_consent(con,args.mode=='enable')
        elif args.cmd == 'set-config':
            res = update_background_policy(con, json.loads(args.json))
        elif args.cmd == 'probe-capabilities':
            res = probe_and_record_capabilities(con)
        elif args.cmd == 'list-queue':
            res = {'ok': True, 'queue': get_queue_summary(con)}
        elif args.cmd == 'ack-assistant-reads':
            res = acknowledge_assistant_reads(con, room_id=args.room_id)
        else:
            res = get_full_status(con)
        print(json.dumps(res, ensure_ascii=False))
    finally:
        con.close()


if __name__ == '__main__':
    main()

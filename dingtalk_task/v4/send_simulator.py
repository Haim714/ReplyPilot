#!/usr/bin/env python3
"""
Phase 4 Round 4 (P0-15 & P1-01): Extensible Platform Send Adapter Interface & Full Simulation Adapter.

Adapter Hierarchy:
  SendAdapter (9 standard methods)
    ├── SimulatorAdapter   (OPEN in Phase 4 R4 — full state & 17-anomaly simulation, ZERO real send!)
    ├── DingTalkAdapter    (READ-ONLY preflight in Phase 4 R4 — `submit_once()` HARD BLOCKED!)
    ├── WeComAdapter       (Reserved platform stub)
    └── FeishuAdapter      (Reserved platform stub)

HARD INVARIANTS:
  - Phase 4 Round 4 NEVER writes to the real DingTalk input box (`real_input_box_writes == 0`).
  - Phase 4 Round 4 NEVER triggers any real message send (`real_messages_sent == 0`).
"""

import json
import os
import sqlite3
import time
from pathlib import Path

import config as _cfg
_DEFAULT_HEALTH_PATH = _cfg.health_file(create_dir=False)


class SendAdapter:
    """Unified 9-method platform send adapter interface (P1-01)."""

    platform = 'abstract'
    is_simulator = False

    def verify_account(self, expected_account_id):
        raise NotImplementedError

    def verify_session(self, expected_room_id, expected_room_kind=None):
        raise NotImplementedError

    def verify_latest_messages(self, room_id, expected_trigger_ids):
        raise NotImplementedError

    def inspect_input_state(self, room_id):
        raise NotImplementedError

    def preflight_check(self, task):
        raise NotImplementedError

    def submit_once(self, task, body):
        raise NotImplementedError

    def verify_echo(self, task, submit_receipt):
        raise NotImplementedError

    def get_delivery_status(self, task, submit_receipt):
        raise NotImplementedError

    def cancel_pending(self, task):
        raise NotImplementedError


class SimulatorAdapter(SendAdapter):
    """P0-15: Full-fidelity simulation adapter reusing the exact same 9-method pipeline
    as future real sending, supporting all 17 required anomaly injections with ZERO side effects
    on real DingTalk."""

    platform = 'dingtalk'
    is_simulator = True

    def __init__(self, *, account_id='default', active_room_id=None, active_room_kind='direct', anomalies=None):
        self.account_id = str(account_id)
        self.active_room_id = active_room_id
        self.active_room_kind = active_room_kind
        self.anomalies = dict(anomalies or {})
        self.submit_calls = 0
        self.real_input_box_writes = 0
        self.real_messages_sent = 0
        self.cancelled_tasks = []

    def get_adapter_state(self, task):
        """Translate simulated environment & injected anomalies into preflight state dict."""
        a = self.anomalies
        rid = int(task['room_id'])
        eff_active_room = a.get('active_room_id')
        if a.get('room_switched'):
            eff_active_room = rid + 9999
        elif eff_active_room is None:
            eff_active_room = self.active_room_id if self.active_room_id is not None else rid

        eff_account = str(a.get('account_id') or ('other_account' if a.get('account_changed') else self.account_id))
        return {
            'platform': str(a.get('platform') or self.platform),
            'account_id': eff_account,
            'active_room_id': eff_active_room,
            'active_room_kind': str(a.get('active_room_kind') or self.active_room_kind),
            'user_typing': bool(a.get('user_typing', False)),
            'input_box_empty': not bool(a.get('input_box_not_empty', False) or a.get('input_box_text')),
            'input_box_text': str(a.get('input_box_text') or ('草稿中...' if a.get('input_box_not_empty') else '')),
            'window_minimized': bool(a.get('window_minimized', False)),
            'dingtalk_running': not bool(a.get('dingtalk_exited', False)),
            'accessibility_trusted': not bool(a.get('accessibility_unavailable', False)),
            'network_ok': not bool(a.get('network_disconnected', False)),
            'external_disk_ok': not bool(a.get('external_disk_disconnected', False)),
            'db_locked': bool(a.get('db_locked', False)),
            'in_history_browse_mode': bool(a.get('in_history_browse_mode', False)),
            'bottom_evidence_trusted': not bool(a.get('bottom_evidence_missing', False)),
            'expected_context_version': a.get('expected_context_version'),
            'expected_draft_version': a.get('expected_draft_version'),
            'confirmed_facts': a.get('confirmed_facts'),
        }

    def verify_account(self, expected_account_id):
        if self.anomalies.get('account_changed'):
            return {'ok': False, 'code': 'account_changed', 'reason_zh': '模拟异常：登录账号已切换'}
        if self.anomalies.get('account_id') and str(self.anomalies['account_id']) != str(expected_account_id):
            return {'ok': False, 'code': 'account_mismatch', 'reason_zh': '模拟异常：账号不一致'}
        return {'ok': True, 'account_id': self.account_id}

    def verify_session(self, expected_room_id, expected_room_kind=None):
        if self.anomalies.get('dingtalk_exited'):
            return {'ok': False, 'code': 'dingtalk_exited', 'reason_zh': '模拟异常：钉钉已退出'}
        if self.anomalies.get('window_minimized'):
            return {'ok': False, 'code': 'window_minimized', 'reason_zh': '模拟异常：窗口已最小化'}
        if self.anomalies.get('room_switched'):
            return {'ok': False, 'code': 'room_switched', 'reason_zh': '模拟异常：当前会话已切换'}
        if self.active_room_id is not None and int(self.active_room_id) != int(expected_room_id):
            return {'ok': False, 'code': 'room_mismatch', 'reason_zh': '模拟异常：当前打开会话与目标不一致'}
        return {'ok': True, 'room_id': int(expected_room_id)}

    def verify_latest_messages(self, room_id, expected_trigger_ids):
        if self.anomalies.get('new_incoming_message'):
            return {'ok': False, 'code': 'new_incoming_message', 'reason_zh': '模拟异常：对方刚刚发送了新消息'}
        if self.anomalies.get('user_already_replied'):
            return {'ok': False, 'code': 'user_already_replied', 'reason_zh': '模拟异常：本人已主动回复'}
        return {'ok': True, 'trigger_event_ids': list(expected_trigger_ids or [])}

    def inspect_input_state(self, room_id):
        if self.anomalies.get('user_typing'):
            return {'ok': False, 'empty': False, 'typing': True, 'code': 'user_typing', 'reason_zh': '模拟异常：用户正在输入'}
        if self.anomalies.get('input_box_not_empty') or self.anomalies.get('input_box_text'):
            return {'ok': False, 'empty': False, 'typing': False, 'code': 'input_box_not_empty', 'reason_zh': '模拟异常：输入框已有内容'}
        return {'ok': True, 'empty': True, 'typing': False}

    def preflight_check(self, task):
        if self.anomalies.get('accessibility_unavailable'):
            return {'ok': False, 'code': 'accessibility_unavailable', 'reason_zh': '模拟异常：辅助功能权限不可用'}
        if self.anomalies.get('external_disk_disconnected'):
            return {'ok': False, 'code': 'external_disk_disconnected', 'reason_zh': '模拟异常：外接磁盘已断开'}
        if self.anomalies.get('network_disconnected'):
            return {'ok': False, 'code': 'network_disconnected', 'reason_zh': '模拟异常：网络已断开'}
        if self.anomalies.get('db_locked'):
            return {'ok': False, 'code': 'db_locked', 'reason_zh': '模拟异常：数据库被占用'}
        for fn in (
            lambda: self.verify_account(task.get('account_id')),
            lambda: self.verify_session(task.get('room_id'), task.get('room_kind')),
            lambda: self.verify_latest_messages(task.get('room_id'), task.get('trigger_event_ids')),
            lambda: self.inspect_input_state(task.get('room_id')),
        ):
            r = fn()
            if not r.get('ok'):
                return r
        return {'ok': True, 'simulated': True}

    def submit_once(self, task, body):
        """Strictly simulated submission — NEVER touches real DingTalk or real input box!"""
        self.submit_calls += 1
        if self.anomalies.get('outcome_unknown') or self.anomalies.get('process_crashed'):
            return {
                'ok': False,
                'outcome': 'outcome_unknown',
                'simulated': True,
                'real_send': False,
                'receipt_id': f"sim-unk-{task['task_id']}-{int(time.time())}",
                'reason_zh': '模拟提交后结果未知（超时/中断），进入 OUTCOME_UNKNOWN 且禁止自动重试',
            }
        if self.anomalies.get('network_disconnected'):
            return {
                'ok': False,
                'outcome': 'failed',
                'simulated': True,
                'real_send': False,
                'reason_zh': '模拟提交前网络断开，执行失败',
            }
        return {
            'ok': True,
            'outcome': 'simulated_submitted',
            'simulated': True,
            'real_send': False,
            'receipt_id': f"sim-{task['task_id']}-{self.submit_calls}",
            'submitted_at': round(time.time(), 2),
            'reason_zh': '模拟提交完成（未写入真实钉钉输入框，未发送真实消息）',
        }

    def verify_echo(self, task, submit_receipt):
        if self.anomalies.get('submitted_no_echo'):
            return {
                'ok': False,
                'echo_confirmed': False,
                'simulated': True,
                'state': 'DELIVERY_UNVERIFIED',
                'reason_zh': '模拟提交后未检测到本人气泡回显，标记为回显/送达未确认，绝不自动重发',
            }
        return {
            'ok': True,
            'echo_confirmed': True,
            'simulated': True,
            'sim_echo_id': f"sim-echo-{task['task_id']}",
            'reason_zh': '模拟本人消息回显核实通过（仅模拟记录，非真实发送）',
        }

    def get_delivery_status(self, task, submit_receipt):
        return {
            'ok': True,
            'simulated': True,
            'real_delivery_confirmed': False,
            'status': 'SIMULATED_ONLY',
            'reason_zh': '模拟执行不代表对方真实送达',
        }

    def cancel_pending(self, task):
        self.cancelled_tasks.append(task['task_id'])
        return {'ok': True, 'cancelled': True, 'simulated': True}


class DingTalkAdapter(SendAdapter):
    """P1-01 & P0-05 (Build 4027): Formal DingTalk execution adapter — GENUINE read-only
    live window verification via `.sync-health` + DB (ZERO clicks, ZERO focus steals,
    ZERO input box writes). `submit_once()` remains HARD LOCKED OFF in Phase 4 Round 4!"""

    platform = 'dingtalk'
    is_simulator = False

    def __init__(self, *, db=None, health_dict=None, health_path=None, max_health_age_sec=30.0, max_exec_health_age_sec=10.0):
        self.db = db
        self.health_dict = health_dict
        self.health_path = Path(health_path) if health_path else _DEFAULT_HEALTH_PATH
        self.max_health_age_sec = float(max_health_age_sec)
        self.max_exec_health_age_sec = float(max_exec_health_age_sec)
        self.real_input_box_writes = 0
        self.real_messages_sent = 0

    def _load_live_health(self):
        if isinstance(self.health_dict, dict):
            return dict(self.health_dict)
        try:
            if self.health_path and self.health_path.is_file():
                raw = json.loads(self.health_path.read_text(encoding='utf-8'))
                if isinstance(raw, dict):
                    return raw
        except Exception:
            pass
        return {}

    def collect_readonly_window_state(self, db=None, room_id=None, health_dict=None, now_ts=None, for_execution=False):
        """P0-05 (Build 4027) & S0-03 (Build 4030): Read-only inspection of real DingTalk window telemetry.
        NEVER writes to DingTalk, NEVER steals focus, NEVER sends any message.
        When `for_execution=True`, enforces strict <=10s telemetry & window_probe freshness (fail-closed!)."""
        ts = float(now_ts if now_ts is not None else time.time())
        h = dict(health_dict) if isinstance(health_dict, dict) else self._load_live_health()
        con = db if db is not None else self.db
        if not h:
            return {
                'readonly_checked': True,
                'readonly_source': 'dingtalk_health_missing',
                'health_fresh': False,
                'account_verified': False,
                'session_evidence_verified': False,
                'input_box_verified': False,
                'dingtalk_running': False,
                'accessibility_trusted': False,
                'external_disk_ok': False,
                'window_minimized': False,
                'active_room_id': None,
                'input_box_empty': False,
                'input_box_text': '',
                'user_typing': False,
                'in_history_browse_mode': False,
                'bottom_evidence_trusted': False,
                'account_id': '',
                'reason_zh': '无法读取真实钉钉监听健康状态，安全阻止盲目执行',
            }

        hb = float(h.get('heartbeat') or 0.0)
        hb_age = max(0.0, ts - hb) if hb > 0 else 99999.0
        eff_max_age = self.max_exec_health_age_sec if for_execution else self.max_health_age_sec
        health_fresh = (hb > 0 and hb_age <= eff_max_age)
        # S0-03 (Build 4030): When executing, also ensure window_probe_ts (if recorded) is fresh (<= eff_max_age)!
        wp_ts = h.get('window_probe_ts')
        wp_age = None
        if wp_ts is not None:
            try:
                wp_age = round(max(0.0, ts - float(wp_ts)), 2)
                if for_execution and (ts - float(wp_ts)) > eff_max_age:
                    health_fresh = False
            except (ValueError, TypeError):
                wp_age = None
                if for_execution:
                    health_fresh = False

        err = str(h.get('error') or '').strip().lower()
        state = str(h.get('state') or '').strip().lower()
        wstate = str(h.get('window_state') or '').strip().lower()
        compat = str(h.get('compatibility_state') or '').strip().lower()
        caps = h.get('compatibility_caps') if isinstance(h.get('compatibility_caps'), dict) else {}

        acc_ok = (err != 'accessibility_not_trusted') and (state not in ('accessibility_not_trusted', 'permission_missing'))
        disk_ok = bool(h.get('storage_ok', True)) and (str(h.get('db_identity') or '') == 'ok')
        dt_running = err not in ('dingtalk_not_running', 'no_dingtalk_window', 'process_not_found') and state != 'dingtalk_not_running'
        win_min = (wstate == 'minimized') or (err == 'window_minimized') or bool(h.get('window_minimized', False))
        _native_verified_chat = (
            str(h.get('reader_path') or '') == 'native_table'
            and state == 'native_listening'
            and bool(h.get('session_verified'))
            and bool(h.get('bottom_evidence_trusted'))
            and bool(h.get('active_room_id'))
            and not err
        )
        non_chat = (err == 'non_chat_page') or (state == 'non_chat_page') or (compat == 'structure_not_visible' and not _native_verified_chat)

        # P0-03 (Build 4029): NEVER fabricate account verification from hardcoded 'default' + heartbeat!
        raw_acct = str(h.get('account_id') or '').strip()
        acct_src = str(h.get('account_evidence_source') or '').strip()
        acct_conf = float(h.get('account_confidence') or 0.0)
        acct_ver_at = h.get('account_verified_at')
        if 'account_verified' in h:
            acct_verified = (
                bool(h.get('account_verified'))
                and bool(raw_acct)
                and acct_src not in (
                    'unverified_default_only',
                    'account_changed_reconfirm_required',
                    'account_reconfirm_required_after_app_restart',
                    'account_binding_expired',
                    'none',
                )
                and disk_ok
                and health_fresh
            )
        else:
            # Missing explicit account_verified -> FAIL CLOSED (cannot treat bare 'default' as verified!)
            acct_verified = False
            if not acct_src:
                acct_src = 'unverified_missing_evidence'

        # Determine currently active DingTalk room ID strictly from explicit internal ID (P1-01: NO title lookup from health!)
        active_rid = h.get('active_room_id')
        if active_rid is not None:
            try:
                active_rid = int(active_rid)
            except (ValueError, TypeError):
                active_rid = None

        # Multi-window same-window binding verification (P0-03 Build 4029)
        chat_win_cnt = int(h.get('chat_window_count') or 1)
        win_bound = bool(h.get('window_bound')) if ('window_bound' in h and h.get('window_bound') is not None) else (chat_win_cnt <= 1)
        if chat_win_cnt > 1 and h.get('window_bound') is not True:
            win_bound = False

        session_ev_verified = (
            (not non_chat) and health_fresh and bool(h.get('session_verified', False))
            and (active_rid is not None and active_rid > 0) and win_bound
        )

        input_present = bool(h.get('window_input_box', 0)) or bool(h.get('input_box_verified', False)) or (str(caps.get('input_box') or '') == 'ok')
        raw_ime = h.get('ime_composing', False)
        ime_unknown = ('ime_composing' in h and raw_ime is None)
        ime_comp = bool(raw_ime)
        input_state = str(h.get('input_state') or '').strip()
        user_typing = bool(h.get('user_typing', False) or h.get('user_input_active', False) or ime_comp or input_state in ('user_typing', 'ime_composing'))
        # P0-04 (Build 4030): Fail CLOSED whenever input_state is unknown/unreadable/not_found,
        # input_box_verified is explicitly False, or IME composition state is unknown!
        # NEVER treat empty `input_box_text` or missing `input_box_empty` as verified empty!
        _bad_input_states = ('unknown', 'unreadable_unknown', 'not_found', 'ime_unknown')
        explicit_ver = h.get('input_box_verified') if 'input_box_verified' in h else None
        if (explicit_ver is not None and not bool(explicit_ver)) or (input_state in _bad_input_states) or ime_unknown:
            has_input_evidence = False
        elif explicit_ver is not None and bool(explicit_ver):
            has_input_evidence = ('input_box_empty' in h) or (input_state == 'empty_verified') or bool(h.get('input_box_not_empty', False)) or bool(str(h.get('input_box_text') or '').strip())
        else:
            # Legacy telemetry dict without explicit `input_box_verified`: require explicit boolean `input_box_empty` and non-unknown state!
            has_input_evidence = isinstance(h.get('input_box_empty'), bool) and (input_state not in _bad_input_states)
        input_non_empty = (
            bool(h.get('input_box_not_empty', False))
            or bool(str(h.get('input_box_text') or '').strip())
            or (h.get('input_box_empty') is not None and not bool(h.get('input_box_empty')))
            or ime_comp
            or input_state in ('has_unsent_text', 'user_typing', 'ime_composing')
        )
        input_box_verified = (not non_chat) and health_fresh and input_present and has_input_evidence and win_bound and (not ime_unknown)
        if not input_box_verified:
            input_empty = False
        else:
            input_empty = (not input_non_empty)

        vis_tail_eid = h.get('visible_tail_event_id')
        latest_db_eid = h.get('latest_db_event_id')
        tail_mismatch = (vis_tail_eid is not None and latest_db_eid is not None and int(vis_tail_eid) != int(latest_db_eid))
        in_hist = bool(h.get('in_history_browse_mode', False)) or (state in ('scrolling_history', 'history_browse')) or tail_mismatch
        # P0-03 (Build 4029): NEVER fabricate bottom trust from DB max(position) when explicit bottom_evidence_trusted is absent!
        if 'bottom_evidence_trusted' in h:
            bottom_ok = bool(h['bottom_evidence_trusted']) and (not non_chat) and (not in_hist) and health_fresh and win_bound
        else:
            bottom_ok = False

        if not health_fresh:
            bottom_ok = False
            dt_running = False
            session_ev_verified = False
            input_box_verified = False
            acct_verified = False

        if non_chat and room_id is not None:
            active_rid = -1

        acct_fail_reasons = []
        if not health_fresh:
            acct_fail_reasons.append('health_stale')
        if not disk_ok:
            acct_fail_reasons.append('disk_or_db_identity_unverified')
        if 'account_verified' not in h:
            acct_fail_reasons.append('missing_account_verified_field')
        elif not bool(h.get('account_verified')):
            acct_fail_reasons.append('account_verified_false')
        if not raw_acct:
            acct_fail_reasons.append('empty_account_id')
        if acct_src in (
            'unverified_default_only',
            'account_changed_reconfirm_required',
            'account_reconfirm_required_after_app_restart',
            'account_binding_expired',
            'none',
        ):
            acct_fail_reasons.append(f'source:{acct_src}')
        account_diag = {
            'snapshot_seq': int(h.get('snapshot_seq') or 0),
            'heartbeat_age_sec': round(hb_age, 2),
            'window_probe_age_sec': wp_age,
            'max_age_sec': eff_max_age,
            'health_fresh': bool(health_fresh),
            'disk_ok': bool(disk_ok),
            'raw_account_present': bool(raw_acct),
            'account_flag': bool(h.get('account_verified', False)),
            'live_account_flag': bool(h.get('live_account_verified', False)),
            'account_evidence_source': acct_src,
            'transient_probe_status': str(h.get('transient_probe_status') or ''),
            'reader_path': str(h.get('reader_path') or ''),
            'fail_reasons': acct_fail_reasons,
        }

        return {
            'readonly_checked': True,
            'readonly_source': 'dingtalk_live_health',
            'health_fresh': health_fresh,
            'heartbeat_age_sec': round(hb_age, 1),
            'snapshot_seq': int(h.get('snapshot_seq') or 0),
            'account_verified': acct_verified,
            'account_evidence_source': acct_src,
            'account_verified_at': acct_ver_at,
            'account_confidence': acct_conf,
            'account_diag': account_diag,
            'session_evidence_verified': session_ev_verified,
            'window_bound': win_bound,
            'chat_window_count': chat_win_cnt,
            'input_box_verified': input_box_verified,
            'input_state': input_state or ('empty_verified' if (input_box_verified and input_empty) else ('has_unsent_text' if (input_box_verified and not input_empty) else 'unreadable_unknown')),
            'ime_composing': ime_comp,
            'dingtalk_running': dt_running,
            'accessibility_trusted': acc_ok,
            'external_disk_ok': disk_ok,
            'window_minimized': win_min,
            'window_state': wstate,
            'non_chat_page': non_chat,
            'active_room_id': active_rid,
            'input_box_present': input_present,
            'input_box_empty': input_empty,
            'input_box_text': str(h.get('input_box_text') or ''),
            'user_typing': user_typing,
            'in_history_browse_mode': in_hist,
            'bottom_evidence_trusted': bottom_ok,
            'visible_tail_event_id': vis_tail_eid,
            'latest_db_event_id': latest_db_eid,
            'bottom_verified_at': h.get('bottom_verified_at'),
            'platform': 'dingtalk',
            'account_id': raw_acct,
        }

    def verify_account(self, expected_account_id):
        st = self.collect_readonly_window_state()
        if not st['health_fresh']:
            return {'ok': False, 'read_only': True, 'code': 'listener_health_stale', 'reason_zh': '后台监听心跳已过期，无法核实真实钉钉账号'}
        if not st['external_disk_ok']:
            return {'ok': False, 'read_only': True, 'code': 'external_disk_unavailable', 'reason_zh': '外置存储或数据库身份校验异常'}
        if (not st.get('account_verified')) or (not str(st.get('account_id') or '').strip()):
            return {'ok': False, 'read_only': True, 'code': 'real_account_unverified', 'reason_zh': '缺少真实钉钉账号证据，禁止默认通过'}
        if expected_account_id and str(st.get('account_id')) != str(expected_account_id):
            return {'ok': False, 'read_only': True, 'code': 'account_mismatch', 'reason_zh': '真实钉钉账号与目标任务账号不一致'}
        return {'ok': True, 'read_only': True, 'account_id': str(st.get('account_id'))}

    def verify_session(self, expected_room_id, expected_room_kind=None):
        st = self.collect_readonly_window_state(room_id=expected_room_id)
        if not st['health_fresh']:
            return {'ok': False, 'read_only': True, 'code': 'listener_health_stale', 'reason_zh': '真实钉钉监听状态过期，无法确认当前窗口'}
        if not st['accessibility_trusted']:
            return {'ok': False, 'read_only': True, 'code': 'accessibility_unavailable', 'reason_zh': '真实钉钉辅助功能权限异常'}
        if not st['dingtalk_running']:
            return {'ok': False, 'read_only': True, 'code': 'dingtalk_not_running', 'reason_zh': '未检测到运行中的真实钉钉窗口'}
        if st['window_minimized']:
            return {'ok': False, 'read_only': True, 'code': 'window_minimized', 'reason_zh': '真实钉钉窗口已最小化'}
        if st['non_chat_page']:
            return {'ok': False, 'read_only': True, 'code': 'non_chat_page', 'reason_zh': '真实钉钉当前不在聊天页面，无法核实目标会话'}
        if st['active_room_id'] is None or int(st['active_room_id']) != int(expected_room_id):
            return {'ok': False, 'read_only': True, 'code': 'active_room_mismatch', 'reason_zh': f"真实钉钉当前会话（{st['active_room_id']}）与目标会话（{expected_room_id}）不一致"}
        return {'ok': True, 'read_only': True, 'room_id': int(expected_room_id), 'window_state': st['window_state']}

    def verify_latest_messages(self, room_id, expected_trigger_ids):
        eids = [int(x) for x in (expected_trigger_ids or [])]
        if self.db is not None and eids:
            try:
                max_ev = self.db.execute("SELECT max(id) FROM context_events WHERE room=?", (int(room_id),)).fetchone()[0]
                if max_ev is not None and int(max_ev) > max(eids):
                    return {'ok': False, 'read_only': True, 'code': 'newer_events_present', 'reason_zh': '目标会话已出现更新的消息，需重新核对'}
            except sqlite3.Error:
                return {'ok': False, 'read_only': True, 'code': 'db_check_failed', 'reason_zh': '读取最新消息失败'}
        return {'ok': True, 'read_only': True, 'trigger_event_ids': eids}

    def inspect_input_state(self, room_id):
        st = self.collect_readonly_window_state(room_id=room_id)
        if not st['health_fresh'] or st['non_chat_page']:
            return {'ok': False, 'read_only': True, 'empty': False, 'typing': False, 'code': 'input_box_unverifiable', 'reason_zh': '无法只读核实真实钉钉输入框状态'}
        if st['user_typing']:
            return {'ok': False, 'read_only': True, 'empty': False, 'typing': True, 'code': 'user_typing', 'reason_zh': '检测到用户正在真实钉钉输入'}
        if not st['input_box_present']:
            return {'ok': False, 'read_only': True, 'empty': False, 'typing': False, 'code': 'input_box_not_found', 'reason_zh': '未检测到真实钉钉聊天输入框'}
        if not st['input_box_empty']:
            return {'ok': False, 'read_only': True, 'empty': False, 'typing': False, 'code': 'input_box_not_empty', 'reason_zh': '真实钉钉输入框已有内容，禁止覆盖'}
        return {'ok': True, 'read_only': True, 'empty': True, 'typing': False, 'note': '只读核实真实钉钉输入框为空（未写入）'}

    def preflight_check(self, task):
        return {
            'ok': False,
            'code': 'real_send_locked_in_phase4_r4',
            'reason_zh': '第四阶段第四轮禁止真实发送，钉钉正式发送适配器仅开放只读预检查',
        }

    def submit_once(self, task, body):
        return {
            'ok': False,
            'outcome': 'blocked',
            'real_send': False,
            'code': 'real_send_locked_in_phase4_r4',
            'reason_zh': '真实发送默认锁定关闭，严禁向真实钉钉输入框写入或发送任何内容',
        }

    def verify_echo(self, task, submit_receipt):
        return {'ok': False, 'echo_confirmed': False, 'code': 'real_send_locked_in_phase4_r4'}

    def get_delivery_status(self, task, submit_receipt):
        return {'ok': False, 'status': 'REAL_SEND_DISABLED', 'real_delivery_confirmed': False}

    def cancel_pending(self, task):
        return {'ok': True, 'cancelled': True, 'real_send': False}


class WeComAdapter(SendAdapter):
    """P1-01: Reserved WeCom (企业微信) adapter architecture stub."""
    platform = 'wecom'
    is_simulator = False

    def _reserved(self):
        return {'ok': False, 'code': 'platform_reserved_not_implemented', 'reason_zh': '企业微信平台发送适配器已预留架构，当前版本未启用'}

    def verify_account(self, expected_account_id): return self._reserved()
    def verify_session(self, expected_room_id, expected_room_kind=None): return self._reserved()
    def verify_latest_messages(self, room_id, expected_trigger_ids): return self._reserved()
    def inspect_input_state(self, room_id): return self._reserved()
    def preflight_check(self, task): return self._reserved()
    def submit_once(self, task, body): return self._reserved()
    def verify_echo(self, task, submit_receipt): return self._reserved()
    def get_delivery_status(self, task, submit_receipt): return self._reserved()
    def cancel_pending(self, task): return self._reserved()


class FeishuAdapter(SendAdapter):
    """P1-01: Reserved Feishu (飞书) adapter architecture stub."""
    platform = 'feishu'
    is_simulator = False

    def _reserved(self):
        return {'ok': False, 'code': 'platform_reserved_not_implemented', 'reason_zh': '飞书平台发送适配器已预留架构，当前版本未启用'}

    def verify_account(self, expected_account_id): return self._reserved()
    def verify_session(self, expected_room_id, expected_room_kind=None): return self._reserved()
    def verify_latest_messages(self, room_id, expected_trigger_ids): return self._reserved()
    def inspect_input_state(self, room_id): return self._reserved()
    def preflight_check(self, task): return self._reserved()
    def submit_once(self, task, body): return self._reserved()
    def verify_echo(self, task, submit_receipt): return self._reserved()
    def get_delivery_status(self, task, submit_receipt): return self._reserved()
    def cancel_pending(self, task): return self._reserved()


def get_adapter(platform='dingtalk', *, simulate=True, **kwargs):
    if simulate:
        ad = SimulatorAdapter(**kwargs)
        ad.platform = str(platform or 'dingtalk')
        return ad
    p = str(platform or 'dingtalk').lower()
    if p == 'dingtalk':
        return DingTalkAdapter(**kwargs)
    if p == 'wecom':
        return WeComAdapter()
    if p == 'feishu':
        return FeishuAdapter()
    return DingTalkAdapter(**kwargs)

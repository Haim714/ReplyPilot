#!/usr/bin/env python3
"""
Phase 5 Round 1 (Build 4031 · P0-05, P0-07, P0-08, P0-09):
Unified 12-Method Platform Real-Send Adapter Layer.

Explicitly separates:
  1. SimulationAdapter       -> NEVER writes to real DingTalk (100% isolated simulation)
  2. DingTalkReadOnlyAdapter -> Read-only inspection ONLY (`prepare_message` & `submit_once` HARD BLOCKED)
  3. DingTalkRealSendAdapter -> Controlled DingTalk real-send adapter (gated by independent Phase 5
                                authorization & single-use confirmation token; wraps `dingtalk_send_bridge`)
  4. WeComRealSendAdapter / FeishuRealSendAdapter -> Reserved platform stubs (disabled in Round 1)
"""

import base64
import hashlib
import json
import sqlite3
import subprocess
import time
from pathlib import Path

V4_DIR = Path(__file__).resolve().parent
BRIDGE_BIN = V4_DIR / 'dingtalk_send_bridge'

import send_simulator as SS


def normalize_message_text(text):
    """Normalize line breaks and strip zero-width/BOM characters while preserving ALL meaningful content
    (amounts, dates, names, punctuation, URLs)."""
    s = str(text or '').replace('\r\n', '\n').replace('\r', '\n')
    for ch in ('\u200b', '\u200c', '\u200d', '\ufeff', '\ufffc'):
        s = s.replace(ch, '')
    return s.strip()


def message_text_hash(text):
    return hashlib.sha256(normalize_message_text(text).encode('utf-8')).hexdigest()[:20]


class PlatformSendAdapter:
    """Unified 12-method platform send adapter interface (P0-05)."""

    platform = 'abstract'
    adapter_kind = 'abstract'  # 'simulation' | 'readonly' | 'real' | 'reserved'
    is_simulator = False
    can_real_send = False

    def inspect_capabilities(self): raise NotImplementedError
    def inspect_account(self, expected_account_id=None): raise NotImplementedError
    def inspect_active_session(self, expected_room_id=None, expected_room_kind=None): raise NotImplementedError
    def inspect_visible_tail(self, room_id): raise NotImplementedError
    def inspect_input_box(self, room_id=None): raise NotImplementedError
    def validate_target(self, target_spec): raise NotImplementedError
    def prepare_message(self, target_spec, body): raise NotImplementedError
    def confirm_submission(self, target_spec, body, confirmation): raise NotImplementedError
    def submit_once(self, target_spec, body, confirmation): raise NotImplementedError
    def verify_outgoing_message(self, target_spec, body, pre_snapshot, submit_result): raise NotImplementedError
    def collect_receipt(self, target_spec, submit_result, verify_result): raise NotImplementedError
    def cancel_pending(self, target_spec): raise NotImplementedError
    def safe_restore_composer(self, target_spec, expected_body): return {'ok': False, 'cleared': False, 'code': 'not_supported'}


class SimulationAdapter(PlatformSendAdapter):
    """P0-05: Simulation-only adapter — NEVER touches real DingTalk or real input box."""

    platform = 'dingtalk'
    adapter_kind = 'simulation'
    is_simulator = True
    can_real_send = False

    def __init__(self, *, db=None, account_id=None, active_room_id=None, active_room_kind='direct',
                 anomalies=None, window_number=101, dingtalk_pid=9001):
        self.db = db
        if account_id is None and db is not None:
            import account_guard as _ag
            account_id = _ag.resolve_db_account_id(db)
        self.account_id = str(account_id)
        self.active_room_id = active_room_id
        self.active_room_kind = active_room_kind
        self.anomalies = dict(anomalies or {})
        self.window_number = int(window_number)
        self.dingtalk_pid = int(dingtalk_pid)
        self.prepare_calls = 0
        self.submit_calls = 0
        self.restore_calls = 0
        self.real_input_box_writes = 0
        self.real_messages_sent = 0
        self._prepared_text = None
        self._prepared_room_id = None
        self._prepared_window_number = None
        self._prepared_pid = None
        self.cancelled_tasks = []

    def inspect_capabilities(self):
        return {
            'ok': True, 'platform': self.platform, 'adapter_kind': self.adapter_kind,
            'can_read': True, 'can_prepare': True, 'can_real_send': False,
            'supports_ax_send_button': not bool(self.anomalies.get('send_button_unavailable')),
            'requires_visible_chat_window': True, 'supports_background_silent_send': False,
        }

    def inspect_account(self, expected_account_id=None):
        if expected_account_id is None and self.db is not None:
            import account_guard as _ag
            expected_account_id = _ag.resolve_db_account_id(self.db)
        a = self.anomalies
        if a.get('account_missing') or a.get('real_account_unverified'):
            return {'ok': False, 'account_verified': False, 'code': 'real_account_unverified', 'reason_zh': '缺少可靠当前账号证据'}
        if a.get('account_changed'):
            return {'ok': False, 'account_verified': False, 'code': 'account_changed', 'reason_zh': '当前登录账号与授权账号不一致'}
        if expected_account_id and str(expected_account_id) != self.account_id:
            return {'ok': False, 'account_verified': False, 'code': 'account_mismatch', 'reason_zh': '账号标识不匹配'}
        return {'ok': True, 'account_verified': True, 'account_id': self.account_id, 'dingtalk_pid': self.dingtalk_pid}

    def inspect_active_session(self, expected_room_id=None, expected_room_kind=None):
        a = self.anomalies
        if a.get('dingtalk_exited'):
            return {'ok': False, 'code': 'dingtalk_exited', 'reason_zh': '钉钉未运行'}
        if a.get('accessibility_unavailable'):
            return {'ok': False, 'code': 'accessibility_unavailable', 'reason_zh': '辅助功能权限未授权'}
        if a.get('window_minimized'):
            return {'ok': False, 'code': 'window_minimized', 'reason_zh': '钉钉窗口已最小化'}
        if a.get('non_chat_page'):
            return {'ok': False, 'code': 'non_chat_page', 'reason_zh': '当前不在聊天页面'}
        if a.get('multi_window_unbound') or int(a.get('chat_window_count', 1)) > 1:
            return {'ok': False, 'code': 'multi_window_unbound', 'reason_zh': '存在多个独立聊天窗口且未唯一绑定'}
        eff_rid = a.get('active_room_id')
        if a.get('room_switched'):
            eff_rid = (int(expected_room_id) + 9999) if expected_room_id is not None else -1
        elif eff_rid is None:
            eff_rid = self.active_room_id if self.active_room_id is not None else expected_room_id
        if expected_room_id is not None and (eff_rid is None or int(eff_rid) != int(expected_room_id)):
            return {'ok': False, 'code': 'active_room_mismatch', 'active_room_id': eff_rid, 'reason_zh': '当前打开会话与目标会话不一致'}
        eff_win = int(a.get('session_window_number') or self.window_number)
        return {
            'ok': True, 'active_room_id': eff_rid, 'room_kind': a.get('active_room_kind', self.active_room_kind),
            'window_number': eff_win, 'window_bound': True, 'chat_window_count': 1,
            'dingtalk_pid': int(a.get('session_pid') or self.dingtalk_pid),
        }

    def inspect_visible_tail(self, room_id):
        a = self.anomalies
        if a.get('in_history_browse_mode'):
            return {'ok': False, 'bottom_evidence_trusted': False, 'in_history_browse_mode': True, 'code': 'history_browse_mode', 'reason_zh': '当前正在浏览历史消息'}
        if a.get('bottom_evidence_missing'):
            return {'ok': False, 'bottom_evidence_trusted': False, 'code': 'bottom_evidence_missing', 'reason_zh': '缺少聊天底部可信证据'}
        return {'ok': True, 'bottom_evidence_trusted': True, 'in_history_browse_mode': False, 'room_id': int(room_id)}

    def inspect_input_box(self, room_id=None):
        a = self.anomalies
        if a.get('search_box_misidentified'):
            return {'ok': False, 'input_box_verified': False, 'input_box_empty': False, 'code': 'composer_not_search_box_failed', 'reason_zh': '错误定位到搜索框而非聊天输入框'}
        if a.get('input_box_unreadable') or a.get('input_state') in ('unknown', 'unreadable_unknown', 'not_found'):
            return {'ok': False, 'input_box_verified': False, 'input_box_empty': False, 'code': 'input_box_unverifiable', 'reason_zh': '输入框不可读取或状态未知'}
        if a.get('window_occluded'):
            return {'ok': False, 'input_box_verified': False, 'input_box_empty': False, 'code': 'window_occluded', 'reason_zh': '输入框被其他弹窗遮挡'}
        if a.get('ime_composing'):
            return {'ok': False, 'input_box_verified': True, 'input_box_empty': False, 'ime_composing': True, 'code': 'ime_composing', 'reason_zh': '输入法正在组合输入'}
        if a.get('user_typing'):
            return {'ok': False, 'input_box_verified': True, 'input_box_empty': False, 'user_typing': True, 'code': 'user_typing', 'reason_zh': '用户正在输入'}
        if a.get('input_box_not_empty') or a.get('input_box_text'):
            return {'ok': False, 'input_box_verified': True, 'input_box_empty': False, 'code': 'input_box_not_empty', 'reason_zh': '输入框存在本人未发送草稿'}
        return {
            'ok': True, 'input_box_verified': True, 'input_box_empty': True, 'composer_editable': True,
            'composer_not_search_box': True, 'ime_composing': False, 'user_typing': False,
            'window_number': int(a.get('input_window_number') or self.window_number),
            'dingtalk_pid': int(a.get('input_pid') or self.dingtalk_pid),
            'input_state': 'empty_verified', 'send_button_found': not bool(a.get('send_button_unavailable')),
        }

    def validate_target(self, target_spec):
        rid = int(target_spec['room_id'])
        acct = target_spec.get('account_id')
        r_acc = self.inspect_account(acct)
        if not r_acc.get('ok'):
            return r_acc
        r_ses = self.inspect_active_session(rid, target_spec.get('room_kind'))
        if not r_ses.get('ok'):
            return r_ses
        r_tail = self.inspect_visible_tail(rid)
        if not r_tail.get('ok'):
            return r_tail
        r_inp = self.inspect_input_box(rid)
        if not r_inp.get('ok'):
            return r_inp
        # P0-03 (Build 4032): Strict single-window & PID binding across session and composer sources!
        ses_wn = int(r_ses.get('window_number') or 0)
        inp_wn = int(r_inp.get('window_number') or 0)
        if ses_wn <= 0 or inp_wn <= 0:
            return {'ok': False, 'code': 'window_number_missing', 'reason_zh': '缺少有效的目标聊天窗口编号，禁止发送'}
        if ses_wn != inp_wn:
            return {'ok': False, 'code': 'window_number_conflict', 'reason_zh': f'后台会话窗口编号（{ses_wn}）与实时输入框窗口编号（{inp_wn}）冲突，立即停止发送'}
        ses_pid = int(r_ses.get('dingtalk_pid') or 0)
        inp_pid = int(r_inp.get('dingtalk_pid') or 0)
        if ses_pid > 0 and inp_pid > 0 and ses_pid != inp_pid:
            return {'ok': False, 'code': 'dingtalk_pid_conflict', 'reason_zh': '钉钉进程编号发生冲突或已重启，禁止发送'}
        # P0-02 (Build 4033 · S06): Enforce bound confirmation window_number & dingtalk_pid BEFORE prepare_message!
        exp_wn = int(target_spec.get('expected_window_number') or 0)
        if exp_wn > 0 and ses_wn != exp_wn:
            return {'ok': False, 'code': 'bound_window_number_mismatch', 'reason_zh': f'执行窗口编号（{ses_wn}）与确认绑定窗口编号（{exp_wn}）不一致，严禁写入或发送'}
        exp_pid = int(target_spec.get('expected_dingtalk_pid') or 0)
        eff_pid = ses_pid or inp_pid
        if exp_pid > 0 and eff_pid > 0 and eff_pid != exp_pid:
            return {'ok': False, 'code': 'bound_dingtalk_pid_mismatch', 'reason_zh': f'当前钉钉进程（{eff_pid}）与确认绑定进程（{exp_pid}）不一致，严禁发送'}
        return {'ok': True, 'room_id': rid, 'window_number': ses_wn, 'dingtalk_pid': eff_pid}

    def prepare_message(self, target_spec, body):
        v = self.validate_target(target_spec)
        if not v.get('ok'):
            return v
        self.prepare_calls += 1
        a = self.anomalies
        if a.get('readback_mismatch'):
            return {'ok': False, 'code': 'readback_mismatch', 'reason_zh': '写入输入框后回读正文不一致，已中止发送'}
        self._prepared_text = normalize_message_text(body)
        self._prepared_room_id = int(target_spec['room_id'])
        self._prepared_window_number = int(v['window_number'])
        self._prepared_pid = int(v.get('dingtalk_pid') or self.dingtalk_pid)
        return {
            'ok': True, 'code': 'prepared_ok', 'simulated': True,
            'window_number': self._prepared_window_number, 'dingtalk_pid': self._prepared_pid,
            'readback_match': True,
            'expected_hash': message_text_hash(body), 'readback_hash': message_text_hash(body),
            'written_len': len(self._prepared_text),
        }

    def confirm_submission(self, target_spec, body, confirmation):
        if not confirmation or not confirmation.get('confirmation_id'):
            return {'ok': False, 'code': 'missing_confirmation', 'reason_zh': '缺少有效用户确认记录'}
        if message_text_hash(body) != str(confirmation.get('body_hash') or ''):
            return {'ok': False, 'code': 'confirmation_body_mismatch', 'reason_zh': '确认后正文发生变化，旧确认已失效'}
        if int(target_spec['room_id']) != int(confirmation.get('room_id') or -1):
            return {'ok': False, 'code': 'confirmation_room_mismatch', 'reason_zh': '目标会话与确认会话不一致，旧确认已失效'}
        a = self.anomalies
        if a.get('room_switched_after_write'):
            return {'ok': False, 'code': 'room_switched_after_write', 'reason_zh': '写入后检测到会话切换，立即中止提交'}
        if a.get('user_modified_after_write'):
            return {'ok': False, 'code': 'input_modified_after_write', 'reason_zh': '写入后用户修改了输入框内容，严禁继续自动提交'}
        if a.get('focus_changed_before_send'):
            return {'ok': False, 'code': 'window_focus_changed', 'reason_zh': '发送前窗口焦点发生变化，已停止提交'}
        # P0-03 (Build 4032): Re-check account, active session, window number & PID right before submit!
        r_acc = self.inspect_account(target_spec.get('account_id'))
        if not r_acc.get('ok'):
            return r_acc
        r_ses = self.inspect_active_session(int(target_spec['room_id']), target_spec.get('room_kind'))
        if not r_ses.get('ok'):
            return r_ses
        cur_wn = int(r_ses.get('window_number') or 0)
        cur_pid = int(r_ses.get('dingtalk_pid') or 0)
        if self._prepared_window_number is not None and cur_wn != self._prepared_window_number:
            return {'ok': False, 'code': 'window_number_changed_before_submit', 'reason_zh': f'提交前窗口编号已从 {self._prepared_window_number} 变为 {cur_wn}，严禁提交'}
        exp_wn = int(confirmation.get('bound_window_number') or target_spec.get('expected_window_number') or 0)
        if exp_wn > 0 and cur_wn != exp_wn:
            return {'ok': False, 'code': 'bound_window_number_mismatch', 'reason_zh': f'提交前窗口编号（{cur_wn}）与确认绑定窗口编号（{exp_wn}）不一致，严禁提交'}
        if self._prepared_pid is not None and cur_pid > 0 and cur_pid != self._prepared_pid:
            return {'ok': False, 'code': 'dingtalk_pid_changed_before_submit', 'reason_zh': '提交前钉钉进程已变化，严禁提交'}
        exp_pid = int(confirmation.get('bound_dingtalk_pid') or target_spec.get('expected_dingtalk_pid') or 0)
        if exp_pid > 0 and cur_pid > 0 and cur_pid != exp_pid:
            return {'ok': False, 'code': 'bound_dingtalk_pid_mismatch', 'reason_zh': '提交前钉钉进程与确认绑定进程不一致，严禁提交'}
        return {'ok': True, 'code': 'confirmed_ready', 'window_number': cur_wn, 'dingtalk_pid': cur_pid}

    def safe_restore_composer(self, target_spec, expected_body):
        self.restore_calls += 1
        if self.anomalies.get('user_modified_after_write'):
            return {'ok': False, 'cleared': False, 'code': 'user_modified_preserved', 'reason_zh': '检测到用户已修改输入框，保留内容提醒人工核查'}
        if self._prepared_text is not None and self._prepared_text == normalize_message_text(expected_body):
            self._prepared_text = None
            return {'ok': True, 'cleared': True, 'code': 'safely_restored_empty', 'reason_zh': '确认输入框仍为程序刚刚写入内容且用户未修改，已安全恢复为空'}
        return {'ok': False, 'cleared': False, 'code': 'cannot_verify_unmodified', 'reason_zh': '无法确认输入框未被修改，保留内容不盲目清空'}

    def submit_once(self, target_spec, body, confirmation):
        chk = self.confirm_submission(target_spec, body, confirmation)
        if not chk.get('ok'):
            return {
                'ok': False, 'outcome': 'cancelled', 'simulated': True, 'real_send': False,
                'code': chk.get('code'), 'reason_zh': chk.get('reason_zh'),
            }
        self.submit_calls += 1
        a = self.anomalies
        if a.get('process_crashed_after_submit') or a.get('outcome_unknown'):
            return {
                'ok': False, 'outcome': 'outcome_unknown', 'simulated': True, 'real_send': False,
                'submit_method': 'simulator', 'reason_zh': '提交后进程异常或结果未知，禁止自动重发',
            }
        if a.get('explicit_send_failed'):
            return {
                'ok': False, 'outcome': 'failed', 'simulated': True, 'real_send': False,
                'submit_method': 'simulator', 'reason_zh': '平台明确返回发送失败',
            }
        if a.get('window_closed_after_submit'):
            return {
                'ok': True, 'outcome': 'submitted_window_closed', 'simulated': True, 'real_send': False,
                'submit_method': 'simulator', 'reason_zh': '提交后窗口关闭，需通过回显核实最终结果',
            }
        return {
            'ok': True, 'outcome': 'submitted_once', 'simulated': True, 'real_send': False,
            'submit_method': 'simulator', 'submitted_at_ts': round(time.time(), 2),
        }

    def verify_outgoing_message(self, target_spec, body, pre_snapshot, submit_result):
        a = self.anomalies
        if submit_result.get('outcome') == 'outcome_unknown':
            return {'ok': False, 'final_status': 'OUTCOME_UNKNOWN', 'self_event_id': None, 'reason_zh': '提交结果未知，请人工核实，严禁自动重发'}
        if submit_result.get('outcome') == 'failed' or not submit_result.get('ok'):
            return {'ok': False, 'final_status': 'FAILED', 'self_event_id': None, 'reason_zh': submit_result.get('reason_zh') or '发送明确失败'}
        if a.get('window_closed_after_submit') or a.get('db_unavailable_after_submit') or a.get('no_echo_detected'):
            return {'ok': False, 'final_status': 'OUTCOME_UNKNOWN', 'self_event_id': None, 'reason_zh': '提交后未能可靠核实本人新消息回显，标记为结果未知'}
        if a.get('only_historical_same_body'):
            return {'ok': False, 'final_status': 'OUTCOME_UNKNOWN', 'self_event_id': None, 'reason_zh': '仅匹配到提交前的历史同文消息，未见新增本人尾部消息，标记为结果未知'}
        # Check real DB if a simulated echo event was inserted strictly AFTER pre_snapshot!
        ev_id = None
        if self.db is not None:
            rid = int(target_spec['room_id'])
            pre_max_id = int(pre_snapshot.get('max_event_id') or 0)
            pre_max_pos = pre_snapshot.get('max_position')
            norm_b = normalize_message_text(body)
            try:
                rows = self.db.execute(
                    "SELECT id, position, body, message_key FROM context_events WHERE room=? AND direction='self' AND id>? ORDER BY id DESC LIMIT 10",
                    (rid, pre_max_id),
                ).fetchall()
                for eid, pos, btxt, mkey in rows:
                    if pre_max_pos is not None and pos is not None and int(pos) <= int(pre_max_pos):
                        continue
                    if normalize_message_text(btxt) == norm_b:
                        ev_id = int(eid)
                        break
            except sqlite3.Error:
                return {'ok': False, 'final_status': 'OUTCOME_UNKNOWN', 'self_event_id': None, 'reason_zh': '提交后数据库短暂不可用，结果未知'}
        return {
            'ok': True, 'final_status': 'CONFIRMED_LOCAL', 'self_event_id': ev_id,
            'reason_zh': '已在模拟回执中确认本人消息出现（未触碰真实钉钉）',
        }

    def collect_receipt(self, target_spec, submit_result, verify_result):
        return {
            'platform': self.platform, 'adapter_kind': self.adapter_kind,
            'is_simulated': True, 'real_send': False,
            'final_status': verify_result.get('final_status') or 'OUTCOME_UNKNOWN',
            'self_event_id': verify_result.get('self_event_id'),
            'submit_method': submit_result.get('submit_method') or 'simulator',
            'reason_zh': verify_result.get('reason_zh') or '',
        }

    def cancel_pending(self, target_spec):
        self._prepared_text = None
        self.cancelled_tasks.append(str(target_spec.get('task_id') or ''))
        return {'ok': True, 'cancelled': True}


class DingTalkReadOnlyAdapter(PlatformSendAdapter):
    """P0-05: Strict Read-Only DingTalk Inspector — NEVER writes to input box, NEVER submits!"""

    platform = 'dingtalk'
    adapter_kind = 'readonly'
    is_simulator = False
    can_real_send = False

    def __init__(self, *, db=None, health_dict=None, bridge_bin=None, max_health_age_sec=10.0):
        self.db = db
        self.health_dict = health_dict
        self.bridge_bin = Path(bridge_bin) if bridge_bin else BRIDGE_BIN
        self.max_health_age_sec = float(max_health_age_sec)
        self.real_input_box_writes = 0
        self.real_messages_sent = 0

    def _run_bridge_inspect(self, window_number=None):
        if not self.bridge_bin.is_file():
            return {'ok': False, 'code': 'bridge_missing', 'reason': 'dingtalk_send_bridge_missing'}
        cmd = [str(self.bridge_bin), '--inspect']
        if window_number is not None and int(window_number) > 0:
            cmd += ['--window-number', str(int(window_number))]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=6)
            if p.stdout.strip():
                return json.loads(p.stdout.strip().splitlines()[-1])
            return {'ok': False, 'code': 'bridge_empty_output', 'reason': (p.stderr or '')[:120]}
        except Exception as e:
            return {'ok': False, 'code': 'bridge_exec_error', 'reason': type(e).__name__}

    def _get_live_health(self):
        if isinstance(self.health_dict, dict):
            return dict(self.health_dict)
        import reply_execution as RE
        return RE._load_freshest_health_dict()

    def inspect_capabilities(self):
        b = self._run_bridge_inspect()
        return {
            'ok': True, 'platform': 'dingtalk', 'adapter_kind': self.adapter_kind,
            'can_read': True, 'can_prepare': False, 'can_real_send': False,
            'bridge_available': self.bridge_bin.is_file(),
            'bridge_ok': bool(b.get('ok')),
            'send_button_found': bool(b.get('send_button_found')),
            'send_button_enabled': bool(b.get('send_button_enabled')),
            'composer_editable': bool(b.get('composer_editable')),
            'requires_visible_chat_window': True,
            'supports_background_silent_send': False,
        }

    def inspect_account(self, expected_account_id=None):
        if expected_account_id is None and self.db is not None:
            import account_guard as _ag
            expected_account_id = _ag.resolve_db_account_id(self.db)
        hd = self._get_live_health()
        dt = SS.DingTalkAdapter(db=self.db, health_dict=hd, max_exec_health_age_sec=self.max_health_age_sec)
        st = dt.collect_readonly_window_state(db=self.db, health_dict=hd, for_execution=True)
        if not st.get('health_fresh'):
            return {'ok': False, 'account_verified': False, 'code': 'listener_health_stale', 'reason_zh': '后台监听状态已过期（>10秒），无法核实当前账号'}
        if not st.get('account_verified'):
            return {'ok': False, 'account_verified': False, 'code': 'real_account_unverified', 'reason_zh': f"无法核实当前登录账号（{st.get('account_evidence_source')}）"}
        if expected_account_id and str(st.get('account_id') or '') != str(expected_account_id):
            return {'ok': False, 'account_verified': False, 'code': 'account_mismatch', 'reason_zh': '当前登录账号与目标账号不一致'}
        return {'ok': True, 'account_verified': True, 'account_id': st.get('account_id'), 'source': st.get('account_evidence_source')}

    def inspect_active_session(self, expected_room_id=None, expected_room_kind=None):
        hd = self._get_live_health()
        dt = SS.DingTalkAdapter(db=self.db, health_dict=hd, max_exec_health_age_sec=self.max_health_age_sec)
        st = dt.collect_readonly_window_state(db=self.db, room_id=expected_room_id, health_dict=hd, for_execution=True)
        if not st.get('health_fresh'):
            return {'ok': False, 'code': 'listener_health_stale', 'reason_zh': '后台监听状态已过期'}
        if not st.get('accessibility_trusted'):
            return {'ok': False, 'code': 'accessibility_unavailable', 'reason_zh': '辅助功能权限未授权'}
        if not st.get('dingtalk_running'):
            return {'ok': False, 'code': 'dingtalk_not_running', 'reason_zh': '钉钉未运行'}
        if st.get('window_minimized'):
            return {'ok': False, 'code': 'window_minimized', 'reason_zh': '钉钉窗口已最小化，请先恢复窗口'}
        if st.get('non_chat_page'):
            return {'ok': False, 'code': 'non_chat_page', 'reason_zh': '当前钉钉不在聊天页面'}
        if not st.get('window_bound'):
            return {'ok': False, 'code': 'multi_window_unbound', 'reason_zh': '存在多个聊天窗口且未唯一绑定目标窗口'}
        act_rid = st.get('active_room_id')
        if expected_room_id is not None and (act_rid is None or int(act_rid) != int(expected_room_id)):
            return {'ok': False, 'code': 'active_room_mismatch', 'active_room_id': act_rid, 'reason_zh': '当前打开的钉钉会话与目标会话不一致，请先在钉钉中打开目标会话'}
        return {
            'ok': True, 'active_room_id': act_rid, 'window_bound': True,
            'window_number': int(hd.get('window_number') or 0),
            'dingtalk_pid': int(hd.get('dingtalk_pid') or 0),
        }

    def inspect_visible_tail(self, room_id):
        hd = self._get_live_health()
        dt = SS.DingTalkAdapter(db=self.db, health_dict=hd, max_exec_health_age_sec=self.max_health_age_sec)
        st = dt.collect_readonly_window_state(db=self.db, room_id=room_id, health_dict=hd, for_execution=True)
        if st.get('in_history_browse_mode'):
            return {'ok': False, 'bottom_evidence_trusted': False, 'code': 'history_browse_mode', 'reason_zh': '当前正在浏览历史消息，请回到底部后再确认发送'}
        if not st.get('bottom_evidence_trusted'):
            return {'ok': False, 'bottom_evidence_trusted': False, 'code': 'bottom_evidence_missing', 'reason_zh': '未能确认聊天位于最新消息底部'}
        return {'ok': True, 'bottom_evidence_trusted': True, 'visible_tail_event_id': st.get('visible_tail_event_id'), 'latest_db_event_id': st.get('latest_db_event_id')}

    def inspect_input_box(self, room_id=None):
        b = self._run_bridge_inspect()
        if not b.get('ok'):
            return {'ok': False, 'input_box_verified': False, 'input_box_empty': False, 'code': b.get('code') or 'bridge_failed', 'reason': str(b.get('reason') or ''), 'reason_zh': f"输入框只读核查失败（{b.get('code')}）"}
        if b.get('minimized') and int(b.get('visible_windows') or 0) == 0:
            return {'ok': False, 'input_box_verified': False, 'input_box_empty': False, 'code': 'window_minimized', 'reason_zh': '钉钉窗口已最小化'}
        if not b.get('window_bound') or not b.get('composer_found'):
            return {'ok': False, 'input_box_verified': False, 'input_box_empty': False, 'code': 'composer_not_bound', 'reason_zh': '未能唯一绑定目标聊天窗口输入框'}
        if b.get('ime_composing'):
            return {'ok': False, 'input_box_verified': True, 'input_box_empty': False, 'ime_composing': True, 'code': 'ime_composing', 'reason_zh': '检测到输入法正在组合输入'}
        if not b.get('input_box_verified') or b.get('input_state') in ('unknown', 'unreadable_unknown', 'not_found'):
            return {'ok': False, 'input_box_verified': False, 'input_box_empty': False, 'code': 'input_box_unverifiable', 'reason_zh': '输入框正文不可读取，禁止盲目写入'}
        if not b.get('input_box_empty'):
            return {'ok': False, 'input_box_verified': True, 'input_box_empty': False, 'code': 'input_box_not_empty', 'reason_zh': '输入框存在本人未发送内容，严禁覆盖'}
        return {
            'ok': True, 'input_box_verified': True, 'input_box_empty': True,
            'window_number': int(b.get('window_number') or 0),
            'dingtalk_pid': int(b.get('dingtalk_pid') or 0),
            'composer_editable': bool(b.get('composer_editable')),
            'composer_not_search_box': bool(b.get('composer_not_search_box')),
            'send_button_found': bool(b.get('send_button_found')),
            'send_button_enabled': bool(b.get('send_button_enabled')),
            'active': bool(b.get('active')),
            'occluded': int(b.get('occluded') or 0),
            'input_state': str(b.get('input_state') or 'empty_verified'),
        }

    def validate_target(self, target_spec):
        rid = int(target_spec['room_id'])
        acct = target_spec.get('account_id')
        r_acc = self.inspect_account(acct)
        if not r_acc.get('ok'):
            return r_acc
        r_ses = self.inspect_active_session(rid, target_spec.get('room_kind'))
        if not r_ses.get('ok'):
            return r_ses
        r_tail = self.inspect_visible_tail(rid)
        if not r_tail.get('ok'):
            return r_tail
        r_inp = self.inspect_input_box(rid)
        if not r_inp.get('ok'):
            return r_inp
        if int(r_inp.get('occluded') or 0) > 0 and not r_inp.get('send_button_enabled'):
            return {'ok': False, 'code': 'window_occluded', 'reason_zh': '目标窗口被其他窗口遮挡，请先露出钉钉聊天窗口'}
        # P0-03 (Build 4032): Strict single-window & PID agreement across session health and live bridge!
        ses_wn = int(r_ses.get('window_number') or 0)
        inp_wn = int(r_inp.get('window_number') or 0)
        if ses_wn > 0 and inp_wn > 0 and ses_wn != inp_wn:
            return {'ok': False, 'code': 'window_number_conflict', 'reason_zh': f'后台会话窗口编号（{ses_wn}）与实时输入框窗口编号（{inp_wn}）不一致，严禁写入或发送'}
        eff_wn = inp_wn if inp_wn > 0 else ses_wn
        if eff_wn <= 0:
            return {'ok': False, 'code': 'window_number_missing', 'reason_zh': '无法获取唯一目标聊天窗口编号，严禁写入或发送'}
        ses_pid = int(r_ses.get('dingtalk_pid') or 0)
        inp_pid = int(r_inp.get('dingtalk_pid') or 0)
        if ses_pid > 0 and inp_pid > 0 and ses_pid != inp_pid:
            return {'ok': False, 'code': 'dingtalk_pid_conflict', 'reason_zh': '钉钉进程编号前后不一致，已中止发送'}
        eff_pid = inp_pid or ses_pid
        # P0-02 (Build 4033 · S06): Enforce bound confirmation window_number & dingtalk_pid BEFORE prepare_message!
        exp_wn = int(target_spec.get('expected_window_number') or 0)
        if exp_wn > 0 and eff_wn != exp_wn:
            return {'ok': False, 'code': 'bound_window_number_mismatch', 'reason_zh': f'当前窗口编号（{eff_wn}）与确认绑定窗口编号（{exp_wn}）不一致，严禁写入或发送'}
        exp_pid = int(target_spec.get('expected_dingtalk_pid') or 0)
        if exp_pid > 0 and eff_pid > 0 and eff_pid != exp_pid:
            return {'ok': False, 'code': 'bound_dingtalk_pid_mismatch', 'reason_zh': '当前钉钉进程与确认绑定进程不一致，严禁发送'}
        return {
            'ok': True, 'room_id': rid,
            'window_number': eff_wn,
            'dingtalk_pid': eff_pid,
            'send_button_enabled': bool(r_inp.get('send_button_enabled')),
            'active': bool(r_inp.get('active')),
        }

    def prepare_message(self, target_spec, body):
        return {'ok': False, 'code': 'readonly_adapter_no_write', 'reason_zh': '只读适配器禁止写入真实钉钉输入框'}

    def confirm_submission(self, target_spec, body, confirmation):
        return {'ok': False, 'code': 'readonly_adapter_no_send', 'reason_zh': '只读适配器禁止执行真实发送'}

    def submit_once(self, target_spec, body, confirmation):
        return {'ok': False, 'outcome': 'blocked', 'real_send': False, 'code': 'readonly_adapter_no_send', 'reason_zh': '只读适配器严禁发送真实消息'}

    def verify_outgoing_message(self, target_spec, body, pre_snapshot, submit_result):
        return {'ok': False, 'final_status': 'BLOCKED', 'code': 'readonly_adapter_no_send'}

    def collect_receipt(self, target_spec, submit_result, verify_result):
        return {'platform': 'dingtalk', 'adapter_kind': 'readonly', 'is_simulated': False, 'real_send': False, 'final_status': 'BLOCKED'}

    def cancel_pending(self, target_spec):
        return {'ok': True, 'cancelled': True}


class DingTalkRealSendAdapter(DingTalkReadOnlyAdapter):
    """P0-05, P0-08, P0-09: Controlled DingTalk Real-Send Adapter.
    Requires explicit independent Phase 5 authorization + single-use user confirmation token.
    Uses `dingtalk_send_bridge` (targeted AX composer write -> readback verify -> single submit)
    and verifies actual outgoing `self` message appearance in formal DB via normal listener path."""

    adapter_kind = 'real'
    is_simulator = False
    can_real_send = True

    def __init__(self, *, db=None, health_dict=None, bridge_bin=None, max_health_age_sec=10.0,
                 allow_enter_fallback=False, echo_wait_timeout_sec=8.0, echo_poll_interval_sec=0.5):
        super().__init__(db=db, health_dict=health_dict, bridge_bin=bridge_bin, max_health_age_sec=max_health_age_sec)
        self.allow_enter_fallback = bool(allow_enter_fallback)
        self.echo_wait_timeout_sec = float(echo_wait_timeout_sec)
        self.echo_poll_interval_sec = float(echo_poll_interval_sec)
        self._last_window_number = 0
        self._last_dingtalk_pid = 0

    def inspect_capabilities(self):
        cap = super().inspect_capabilities()
        cap['can_prepare'] = bool(cap.get('bridge_available'))
        cap['can_real_send'] = bool(cap.get('bridge_available'))
        cap['allow_enter_fallback'] = self.allow_enter_fallback
        return cap

    def _run_bridge_cmd(self, args):
        if not self.bridge_bin.is_file():
            return {'ok': False, 'code': 'bridge_missing', 'reason': 'dingtalk_send_bridge_missing'}
        try:
            p = subprocess.run([str(self.bridge_bin)] + list(args), capture_output=True, text=True, timeout=8)
            if p.stdout.strip():
                return json.loads(p.stdout.strip().splitlines()[-1])
            return {'ok': False, 'code': 'bridge_empty_output', 'reason': (p.stderr or '')[:120]}
        except subprocess.TimeoutExpired:
            return {'ok': False, 'code': 'bridge_timeout', 'outcome': 'outcome_unknown', 'reason': 'bridge_timeout'}
        except Exception as e:
            return {'ok': False, 'code': 'bridge_exec_error', 'reason': type(e).__name__}

    def prepare_message(self, target_spec, body):
        v = self.validate_target(target_spec)
        if not v.get('ok'):
            return v
        wnum = int(v.get('window_number') or 0)
        b64 = base64.b64encode(str(body).encode('utf-8')).decode('ascii')
        args = ['--prepare-write', '--expected-text-b64', b64, '--window-number', str(wnum)]
        res = self._run_bridge_cmd(args)
        if res.get('ok') and res.get('readback_match'):
            self.real_input_box_writes += 1
            self._last_window_number = int(res.get('window_number') or wnum)
            self._last_dingtalk_pid = int(res.get('dingtalk_pid') or v.get('dingtalk_pid') or 0)
            return res
        return {
            'ok': False,
            'code': str(res.get('code') or 'prepare_write_failed'),
            'reason_zh': f"输入框安全写入或回读比对未通过（{res.get('code')}），已停止提交",
            'bridge': res,
        }

    def confirm_submission(self, target_spec, body, confirmation):
        if not confirmation or not confirmation.get('confirmation_id'):
            return {'ok': False, 'code': 'missing_confirmation', 'reason_zh': '缺少有效人工确认凭证'}
        if message_text_hash(body) != str(confirmation.get('body_hash') or ''):
            return {'ok': False, 'code': 'confirmation_body_mismatch', 'reason_zh': '最终正文与用户确认版本不一致'}
        if int(target_spec['room_id']) != int(confirmation.get('room_id') or -1):
            return {'ok': False, 'code': 'confirmation_room_mismatch', 'reason_zh': '目标会话与用户确认会话不一致'}
        r_acc = self.inspect_account(str(target_spec.get('account_id') or 'default'))
        if not r_acc.get('ok'):
            return r_acc
        r_ses = self.inspect_active_session(int(target_spec['room_id']), target_spec.get('room_kind'))
        if not r_ses.get('ok'):
            return r_ses
        ses_wn = int(r_ses.get('window_number') or 0)
        if self._last_window_number <= 0:
            return {'ok': False, 'code': 'window_number_missing', 'reason_zh': '缺少已绑定写入窗口编号，严禁提交'}
        if ses_wn <= 0 or ses_wn != self._last_window_number:
            return {'ok': False, 'code': 'window_number_conflict', 'reason_zh': f'提交前会话窗口编号（{ses_wn}）与写入窗口编号（{self._last_window_number}）不一致，立即中止'}
        exp_wn = int(confirmation.get('bound_window_number') or target_spec.get('expected_window_number') or 0)
        if exp_wn > 0 and ses_wn != exp_wn:
            return {'ok': False, 'code': 'bound_window_number_mismatch', 'reason_zh': f'提交前窗口编号（{ses_wn}）与确认绑定窗口编号（{exp_wn}）不一致，立即中止'}
        ses_pid = int(r_ses.get('dingtalk_pid') or 0)
        if self._last_dingtalk_pid > 0 and ses_pid > 0 and ses_pid != self._last_dingtalk_pid:
            return {'ok': False, 'code': 'dingtalk_pid_changed_before_submit', 'reason_zh': '提交前钉钉进程已重启，严禁提交'}
        exp_pid = int(confirmation.get('bound_dingtalk_pid') or target_spec.get('expected_dingtalk_pid') or 0)
        if exp_pid > 0 and ses_pid > 0 and ses_pid != exp_pid:
            return {'ok': False, 'code': 'bound_dingtalk_pid_mismatch', 'reason_zh': '提交前钉钉进程与确认绑定进程不一致，立即中止'}
        return {'ok': True, 'code': 'confirmed_ready', 'window_number': self._last_window_number, 'dingtalk_pid': self._last_dingtalk_pid}

    def safe_restore_composer(self, target_spec, expected_body):
        if self._last_window_number <= 0:
            return {'ok': False, 'cleared': False, 'code': 'window_number_missing'}
        b64 = base64.b64encode(str(expected_body).encode('utf-8')).decode('ascii')
        return self._run_bridge_cmd(['--safe-clear-prepared', '--window-number', str(self._last_window_number), '--expected-text-b64', b64])

    def submit_once(self, target_spec, body, confirmation):
        chk = self.confirm_submission(target_spec, body, confirmation)
        if not chk.get('ok'):
            return {'ok': False, 'outcome': 'cancelled', 'real_send': False, 'code': chk.get('code'), 'reason_zh': chk.get('reason_zh')}
        wnum = int(chk.get('window_number') or self._last_window_number or 0)
        b64 = base64.b64encode(str(body).encode('utf-8')).decode('ascii')
        args = ['--submit-prepared', '--expected-text-b64', b64]
        if wnum > 0:
            args += ['--window-number', str(wnum)]
        if self.allow_enter_fallback:
            args.append('--allow-enter-fallback')
        res = self._run_bridge_cmd(args)
        if res.get('code') == 'bridge_timeout':
            return {
                'ok': False, 'outcome': 'outcome_unknown', 'real_send': True,
                'code': 'bridge_timeout', 'submit_method': 'unknown',
                'reason_zh': '提交动作执行超时，结果未知，严禁自动重试',
            }
        if res.get('ok') and res.get('code') == 'submitted_once':
            self.real_messages_sent += 1
            return {
                'ok': True, 'outcome': 'submitted_once', 'real_send': True,
                'submit_method': str(res.get('submit_method') or 'ax_send_button'),
                'submitted_at_ts': round(time.time(), 2),
                'window_number': int(res.get('window_number') or wnum),
                'dingtalk_pid': int(res.get('dingtalk_pid') or 0),
            }
        return {
            'ok': False, 'outcome': 'failed', 'real_send': False,
            'code': str(res.get('code') or 'submit_failed'),
            'reason_zh': f"发送提交未执行（{res.get('code')}）",
            'bridge': res,
        }

    def verify_outgoing_message(self, target_spec, body, pre_snapshot, submit_result):
        """P0-09: Wait for normal listener pipeline to capture new `self` message strictly AFTER pre_snapshot!
        NEVER inserts draft directly into `events` and NEVER matches pre-existing historical same-body events!"""
        if submit_result.get('outcome') == 'outcome_unknown':
            return {'ok': False, 'final_status': 'OUTCOME_UNKNOWN', 'self_event_id': None, 'reason_zh': '发送提交结果未知，请人工核实，禁止自动重发'}
        if not submit_result.get('ok'):
            return {'ok': False, 'final_status': 'FAILED', 'self_event_id': None, 'reason_zh': submit_result.get('reason_zh') or '真实发送失败'}
        if self.db is None:
            return {'ok': False, 'final_status': 'OUTCOME_UNKNOWN', 'self_event_id': None, 'reason_zh': '无数据库连接，无法核实本人新消息入库'}

        rid = int(target_spec['room_id'])
        pre_max_id = int(pre_snapshot.get('max_event_id') or 0)
        pre_max_pos = pre_snapshot.get('max_position')
        norm_b = normalize_message_text(body)
        deadline = time.time() + self.echo_wait_timeout_sec

        while True:
            try:
                rows = self.db.execute(
                    """SELECT id, position, body, message_key, sent_at, captured_at
                       FROM context_events
                       WHERE room=? AND direction='self' AND id>?
                       ORDER BY id DESC LIMIT 12""",
                    (rid, pre_max_id),
                ).fetchall()
                for eid, pos, btxt, mkey, sent_at, cap_at in rows:
                    if pre_max_pos is not None and pos is not None and int(pos) <= int(pre_max_pos):
                        continue
                    if normalize_message_text(btxt) == norm_b:
                        return {
                            'ok': True, 'final_status': 'CONFIRMED_LOCAL',
                            'self_event_id': int(eid),
                            'platform_message_key': str(mkey or ''),
                            'position': pos,
                            'captured_at': str(cap_at or ''),
                            'reason_zh': '已在钉钉聊天中确认发送记录（本地本人消息已入库，不代表对方已读）。',
                        }
            except sqlite3.Error:
                return {'ok': False, 'final_status': 'OUTCOME_UNKNOWN', 'self_event_id': None, 'reason_zh': '提交后数据库短暂不可用，标记结果未知并禁止重发'}
            if time.time() >= deadline:
                break
            time.sleep(self.echo_poll_interval_sec)

        return {
            'ok': False, 'final_status': 'OUTCOME_UNKNOWN', 'self_event_id': None,
            'reason_zh': '发送动作已提交但超时未在聊天区域检测到新增本人消息，标记为结果未知，请人工核查（禁止自动重发）。',
        }

    def collect_receipt(self, target_spec, submit_result, verify_result):
        return {
            'platform': 'dingtalk', 'adapter_kind': 'real',
            'is_simulated': False, 'real_send': bool(submit_result.get('real_send')),
            'final_status': verify_result.get('final_status') or 'OUTCOME_UNKNOWN',
            'self_event_id': verify_result.get('self_event_id'),
            'platform_message_key': verify_result.get('platform_message_key') or '',
            'submit_method': submit_result.get('submit_method') or '',
            'reason_zh': verify_result.get('reason_zh') or '',
        }


class WeComRealSendAdapter(PlatformSendAdapter):
    platform = 'wecom'
    adapter_kind = 'reserved'
    def _res(self): return {'ok': False, 'code': 'platform_reserved_not_implemented', 'reason_zh': '企业微信真实发送适配器仅预留架构，本轮未开放'}
    def inspect_capabilities(self): return self._res()
    def inspect_account(self, expected_account_id='default'): return self._res()
    def inspect_active_session(self, expected_room_id=None, expected_room_kind=None): return self._res()
    def inspect_visible_tail(self, room_id): return self._res()
    def inspect_input_box(self, room_id=None): return self._res()
    def validate_target(self, target_spec): return self._res()
    def prepare_message(self, target_spec, body): return self._res()
    def confirm_submission(self, target_spec, body, confirmation): return self._res()
    def submit_once(self, target_spec, body, confirmation): return self._res()
    def verify_outgoing_message(self, target_spec, body, pre_snapshot, submit_result): return self._res()
    def collect_receipt(self, target_spec, submit_result, verify_result): return self._res()
    def cancel_pending(self, target_spec): return self._res()


class FeishuRealSendAdapter(WeComRealSendAdapter):
    platform = 'feishu'
    def _res(self): return {'ok': False, 'code': 'platform_reserved_not_implemented', 'reason_zh': '飞书真实发送适配器仅预留架构，本轮未开放'}

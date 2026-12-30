"""Phase 6 Comprehensive Automated Verification Suite (Build 4048).

Tests P0-01..P0-06 and P1-01..P1-06 strictly on isolated temp/in-memory databases.
Zero real messages sent, zero paid API calls, zero mutations to the official DB.
"""
import datetime
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import ai_assistant as ai
import auto_sync
import autopilot
import background_ops as ops
import build_version as bv
import db_resilience as dbr
import dm_modes as modes
import draft_session as ds
import inbox_pipeline as inbox
import message_ledger as ml


# 逻辑增量 4062/4063: deterministic AX bottom probe stub scoped strictly to module lifecycle (NEVER mutates on import!).
def _test_independent_bottom_probe(expected_room_title=None):
    return {'ok': True, 'independent_bottom_evidence': True, 'reason': 'test_ax_content_bottom_geometry',
            'jump_hint': False, 'has_content_geometry': True, 'at_bottom_geometry': True,
            'room': expected_room_title or ''}

import personal_rules as dm
import background_sync as _bgs_test
_PROBE_PATCHER = None


def setUpModule():
    global _PROBE_PATCHER
    _PROBE_PATCHER = patch.object(_bgs_test, 'independent_bottom_probe', _test_independent_bottom_probe)
    _PROBE_PATCHER.start()


def tearDownModule():
    global _PROBE_PATCHER
    if _PROBE_PATCHER is not None:
        _PROBE_PATCHER.stop()
        _PROBE_PATCHER = None


class TestP001KeychainAndAIState(unittest.TestCase):
    def setUp(self):
        import scoped_reply as sr
        import verify_scoped_reply as fixture
        self.sr = sr
        fixture.Scoped.setUp(self)
        self.rows = fixture.Scoped._test_grant(self)
        self.assertEqual(
            sr.configure(
                self.db, 1, 2, minutes=60, confirmed=True, natural_author=11,
                confirm_natural=True, persistent=True, test_receipt=1, dingtalk_pid=9001,
            ),
            'enabled_future_only',
        )
        sr.observe_baseline(self.db, self.h, '测试联系人甲', self.rows)
        self.scope = ds.binding(self.db)
        self.identity = ds._identity(self.db, self.scope)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        p = patch.multiple(
            ds, _session=None, _attempted=None, _keychain_blocked=None,
            _retry_count=0, _next_retry_at=None, _retries_exhausted=False,
            _pending_recovery_trigger=None, _last_accounted_session=None,
            _last_error='', _last_error_at=None, _last_recovery_at=None,
            _last_runtime_error='', _last_runtime_error_at=None,
            _last_wall_ts=None, _last_uptime_ts=None, _last_dingtalk_pid=None,
            HERE=root, REQUEST=root / 'request',
        )
        p.start()
        self.addCleanup(p.stop)
        p2 = patch.object(ds, 'Session')
        self.session = p2.start()
        self.addCleanup(p2.stop)
        p3 = patch.dict(ds.os.environ, {'XINJIAN_NO_KEYCHAIN': '0'})
        p3.start()
        self.addCleanup(p3.stop)
        self.stub = self.session.return_value
        self.stub.configure_mock(scope=self.scope, identity=self.identity, restore=True, status='restoring', remember=False)
        self.stub.proc.poll.return_value = None

    def test_10_ai_service_states_and_backoff(self):
        self.assertEqual(len(ds.AI_SERVICE_STATES), 10)
        self.assertTrue(ds._remember(self.db, self.scope, self.identity))
        t0 = 1800000000.0
        self.assertEqual(ds.poll(self.db, now_ts=t0), 'restoring')
        self.assertEqual(ds.status_detail(self.db)['ai_service_state'], 'restoring')
        self.session.assert_called_once_with(self.scope, self.identity, restore=True)

        # Simulate Keychain locked (-25308): immediate polls MUST NOT loop!
        self.stub.status = 'unavailable:-25308'
        self.stub.proc.poll.return_value = 1
        for i in range(6):
            ds.poll(self.db, now_ts=t0 + i + 1)
        self.assertEqual(self.session.call_count, 1)
        det = ds.status_detail(self.db)
        self.assertEqual(det['ai_service_state'], 'keychain_locked')
        self.assertEqual(det['keychain_state'], 'locked')

        # After first backoff (30s) elapses -> 2nd silent restore attempt (NEVER interactive!)
        next_stub = Mock(scope=self.scope, identity=self.identity, restore=True, status='restoring', remember=False, had_choice=False)
        next_stub.proc.poll.return_value = None
        self.session.return_value = next_stub
        ds.poll(self.db, now_ts=t0 + 35.0)
        self.assertEqual(self.session.call_count, 2)
        self.assertTrue(self.session.call_args.kwargs.get('restore'))

        # Simulate ready -> then network error -> then recovery trigger
        next_stub.status = 'ready'
        ds.poll(self.db, now_ts=t0 + 36.0)
        self.assertEqual(ds.status_detail(self.db)['ai_service_state'], 'ready')
        ds.record_runtime_outcome(ok=False, error_code='network_error')
        self.assertEqual(ds.status_detail(self.db)['ai_service_state'], 'network_error')
        ds.record_runtime_outcome(ok=False, error_code='model_unavailable')
        self.assertEqual(ds.status_detail(self.db)['ai_service_state'], 'model_error')
        ds.record_runtime_outcome(ok=False, error_code='rate_limit')
        self.assertEqual(ds.status_detail(self.db)['ai_service_state'], 'temporarily_unavailable')
        ds.record_runtime_outcome(ok=True)
        self.assertEqual(ds.status_detail(self.db)['ai_service_state'], 'ready')

        # Revoke cloud consent -> revoked state
        inbox.set_consent(self.db, False)
        ds.poll(self.db, now_ts=t0 + 40.0)
        self.assertEqual(ds.status_detail(self.db)['ai_service_state'], 'revoked')

    def test_sleep_wake_and_pid_change_trigger_silent_recovery(self):
        self.assertTrue(ds._remember(self.db, self.scope, self.identity))
        t0 = 1800001000.0
        ds.poll(self.db, dingtalk_pid=9001, now_ts=t0)
        self.stub.status = 'unavailable:-25308'
        self.stub.proc.poll.return_value = 1
        ds.poll(self.db, dingtalk_pid=9001, now_ts=t0 + 1)
        self.assertEqual(self.session.call_count, 1)
        # Wall-clock jump of 25s while uptime only advanced 1s -> genuine Mac sleep/wake!
        next_stub = Mock(scope=self.scope, identity=self.identity, restore=True, status='restoring', remember=False, had_choice=False)
        next_stub.proc.poll.return_value = None
        self.session.return_value = next_stub
        ds.poll(self.db, dingtalk_pid=9001, now_ts=t0 + 25.0, uptime_ts=t0 + 2.0)
        self.assertEqual(self.session.call_count, 2)

    def test_p001_rework_all_7_restore_failure_and_cap_scenarios(self):
        self.assertTrue(ds._remember(self.db, self.scope, self.identity))
        t0 = 1800010000.0
        launched = []

        def make_fail_stub(*args, **kwargs):
            s = Mock(scope=self.scope, identity=self.identity, restore=kwargs.get('restore', False),
                     status='unavailable:-25293', remember=False, had_choice=False)
            s.proc.poll.return_value = 1
            launched.append(s)
            return s

        self.session.side_effect = make_fail_stub
        # 1) Initial attempt fails with -25293
        ds.poll(self.db, now_ts=t0, uptime_ts=t0)
        self.assertEqual(len(launched), 1)
        # Account failure on next poll
        ds.poll(self.db, now_ts=t0 + 2.0, uptime_ts=t0 + 2.0)
        det1 = ds.status_detail(self.db, now_ts=t0 + 2.0)
        self.assertEqual(det1['retry_count'], 1)
        self.assertIsNotNone(det1['next_retry_at'])
        self.assertGreater(det1['next_retry_at'], t0 + 2.0)
        self.assertTrue(det1['needs_user_action'])
        self.assertEqual(det1['ai_service_state'], 'user_confirmation_required')

        # 2) Normal poll delay > 15s (wall_delta=30, uptime_delta=30 -> sleep_gap=0) MUST NOT trigger sleep_wake!
        ds.poll(self.db, now_ts=t0 + 32.0, uptime_ts=t0 + 32.0)
        self.assertEqual(len(launched), 1, 'Normal >15s poll delay must NEVER fake sleep_wake!')

        # 3) Simulate genuine sleep/wake followed by 10 rapid failure polls over 73s (exact GPT repro!)
        ds.notify_recovery_trigger('sleep_wake', now_ts=t0 + 40.0)
        for step in range(1, 12):
            cur_t = t0 + 40.0 + step * 7.0
            ds.poll(self.db, now_ts=cur_t, uptime_ts=cur_t)
        # Must hit MAX_ACL_RETRIES (2) and STOP completely — NEVER 10 launches!
        self.assertEqual(len(launched), 2, f'Infinite loop regression: launched {len(launched)} times!')
        det_cap = ds.status_detail(self.db, now_ts=t0 + 120.0)
        self.assertEqual(det_cap['retry_count'], 2)
        self.assertTrue(det_cap['retries_exhausted'])
        self.assertIsNone(det_cap['next_retry_at'])
        self.assertTrue(det_cap['needs_user_action'])
        self.assertEqual(det_cap['ai_service_state'], 'user_confirmation_required')

        # 4) Even after 30 minutes of further polls, retries stay stopped until explicit user unlock!
        for step in range(1, 10):
            cur_t = t0 + 120.0 + step * 200.0
            ds.poll(self.db, now_ts=cur_t, uptime_ts=cur_t)
        self.assertEqual(len(launched), 2)

        # 5) Restore timeout (>12s hung in 'restoring') must surface needs_user_action + dm_modes unlock button
        hung = Mock(scope=self.scope, identity=self.identity, restore=True, status='restoring', remember=False, had_choice=False)
        hung.proc.poll.return_value = None
        ds._session = hung
        ds._last_attempt_at = t0 + 2000.0
        det_to = ds.status_detail(self.db, now_ts=t0 + 2015.0)
        self.assertTrue(det_to['needs_user_action'])
        self.assertEqual(det_to['ai_service_state'], 'user_confirmation_required')
        ov = modes.compute_runtime_overview(self.db, {
            'heartbeat': time.time(), 'storage_ok': True, 'state': 'ok',
            'draft_access': 'restoring', 'draft_access_detail': dict(det_to, last_attempt_at=time.time() - 20.0),
        })
        self.assertTrue(ov['gpt_needs_keychain'])
        self.assertFalse(ov['gpt_restoring'])

        # 6) Explicit user unlock confirmation -> recovers cleanly to ready, clears retry_count, sets last_recovery_at!
        ok_stub = Mock(scope=self.scope, identity=self.identity, restore=False, status='ready', remember=True, had_choice=False)
        ok_stub.proc.poll.return_value = None
        self.session.side_effect = None
        self.session.return_value = ok_stub
        ds.REQUEST.write_text(self.scope[2])
        self.assertEqual(ds.poll(self.db, now_ts=t0 + 2100.0, uptime_ts=t0 + 2100.0), 'ready')
        det_ok = ds.status_detail(self.db, now_ts=t0 + 2100.0)
        self.assertEqual(det_ok['ai_service_state'], 'ready')
        self.assertEqual(det_ok['retry_count'], 0)
        self.assertFalse(det_ok['needs_user_action'])
        self.assertIsNotNone(det_ok['last_recovery_at'])
        self.assertTrue(ds._saved(self.db, self.identity))

    def test_p005_03_no_cross_room_consent_leak_and_once_stays_once(self):
        # Record a remembered consent on a DIFFERENT room (room 999) with the same epoch/model/endpoint
        with self.db:
            self.db.execute('''CREATE TABLE IF NOT EXISTS draft_resume_consent(
                grant_id TEXT PRIMARY KEY,room INTEGER NOT NULL,person INTEGER NOT NULL,author INTEGER NOT NULL,
                receipt INTEGER NOT NULL,revision TEXT NOT NULL,epoch REAL NOT NULL,model TEXT NOT NULL,endpoint TEXT NOT NULL)''')
            self.db.execute(
                'INSERT INTO draft_resume_consent VALUES(?,?,?,?,?,?,?,?,?)',
                ('other-grant', 999, 99, 99, 0, 'rev-x', self.identity[6], self.identity[7], self.identity[8]),
            )
        # Room 1 must NOT silently inherit Room 999's remembered consent!
        ds.poll(self.db, now_ts=1800002000.0)
        self.assertFalse(ds._saved(self.db, self.identity))
        self.session.assert_not_called()

        # Explicit 'once' choice must NEVER be upgraded to permanent
        ds._set_room_pref_locked(self.db, 1, 'once')
        self.db.commit()
        ds.poll(self.db, now_ts=1800002005.0)
        self.assertFalse(ds._saved(self.db, self.identity))

        # 3 simulated restarts after explicit remember -> stays remembered & restores cleanly
        self.assertTrue(ds._remember(self.db, self.scope, self.identity))
        for cycle in range(3):
            ds._session = None
            ds._attempted = None
            self.stub.status = 'ready'
            self.stub.proc.poll.return_value = None
            self.assertEqual(ds.poll(self.db, now_ts=1800002100.0 + cycle * 5), 'ready')
            self.assertTrue(ds._saved(self.db, self.identity))


class TestP002ModelParser100Cases(unittest.TestCase):
    def test_100_synthetic_model_response_cases(self):
        valid_cases = []
        invalid_cases = []

        # 1..20: Clean direct JSON variants (string summary, dict summary, unicode, emoji, quotes, escaped braces)
        for i in range(1, 21):
            if i % 2 == 0:
                obj = {'summary': f'主题{i}：正常沟通', 'intent_code': 'general_inquiry', 'urgency_code': 'normal',
                       'reply_advice_code': 'reply_soon', 'draft_text': f'收到，第{i}件事我先看一下，稍后回你👍'}
            else:
                obj = {'summary': {'one_line': f'沟通事项{i}', 'discussing': f'议题{i}', 'unresolved': ''},
                       'intent_code': 'casual_chat', 'urgency_code': 'later',
                       'reply_advice_code': 'reply_later', 'draft_text': f'好的“收到”第{i}条，没问题！'}
            valid_cases.append((f'direct_{i}', json.dumps(obj, ensure_ascii=False), 'ok'))

        # 21..35: Markdown fenced JSON (```json, ```JSON, ```, with intro/outro text)
        for i in range(1, 16):
            obj = {'summary': f'代码块主题{i}', 'draft_text': f'好的，收到第{i}条消息。'}
            j = json.dumps(obj, ensure_ascii=False)
            if i % 3 == 0:
                txt = f'以下是结果：\n```json\n{j}\n```\n希望有帮助。'
            elif i % 3 == 1:
                txt = f'```JSON\n{j}\n```'
            else:
                txt = f'```\n{j}\n```'
            valid_cases.append((f'fenced_{i}', txt, 'fenced_json_recovered'))

        # 36..45: Leading/trailing commentary (including stray braces in commentary!) + BOM + <think>
        for i in range(1, 11):
            obj = {'summary': f'包装主题{i}', 'draft_text': f'收到，马上处理第{i}项。'}
            j = json.dumps(obj, ensure_ascii=False)
            if i <= 3:
                txt = f'\ufeff好的，JSON 如下：{j}（说明：无需改动）'
            elif i <= 6:
                txt = f'<think>先分析上下文内容 {{临时思考}}</think>\n{j}'
            else:
                txt = f'分析完毕：\n{j}\n注意：字段 {{extra}} 已忽略。'
            valid_cases.append((f'wrapped_{i}', txt, None))

        # 46..50: Allowed empty draft for already_replied / hold_reply
        for i, adv in enumerate(('already_replied', 'hold_reply', 'already_replied', 'hold_reply', 'already_replied'), 1):
            obj = {'summary': f'无需回复{i}', 'reply_advice_code': adv, 'draft_text': ''}
            valid_cases.append((f'no_draft_allowed_{i}', json.dumps(obj, ensure_ascii=False), 'ok'))

        # 51..60: Empty / whitespace / zero-width / control-only outputs
        for i, raw in enumerate([
            None, '', '   ', '\n\t\r ', '\u200b\u200c\u200d\ufeff',
            '<think>只有思考没有正文</think>',
            json.dumps({'summary': '测试', 'draft_text': ''}),
            json.dumps({'summary': '测试', 'draft_text': '   \n\t  '}),
            json.dumps({'summary': '测试', 'draft_text': '\u200b\u200d\ufeff'}),
            json.dumps({'summary': '测试', 'draft_text': '\u00ad\u2060'}),
        ], 1):
            invalid_cases.append((f'empty_{i}', raw, 'empty_output'))

        # 61..70: Plain text non-JSON (must NEVER leak into reply!)
        for i, raw in enumerate([
            '好的，收到！', '我在呢，什么事？', '请问您什么时候方便？',
            'Sure, I will check it later.', '1. 核实报价\n2. 明天回复',
            '回复：收到，谢谢！', 'draft_text: 好的', 'summary: 问好\ndraft_text: 你好',
            '抱歉，我无法完成这个请求。', 'OK',
        ], 1):
            invalid_cases.append((f'plain_text_{i}', raw, 'plain_text_non_json'))

        # 71..80: Truncated JSON / unclosed fence / unclosed think
        for i, raw in enumerate([
            '{"summary": "询问进度", "draft_text": "收到，我查一下',
            '```json\n{"summary": "问好", "draft_text": "在呢"',
            '{"summary": {"one_line": "截断',
            '<think>正在思考但是被截断了没有闭合',
            '{"summary": "A", "draft_text": "B"',
            '```json\n{"summary": "A"}',
            '{"summary": "未结束对象", "risk_hints": ["a", "b"',
            '前言 {"summary": "半截", "draft_text": "半',
            '{"summary": "转义截断", "draft_text": "你好\\',
            '{"summary": {"one_line": "ok"}, "draft_text": "ok", "extra": [1, 2',
        ], 1):
            invalid_cases.append((f'truncated_{i}', raw, 'truncated_output'))

        # 81..90: Missing required fields / wrong field types
        for i, raw in enumerate([
            json.dumps({'draft_text': '缺少summary'}),
            json.dumps({'summary': '', 'draft_text': '空summary'}),
            json.dumps({'summary': {}, 'draft_text': '空dict summary'}),
            json.dumps({'summary': {'one_line': '   '}, 'draft_text': '空白summary'}),
            json.dumps({'summary': 12345, 'draft_text': '数字summary'}),
            json.dumps({'summary': '有summary但缺draft'}),
            json.dumps({'summary': '有summary', 'draft_text': None}),
            json.dumps({'summary': '有summary', 'draft_text': ['不能是数组']}),
            json.dumps({'summary': '有summary', 'draft_text': {'text': '不能是对象'}}),
            json.dumps({'summary': '有summary', 'draft_text': 123}),
        ], 1):
            invalid_cases.append((f'missing_field_{i}', raw, 'missing_required_fields'))

        # 91..100: Unexpected response shapes & JSON/schema field name leaks inside draft_text
        for i, raw in enumerate([
            ['not', 'a', 'string'],
            12345,
            '[1, 2, 3]',
            '"just a json string"',
            'true',
            json.dumps({'summary': '泄露测试', 'draft_text': 'draft_text'}),
            json.dumps({'summary': '泄露测试', 'draft_text': 'summary'}),
            json.dumps({'summary': '泄露测试', 'draft_text': '{"summary": "x", "draft_text": "y"}'}),
            json.dumps({'summary': '泄露测试', 'draft_text': '```json\n{"draft_text": "hi"}\n```'}),
            json.dumps({'summary': '泄露测试', 'draft_text': 'null'}),
        ], 1):
            invalid_cases.append((f'bad_shape_{i}', raw, 'unexpected_response_shape'))

        self.assertEqual(len(valid_cases) + len(invalid_cases), 100)
        for name, raw, exp_cat in valid_cases:
            res = ai.parse_structured_model_output_detailed(raw)
            self.assertTrue(res['ok'], f'{name} should pass: {res}')
            if exp_cat:
                self.assertEqual(res['category'], exp_cat, f'{name} category mismatch: {res}')
        for name, raw, exp_cat in invalid_cases:
            res = ai.parse_structured_model_output_detailed(raw)
            self.assertFalse(res['ok'], f'{name} MUST be rejected: {res}')
            self.assertEqual(res['category'], exp_cat, f'{name} category mismatch: {res}')

    def test_failure_policy_and_desensitized_diagnostics(self):
        # timeout_outcome_unknown MUST NEVER retry
        p_to = ai.get_model_failure_policy('timeout_outcome_unknown', api_called=True)
        self.assertFalse(p_to['should_retry'])
        self.assertEqual(p_to['action'], 'fallback_manual_review')

        # network_error before send -> retry once; after send -> never retry
        self.assertTrue(ai.get_model_failure_policy('network_error', api_called=False)['should_retry'])
        self.assertFalse(ai.get_model_failure_policy('network_error', api_called=True)['should_retry'])

        # auth_error / insufficient_balance -> pause and alert
        self.assertEqual(ai.get_model_failure_policy('auth_error')['action'], 'pause_and_alert')
        self.assertEqual(ai.get_model_failure_policy('insufficient_balance')['action'], 'pause_and_alert')

        # Desensitized diagnostic telemetry stores zero raw chat text or keys
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        self.assertTrue(ai.record_model_parse_diagnostic(
            db, model_name='gpt-6.3-astra', category='plain_text_non_json',
            error_code='invalid_json', finish_reason='stop', raw_len=88, has_fence=False, has_braces=False, api_called=True,
        ))
        cols = [r[1] for r in db.execute('PRAGMA table_info(ai_parse_diagnostics)').fetchall()]
        self.assertNotIn('raw_text', cols)
        self.assertNotIn('api_key', cols)

    def test_p002_rework_5_gpt_ambiguous_and_malformed_outputs_strictly_rejected(self):
        cases = [
            ('two_conflicting_json_objects',
             '{"summary":"问好","draft_text":"可以的"} {"summary":"问好","draft_text":"不行"}'),
            ('two_conflicting_fenced_blocks',
             '```json\n{"summary":"报价","draft_text":"同意"}\n```\n```json\n{"summary":"报价","draft_text":"不同意"}\n```'),
            ('array_wrapped_single_object',
             '[{"summary":"问好","draft_text":"在呢，什么事？"}]'),
            ('commentary_plus_array_wrapped_object',
             '建议如下：\n[{"summary":"问好","draft_text":"在呢，什么事？"}]'),
            ('summary_one_line_is_list',
             json.dumps({'summary': {'one_line': ['第一句', '第二句']}, 'draft_text': '收到'}, ensure_ascii=False)),
            ('summary_discussing_is_int',
             json.dumps({'summary': {'one_line': '正常', 'discussing': 123}, 'draft_text': '收到'}, ensure_ascii=False)),
            ('duplicate_draft_text_key',
             '{"summary":"问好","draft_text":"第一版回复","draft_text":"第二版回复"}'),
            ('duplicate_key_inside_fence',
             '```json\n{"summary":"问好","draft_text":"A","draft_text":"B"}\n```'),
            ('risk_hints_wrong_type_string',
             json.dumps({'summary': '问好', 'draft_text': '收到', 'risk_hints': 'not_a_list'}, ensure_ascii=False)),
            # Build 4050 P0-01: 4 NEW GPT ambiguous & partially-truncated cases!
            ('r2_plain_json_followed_by_conflicting_fenced_json',
             '{"summary":"确认","draft_text":"同意这个方案"}\n```json\n{"summary":"确认","draft_text":"不同意这个方案"}\n```'),
            ('r2_fenced_json_followed_by_conflicting_plain_json',
             '```json\n{"summary":"确认","draft_text":"同意这个方案"}\n```\n{"summary":"确认","draft_text":"不同意这个方案"}'),
            ('r2_complete_json_followed_by_truncated_second_json',
             '{"summary":"确认","draft_text":"好的，我来处理"}\n{"summary":"确认","draft_text":"等一下，其实'),
            ('r2_complete_fence_followed_by_truncated_second_fence',
             '```json\n{"summary":"确认","draft_text":"好的，我来处理"}\n```\n```json\n{"summary":"确认","draft_text":"等一下，其实'),
        ]
        for name, raw in cases:
            res = ai.parse_structured_model_output_detailed(raw)
            self.assertFalse(res['ok'], f'{name} MUST be rejected, got: {res}')
            self.assertEqual(res['error_code'], 'invalid_json', f'{name} error_code mismatch: {res}')
            self.assertIn(res['category'], ('unexpected_response_shape', 'truncated_output'), f'{name} category mismatch: {res}')
        # End-to-end check through _call_cloud_wandapi for ALL 13 malformed/ambiguous cases (zero auto-send leakage!)
        for name, raw in cases:
            raw_http = json.dumps({'model': 'gpt-6.3-astra', 'choices': [{'finish_reason': 'stop', 'message': {'content': raw}}], 'usage': {'prompt_tokens': 10, 'completion_tokens': 10, 'total_tokens': 20}})
            res_api = ai._call_cloud_wandapi(
                'system', 'user', ai.CFG.DEFAULT_MODEL, base_url=ai.CFG.DEFAULT_BASE_URL,
                cancel_event=threading.Event(), inbox_transport=lambda b, c: (raw_http, None, 1),
            )
            self.assertFalse(res_api['ok'], f'Cloud call MUST reject {name}')
            self.assertEqual(res_api['error_code'], 'invalid_json')
            self.assertIn(res_api.get('parse_category'), ('unexpected_response_shape', 'truncated_output'))


class TestP003BackgroundTaskLifecycle(unittest.TestCase):
    def _make_db(self):
        import test_account_fixture as taf
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        taf.stamp_test_db(db, taf.TEST_ACCOUNT_UUID)
        ops.install_background_ops_tables(db)
        with db:
            db.execute('CREATE TABLE conversations(id INTEGER PRIMARY KEY, title TEXT)')
            db.execute("INSERT INTO conversations VALUES(11, '测试新称')")
            db.execute('''CREATE TABLE session_sync_tasks(
                id INTEGER PRIMARY KEY, room_id INTEGER, title TEXT, task_state TEXT,
                outcome_category TEXT, linked_event_id INTEGER, unread INTEGER,
                awaiting_new_event INTEGER, last_result TEXT)''')
            db.execute('''CREATE TABLE events(
                id INTEGER PRIMARY KEY, room INTEGER, position INTEGER, direction TEXT,
                body TEXT, message_key TEXT, captured_at TEXT)''')
            db.execute('''CREATE TABLE session_sync_batches(
                id INTEGER PRIMARY KEY, task_id INTEGER, room_id INTEGER, integrity_status TEXT,
                superseded_by_batch_id INTEGER, expected_incoming_count INTEGER,
                verified_incoming_count INTEGER, fetched_other_count INTEGER,
                tail_preview_matched INTEGER, baseline_bridge_verified INTEGER, has_gap INTEGER,
                batch_state TEXT DEFAULT 'completed', history_isolated INTEGER DEFAULT 0)''')
        return db

    def test_bgq_renamed_room_archived_without_deletion(self):
        db = self._make_db()
        created = '2026-12-24T17:51:03+08:00'
        with db:
            db.execute("""INSERT INTO background_task_queue(
                task_id, platform, account_id, window_number, room_id, room_title,
                task_type, state, reason, payload_json, created_at, updated_at)
                VALUES('BGQ-demo000001','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),84,11,'测试旧称','select_session',
                       'QUEUED','resumed_after_window_readable',?,?,?)""",
                (json.dumps({'source_key': 'session:43:66', 'unread_before': 1}), created, created))
        rep = ops.reconcile_stale_background_tasks(db)
        self.assertEqual(rep['renamed_cancelled'], 1)
        row = db.execute("SELECT state, reason, created_at FROM background_task_queue WHERE task_id='BGQ-demo000001'").fetchone()
        self.assertEqual(row, ('CANCELLED', 'stale_room_title_changed', created))
        self.assertEqual(db.execute("SELECT count(*) FROM background_task_queue").fetchone()[0], 1)
        self.assertEqual(ops.describe_task_lifecycle(row[0], row[1]), 'EXPIRED')

    def test_bound_batch_completed_closes_held_task_and_stops_thrashing(self):
        db = self._make_db()
        t_old = '2026-12-25T10:00:00+00:00'
        with db:
            db.execute("INSERT INTO session_sync_tasks VALUES(43,11,'测试新称','completed_full_body','full_body_synced',300,0,0,'ok')")
            # Latest linked_event_id is now a SELF message, while bound batch 91 WAS complete_verified for OTHER!
            db.execute("INSERT INTO events VALUES(300,11,50,'self','好的','mk-300','2026-12-25 10:05:00')")
            db.execute("INSERT INTO session_sync_batches VALUES(91,43,11,'complete_verified',NULL,1,1,1,1,1,0,'completed',0)")
            db.execute("""INSERT INTO background_task_queue(
                task_id, platform, account_id, window_number, room_id, room_title,
                task_type, state, reason, payload_json, created_at, updated_at)
                VALUES('BGQ-demo000002','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),84,11,'测试新称','select_session',
                       'DEGRADED_UNSUPPORTED','waiting_incoming_body_evidence',?,?,?)""",
                (json.dumps({'source_key': 'session:43:70', 'unread_before': 1, 'batch_id': 91}), t_old, t_old))
        rep = ops.reconcile_stale_background_tasks(db)
        self.assertEqual(rep['superseded'], 1)
        self.assertEqual(db.execute("SELECT state FROM background_task_queue WHERE task_id='BGQ-demo000002'").fetchone()[0], 'DONE')

    def test_unchanged_held_row_never_thrashes_updated_at_over_50_ticks(self):
        db = self._make_db()
        t0 = '2026-12-26T10:00:00+00:00'
        with db:
            db.execute("INSERT INTO session_sync_tasks VALUES(43,11,'测试新称','completed_full_body','full_body_synced',300,0,0,'ok')")
            db.execute("INSERT INTO events VALUES(300,11,50,'self','早前的自己消息','mk-300','2026-12-25 09:00:00')")
            db.execute("""INSERT INTO background_task_queue(
                task_id, platform, account_id, window_number, room_id, room_title,
                task_type, state, reason, payload_json, created_at, updated_at)
                VALUES('BGQ-hold','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),84,11,'测试新称','select_session',
                       'DEGRADED_UNSUPPORTED','waiting_incoming_body_evidence',?,?,?)""",
                (json.dumps({'source_key': 'session:43:70', 'unread_before': 1}), t0, t0))
        ops.reconcile_stale_background_tasks(db)
        u1 = db.execute("SELECT updated_at FROM background_task_queue WHERE task_id='BGQ-hold'").fetchone()[0]
        for _ in range(50):
            ops.reconcile_stale_background_tasks(db)
        u2 = db.execute("SELECT updated_at FROM background_task_queue WHERE task_id='BGQ-hold'").fetchone()[0]
        self.assertEqual(u1, u2)

    def test_p003_rework_restarts_priority_cancelled_stay_cancelled_and_crash_recovery(self):
        db = self._make_db()
        # 1) New high-priority incoming message (priority=10) beats lower-priority historical task (priority=80)
        ops.enqueue_background_task(db, room_id=11, room_title='测试新称', task_type='select_session',
                                    priority=80, payload={'source_key': 'session:43:1'}, window_number=84)
        ops.enqueue_background_task(db, room_id=12, room_title='新联系人', task_type='select_session',
                                    priority=10, payload={'source_key': 'session:44:1'}, window_number=84)
        c1 = ops.claim_next_serial_task(db, lease_owner='w-1', window_number=84)
        self.assertTrue(c1['ok'])
        self.assertEqual(c1['task']['room_id'], 12, 'Higher-priority live message must be claimed first!')

        # 2) Simulate unexpected worker crash while lease is RUNNING -> restart recovery re-queues safely
        for restart_i in range(3):
            rec = ops.recover_background_queue_on_restart(db)
            if restart_i == 0:
                self.assertEqual(rec['recovered_running'], 1)
            else:
                self.assertEqual(rec['recovered_running'], 0)

        # 3) Cancelled task MUST NEVER re-enter execution queue across reconciles or restarts!
        tid_c = c1['task']['task_id']
        ops.finish_serial_task(db, tid_c, state='CANCELLED', reason='user_cancelled')
        for _ in range(3):
            ops.recover_background_queue_on_restart(db)
            ops.reconcile_stale_background_tasks(db)
        st_c = db.execute("SELECT state FROM background_task_queue WHERE task_id=?", (tid_c,)).fetchone()[0]
        self.assertEqual(st_c, 'CANCELLED')

        # 4) 50 repeated session-switch enqueue attempts on same source_key produce zero duplicates
        for _ in range(50):
            ops.enqueue_background_task(db, room_id=11, room_title='测试新称', task_type='select_session',
                                        priority=50, payload={'source_key': 'session:43:1'}, window_number=84)
        cnt = db.execute("SELECT count(*) FROM background_task_queue WHERE room_id=11 AND state='QUEUED'").fetchone()[0]
        self.assertEqual(cnt, 1)


class TestP005PermissionsAndP006Ledger(unittest.TestCase):
    def setUp(self):
        import verify_personal_rules as fixture
        fixture.Personal.setUp(self)
        modes.sr.configure(self.db, 1, 2)
        self.contact = dict(person=2, name='测试联系人甲', role='同事')

    def _apply(self, mode=None, category=None, enable_gpt_confirmed=False):
        q = dict(modes=modes.defaults(self.db), confirm=True)
        if enable_gpt_confirmed:
            q['enable_gpt_confirmed'] = True
        if category:
            q['modes']['同事'] = category
        if mode:
            q['edit'] = dict(self.contact, mode=mode)
        q['token'] = modes.preview(self.db, q)['token']
        modes.apply(self.db, q)

    def test_gpt_master_off_stays_off_across_bootstrap_category_and_3_restarts(self):
        self._apply('natural')
        self.assertTrue(inbox.consent(self.db)[0])
        # User explicitly turns OFF GPT master switch
        inbox.set_consent(self.db, False)
        self.assertFalse(inbox.consent(self.db)[0])
        self.assertTrue(inbox.is_gpt_master_explicitly_disabled(self.db))

        # Simulate 3 workbench startups (autopilotBootstrap -> ensure_runtime_ready) + category saves
        for _ in range(3):
            autopilot.ensure_runtime_ready(self.db, allow_start_listener=False)
            self.assertFalse(inbox.consent(self.db)[0], 'Workbench startup MUST NEVER re-enable disabled GPT!')
            self._apply(category='draft')
            self.assertFalse(inbox.consent(self.db)[0], 'Category save MUST NEVER silently re-enable disabled GPT!')

    def test_revoked_contact_stays_revoked_across_category_reapply_and_3_restarts(self):
        self._apply('inherit')
        self._apply(category='natural')
        self.assertTrue(modes.sr.active(self.db))
        # Revoke contact
        modes.sr.configure(self.db, 1, 2)
        self.assertFalse(modes.sr.active(self.db))
        for _ in range(3):
            modes.sr.executor.rotate_boot_session_on_restart(self.db)
            self._apply(category='natural')
            self.assertFalse(modes.sr.active(self.db), 'Revoked contact MUST NOT resurrect on category reapply!')

    def test_p006_failed_generation_auto_routes_to_review_and_manual_reply_closes(self):
        self._apply('natural')
        import verify_personal_rules as fixture
        job = fixture.Personal.add(self, 3, '帮我看下这个文档', 1)
        eid = int(job[0])
        future_t = time.time() + 20.0
        # Simulate model failure -> finish_job('draft_failed') -> MUST create inbox_review + ledger (0 silent drops!)
        with patch.object(inbox.time, 'time', return_value=future_t), \
                patch.object(ai, 'analyze_and_draft', return_value={'ok': False, 'error_code': 'invalid_json', 'api_called': True}):
            st = inbox.advance(self.db, job, mock=False)
        self.assertEqual(st, 'draft_failed')
        rev = self.db.execute("SELECT reason, handled FROM inbox_review WHERE tail=? AND room=1", (eid,)).fetchone()
        self.assertIsNotNone(rev, 'Failed GPT generation MUST create a fallback inbox_review card (zero silent drops)!')
        self.assertEqual(rev[0], 'ai_failed')
        self.assertIsNone(rev[1])
        led = self.db.execute("SELECT terminal_state, message_count FROM message_processing_ledger WHERE tail_event_id=?", (eid,)).fetchone()
        self.assertEqual(led, ('处理失败', 1))

        # Now simulate user replying manually in DingTalk -> archive_superseded_reviews auto-closes review & ledger!
        with self.db:
            self.db.execute(
                "INSERT INTO events(id,room,position,author,direction,body,message_key,source,captured_at) VALUES(?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)",
                (eid + 1, 1, 99, 10, 'self', '我手动回复你了', f'mk-self-{eid+1}', 'snapshot'),
            )
        closed = dm.archive_superseded_reviews(self.db)
        self.assertGreaterEqual(closed, 1)
        self.assertIsNotNone(self.db.execute("SELECT handled FROM inbox_review WHERE tail=?", (eid,)).fetchone()[0])
        self.assertEqual(
            self.db.execute("SELECT terminal_state FROM message_processing_ledger WHERE tail_event_id=?", (eid,)).fetchone()[0],
            '已人工回复',
        )
        summary = ml.query_today_summary(self.db)
        self.assertEqual(summary['manual_replied_rounds'], 1)
        self.assertEqual(summary['received_messages'], 1)


class TestP101HistoryAndP102PopupAndP106Disk(unittest.TestCase):
    def test_p101_non_destructive_diagnosis(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        with db:
            db.execute('CREATE TABLE conversations(id INTEGER PRIMARY KEY, title TEXT, kind TEXT)')
            db.execute("INSERT INTO conversations VALUES(2,'示例测试群','group'),(6,'我（测试本人）','direct'),(11,'测试新称','direct')")
            db.execute('CREATE TABLE pending(room INTEGER, batch TEXT)')
            db.execute("INSERT INTO pending VALUES(2,?)", (json.dumps([['', 'other', 'AI小钉', 'AI小钉:']]),))
            db.execute("INSERT INTO pending VALUES(6,?)", (json.dumps([['', 'self', '我', '备忘录']]),))
            db.execute('CREATE TABLE sync_gaps(id INTEGER PRIMARY KEY, room INTEGER, state TEXT, reason TEXT, started_at REAL)')
            db.execute("INSERT INTO sync_gaps VALUES(1, 2, 'needs_recheck', 'trusted_anchor_overlap_but_pending_messages_remain', 1000.0)")
            db.execute("INSERT INTO sync_gaps VALUES(77, 11, 'open', 'window_minimized', 1000.0)")
        diag = auto_sync.diagnose_pending_and_gaps(db)
        self.assertTrue(diag['ok'])
        self.assertEqual(diag['pending_total'], 2)
        self.assertEqual(diag['open_gaps_total'], 2)
        self.assertEqual(diag['blocking_enabled_rooms'], [])
        # Zero rows deleted!
        self.assertEqual(db.execute('SELECT count(*) FROM pending').fetchone()[0], 2)
        self.assertEqual(db.execute('SELECT count(*) FROM sync_gaps').fetchone()[0], 2)

    def test_p102_popup_cache_cleanup_and_lockscreen_privacy(self):
        tmp_f = Path(tempfile.gettempdir()) / f'xinjian_test_cards_{os.getpid()}.json'
        self.addCleanup(lambda: tmp_f.unlink(missing_ok=True))
        with patch.object(autopilot, 'POPUP_CARDS_FILE', tmp_f):
            autopilot._write_popup_cards_cache([{'tail': 1, 'incoming_text': '机密报价50万', 'suggested_reply': '好的'}], redact_locked=True)
            data = json.loads(tmp_f.read_text(encoding='utf-8'))
            self.assertNotIn('50万', json.dumps(data, ensure_ascii=False))
            self.assertTrue(data['cards'][0]['locked_redacted'])
            # Clearing to 0 cards MUST delete /tmp cache file completely!
            autopilot._write_popup_cards_cache([])
            self.assertFalse(tmp_f.exists())

    def test_p104_timed_pause_and_resume(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        autopilot.pause_autopilot(db, minutes=15)
        paused, until_ts, reason = autopilot.is_autopilot_paused(db)
        self.assertTrue(paused)
        self.assertIn('15', reason)
        # Auto-expires when time passes until_ts
        paused_later, _, _ = autopilot.is_autopilot_paused(db, now_ts=until_ts + 5.0)
        self.assertFalse(paused_later)

    def test_p106_disk_missing_backup_and_rotation(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        # Missing DB on non-existent external volume -> MUST NOT create blank DB
        miss = root / 'unmounted_vol' / 'official.sqlite3'
        chk = dbr.check_storage_volume(miss)
        self.assertFalse(chk['available'])
        self.assertFalse(miss.exists())

        # Valid DB online backup + integrity verification + rotation
        src_db = root / 'official.sqlite3'
        con = sqlite3.connect(str(src_db))
        with con:
            con.execute('CREATE TABLE events(id INTEGER PRIMARY KEY, body TEXT)')
            con.execute('CREATE TABLE conversations(id INTEGER PRIMARY KEY, title TEXT)')
            con.execute('CREATE TABLE people(id INTEGER PRIMARY KEY, name TEXT)')
            con.execute('CREATE TABLE sync_state(key TEXT PRIMARY KEY, value TEXT)')
            con.execute("INSERT INTO events VALUES(1, 'hello')")
        con.close()

        vid = dbr.verify_db_identity(src_db)
        self.assertTrue(vid['ok'])
        self.assertEqual(vid['event_count'], 1)

        bdir = root / 'backups'
        for idx in range(4):
            r = dbr.run_periodic_online_backup(src_db, backup_dir=bdir, min_interval_sec=0, max_keep=2, now_ts=1800000000.0 + idx * 10)
            self.assertTrue(r['ok'])
        self.assertEqual(len(list(bdir.glob('auto_backup_*.sqlite3'))), 2)

        # Log rotation
        lf = root / 'worker.log'
        lf.write_bytes(b'x' * 2048)
        rot = dbr.rotate_logs_and_cleanup_tmp(root, max_log_bytes=1024, max_rotated=2)
        self.assertEqual(rot['rotated_logs'], 1)
        self.assertTrue((root / 'worker.log.1').is_file())

        # Code build version bumped cleanly to 4058
        self.assertTrue(str(bv.CODE_BUILD_VERSION).isdigit() and int(bv.CODE_BUILD_VERSION) >= 4059)

    def test_p002_version_consistency_mismatch_detection(self):
        import deploy_formal_app as dfa
        import plistlib
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        bundle = root / 'Test.app'
        (bundle / 'Contents' / 'MacOS').mkdir(parents=True)
        exe = bundle / 'Contents' / 'MacOS' / '信笺助手'
        exe.write_bytes(b'NEW_BINARY_4050')
        with (bundle / 'Contents' / 'Info.plist').open('wb') as f:
            plistlib.dump({
                'CFBundleShortVersionString': str(getattr(bv, 'PRODUCT_VERSION', '4.1')),
                'CFBundleVersion': bv.CODE_BUILD_VERSION,
                'CFBundleIdentifier': 'app.replypilot.desktop',
                'XJBuildTime': '2026-12-27 01:20',
            }, f)
        rt = root / 'rt.json'
        # Mismatch case: running workbench reports old 4049 build & old hash -> needs_restart MUST be True!
        rt.write_text(json.dumps({
            'pid': os.getpid(), 'running_build': '4049', 'build_time': '2026-12-27 00:35',
            'executable_sha256': 'oldhash', 'started_at': time.time() - 600,
        }), encoding='utf-8')
        d_bad = dfa.collect_version_details({'pid': 123, 'host_pid': 456, 'code_build_version': bv.CODE_BUILD_VERSION}, app_bundle=bundle, runtime_file=rt)
        self.assertTrue(d_bad['needs_restart'])
        self.assertFalse(d_bad['all_consistent'])
        self.assertFalse(d_bad['workbench_matches_disk'])

        # Match case: running workbench reports current build & matching sha256 -> all_consistent MUST be True!
        rt.write_text(json.dumps({
            'pid': os.getpid(), 'running_build': bv.CODE_BUILD_VERSION, 'build_time': '2026-12-27 01:20',
            'executable_sha256': dfa._sha256_file(exe), 'started_at': time.time(),
        }), encoding='utf-8')
        d_ok = dfa.collect_version_details({'pid': 123, 'host_pid': 456, 'code_build_version': bv.CODE_BUILD_VERSION,
                                            'logic_build_version': bv.LOGIC_BUILD_VERSION,
                                            'loaded_source_fingerprint': bv.LOADED_SOURCE_FINGERPRINT}, app_bundle=bundle, runtime_file=rt)
        self.assertFalse(d_ok['needs_restart'])
        self.assertTrue(d_ok['all_consistent'])
        self.assertTrue(d_ok['workbench_matches_disk'])


class TestPhase6R2UnifiedAuthAndDistinctStates(unittest.TestCase):
    def setUp(self):
        import verify_personal_rules as fixture
        fixture.Personal.setUp(self)
        modes.sr.configure(self.db, 1, 2)
        self.contact = dict(person=2, name='测试联系人甲', role='同事')

    def test_p003_grant_revoked_and_expired_never_conflated_with_human_review(self):
        # Enable natural, then revoke ack_grant while dm_preferences stays natural
        q = dict(modes=modes.defaults(self.db), confirm=True, edit=dict(self.contact, mode='natural'))
        q['token'] = modes.preview(self.db, q)['token']
        modes.apply(self.db, q)
        with self.db:
            self.db.execute('DELETE FROM ack_grants WHERE room=1')
        now = time.time()
        h_ok = {'heartbeat': now, 'storage_ok': True, 'state': 'ok', 'draft_access': 'ready', 'window_mode_7': 'background_visible'}
        ov = modes.compute_runtime_overview(self.db, h_ok)
        cd = ov['contact_details']['2']
        self.assertEqual(cd['live_exec_code'], 'grant_revoked')
        self.assertNotEqual(cd['live_exec_code'], 'waiting_human_review')
        self.assertEqual(ov['summary']['pending_review_count'], 0)
        self.assertEqual(ov['summary']['auth_error_contacts'], 1)

        # User paused -> user_paused (NOT waiting_human_review!)
        autopilot.pause_autopilot(self.db, minutes=15)
        ov_p = modes.compute_runtime_overview(self.db, h_ok)
        self.assertEqual(ov_p['contact_details']['2']['live_exec_code'], 'user_paused')
        self.assertEqual(ov_p['summary']['pending_review_count'], 0)
        autopilot.resume_autopilot(self.db)

        # Unified home_status separates auth_errors from pending_reviews and tracks 3 dimensions!
        summ = autopilot.autopilot_summary(self.db, h_ok)
        hs = summ['home_status']
        self.assertEqual(hs['pending_reviews'], 0)
        self.assertEqual(hs['auth_errors'], 1)
        self.assertEqual(hs['configured_auto'], 1)
        self.assertEqual(hs['authorized_auto'], 0)
        self.assertEqual(hs['actual_auto'], 0)

    def test_p004_p005_unified_auth_once_vs_persistent_and_batch_ops(self):
        # 1) Unified preview & apply with grant_duration='once' MUST NOT auto-upgrade to permanent!
        q = dict(modes=modes.defaults(self.db), confirm=True, grant_duration='once', minutes=30,
                 edit=dict(self.contact, mode='natural'))
        prev = modes.unified_auth_preview(self.db, q)
        self.assertTrue(prev['ok'])
        self.assertEqual(len(prev['checks']), 4)
        q['token'] = prev['token']
        res = modes.unified_auth_apply(self.db, q)
        self.assertTrue(res['ok'])
        self.assertEqual(res['authorized_auto_count'], 1)
        self.assertEqual(ds._room_pref(self.db, 1), 'once')
        plan_r = dm.plan(self.db, 1)
        self.assertTrue(plan_r is None or plan_r[1] == 0, 'once grant must NEVER upgrade to persistent=1!')

        # 2) Batch pause & resume preserves category without reviving revoked grants
        bp = modes.batch_pause_contacts(self.db, [2], paused=True)
        self.assertEqual(bp['changed'], 1)
        self.assertEqual(modes.rp.get_room_execution_policy(self.db, 1)['mode'], 'temp_paused')
        br = modes.batch_pause_contacts(self.db, [2], paused=False)
        self.assertEqual(br['changed'], 1)
        self.assertEqual(modes.rp.get_room_execution_policy(self.db, 1)['mode'], 'inherit_global')

        # 3) Batch assign category updates verified contact cleanly
        ba = modes.batch_assign_contacts(self.db, [2], '客户', confirm=True)
        self.assertTrue(ba['ok'])
        self.assertEqual(ba['updated'], 1)
        self.assertEqual(modes.rp.get_contact_execution_policy(self.db, 2)['role'], '客户')


class TestPhase6R2ReworkBuild4051(unittest.TestCase):
    def setUp(self):
        import verify_personal_rules as fixture
        fixture.Personal.setUp(self)
        modes.sr.configure(self.db, 1, 2)
        self.contact = dict(person=2, name='测试联系人甲', role='同事')

    def test_rework_01_keychain_acl_verification_and_sources(self):
        v4_dir = Path(__file__).resolve().parent
        ap_src = (v4_dir / 'assistant_panel.inc').read_text(encoding='utf-8')
        ais_src = (v4_dir / 'ai_settings_panel.inc').read_text(encoding='utf-8')
        wd_src = (v4_dir / 'WandDraft.m').read_text(encoding='utf-8')
        self.assertIn('app.replypilot.desktop.WandAPI.bg', wd_src)
        self.assertIn('xjRunWandDraftControl', ap_src)
        self.assertIn('xjProbeWandDraftSilentRestore', ap_src)
        self.assertIn('xjGrantWandDraftKeychainAccess', ap_src)
        self.assertIn('grantBackgroundKeychainTrust:', ais_src)
        # Verify draft_session records persistent_acl_verified=False on -25293 and True on restore ready
        with patch.multiple(ds, _persistent_acl_verified=None, _last_error='', _retry_count=0, _retries_exhausted=False, _next_retry_at=None, _keychain_blocked=None):
            ds._record_restore_failure(('s',), ('i',), 'unavailable:-25293', time.time())
            self.assertFalse(ds._persistent_acl_verified)
            det = ds.status_detail(self.db)
            self.assertIs(det['persistent_acl_verified'], False)
            self.assertTrue(det['needs_user_action'])

    def test_rework_02_workbench_wired_to_unified_auth_and_desk_rules(self):
        import desk_rules
        v4_dir = Path(__file__).resolve().parent
        arp_src = (v4_dir / 'auto_reply_panel.inc').read_text(encoding='utf-8')
        self.assertIn('unifiedAuthPreview', arp_src)
        self.assertIn('unifiedAuthApply', arp_src)
        self.assertNotIn('@"modesPreview"', arp_src)
        self.assertNotIn('@"modesApply"', arp_src)
        for cat in ('重要联系人', '陌生人', '机器人', '禁止回复'):
            self.assertIn(cat, arp_src)
        # End-to-end desk_rules unifiedAuthPreview -> unifiedAuthApply
        q = {'action': 'unifiedAuthPreview', 'modes': modes.defaults(self.db, include_extended=True),
             'grant_duration': 'persistent', 'edit': dict(self.contact, mode='natural')}
        p = desk_rules.act(self.db, q)
        self.assertTrue(p['ok'])
        self.assertEqual(len(p['checks']), 4)
        a = desk_rules.act(self.db, dict(q, action='unifiedAuthApply', token=p['token'], confirm=True, enable_gpt_confirmed=True))
        self.assertTrue(a['ok'])
        self.assertEqual(a['authorized_auto_count'], 1)

    def test_rework_03_once_and_persistent_bidirectional_switching(self):
        base_m = modes.defaults(self.db, include_extended=True)
        # 1) Enable with 'once'
        q_once = dict(modes=base_m, confirm=True, grant_duration='once', minutes=30, edit=dict(self.contact, mode='natural'))
        p1 = modes.unified_auth_preview(self.db, q_once)
        self.assertEqual(p1['rows'][0]['action'], 'enable')
        modes.unified_auth_apply(self.db, dict(q_once, token=p1['token']))
        self.assertEqual(ds._room_pref(self.db, 1), 'once')
        self.assertTrue(dm.plan(self.db, 1) is None or dm.plan(self.db, 1)[1] == 0)

        # 2) Switch 'once' -> 'persistent': MUST NOT stay 'keep'!
        q_pers = dict(modes=base_m, confirm=True, grant_duration='persistent', edit=dict(self.contact, mode='natural'))
        p2 = modes.unified_auth_preview(self.db, q_pers)
        self.assertEqual(p2['rows'][0]['action'], 'enable', 'once -> persistent must trigger enable, not keep!')
        modes.unified_auth_apply(self.db, dict(q_pers, token=p2['token']))
        self.assertEqual(ds._room_pref(self.db, 1), 'remember')
        self.assertEqual(dm.plan(self.db, 1)[1], 1)

        # 3) Switch 'persistent' -> 'once': MUST downgrade persistent=0 and delete draft_resume_consent!
        q_back = dict(modes=base_m, confirm=True, grant_duration='once', minutes=45, edit=dict(self.contact, mode='natural'))
        p3 = modes.unified_auth_preview(self.db, q_back)
        self.assertEqual(p3['rows'][0]['action'], 'enable', 'persistent -> once must trigger enable, not keep!')
        modes.unified_auth_apply(self.db, dict(q_back, token=p3['token']))
        self.assertEqual(ds._room_pref(self.db, 1), 'once')
        self.assertTrue(dm.plan(self.db, 1) is None or dm.plan(self.db, 1)[1] == 0)
        if modes.exists(self.db, 'draft_resume_consent'):
            self.assertEqual(self.db.execute('SELECT count(*) FROM draft_resume_consent WHERE room=1').fetchone()[0], 0)

    def test_rework_04_quit_stopServiceOnly_preserves_all_grants(self):
        import desk_rules
        v4_dir = Path(__file__).resolve().parent
        wb_src = (v4_dir / 'workbench4.m').read_text(encoding='utf-8')
        self.assertIn('@"stopServiceOnly"', wb_src)
        self.assertNotIn('runDeskActionPayload:@{@"action":@"stop"}', wb_src)
        q = dict(modes=modes.defaults(self.db), confirm=True, grant_duration='persistent', edit=dict(self.contact, mode='natural'))
        q['token'] = modes.preview(self.db, q)['token']
        modes.apply(self.db, q)
        self.assertEqual(self.db.execute('SELECT count(*) FROM ack_grants WHERE room=1').fetchone()[0], 1)
        self.assertEqual(dm.plan(self.db, 1)[1], 1)
        with patch.object(desk_rules.svc, 'stop') as mock_stop:
            msg = desk_rules.act(self.db, {'action': 'stopServiceOnly'})
            mock_stop.assert_called_once()
        self.assertIn('保留', msg)
        # Persistent grant & schedule MUST remain 100% intact after quit!
        self.assertEqual(self.db.execute('SELECT count(*) FROM ack_grants WHERE room=1').fetchone()[0], 1)
        self.assertEqual(dm.plan(self.db, 1)[1], 1)

    def test_rework_05_extended_11_categories_and_inheritance(self):
        ext = modes.defaults(self.db, include_extended=True)
        self.assertEqual(len(ext), 11)
        ext['重要联系人'] = 'natural'
        ext['陌生人'] = 'listen'
        ext['禁止回复'] = 'off'
        # Assign contact 2 to 重要联系人 -> inherits natural and gets live grant!
        r1 = modes.batch_assign_contacts(self.db, [2], '重要联系人', modes_override=ext, confirm=True, enable_gpt_confirmed=True)
        self.assertTrue(r1['ok'])
        self.assertEqual(modes.rp.get_contact_execution_policy(self.db, 2)['role'], '重要联系人')
        self.assertEqual(dm.get(self.db, 1)['mode'], 'natural')
        self.assertIsNotNone(dm.live_grant(self.db, 1, 2, time.time()))
        # Assign contact 2 to 禁止回复 -> forbids auto reply, sets off, revokes grant!
        r2 = modes.batch_assign_contacts(self.db, [2], '禁止回复', modes_override=ext, confirm=True)
        self.assertTrue(r2['ok'])
        cp2 = modes.rp.get_contact_execution_policy(self.db, 2)
        self.assertTrue(cp2['forbid_auto_reply'])
        self.assertEqual(dm.get(self.db, 1)['mode'], 'off')
        self.assertIsNone(dm.live_grant(self.db, 1, 2, time.time()))
        # Subsequent batch assign to 同事 MUST skip forbidden contact!
        r3 = modes.batch_assign_contacts(self.db, [2], '同事', modes_override=ext, confirm=True)
        self.assertEqual(r3['updated'], 0)
        self.assertEqual(r3['skipped'], 1)
        self.assertEqual(modes.rp.get_contact_execution_policy(self.db, 2)['role'], '禁止回复')

    def test_rework_06_batch_config_failure_rolls_back_atomically(self):
        # 1) batch_assign_contacts failure mid-apply MUST roll back contact role & version_no atomically!
        orig_cp = modes.rp.get_contact_execution_policy(self.db, 2)
        ext = modes.defaults(self.db, include_extended=True)
        ext['重要联系人'] = 'natural'
        with patch.object(modes.sr, 'configure', side_effect=RuntimeError('injected_mid_tx_failure')):
            with self.assertRaises(RuntimeError):
                modes.batch_assign_contacts(self.db, [2], '重要联系人', modes_override=ext, confirm=True, enable_gpt_confirmed=True)
        after_cp = modes.rp.get_contact_execution_policy(self.db, 2)
        self.assertEqual(after_cp['role'], orig_cp['role'])
        self.assertEqual(after_cp['version_no'], orig_cp['version_no'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM ack_grants WHERE room=1').fetchone()[0], 0)

        # 2) batch_classify_apply failure mid-apply on unclassified contact MUST roll back explicit=False!
        with self.db:
            self.db.execute("DELETE FROM reply_execution_policies WHERE scope_type='contact' AND person_id=2")
        self.assertFalse(modes.rp.get_contact_execution_policy(self.db, 2)['explicit'])
        p = modes.batch_classify_preview(self.db, {'role': '同事'})
        self.assertGreaterEqual(p['count'], 1)
        with patch.object(modes, '_apply_locked', side_effect=RuntimeError('injected_classify_fail')):
            with self.assertRaises(RuntimeError):
                modes.batch_classify_apply(self.db, {'role': '同事', 'token': p['token'], 'confirm': True})
        self.assertFalse(modes.rp.get_contact_execution_policy(self.db, 2)['explicit'])

    def test_rework_07_paused_and_preflight_no_false_positives(self):
        now = time.time()
        h_ok = {'heartbeat': now, 'storage_ok': True, 'state': 'ok', 'draft_access': 'ready', 'window_mode_7': 'background_visible'}
        q = dict(modes=modes.defaults(self.db), confirm=True, grant_duration='persistent', edit=dict(self.contact, mode='natural'))
        q['token'] = modes.preview(self.db, q)['token']
        modes.apply(self.db, q)
        # Running before pause
        ov0 = modes.compute_runtime_overview(self.db, h_ok)
        self.assertEqual(ov0['contact_details']['2']['live_exec_code'], 'auto_running')
        self.assertEqual(ov0['summary']['actual_auto_count'], 1)
        # Pause via batch_pause_contacts -> MUST report user_paused & actual_auto_count == 0!
        modes.batch_pause_contacts(self.db, [2], paused=True)
        ov1 = modes.compute_runtime_overview(self.db, h_ok)
        self.assertEqual(ov1['contact_details']['2']['live_exec_code'], 'user_paused')
        self.assertFalse(ov1['contact_details']['2']['actual_auto_ready'])
        self.assertEqual(ov1['summary']['actual_auto_count'], 0)
        # Resume -> back to auto_running
        modes.batch_pause_contacts(self.db, [2], paused=False)
        ov2 = modes.compute_runtime_overview(self.db, h_ok)
        self.assertEqual(ov2['contact_details']['2']['live_exec_code'], 'auto_running')
        self.assertEqual(ov2['summary']['actual_auto_count'], 1)
        # Room policy never_auto_reply MUST NOT be un-banned by batch_pause_contacts(paused=False)!
        modes.rp.set_room_execution_policy(self.db, 1, room_kind='direct', mode='never_auto_reply')
        res_skip = modes.batch_pause_contacts(self.db, [2], paused=False)
        self.assertEqual(res_skip['changed'], 0)
        self.assertEqual(modes.rp.get_room_execution_policy(self.db, 1)['mode'], 'never_auto_reply')
        ov3 = modes.compute_runtime_overview(self.db, h_ok)
        self.assertFalse(ov3['contact_details']['2']['actual_auto_ready'])

        # Preflight check: Keychain blocked (-25293) MUST report gpt_cloud ok=False, keychain_blocked=True!
        h_blk = {'heartbeat': now, 'storage_ok': True, 'state': 'ok', 'draft_access': 'unavailable:-25293'}
        prev_blk = modes.unified_auth_preview(
            self.db, {'modes': modes.defaults(self.db), 'edit': dict(self.contact, mode='natural')}, health=h_blk
        )
        gpt_ck = [c for c in prev_blk['checks'] if c['layer'] == 'gpt_cloud'][0]
        self.assertFalse(gpt_ck['ok'])
        self.assertTrue(gpt_ck['keychain_blocked'])


class TestPhase6Build4052Rework(unittest.TestCase):
    """Build 4052 8-item safety & execution rework regression suite."""

    def setUp(self):
        import scoped_reply as sr
        self._real_live_adapter = sr._LiveAdapter
        import verify_personal_rules as fixture
        self._p = fixture.Personal('test_scope')
        self._p.setUp()
        self.addCleanup(self._p.doCleanups)
        self.addCleanup(self._p.tearDown)
        self.db = self._p.db
        self.now = self._p.now
        self.contact = dict(person=2, name='测试联系人甲', role='同事', mode='natural')

    def _enable_natural_room1(self, *, grant_duration='persistent', minutes=None):
        modes.sr.configure(self.db, 1, 2)
        q = dict(modes=modes.defaults(self.db), confirm=True, grant_duration=grant_duration, edit=dict(self.contact))
        if minutes is not None:
            q['minutes'] = minutes
        p = modes.unified_auth_preview(self.db, q)
        self.assertTrue(p['ok'], p)
        r = modes.unified_auth_apply(self.db, dict(q, token=p['token'], enable_gpt_confirmed=True))
        self.assertTrue(r['ok'], r)
        return dm.get(self.db, 1)

    def test_4052_01_high_risk_draft_never_auto_sent(self):
        import scoped_reply as sr
        self._p.natural()
        self.assertTrue(sr._draft_risk_blocks_auto_send('high', '[]'))
        self.assertTrue(sr._draft_risk_blocks_auto_send('critical', '[]'))
        self.assertTrue(sr._draft_risk_blocks_auto_send('low', '["manual_only"]'))
        self.assertTrue(sr._draft_risk_blocks_auto_send('low', '["manual_review_only"]'))
        self.assertTrue(sr._draft_risk_blocks_auto_send('low', '["unverified_evidence"]'))
        self.assertFalse(sr._draft_risk_blocks_auto_send('low', '[]'))

        # Baseline low-risk natural draft passes candidate()
        with patch.object(inbox, 'draft_all_risks_enabled', return_value=True):
            self.assertIsNotNone(sr.candidate(self.db, 1, self.now + 12))

        # High-risk draft MUST be rejected even when draft_all_risks_enabled=True!
        for sql in (
            "UPDATE ai_reply_drafts SET risk_level='high'",
            "UPDATE ai_reply_drafts SET risk_level='critical'",
            "UPDATE ai_reply_drafts SET risk_codes_json='[\"manual_review_only\"]'",
            "UPDATE ai_reply_drafts SET risk_codes_json='[\"unverified_evidence\"]'",
        ):
            try:
                self.db.execute(sql)
                with patch.object(inbox, 'draft_all_risks_enabled', return_value=True):
                    self.assertIsNone(sr.candidate(self.db, 1, self.now + 12), f'must block: {sql}')
            finally:
                self.db.rollback()

    def test_4052_02_enforce_manual_review_and_forbid_auto_send_decisions(self):
        import scoped_reply as sr
        self._p.natural()

        # Unconditionally enforce require_manual_review=1 & auto_reply_candidate=0 even when draft_all_risks_enabled=True!
        for sql in (
            "UPDATE message_decisions SET require_manual_review=1",
            "UPDATE message_decisions SET auto_reply_candidate=0",
            "UPDATE message_decisions SET risk_level='R3'",
        ):
            try:
                self.db.execute(sql)
                with patch.object(inbox, 'draft_all_risks_enabled', return_value=True):
                    self.assertIsNone(sr.candidate(self.db, 1, self.now + 12), f'must block: {sql}')
            finally:
                self.db.rollback()

        # Room policy require_manual_review MUST also block auto-send even when draft_all_risks_enabled=True!
        modes.rp.set_room_execution_policy(self.db, 1, room_kind='direct', mode='require_manual_review')
        with patch.object(inbox, 'draft_all_risks_enabled', return_value=True):
            self.assertIsNone(sr.candidate(self.db, 1, self.now + 12))

    def test_4052_03_review_center_composer_fill_and_popup_sync(self):
        import autopilot
        self._p.natural()
        tail = self.db.execute("SELECT tail FROM inbox_draft_jobs ORDER BY tail DESC LIMIT 1").fetchone()[0]
        now = time.time()
        with self.db:
            self.db.execute("UPDATE inbox_draft_jobs SET status='manual_review' WHERE tail=?", (tail,))
            self.db.execute(
                "INSERT OR REPLACE INTO inbox_review(tail,room,reason,opened,handled) VALUES(?,1,'risk',?,NULL)",
                (tail, now),
            )
        h = {'heartbeat': now, 'window_probe_ts': now, 'active_room_id': 1, 'session_verified': True,
             'dingtalk_pid': 1234, 'window_number': 55, 'window_bound': True}
        cards = autopilot.pending_review_cards(self.db, h)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]['selection'], tail)
        self.assertFalse(cards[0]['filled_in_dingtalk'])

        # Fill into DingTalk composer via fill_review_draft -> updates review_handoffs AND popup cache!
        with patch.object(autopilot, '_write_popup_cards_cache') as mock_cache:
            res = autopilot.fill_review_draft(
                self.db, tail, '好的，我核对后发您', health=h,
                native_fn=lambda op, data: 'ready' if op == 'probe' else 'filled',
            )
            self.assertTrue(res['ok'], res)
            mock_cache.assert_called_once()
        cards2 = autopilot.pending_review_cards(self.db, h)
        self.assertTrue(cards2[0]['filled_in_dingtalk'])

    def test_4052_04_window_probe_ts_fresh_and_pending_auto_send_rooms(self):
        import scoped_reply as sr
        import background_sync as bsync
        self._p.natural()

        # 1) _LiveAdapter._get_live_health MUST re-probe real live window state & refresh heartbeat/window_probe_ts!
        stale_h = {'heartbeat': time.time() - 30.0, 'window_probe_ts': time.time() - 30.0, 'active_room_id': 1, 'window_bound': True}
        adapter = self._real_live_adapter(self.db, {}, allow_idle_foreground=True, health_dict=stale_h)
        with patch.object(bsync, 'window_state', return_value={
            'ok': True, 'state': 'background_occluded', 'window_mode_7': 'background_occluded',
            'window_bound': True, 'number': 12750, 'dingtalk_pid': 54190, 'chat_window_count': 1,
            'ime_composing': False, 'user_typing': False, 'input_box_verified': True, 'input_box_empty': True,
        }):
            live_h = adapter._get_live_health()
        self.assertLess(abs(time.time() - live_h['heartbeat']), 2.0)
        self.assertLess(abs(time.time() - live_h['window_probe_ts']), 2.0)
        self.assertEqual(live_h['window_mode_7'], 'background_occluded')

        # 2) background_sync sets fresh window_probe_ts in _build_idle_room_h & live-probes during GPT wait
        bs_src = (Path(__file__).resolve().parent / 'background_sync.py').read_text(encoding='utf-8')
        self.assertIn('window_probe_ts=now_idle', bs_src)
        self.assertIn('_ws_wait = window_state()', bs_src)

        # 3) pending_auto_send_rooms discovers valid unclaimed draft_ready job for non-active room!
        pending = sr.pending_auto_send_rooms(self.db, now_ts=self.now + 12)
        self.assertTrue(any(r['room_id'] == 1 for r in pending), pending)

    def test_4052_05_occluded_send_and_non_active_room_dispatch_wiring(self):
        v4_dir = Path(__file__).resolve().parent
        bridge_src = (v4_dir / 'dingtalk_send_bridge.m').read_text(encoding='utf-8')
        probe_src = (v4_dir / 'window_probe.m').read_text(encoding='utf-8')
        sync_src = (v4_dir / 'background_sync.py').read_text(encoding='utf-8')
        self.assertIn('kAXMainWindowAttribute', bridge_src)
        self.assertIn('kAXFocusedWindowAttribute', bridge_src)
        self.assertIn('onscreen', probe_src)
        self.assertIn('pending_auto_send_rooms', sync_src)
        self.assertIn('dispatch_new_review_popups', sync_src)

    def test_4052_06_accessibility_false_alarm_eliminated(self):
        import background_ops as ops
        ops.install_background_ops_tables(self.db)
        ops.set_capability_status(self.db, 'supports_background_read', 'verified', verified_by='live_probe', window_mode_7='background_occluded', detail_zh='ok')
        now = time.time()

        # Non-listener caller returns accessibility_not_trusted while listener host is healthy -> MUST NOT overwrite!
        res = ops.probe_and_record_capabilities(
            self.db,
            bridge_fn=lambda args: {'ok': False, 'reason': 'accessibility_not_trusted', 'window_mode_7': 'unknown'},
            health={'heartbeat': now, 'state': 'idle', 'window_mode_7': 'background_occluded', 'last_ok_read': now},
        )
        self.assertTrue(res['ok'])
        self.assertTrue(res.get('caller_not_listener_host'))
        self.assertTrue(res.get('listener_ax_verified'))
        caps = ops.get_capabilities(self.db)
        self.assertEqual(caps['supports_background_read']['status'], 'verified')

        # Genuine listener permission_missing -> STILL marks permission_missing honestly!
        res_bad = ops.probe_and_record_capabilities(
            self.db,
            bridge_fn=lambda args: {'ok': False, 'reason': 'accessibility_not_trusted', 'window_mode_7': 'unknown'},
            health={'heartbeat': now, 'state': 'permission_missing', 'error': 'accessibility_not_trusted'},
        )
        self.assertFalse(res_bad['ok'])
        self.assertEqual(ops.get_capabilities(self.db)['supports_background_read']['status'], 'permission_missing')

        # Workbench guards AXIsProcessTrusted() with independentListenerAXHealthy()
        wb_src = (Path(__file__).resolve().parent / 'workbench4.m').read_text(encoding='utf-8')
        self.assertIn('independentListenerAXHealthy', wb_src)

    def test_4052_07_configurable_temp_grant_durations(self):
        # 1) 10-minute temp grant
        self._enable_natural_room1(grant_duration='once', minutes=10)
        g10 = dm.live_grant(self.db, 1, 2, time.time())
        self.assertIsNotNone(g10)
        rem10 = g10[1] - time.time()
        self.assertTrue(540 <= rem10 <= 620, f'expected ~600s, got {rem10}')
        ov = modes.compute_runtime_overview(self.db, {'heartbeat': time.time(), 'storage_ok': True, 'state': 'ok', 'draft_access': 'ready'})
        self.assertIn(ov['contact_details']['2']['grant_remaining_min'], (9, 10))

        # 2) Adjust timed duration 10m -> 120m MUST trigger action='enable' (NOT 'keep')!
        q120 = dict(modes=modes.defaults(self.db), confirm=True, grant_duration='once', minutes=120, edit=dict(self.contact))
        p120 = modes.unified_auth_preview(self.db, q120)
        self.assertEqual(p120['rows'][0]['action'], 'enable')
        self.assertEqual(p120['grant_minutes'], 120)
        modes.unified_auth_apply(self.db, dict(q120, token=p120['token'], enable_gpt_confirmed=True))
        g120 = dm.live_grant(self.db, 1, 2, time.time())
        rem120 = g120[1] - time.time()
        self.assertTrue(7100 <= rem120 <= 7230, f'expected ~7200s, got {rem120}')

        # 3) Adjust timed duration 120m -> 240m
        q240 = dict(modes=modes.defaults(self.db), confirm=True, grant_duration='once', minutes=240, edit=dict(self.contact))
        p240 = modes.unified_auth_preview(self.db, q240)
        self.assertEqual(p240['rows'][0]['action'], 'enable')
        modes.unified_auth_apply(self.db, dict(q240, token=p240['token'], enable_gpt_confirmed=True))
        g240 = dm.live_grant(self.db, 1, 2, time.time())
        rem240 = g240[1] - time.time()
        self.assertTrue(14300 <= rem240 <= 14430, f'expected ~14400s, got {rem240}')

        # 4) Out-of-bounds temp minutes rejected
        with self.assertRaises(ValueError):
            modes.unified_auth_preview(self.db, dict(modes=modes.defaults(self.db), grant_duration='once', minutes=2, edit=dict(self.contact)))

    def test_4052_08_formal_batch_ui_and_duration_presets(self):
        import desk_rules
        inc_src = (Path(__file__).resolve().parent / 'auto_reply_panel.inc').read_text(encoding='utf-8')
        self.assertIn('contactAuthTable.allowsMultipleSelection=YES;', inc_src)
        self.assertIn('batchAssignSelectedContacts:', inc_src)
        self.assertIn('batchPauseSelectedContacts:', inc_src)
        self.assertIn('batchResumeSelectedContacts:', inc_src)
        self.assertIn('@"batchAssignContacts"', inc_src)
        self.assertIn('@"batchPauseContacts"', inc_src)
        for preset in ('10 分钟', '30 分钟', '60 分钟', '2 小时', '4 小时'):
            self.assertIn(preset, inc_src)

        # End-to-end desk_rules batchAssignContacts forwarding grant_duration='once' + minutes=120
        modes.sr.configure(self.db, 1, 2)
        ext = modes.defaults(self.db, include_extended=True)
        ext['重要联系人'] = 'natural'
        r = desk_rules.act(self.db, {
            'action': 'batchAssignContacts',
            'person_ids': [2],
            'role': '重要联系人',
            'modes': ext,
            'confirm': True,
            'enable_gpt_confirmed': True,
            'grant_duration': 'once',
            'minutes': 120,
        })
        self.assertTrue(r['ok'], r)
        g = dm.live_grant(self.db, 1, 2, time.time())
        self.assertIsNotNone(g)
        self.assertTrue(7100 <= g[1] - time.time() <= 7230)


class TestPhase6Build4053Rework(unittest.TestCase):
    """Build 4053 7-item safety, recovery & verification rework regression suite."""

    def setUp(self):
        import scoped_reply as sr
        self._real_live_adapter = sr._LiveAdapter
        import verify_personal_rules as fixture
        self._p = fixture.Personal('test_scope')
        self._p.setUp()
        self.addCleanup(self._p.doCleanups)
        self.addCleanup(self._p.tearDown)
        self.db = self._p.db
        self.now = self._p.now
        self.contact = dict(person=2, name='测试联系人甲', role='同事', mode='natural')

    def test_4053_01_batch_auth_strictly_scoped_to_selected_contacts(self):
        # fixture.Personal already has TWO verified direct contacts: (room=1, person=2) and (room=2, person=3)
        modes.sr.configure(self.db, 1, 2)
        # 1) Give contact A (person=2, room=1) a PERSISTENT natural grant
        qA = dict(modes=modes.defaults(self.db), confirm=True, grant_duration='persistent', edit=dict(self.contact))
        pA = modes.unified_auth_preview(self.db, qA)
        modes.unified_auth_apply(self.db, dict(qA, token=pA['token'], enable_gpt_confirmed=True))
        grantA_before = dm.live_grant(self.db, 1, 2, time.time())
        planA_before = dm.plan(self.db, 1)
        self.assertIsNotNone(grantA_before)
        self.assertEqual(planA_before[1], 1)

        # 2) Batch-assign ONLY contact B (person=3, room=2) with grant_duration='once', minutes=30!
        ext = modes.defaults(self.db, include_extended=True)
        ext['重要联系人'] = 'natural'
        res = modes.batch_assign_contacts(
            self.db, [3], '重要联系人', modes_override=ext, confirm=True,
            enable_gpt_confirmed=True, grant_duration='once', minutes=30,
        )
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['target_person_ids'], [3])

        # Contact B got 30-min timed grant
        grantB = dm.live_grant(self.db, 2, 3, time.time())
        self.assertIsNotNone(grantB)
        self.assertTrue(1700 <= grantB[1] - time.time() <= 1830)
        self.assertEqual(dm.plan(self.db, 2)[1], 0)

        # Unselected contact A MUST remain 100% untouched (same grant_id, still persistent=1!)
        grantA_after = dm.live_grant(self.db, 1, 2, time.time())
        planA_after = dm.plan(self.db, 1)
        self.assertEqual(grantA_after[0], grantA_before[0])
        self.assertEqual(grantA_after[1], grantA_before[1])
        self.assertEqual(planA_after, planA_before)

    def test_4053_02_auto_recover_baseline_after_worker_restart(self):
        import os
        import scoped_reply as sr
        self._p.natural()
        # Convert room 1 grant into a persistent test-nl-* grant with alive dt_pid & baseline=NULL (post-restart state)
        cur_gid = dm.get(self.db, 1)['grant_id']
        test_gid = 'test-' + cur_gid if not cur_gid.startswith('test-') else cur_gid
        alive_pid = os.getpid()
        anchors = [r[0] for r in self.db.execute("SELECT id FROM context_events WHERE room=1 AND position IS NOT NULL ORDER BY position DESC, id DESC LIMIT 2").fetchall()]
        digest = sr.ai._compute_events_digest(self.db, anchors)
        self_ev = self.db.execute("SELECT id, body, message_key FROM context_events WHERE room=1 AND direction='self' ORDER BY id DESC LIMIT 1").fetchone()
        self_ev_id, self_body, self_mkey = int(self_ev[0]), str(self_ev[1]), str(self_ev[2])
        bhash = sr.adapters.message_text_hash(self_body)
        with self.db:
            self.db.execute("PRAGMA foreign_keys=OFF")
            self.db.execute("UPDATE people SET kind='human' WHERE id=2")
            self.db.execute(
                """INSERT INTO real_send_authorizations(
                    confirmation_id,platform,account_id,room_id,room_kind,person_id,mode,
                    body_hash,body_len,body_safe_summary,status,use_count,max_uses,
                    confirmed_at_ts,expires_at_ts,consumed_task_id
                ) VALUES('CONF-test-4053','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),1,'direct',2,'single_test',
                    ?,?,?,'consumed',1,1,?,?,'task-test-4053')""",
                (bhash, len(self_body), self_body[:20], time.time(), time.time() + 300),
            )
            self.db.execute(
                """INSERT INTO real_send_receipts(
                    receipt_id,task_id,confirmation_id,platform,account_id,room_id,room_kind,person_id,
                    reply_kind,body_hash,body_len,body_safe_summary,submitted_at_ts,final_status,
                    platform_message_key,is_simulated,anomaly,needs_manual_check,self_event_id
                ) VALUES('RCP-test-4053','task-test-4053','CONF-test-4053','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),1,'direct',2,
                    'single_test',?,?,?,?,'CONFIRMED_LOCAL',?,0,0,0,?)""",
                (bhash, len(self_body), self_body[:20], time.time(), self_mkey, self_ev_id),
            )
            rec_id = self.db.execute("SELECT last_insert_rowid()").fetchone()[0]
            self.db.execute("UPDATE ack_grants SET grant_id=?, expires=? WHERE room=1", (test_gid, dm.UNTIL_REVOKED))
            self.db.execute("UPDATE dm_preferences SET grant_id=? WHERE room=1", (test_gid,))
            self.db.execute("CREATE TABLE IF NOT EXISTS dm_schedule(room INTEGER PRIMARY KEY, grant_id TEXT UNIQUE, persistent INTEGER, start TEXT, end TEXT)")
            self.db.execute("INSERT OR REPLACE INTO dm_schedule VALUES(1,?,1,'','')", (test_gid,))
            self.db.execute("""CREATE TABLE IF NOT EXISTS ack_test_pairs(
                grant_id TEXT PRIMARY KEY, room INTEGER, person INTEGER, receipt INTEGER, author INTEGER,
                self_event INTEGER, dt_pid INTEGER, anchor TEXT, anchor_digest TEXT, baseline INTEGER)""")
            self.db.execute(
                "INSERT OR REPLACE INTO ack_test_pairs VALUES(?,1,2,?,11,?,?,?,?,NULL)",
                (test_gid, rec_id, self_ev_id, alive_pid, json.dumps(anchors), digest),
            )
            self.db.execute("PRAGMA foreign_keys=ON")

        self.assertEqual(len(sr.rooms_needing_baseline(self.db)), 1)
        # Wrong DingTalk PID (DingTalk restarted) -> MUST NOT fabricate baseline!
        self.assertEqual(sr.recover_same_pid_baselines(self.db, live_dt_pid=alive_pid + 9999), [])
        self.assertIsNone(self.db.execute("SELECT baseline FROM ack_test_pairs WHERE grant_id=?", (test_gid,)).fetchone()[0])

        # Same alive DingTalk PID (only worker restarted) -> auto-recovers baseline cleanly!
        rec = sr.recover_same_pid_baselines(self.db, live_dt_pid=alive_pid)
        self.assertEqual(len(rec), 1)
        self.assertEqual(rec[0]['room_id'], 1)
        self.assertIsNotNone(self.db.execute("SELECT baseline FROM ack_test_pairs WHERE grant_id=?", (test_gid,)).fetchone()[0])
        self.assertEqual(sr.rooms_needing_baseline(self.db), [])

    def test_4053_03_live_window_probe_before_background_send(self):
        import background_sync as bsync
        stale_ts = time.time() - 40.0
        stale_h = {
            'heartbeat': stale_ts, 'window_probe_ts': stale_ts, 'active_room_id': 1,
            'window_bound': True, 'window_mode_7': 'background_occluded', 'user_typing': False,
        }
        adapter = self._real_live_adapter(self.db, {}, allow_idle_foreground=True, health_dict=stale_h)

        # 1) Live window changed to minimized + user_typing=True -> MUST reflect real minimized state, NOT cached dict!
        with patch.object(bsync, 'window_state', return_value={
            'ok': True, 'state': 'minimized', 'window_mode_7': 'window_minimized',
            'window_bound': False, 'user_typing': True, 'ime_composing': False,
        }):
            h_min = adapter._get_live_health()
        self.assertEqual(h_min['window_mode_7'], 'window_minimized')
        self.assertFalse(h_min['window_bound'])
        self.assertTrue(h_min['user_typing'])
        self.assertGreater(h_min['window_probe_ts'], stale_ts)  # genuinely re-probed, not cached

        # 2) Live window probe failed -> MUST NOT fabricate fresh window_probe_ts!
        # 4077: _LiveAdapter keeps a <0.35s short-TTL per-phase cache; invalidate it
        # first so this assertion exercises a REAL failing probe (the contract under test).
        adapter._invalidate_live_caches()
        with patch.object(bsync, 'window_state', return_value={'ok': False, 'state': 'probe_failed'}):
            h_fail = adapter._get_live_health()
        self.assertFalse(h_fail['window_bound'])
        self.assertEqual(h_fail['window_probe_ts'], stale_ts)

    def test_4053_04_historical_abnormal_drafts_classified_and_reviewed(self):
        import autopilot
        self._p.natural()
        now = time.time()
        old_ts = now - 600.0
        epoch = inbox.consent(self.db)[1]
        inbox.install(self.db)
        # Room 1: tail=4 is existing draft_ready (expired & high risk) and latest incoming -> should promote to manual_review!
        with self.db:
            self.db.execute("UPDATE inbox_draft_jobs SET created=? WHERE tail=4", (old_ts,))
            self.db.execute("UPDATE ai_reply_drafts SET risk_level='high'")
            # Add an older unsent draft_ready (tail=3) superseded by newer incoming tail=4 -> expired_superseded
            self.db.execute(
                "INSERT OR REPLACE INTO inbox_draft_jobs(tail,room,event_ids,source,created,status,next_check,consent_epoch) VALUES(3,1,'[3]','current',?,'draft_ready',0,?)",
                (old_ts - 60, epoch),
            )
            # Room 2 (built-in fixture contact person=3, author=21): incoming id=90 superseded by later self reply (id=91) -> superseded_by_self!
            max_p2 = int(self.db.execute("SELECT coalesce(max(position),0) FROM events WHERE room=2").fetchone()[0] or 0)
            self.db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(90,2,21,'other','你好乙',?,'snapshot','k-90',0)", (max_p2 + 1,))
            self.db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(91,2,20,'self','好的',?,'snapshot','k-91',0)", (max_p2 + 2,))
            self.db.execute(
                "INSERT OR REPLACE INTO inbox_draft_jobs(tail,room,event_ids,source,created,status,next_check,consent_epoch) VALUES(90,2,'[90]','current',?,'draft_ready',0,?)",
                (old_ts, epoch),
            )
            # Room 2: add latest unanswered incoming id=92 with draft_failed -> should open inbox_review!
            self.db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(92,2,21,'other','再确认一下',?,'snapshot','k-92',0)", (max_p2 + 3,))
            self.db.execute(
                "INSERT OR REPLACE INTO inbox_draft_jobs(tail,room,event_ids,source,created,status,next_check,consent_epoch) VALUES(92,2,'[92]','current',?,'draft_failed',0,?)",
                (old_ts, epoch),
            )

        before_cnt = self.db.execute("SELECT count(*) FROM inbox_draft_jobs").fetchone()[0]
        rep = inbox.reconcile_historical_abnormal_drafts(self.db, now_ts=now)
        after_cnt = self.db.execute("SELECT count(*) FROM inbox_draft_jobs").fetchone()[0]
        self.assertEqual(before_cnt, after_cnt, 'must never delete rows!')
        self.assertTrue(any(x['tail'] == 4 for x in rep['promoted_to_manual_review']), rep)
        self.assertTrue(any(x['tail'] == 3 for x in rep['expired_superseded']), rep)
        self.assertTrue(any(x['tail'] == 90 for x in rep['superseded_by_self']), rep)
        self.assertTrue(any(x['tail'] == 92 for x in rep['failed_latest_review']), rep)
        self.assertEqual(self.db.execute("SELECT status FROM inbox_draft_jobs WHERE tail=4").fetchone()[0], 'manual_review')
        self.assertEqual(self.db.execute("SELECT status FROM inbox_draft_jobs WHERE tail=3").fetchone()[0], 'expired_superseded')
        self.assertEqual(self.db.execute("SELECT status FROM inbox_draft_jobs WHERE tail=90").fetchone()[0], 'superseded_by_self')
        self.assertIsNotNone(self.db.execute("SELECT reason FROM inbox_review WHERE room=1 AND tail=4 AND handled IS NULL").fetchone())
        self.assertIsNotNone(self.db.execute("SELECT reason FROM inbox_review WHERE room=2 AND tail=92 AND handled IS NULL").fetchone())
        cls = autopilot.classify_abnormal_drafts(self.db)
        self.assertTrue(cls['ok'])
        self.assertGreaterEqual(cls['open_reviews'], 2)

    def test_4053_05_unified_auth_accessibility_truthfulness(self):
        import send_simulator as ss
        now = time.time()
        q = {'modes': modes.defaults(self.db), 'edit': dict(self.contact, mode='natural')}

        # 1) Healthy independent listener -> background_read ok=True, accessibility_ok=True
        p_ok = modes.unified_auth_preview(
            self.db, q,
            health={'heartbeat': now, 'storage_ok': True, 'state': 'waiting_for_new_page', 'draft_access': 'ready'},
        )
        bg_ok = [c for c in p_ok['checks'] if c['layer'] == 'background_read'][0]
        self.assertTrue(bg_ok['ok'])
        self.assertTrue(bg_ok['accessibility_ok'])
        self.assertIn('信笺监听服务', bg_ok['label'])

        # 2) Genuine listener permission_missing -> background_read ok=False, accessibility_ok=False
        p_bad = modes.unified_auth_preview(
            self.db, q,
            health={'heartbeat': now, 'storage_ok': True, 'state': 'permission_missing', 'draft_access': 'ready'},
        )
        bg_bad = [c for c in p_bad['checks'] if c['layer'] == 'background_read'][0]
        self.assertFalse(bg_bad['ok'])
        self.assertFalse(bg_bad['accessibility_ok'])
        self.assertIn('信笺监听服务', bg_bad['label'])

        # 3) send_simulator treats state='permission_missing' as accessibility_trusted=False
        dt = ss.DingTalkAdapter(db=self.db)
        st = dt.collect_readonly_window_state(
            db=self.db, health_dict={'heartbeat': now, 'state': 'permission_missing', 'storage_ok': True, 'db_identity': 'ok'},
        )
        self.assertFalse(st['accessibility_trusted'])

    def test_4053_06_continuous_dialogue_high_risk_vs_clean_medium(self):
        import scoped_reply as sr
        self._p.natural()
        # Clean medium risk with empty codes is allowed in draft_allowed for R2 discussion
        self.assertTrue(dm.draft_allowed(self.db, 1, 2, [4], 1, 'R1', 'low', '[]'))
        self.assertTrue(sr._draft_risk_blocks_auto_send('high', '["decision_risk_r2","ambiguous_intent"]'))
        self.assertFalse(sr._draft_risk_blocks_auto_send('medium', '[]'))

    def test_4053_07_occluded_non_active_room_roundtrip_readiness(self):
        import background_sync as bsync
        import scoped_reply as sr
        self._p.natural()
        # Simulate occluded DingTalk currently open on a DIFFERENT chat (room 2) while room 1 has a valid draft_ready
        pending = sr.pending_auto_send_rooms(self.db, now_ts=self.now + 12)
        self.assertTrue(any(x['room_id'] == 1 for x in pending))
        with patch.object(bsync, 'window_state', return_value={
            'ok': True, 'state': 'background_occluded', 'window_mode_7': 'background_occluded',
            'window_bound': True, 'number': 12750, 'dingtalk_pid': 54190, 'chat_window_count': 1,
            'ime_composing': False, 'user_typing': False, 'input_box_verified': True, 'input_box_empty': True,
        }):
            h_live = sr._refresh_health_with_live_window_probe({'heartbeat': time.time(), 'active_room_id': 1})
        self.assertEqual(h_live['window_mode_7'], 'background_occluded')
        self.assertTrue(h_live['window_bound'])
        self.assertTrue(h_live['input_box_verified'])
        self.assertTrue(h_live['input_box_empty'])


class TestPhase6Build4054Rework(unittest.TestCase):
    """Build 4054 4-item core rework: GPT consent isolation, atomic rollback, review non-blocking & full E2E."""

    def setUp(self):
        import scoped_reply as sr
        self._real_live_adapter = sr._LiveAdapter
        import verify_personal_rules as fixture
        self._p = fixture.Personal('test_scope')
        self._p.setUp()
        self.addCleanup(self._p.doCleanups)
        self.addCleanup(self._p.tearDown)
        self.db = self._p.db
        self.now = self._p.now
        self.contact = dict(person=2, name='测试联系人甲', role='同事', mode='natural')

    def test_4054_01_gpt_consent_strictly_isolated_for_non_ai_ops(self):
        # Seed default category 同事='natural' (category save without edit), then user explicitly turns GPT OFF!
        modes.sr.configure(self.db, 1, 2)
        q_cat0 = dict(modes=dict(modes.defaults(self.db, include_extended=True), 同事='natural'), confirm=True, grant_duration='persistent')
        p_cat0 = modes.unified_auth_preview(self.db, q_cat0)
        modes.unified_auth_apply(self.db, dict(q_cat0, token=p_cat0['token'], enable_gpt_confirmed=True))
        self.assertEqual(inbox.consent(self.db)[0], 1)

        # User explicitly disables GPT master consent
        inbox.set_consent(self.db, False)
        self.assertEqual(inbox.consent(self.db)[0], 0)
        self.assertTrue(inbox.is_gpt_master_explicitly_disabled(self.db))

        cur_ext = modes.defaults(self.db, include_extended=True)
        self.assertEqual(cur_ext['同事'], 'natural')

        # 1) Setting contact to 'listen' (even with enable_gpt_confirmed=True & 同事='natural' in defaults!) MUST NOT re-enable GPT!
        q_lis = dict(modes=cur_ext, confirm=True, enable_gpt_confirmed=True, edit=dict(self.contact, mode='listen'))
        p_lis = modes.unified_auth_preview(self.db, q_lis)
        self.assertFalse(p_lis['needs_gpt_confirm'])
        gpt_ck = [c for c in p_lis['checks'] if c['layer'] == 'gpt_cloud'][0]
        self.assertEqual(gpt_ck['label'], '当前模式无需 GPT')
        modes.unified_auth_apply(self.db, dict(q_lis, token=p_lis['token']))
        self.assertEqual(inbox.consent(self.db)[0], 0)

        # 2) Setting contact to 'off' MUST NOT re-enable GPT!
        q_off = dict(modes=cur_ext, confirm=True, enable_gpt_confirmed=True, edit=dict(self.contact, mode='off'))
        p_off = modes.unified_auth_preview(self.db, q_off)
        modes.unified_auth_apply(self.db, dict(q_off, token=p_off['token']))
        self.assertEqual(inbox.consent(self.db)[0], 0)

        # 3) Category change lowering 客户 -> 'off' (while 同事 remains 'natural') MUST NOT re-enable GPT!
        mod_cat = dict(cur_ext, 客户='off')
        q_cat = dict(modes=mod_cat, confirm=True, enable_gpt_confirmed=True)
        p_cat = modes.unified_auth_preview(self.db, q_cat)
        modes.unified_auth_apply(self.db, dict(q_cat, token=p_cat['token']))
        self.assertEqual(inbox.consent(self.db)[0], 0)

        # 4) batch_assign_contacts to 陌生人 ('listen') or 禁止回复 ('off') MUST NOT re-enable GPT!
        r_stranger = modes.batch_assign_contacts(self.db, [3], '陌生人', modes_override=cur_ext, confirm=True, enable_gpt_confirmed=True)
        self.assertTrue(r_stranger['ok'])
        self.assertEqual(inbox.consent(self.db)[0], 0)
        r_ban = modes.batch_assign_contacts(self.db, [3], '禁止回复', modes_override=cur_ext, confirm=True, enable_gpt_confirmed=True)
        self.assertTrue(r_ban['ok'])
        self.assertEqual(inbox.consent(self.db)[0], 0)

        # 5) batch_classify_apply into 陌生人 ('listen') MUST NOT re-enable GPT!
        with self.db:
            self.db.execute("DELETE FROM reply_execution_policies WHERE scope_type='contact' AND person_id=2")
            self.db.execute("DELETE FROM dm_preferences WHERE room=1")
        p_cls = modes.batch_classify_preview(self.db, {'role': '陌生人', 'modes': cur_ext})
        if p_cls['count'] > 0:
            modes.batch_classify_apply(self.db, {'role': '陌生人', 'modes': cur_ext, 'token': p_cls['token'], 'confirm': True, 'enable_gpt_confirmed': True})
        self.assertEqual(inbox.consent(self.db)[0], 0)

    def test_4054_02_gpt_consent_rolls_back_atomically_on_failure(self):
        import group_rules as gr
        modes.sr.configure(self.db, 1, 2)
        inbox.set_consent(self.db, False)
        self.assertEqual(inbox.consent(self.db)[0], 0)
        grants_before = self.db.execute("SELECT count(*) FROM inbox_draft_grants").fetchone()[0]
        disabled_before = inbox.is_gpt_master_explicitly_disabled(self.db)
        self.assertTrue(disabled_before)

        # Case A: modes.apply fails mid-transaction -> GPT consent MUST stay OFF and grants unchanged!
        q_apply = dict(modes=modes.defaults(self.db, include_extended=True), confirm=True, grant_duration='persistent',
                       enable_gpt_confirmed=True, edit=dict(self.contact, mode='natural'))
        p_apply = modes.unified_auth_preview(self.db, q_apply)
        with patch.object(modes.sr, 'configure', side_effect=RuntimeError('injected_apply_fail')):
            with self.assertRaises(RuntimeError):
                modes.unified_auth_apply(self.db, dict(q_apply, token=p_apply['token']))
        self.assertEqual(inbox.consent(self.db)[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM inbox_draft_grants").fetchone()[0], grants_before)
        self.assertTrue(inbox.is_gpt_master_explicitly_disabled(self.db))

        # Case B: batch_assign_contacts fails mid-transaction -> BOTH contact role AND GPT consent roll back!
        orig_role = modes.rp.get_contact_execution_policy(self.db, 2)['role']
        ext = dict(modes.defaults(self.db, include_extended=True), 重要联系人='natural')
        with patch.object(modes.sr, 'configure', side_effect=RuntimeError('injected_batch_fail')):
            with self.assertRaises(RuntimeError):
                modes.batch_assign_contacts(self.db, [2], '重要联系人', modes_override=ext, confirm=True, enable_gpt_confirmed=True)
        self.assertEqual(modes.rp.get_contact_execution_policy(self.db, 2)['role'], orig_role)
        self.assertEqual(inbox.consent(self.db)[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM inbox_draft_grants").fetchone()[0], grants_before)

        # Case C: group_rules.save_group_rule fails mid-transaction -> BOTH group rule AND GPT consent roll back!
        with self.db:
            self.db.execute("INSERT INTO conversations(id,platform,account_id,kind,title,identity_status) VALUES(99,'dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),'group','测试群99','confirmed')")
        with patch.object(gr.RSE, 'save_real_send_policy', side_effect=RuntimeError('injected_group_fail')):
            with self.assertRaises(RuntimeError):
                gr.save_group_rule(self.db, 99, 'at_auto')
        self.assertIsNone(gr.get(self.db, 99))
        self.assertEqual(inbox.consent(self.db)[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM inbox_draft_grants").fetchone()[0], grants_before)

    def test_4054_03_historical_review_non_blocking_while_fresh_and_uncertain_block(self):
        import desk_rules
        modes.sr.configure(self.db, 1, 2)
        q_en = dict(modes=modes.defaults(self.db, include_extended=True), confirm=True, grant_duration='persistent', edit=dict(self.contact, mode='natural'))
        p_en = modes.unified_auth_preview(self.db, q_en)
        modes.unified_auth_apply(self.db, dict(q_en, token=p_en['token'], enable_gpt_confirmed=True))
        now = time.time()
        # Ensure grant floor = 4 on room 1
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO events(id,room,author,direction,body,position,source,message_key,eligible,captured_at) VALUES(4,1,11,'other','文档能发吗',4,'snapshot','k-4',0,datetime('now','-6 hours'))")
            self.db.execute("UPDATE ack_grants SET floor=4, expires=? WHERE room=1", (now + 3600,))
            self.db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible,captured_at) VALUES(5,1,11,'other','今天能打款吗',5,'snapshot','k-5',0,datetime('now'))")
            self.db.execute("INSERT OR REPLACE INTO inbox_review(tail,room,reason,opened,handled) VALUES(5,1,'finance',?,NULL)", (now - 120.0,))

        # 1) Fresh (<30 min) active post-floor review MUST still block auto-reply!
        self.assertTrue(dm.prior_review(self.db, 1, -1, now_ts=now))

        # 2) Same review after 40 min (> REVIEW_BLOCK_WINDOW_SEC=1800s):
        #    MUST remain visible in 待确认 (review_groups), yet NO LONGER block future low-risk conversations!
        self.assertEqual(len(desk_rules.review_groups(self.db)), 1)
        self.assertFalse(dm.prior_review(self.db, 1, -1, now_ts=now + 2400.0))

        # 3) Historical pre-floor review (tail=4 <= floor=4) opened recently at `now`:
        #    STILL visible in 待确认, yet MUST NOT freeze room 1 (`auto_running`)!
        with self.db:
            self.db.execute("DELETE FROM inbox_review WHERE room=1")
            self.db.execute("INSERT INTO inbox_review(tail,room,reason,opened,handled) VALUES(4,1,'risk',?,NULL)", (now,))
        self.assertEqual(len(desk_rules.review_groups(self.db)), 1)
        self.assertFalse(dm.prior_review(self.db, 1, -1, now_ts=now))
        h_ok = {'heartbeat': now, 'storage_ok': True, 'state': 'ok', 'draft_access': 'ready', 'window_mode_7': 'background_occluded'}
        ov = modes.compute_runtime_overview(self.db, h_ok)
        self.assertEqual(ov['contact_details']['2']['live_exec_code'], 'auto_running')
        self.assertEqual(ov['summary']['actual_auto_count'], 1)
        self.assertEqual(ov['summary']['pending_review_count'], 1)

        # 4) `send_uncertain` review ALWAYS blocks even after 2 hours until user explicitly inspects & handles!
        with self.db:
            self.db.execute("UPDATE inbox_review SET reason='send_uncertain', tail=5 WHERE room=1")
        self.assertTrue(dm.prior_review(self.db, 1, -1, now_ts=now + 7200.0))

    def test_4054_04_occluded_cross_room_burst_auto_send_and_manual_review_e2e(self):
        import autopilot
        import background_sync as bsync
        import scoped_reply as sr
        self._p.natural()
        # 1) Multi-message burst [3, 4] already queued on room 1 while DingTalk is occluded on room 2 (cross-room!)
        pending = sr.pending_auto_send_rooms(self.db, now_ts=self.now + 12)
        self.assertTrue(any(r['room_id'] == 1 and r['item']['trigger_event_ids'] == [3, 4] for r in pending), pending)

        # 2) Live window probe under background_occluded verifies bound & empty input box
        with patch.object(bsync, 'window_state', return_value={
            'ok': True, 'state': 'background_occluded', 'window_mode_7': 'background_occluded',
            'window_bound': True, 'number': 12750, 'dingtalk_pid': 54190, 'chat_window_count': 1,
            'ime_composing': False, 'user_typing': False, 'input_box_verified': True, 'input_box_empty': True,
        }):
            h_occ = sr._refresh_health_with_live_window_probe({'heartbeat': time.time(), 'active_room_id': 1})
        self.assertEqual(h_occ['window_mode_7'], 'background_occluded')
        self.assertTrue(h_occ['window_bound'] and h_occ['input_box_empty'])

        # 3) Auto-send low-risk burst [3, 4] -> CONFIRMED_LOCAL + ledger synced to 已自动回复
        with patch('time.time', return_value=self.now + 12):
            res_send = sr.tick(self.db, dict(self._p.h, window_mode_7='background_occluded', _live_account_read_at=self.now + 12))
        self.assertEqual(res_send, 'CONFIRMED_LOCAL')
        self.assertEqual(self._p.adapter.submit_calls, 1)
        led = self.db.execute("SELECT terminal_state FROM message_processing_ledger WHERE tail_event_id=4").fetchone()
        self.assertIsNotNone(led)
        self.assertEqual(led[0], '已自动回复')

        # 4) Subsequent high-risk incoming message -> strictly manual_review (0 auto-send!) + composer fill + popup cache!
        job_hr = self._p.add(6, '请把合同和付款账号发我一下', 30)
        with patch('time.time', return_value=self.now + 50):
            st_hr = self._p.runjob(job_hr, 50)
        self.assertEqual(st_hr, 'manual_review')
        self.assertIsNone(sr.candidate(self.db, 1, self.now + 51))
        self.assertEqual(self._p.adapter.submit_calls, 1, 'high-risk message MUST NOT trigger auto-send!')
        now_r = time.time()
        h_rev = {'heartbeat': now_r, 'window_probe_ts': now_r, 'active_room_id': 1, 'session_verified': True,
                 'dingtalk_pid': 54190, 'window_number': 12750, 'window_bound': True}
        cards = autopilot.pending_review_cards(self.db, h_rev)
        self.assertTrue(any(c['tail'] == 6 for c in cards), cards)
        with patch.object(autopilot, '_write_popup_cards_cache') as mock_pop:
            fill_r = autopilot.fill_review_draft(
                self.db, 6, '收到，合同和付款信息我核对后回复您。', health=h_rev,
                native_fn=lambda op, data: 'ready' if op == 'probe' else 'filled',
            )
            self.assertTrue(fill_r['ok'], fill_r)
            mock_pop.assert_called_once()
        cards2 = autopilot.pending_review_cards(self.db, h_rev)
        self.assertTrue(next(c for c in cards2 if c['tail'] == 6)['filled_in_dingtalk'])

    def test_4054_05_stale_orphan_popup_cleanup_and_prefill_refresh(self):
        import autopilot
        # 1) Legacy orphan review_popup process without meta file MUST be terminated before launching fresh popup
        killed = []
        with patch.object(autopilot, 'POPUP_META_FILE', Path('/tmp/nonexistent_xinjian_popup_meta_test.json')), \
             patch.object(autopilot, '_find_running_review_popup_pids', return_value=[48986]), \
             patch.object(autopilot, '_terminate_pid_and_wait', side_effect=lambda p, **kw: killed.append(p) or True), \
             patch.dict(os.environ, {'XINJIAN_NO_POPUP': '0'}):
            res = autopilot.cleanup_stale_review_popup(expected_build='4054')
        self.assertTrue(res)
        self.assertEqual(killed, [48986])

        # 2) refresh_review_popup(force_show=True) updates cards cache and relaunches/refreshes popup
        #    even if tail was ALREADY recorded in review_popup_notified earlier (e.g. before composer fill)!
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO inbox_review(tail,room,reason,opened,handled) VALUES(4,1,'legal',?,NULL)", (time.time(),))
            self.db.execute("CREATE TABLE IF NOT EXISTS review_popup_notified(tail INTEGER PRIMARY KEY, room INTEGER NOT NULL, notified_at REAL NOT NULL)")
            self.db.execute("INSERT OR REPLACE INTO review_popup_notified(tail,room,notified_at) VALUES(4,1,?)", (time.time(),))
        h_rev = {'heartbeat': time.time(), 'active_room_id': 1, 'session_verified': True}
        with patch.object(autopilot, 'is_macos_screen_locked', return_value=False), \
             patch.object(autopilot, '_write_popup_cards_cache') as mock_cache, \
             patch.object(autopilot, 'cleanup_stale_review_popup', return_value=False) as mock_clean, \
             patch.object(autopilot.subprocess, 'Popen') as mock_popen, \
             patch.dict(os.environ, {'XINJIAN_NO_POPUP': '0'}):
            shown = autopilot.refresh_review_popup(self.db, h_rev, force_show=True)
        self.assertTrue(shown)
        mock_cache.assert_called_once()
        mock_clean.assert_called_once()
        mock_popen.assert_called_once()
        # 3) Regression guard: review_popup.m must NEVER call blocking [NSSound soundNamed:...] on main thread
        popup_src = (Path(autopilot.__file__).resolve().parent / 'review_popup.m').read_text(encoding='utf-8')
        self.assertNotIn('[NSSound soundNamed:', popup_src)
        self.assertIn('windowWillClose:', popup_src)

    def test_4054_06_unsent_draft_during_autosend_does_not_abort_restore(self):
        import background_sync as bsync
        # Verify the exact guard logic in background_sync._on_idle_room_synced:
        # While `_sr.busy()` is actively writing into DingTalk's composer, `unsent_draft_present` MUST NOT
        # be misclassified as `user_active`, whereas genuine keyboard/mouse activity MUST abort immediately!
        src = Path(bsync.__file__).read_text(encoding='utf-8')
        self.assertIn("_act_why != 'unsent_draft_present'", src)
        # Verify real keyboard/mouse activity still fails check_operation_guards with non-draft reason
        import auto_sync as _as
        ok_draft, why_draft = _as.check_operation_guards(
            {'ok': True, 'input_has_draft': True, 'keyboard_idle_seconds': 60.0, 'app_active': True},
            {'idle_threshold_sec': 30, 'paused': False},
            synthetic_context={'min_kbd_idle': 30.0},
        )
        self.assertFalse(ok_draft)
        self.assertEqual(why_draft, 'unsent_draft_present')
        ok_kbd, why_kbd = _as.check_operation_guards(
            {'ok': True, 'input_has_draft': False, 'keyboard_idle_seconds': 0.5, 'app_active': True},
            {'idle_threshold_sec': 30, 'paused': False},
            synthetic_context={'min_kbd_idle': 30.0},
        )
        self.assertFalse(ok_kbd)
        self.assertNotEqual(why_kbd, 'unsent_draft_present')

    def test_4054_07_ai_autosend_never_closes_manual_review(self):
        import hashlib
        import message_ledger as ml
        import review_handoff as rh
        self._p.natural()
        now = time.time()
        ml.install_ledger(self.db)
        with self.db:
            self.db.execute(
                "INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible,captured_at) "
                "VALUES(10,1,11,'other','文档今天下午发我可以吗？',10,'snapshot','k-10',0,datetime(?,'unixepoch'))",
                (now - 600,),
            )
            self.db.execute(
                "INSERT INTO inbox_review(tail,room,reason,opened,handled) VALUES(10,1,'risk',?,NULL)",
                (now - 500,),
            )
            ml.upsert_ledger_entry(self.db, room_id=1, person_id=2, tail_event_id=10, trigger_event_ids=[10], received_at=now - 600, terminal_state='待人工审核', terminal_reason='risk', now_ts=now - 500)
            # Newer low-risk turn + AI auto-sent self reply (id=12) — first test the 150ms race BEFORE self_event_id is written!
            self.db.execute(
                "INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible,captured_at) "
                "VALUES(11,1,11,'other','在吗？',11,'snapshot','k-11',0,datetime(?,'unixepoch'))",
                (now - 20,),
            )
            self.db.execute(
                "INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible,captured_at) "
                "VALUES(12,1,10,'self','在的，想聊什么呀？',12,'snapshot','k-12',0,datetime(?,'unixepoch'))",
                (now - 5,),
            )
            bhash = hashlib.sha256('在的，想聊什么呀？'.encode('utf-8')).hexdigest()[:20]
            self.db.execute(
                """INSERT INTO real_send_receipts(
                    receipt_id,task_id,confirmation_id,platform,account_id,room_id,room_kind,person_id,
                    trigger_event_ids_json,reply_kind,is_simulated,body_hash,body_len,body_safe_summary,
                    submitted_at_ts,final_status,self_event_id)
                   VALUES('RCP-race-12','ack-1-11','CONF-race-12','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),1,'direct',2,
                          '[11]','scoped_ack',0,?,7,'在的，想聊什么呀？',?,'SUBMITTING',NULL)""",
                (bhash, now - 6),
            )

        # 1) During the 150ms race (self_event_id IS NULL, final_status='SUBMITTING'), NONE of the settlement paths may close #10!
        self.assertEqual(dm.archive_superseded_reviews(self.db), 0)
        self.assertEqual(rh.settle_only(self.db, {'active_room_id': 1, 'session_verified': True}), 'way_a_unified')
        self.assertIsNone(self.db.execute("SELECT handled FROM inbox_review WHERE tail=10").fetchone()[0])
        self.assertEqual(self.db.execute("SELECT terminal_state FROM message_processing_ledger WHERE tail_event_id=10").fetchone()[0], '待人工审核')

        # 2) Even after receipt finishes CONFIRMED_LOCAL (self_event_id=12), AI auto-send MUST STILL NOT close #10!
        with self.db:
            self.db.execute("UPDATE real_send_receipts SET final_status='CONFIRMED_LOCAL', self_event_id=12 WHERE receipt_id='RCP-race-12'")
        self.assertEqual(dm.archive_superseded_reviews(self.db), 0)
        self.assertEqual(rh.settle_only(self.db, {'active_room_id': 1, 'session_verified': True}), 'way_a_unified')
        self.assertIsNone(self.db.execute("SELECT handled FROM inbox_review WHERE tail=10").fetchone()[0])
        self.assertTrue(dm.is_blocking_review(self.db, 1, 10, 'risk', now - 500, now_ts=now))

        # 3) A later turn (#13 high-risk) followed by a genuine HUMAN reply (#14, no receipt) settles #13 ONLY, NOT #10!
        with self.db:
            self.db.execute(
                "INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible,captured_at) "
                "VALUES(13,1,11,'other','明天合同能定吗？',13,'snapshot','k-13',0,datetime(?,'unixepoch'))",
                (now - 2,),
            )
            self.db.execute("INSERT INTO inbox_review(tail,room,reason,opened,handled) VALUES(13,1,'legal',?,NULL)", (now - 2,))
            ml.upsert_ledger_entry(self.db, room_id=1, person_id=2, tail_event_id=13, trigger_event_ids=[13], received_at=now - 2, terminal_state='待人工审核', terminal_reason='legal', now_ts=now - 2)
            self.db.execute(
                "INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible,captured_at) "
                "VALUES(14,1,10,'self','合同我明天确认后回你',14,'snapshot','k-14',0,datetime(?,'unixepoch'))",
                (now,),
            )
        self.assertEqual(dm.archive_superseded_reviews(self.db), 1)
        self.assertIsNotNone(self.db.execute("SELECT handled FROM inbox_review WHERE tail=13").fetchone()[0])
        self.assertIsNone(self.db.execute("SELECT handled FROM inbox_review WHERE tail=10").fetchone()[0])
        self.assertEqual(self.db.execute("SELECT terminal_state FROM message_processing_ledger WHERE tail_event_id=13").fetchone()[0], '已人工回复')
        self.assertEqual(self.db.execute("SELECT terminal_state FROM message_processing_ledger WHERE tail_event_id=10").fetchone()[0], '待人工审核')

    def test_4054_08_existing_draft_contact_never_unexpectedly_enables_gpt(self):
        # Contact 2 already configured as 客户 -> draft (人工审核), then user explicitly turns GPT OFF!
        modes.sr.configure(self.db, 1, 2)
        ext0 = dict(modes.defaults(self.db, include_extended=True), 客户='draft', 领导='draft')
        q0 = dict(modes=ext0, confirm=True, enable_gpt_confirmed=True)
        p0 = modes.unified_auth_preview(self.db, q0)
        modes.unified_auth_apply(self.db, dict(q0, token=p0['token']))
        q_c2 = dict(modes=ext0, confirm=True, enable_gpt_confirmed=True, edit=dict(self.contact, role='客户', mode='draft'))
        p_c2 = modes.unified_auth_preview(self.db, q_c2)
        modes.unified_auth_apply(self.db, dict(q_c2, token=p_c2['token']))
        self.assertEqual(dm.get(self.db, 1)['mode'], 'draft')

        # User explicitly turns GPT master consent OFF
        inbox.set_consent(self.db, False)
        self.assertEqual(inbox.consent(self.db)[0], 0)

        # 1) Category save changing ANOTHER category (普通联系人 -> off) while Contact 2 is ALREADY `draft` MUST NOT re-enable GPT!
        ext1 = dict(modes.defaults(self.db, include_extended=True), 普通联系人='off')
        q_cat = dict(modes=ext1, confirm=True, enable_gpt_confirmed=True)
        p_cat = modes.unified_auth_preview(self.db, q_cat)
        self.assertFalse(p_cat['needs_gpt_confirm'])
        modes.unified_auth_apply(self.db, dict(q_cat, token=p_cat['token']))
        self.assertEqual(inbox.consent(self.db)[0], 0)

        # 2) Changing Contact 2's role from 客户(draft) -> 领导(draft) with mode='inherit' MUST NOT re-enable GPT!
        cur_ext = modes.defaults(self.db, include_extended=True)
        q_role = dict(modes=cur_ext, confirm=True, enable_gpt_confirmed=True, edit=dict(self.contact, role='领导', mode='inherit'))
        p_role = modes.unified_auth_preview(self.db, q_role)
        self.assertFalse(p_role['needs_gpt_confirm'])
        modes.unified_auth_apply(self.db, dict(q_role, token=p_role['token']))
        self.assertEqual(inbox.consent(self.db)[0], 0)

        # 3) Batch-assigning Contact 2 (already draft) to 客户(draft) MUST NOT re-enable GPT!
        r_ba = modes.batch_assign_contacts(self.db, [2], '客户', modes_override=cur_ext, confirm=True, enable_gpt_confirmed=True)
        self.assertTrue(r_ba['ok'])
        self.assertEqual(inbox.consent(self.db)[0], 0)

        # 4) Switching Contact 2 from listen -> draft (genuine new AI activation!) DOES require & enable GPT!
        q_lis = dict(modes=cur_ext, confirm=True, enable_gpt_confirmed=True, edit=dict(self.contact, role='陌生人', mode='listen'))
        p_lis = modes.unified_auth_preview(self.db, q_lis)
        modes.unified_auth_apply(self.db, dict(q_lis, token=p_lis['token']))
        self.assertEqual(inbox.consent(self.db)[0], 0)
        q_new_draft = dict(modes=cur_ext, confirm=True, enable_gpt_confirmed=True, edit=dict(self.contact, role='客户', mode='draft'))
        p_new_draft = modes.unified_auth_preview(self.db, q_new_draft)
        self.assertTrue(p_new_draft['needs_gpt_confirm'])
        modes.unified_auth_apply(self.db, dict(q_new_draft, token=p_new_draft['token']))
        self.assertEqual(inbox.consent(self.db)[0], 1)

    def test_4054_09_cross_room_autosend_restores_origin_chat_and_app(self):
        import auto_sync as _as
        import background_ops as _bgo
        import discover_sessions as _ds
        _ds.ensure_tables(self.db)
        _as.ensure_tables(self.db)
        _bgo.install_background_ops_tables(self.db)
        _bgo.update_background_policy(self.db, {
            'background_mode': 'foreground_assisted', 'idle_threshold_sec': 30,
            'allow_change_unread': True, 'allow_activate_dingtalk': True, 'allow_move_mouse': True,
        })
        _as.save_sync_config(self.db, {
            'mode': 'idle_auto_sync', 'idle_threshold_sec': 30,
            'read_state_warning_acked': True, 'auto_restore_origin': True, 'paused': False,
        })
        # Create an origin room (room 99) and an unread target room (room 1) with an open sync task/batch
        with self.db:
            self.db.execute("INSERT INTO conversations(id,platform,account_id,kind,title,identity_status) VALUES(99,'dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),'direct','原办公会话','confirmed')")
            self.db.execute("INSERT INTO identities(id,room,label,person,sender_type,confidence) VALUES(901,99,'我',1,'self','confirmed')")
            self.db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(900,99,901,'self','原会话锚点',1,'snapshot','k-orig-900',0)")
            self.db.execute(
                "INSERT INTO session_sync_tasks(id,source,room_id,room_hash,title,unread,preview_hash,preview_text,task_state,awaiting_new_event) "
                "VALUES(501,'session_list',1,'h-room-1','测试联系人甲',1,'ph-50','在吗？','awaiting_open',1)"
            )
            _as.record_incoming_batch(self.db, 501, 1, 'h-room-1', '测试联系人甲', 1, 'ph-50', '在吗？', explicit_baseline_event_id=4)

        state = {'room': '原办公会话', 'frontmost': 'com.google.Chrome', 'draft_in_box': False, 'selects': [], 'restores': []}

        class _FakeStore:
            def __init__(self, db):
                self.db = db
                self.last_room_id = 1
                self.last_resolution = {'status': 'resolved', 'room_id': 1}
                self.t = type('_T', (), {'resolve_pending': lambda _s, room_id=None: 0})()

            def put(self, title, rows, evidence=None, mode='history', room_meta=None):
                with self.db:
                    self.db.execute(
                        "INSERT OR IGNORE INTO events(id,room,author,direction,body,position,source,message_key,eligible) "
                        "VALUES(50,1,11,'other','在吗？',50,'snapshot','k-50',0)"
                    )
                    self.db.execute("INSERT OR IGNORE INTO snapshots(id,room,digest,batch,status) VALUES(50,1,'d50','[]','saved')")
                    self.db.execute("INSERT OR IGNORE INTO capture_links(snapshot_id,event_id,row_index,digest) VALUES(50,4,0,'a'),(50,50,1,'b')")

        def _inspect():
            return {
                'ok': True, 'idle_seconds': 45.0, 'keyboard_idle_seconds': 45.0,
                'scroll_idle_seconds': 45.0, 'mouse_click_idle_seconds': 45.0,
                'right_click_idle_seconds': 45.0, 'mouse_x': 500.0, 'mouse_y': 400.0,
                'frontmost_bundle_id': state['frontmost'], 'app_active': (state['frontmost'] == 'com.alibaba.DingTalkMac'),
                'input_has_draft': state['draft_in_box'], 'modal_active': False,
                'call_or_file_dialog_active': False, 'window_frame': [0, 0, 1200, 800],
            }

        def _select(title, min_idle=25.0, synthetic_context=None):
            state['selects'].append(title)
            state['room'] = title
            state['frontmost'] = 'com.alibaba.DingTalkMac'
            return {'ok': True, 'method': 'ax_click', 'saved_mouse_x': 500.0, 'saved_mouse_y': 400.0}

        def _read():
            if state['room'] == '原办公会话':
                return ('原办公会话', [['k-orig-900', 'self', '我', '原会话锚点']], {}, {'room_id': 99})
            return ('测试联系人甲', [['k-4', 'other', '测试联系人甲', '文档能发吗'], ['k-50', 'other', '测试联系人甲', '在吗？']], {}, {'room_id': 1})

        def _restore_app(bundle_id, synthetic_context=None):
            state['restores'].append(bundle_id)
            state['frontmost'] = bundle_id
            return {'ok': True, 'bundle_id': bundle_id}

        def _on_synced(*, room_id, room_title, new_event_ids, is_user_active_fn):
            # Simulate our own real_send writing draft into DingTalk composer (input_has_draft=True)
            state['draft_in_box'] = True
            act, why = is_user_active_fn()
            # Guard reports unsent_draft_present — our background_sync loop ignores ONLY unsent_draft_present while _sr.busy()!
            self.assertTrue(act and why == 'unsent_draft_present')
            # Message submitted -> composer empty again!
            state['draft_in_box'] = False
            act2, why2 = is_user_active_fn()
            self.assertFalse(act2, why2)
            return 'auto_replied'

        rep = _as.execute_pending_sync_cycle(
            _FakeStore(self.db),
            origin_room_title='原办公会话',
            origin_room_id=99,
            inspect_fn=_inspect,
            select_fn=_select,
            read_page_fn=_read,
            restore_app_fn=_restore_app,
            on_room_synced_fn=_on_synced,
        )
        self.assertTrue(rep.get('restored_origin'), rep)
        self.assertTrue(rep.get('restore_verified_by_reread'), rep)
        self.assertTrue(rep.get('restored_frontmost_app'), rep)
        self.assertFalse(rep.get('aborted_by_user'), rep)
        self.assertEqual(state['selects'], ['测试联系人甲', '原办公会话'])
        self.assertEqual(state['restores'], ['com.google.Chrome'])
        self.assertEqual(state['room'], '原办公会话')
        self.assertEqual(state['frontmost'], 'com.google.Chrome')


class TestPhase6Build4055StyleAndNaturalness(unittest.TestCase):
    """Build 4055: Reply naturalness, anti-repetition & contact-role style optimization."""

    def setUp(self):
        import verify_personal_rules as fixture
        self._p = fixture.Personal('test_scope')
        self._p.setUp()
        self.addCleanup(self._p.doCleanups)
        self.addCleanup(self._p.tearDown)
        self.db = self._p.db
        self.now = self._p.now

    def test_4055_01_style_learning_excludes_ai_autosent_self_echo(self):
        import memory_engine as ME
        ME.install_memory_tables(self.db)
        with self.db:
            self.db.execute(
                "INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) "
                "VALUES(20,1,10,'self','在的，想聊什么呀？',20,'snapshot','k-ai-20',0)"
            )
            self.db.execute(
                "INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) "
                "VALUES(21,1,10,'self','好，等下我看一眼回你',21,'snapshot','k-hu-21',0)"
            )
            self.db.execute(
                "INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) "
                "VALUES(22,1,10,'self','第一个没有，你问下小张看看',22,'snapshot','k-hu-22',0)"
            )
            self.db.execute(
                """INSERT INTO real_send_receipts(
                    receipt_id,task_id,confirmation_id,platform,account_id,room_id,room_kind,person_id,
                    trigger_event_ids_json,reply_kind,is_simulated,body_hash,body_len,body_safe_summary,
                    submitted_at_ts,final_status,self_event_id)
                   VALUES('RCP-ai-20','ack-1-4','CONF-ai-20','dingtalk','default',1,'direct',2,
                          '[4]','scoped_ack',0,'h20',7,'在的，想聊什么呀？',?,'CONFIRMED_LOCAL',20)""",
                (time.time(),),
            )
        rep = ME.learn_communication_styles(self.db)
        self.assertTrue(rep.get('ok'), rep)
        self.assertGreaterEqual(rep.get('excluded_counts', {}).get('ai_auto_sent', 0), 1)
        st = ME._fetch_style_row(self.db, 'person', '2')
        self.assertIsNotNone(st)
        self.assertNotIn('在的，想聊什么呀？', st.get('examples') or [])

    def test_4055_02_contact_role_synced_to_style_and_prompt(self):
        import ai_assistant as ai
        import memory_engine as ME
        import reply_style_engine as rse
        # Even when contact_profiles has placeholder '未确认联系人', reply_execution_policies.role='领导' MUST win!
        ME.install_memory_tables(self.db)
        modes.rp.set_contact_execution_policy(self.db, 2, role='领导')
        self.assertEqual(rse.resolve_contact_role(self.db, 2, room_id=1), '领导')
        self.assertEqual(rse.default_style_for_role('领导'), 'formal')
        self.assertEqual(rse.default_style_for_role('客户'), 'polite')
        self.assertEqual(rse.default_style_for_role('同事'), 'natural')
        eff = ME.resolve_effective_style(self.db, person_id=2, room_id=1)
        self.assertEqual(eff['category'], '领导')
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(4,1,11,'other','今天项目进展如何？',4,'snapshot','k-4-style',0)")
        bundle = ai.build_unified_context(self.db, 1, context_mode='latest_batch', reply_style='formal', selected_event_ids=[4])
        usr_p = bundle['payload']['user_prompt']
        self.assertIn('正式商务', usr_p)
        self.assertIn('对方是领导', usr_p)

    def test_4055_03_recent_self_avoid_privacy_isolation_and_scoped_receipt(self):
        import ai_assistant as ai
        import reply_style_engine as rse
        with self.db:
            self.db.execute("INSERT INTO conversations(id,platform,account_id,kind,title,identity_status) VALUES(88,'dingtalk','default','direct','其他联系人','confirmed')")
            self.db.execute("INSERT INTO identities(id,room,label,person,sender_type,confidence) VALUES(880,88,'我',1,'self','confirmed')")
            # Other room self phrase MUST NOT leak into room 1
            self.db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(881,88,880,'self','其他会话的措辞',1,'snapshot','k-881',0)")
            # Room 1: mix of safe short self phrase + sensitive/financial/URL/digit self phrases (before event 40)
            self.db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(30,1,10,'self','在的，想聊什么呀？',30,'snapshot','k-30',0)")
            self.db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(31,1,10,'self','已给王总转5000元',31,'snapshot','k-31',0)")
            self.db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(32,1,10,'self','验证码是889900',32,'snapshot','k-32',0)")
            self.db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(33,1,10,'self','https://internal.example.com/a',33,'snapshot','k-33',0)")
            self.db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(40,1,11,'other','在吗？',40,'snapshot','k-40',0)")
        avoid = rse.collect_recent_self_avoid_phrases(self.db, 1, before_event_id=40)
        self.assertIn('在的，想聊什么呀？', avoid)
        self.assertNotIn('其他会话的措辞', avoid)
        for bad in ('5000', '889900', 'internal.example.com'):
            self.assertFalse(any(bad in x for x in avoid), avoid)
        # latest_batch bundle MUST keep included_event_ids == [40] strictly AND NEVER leak out-of-scope event #30 into cloud user_prompt!
        bundle = ai.build_unified_context(self.db, 1, context_mode='latest_batch', selected_event_ids=[40])
        self.assertEqual(bundle['included_event_ids'], [40])
        self.assertNotIn('在的，想聊什么呀？', bundle['payload']['user_prompt'])
        self.assertEqual(bundle['style_meta']['prompt_recent_self_avoid'], [])
        # When event #30 IS explicitly inside included_event_ids (e.g. recent_20), it IS authorized to appear in prompt_recent_self_avoid
        bundle_hist = ai.build_unified_context(self.db, 1, context_mode='recent_20')
        self.assertIn(30, bundle_hist['included_event_ids'])
        self.assertIn('在的，想聊什么呀？', bundle_hist['style_meta']['prompt_recent_self_avoid'])
        self.assertIn('本上下文中我方已发措辞', bundle_hist['payload']['user_prompt'])

    def test_4055_04_near_verbatim_repeat_detection_and_style_role_diversification(self):
        import reply_style_engine as rse
        # Near-verbatim repeat detection
        self.assertTrue(rse.is_repetitive_reply('在的，想聊什么呀？', ['在的，想聊什么呀？']))
        self.assertTrue(rse.is_repetitive_reply('在的，想聊什么呀！', ['在的，想聊什么呀？']))
        self.assertTrue(rse.is_repetitive_reply('在的想聊什么呀', ['在的，想聊什么呀？']))
        self.assertFalse(rse.is_repetitive_reply('示例文件已检查完毕', ['在的，想聊什么呀？']))

        # 5 consecutive casual pings MUST diversify without repeating any prior phrase & pass permits/risk
        recent = ['在的，想聊什么呀？']
        seen = set(recent)
        for _ in range(5):
            alt, changed = rse.diversify_repetitive_reply('在的，想聊什么呀？', ['在吗？'], recent, style='natural', role='同事', dialogue=True, db=self.db)
            self.assertTrue(changed)
            self.assertNotIn(alt, seen)
            self.assertIsNone(dm.risk([alt], db=self.db))
            self.assertTrue(dm.permits(['在吗？'], alt, 'natural', dialogue=True))
            seen.add(alt)
            recent.insert(0, alt)

        # Leader role MUST produce respectful wording without casual particles (呀/啦/~)
        alt_l, ch_l = rse.diversify_repetitive_reply('在的，想聊什么呀？', ['在吗？'], ['在的，想聊什么呀？'], style='natural', role='领导', dialogue=True, db=self.db)
        self.assertTrue(ch_l)
        self.assertIn('您好', alt_l)
        self.assertFalse(any(p in alt_l for p in ('呀', '啦', '~')))

        # Substantive work reply MUST NOT be altered by casual greeting diversifier
        sub = '这份方案我下午核对一下结构再回你'
        kept, ch_sub = rse.diversify_repetitive_reply(sub, ['方案进度如何？'], [sub], style='natural', role='同事', dialogue=True, db=self.db)
        self.assertFalse(ch_sub)
        self.assertEqual(kept, sub)

    def test_4055_05_safe_review_draft_4turn_anti_repeat_and_5_styles(self):
        import review_handoff as rh
        initial = rh.compose_safe_review_draft(self.db, 1, 2, 'finance', 'finance', ['能转5000吗'], style='natural')
        with self.db:
            self.db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(60,1,10,'self',?,60,'snapshot','k-60',0)", (initial,))
        d_nat = rh.compose_safe_review_draft(self.db, 1, 2, 'finance', 'finance', ['能转5000吗'], style='natural')
        self.assertNotEqual(d_nat, initial)
        d_con = rh.compose_safe_review_draft(self.db, 1, 2, 'finance', 'finance', ['能转5000吗'], style='concise')
        d_for = rh.compose_safe_review_draft(self.db, 1, 2, 'finance', 'finance', ['能转5000吗'], style='formal')
        d_pol = rh.compose_safe_review_draft(self.db, 1, 2, 'finance', 'finance', ['能转5000吗'], style='polite')
        d_rig = rh.compose_safe_review_draft(self.db, 1, 2, 'finance', 'finance', ['能转5000吗'], style='rigorous')
        self.assertEqual(len({d_nat, d_con, d_for, d_pol, d_rig}), 5, (d_nat, d_con, d_for, d_pol, d_rig))
        self.assertIn('您好', d_pol)

    def test_4055_06_adaptive_temperature_by_style_and_risk(self):
        import reply_style_engine as rse
        self.assertEqual(rse.effective_temperature('natural', 'R1', has_recent_avoid=True), 0.55)
        self.assertEqual(rse.effective_temperature('formal', 'R1', has_recent_avoid=True), 0.3)
        self.assertEqual(rse.effective_temperature('rigorous', 'R1', has_recent_avoid=True), 0.3)
        self.assertEqual(rse.effective_temperature('natural', 'R3', has_recent_avoid=True), 0.25)
        self.assertEqual(rse.effective_temperature('natural', 'R1', has_recent_avoid=True, is_polish=True), 0.3)

    def test_4055_07_backup_self_contained_no_orphan_sidecars_and_wal_checkpoint(self):
        import tempfile
        import db_resilience as dbr
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / 'test_live.sqlite3'
            bdir = Path(td) / 'auto_online'
            bdir.mkdir()
            con = sqlite3.connect(str(dbp))
            con.execute('PRAGMA journal_mode=WAL')
            con.execute('CREATE TABLE events(id INTEGER PRIMARY KEY, body TEXT)')
            for i in range(1, 40):
                con.execute('INSERT INTO events VALUES(?,?)', (i, 'x' * 200))
            con.commit()
            # Plant stale orphaned .tmp_backup_*.sqlite3-wal / -shm sidecars
            (bdir / '.tmp_backup_20261227_010000_123.sqlite3-wal').write_bytes(b'stale')
            (bdir / '.tmp_backup_20261227_010000_123.sqlite3-shm').write_bytes(b'stale')
            con.close()

            ck = dbr.checkpoint_wal(dbp, max_wal_bytes=1, force=True)
            self.assertTrue(ck['ok'] and not ck['skipped'], ck)
            bak = dbr.run_periodic_online_backup(dbp, backup_dir=bdir, min_interval_sec=0, max_keep=3)
            self.assertTrue(bak['ok'] and not bak['skipped'], bak)
            self.assertGreaterEqual(bak.get('cleaned_sidecars', 0), 2)
            # Zero orphaned .tmp_backup_* sidecars remain, and backup itself uses DELETE journal mode!
            self.assertEqual(list(bdir.glob('.tmp_backup_*')), [])
            bcon = sqlite3.connect(bak['backup_path'])
            jmode = bcon.execute('PRAGMA journal_mode').fetchone()[0]
            bcon.close()
            self.assertEqual(str(jmode).lower(), 'delete')

    def test_4055_08_network_reconnect_triggers_gpt_recovery(self):
        import db_resilience as dbr
        import draft_session as ds
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS sync_state(key TEXT PRIMARY KEY, value TEXT)")
        with patch.object(ds, 'notify_recovery_trigger') as mock_trig:
            info = dbr.record_network_reconnect(self.db, 1000.0, 1045.5)
        self.assertEqual(info['duration_sec'], 45.5)
        mock_trig.assert_called_once_with('network_recovered', now_ts=1045.5)
        saved = self.db.execute("SELECT value FROM sync_state WHERE key='last_network_reconnect'").fetchone()
        self.assertIsNotNone(saved)
        self.assertIn('45.5', saved[0])

    def test_4055_09_desensitized_diagnostics_export_zero_pii_and_rotation(self):
        import tempfile
        import autopilot
        # Plant a sensitive secret message body in room 1 — MUST NEVER appear in diagnostics!
        with self.db:
            self.db.execute(
                "INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) "
                "VALUES(95,1,11,'other','机密口令XYZ998877不要外泄',95,'snapshot','k-95-sec',0)"
            )
        with tempfile.TemporaryDirectory() as td:
            rep = autopilot.export_desensitized_diagnostics(
                self.db,
                health={'heartbeat': time.time(), 'pid': 9592, 'host_pid': 10286, 'state': 'ok', 'draft_access': 'ready', 'code_build_version': '4055'},
                write_file=True,
                output_dir=td,
            )
            self.assertTrue(rep['ok'])
            self.assertTrue(rep['desensitized'])
            self.assertTrue(Path(rep['report_path']).is_file())
            raw_txt = Path(rep['report_path']).read_text(encoding='utf-8')
            self.assertNotIn('机密口令XYZ998877', raw_txt)
            self.assertNotIn('测试联系人甲', raw_txt)
            self.assertIn('storage_and_db', rep)
            self.assertIn('gpt_service', rep)
            self.assertIn('cross_room_restore_stats', rep)


class TestPhase6Build4056AuditFixes(unittest.TestCase):
    """Build 4056: 4 independent regression tests for AI context boundary, review/ledger consistency,
    WAL checkpoint non-blocking / no-false-success, and diagnostics export write-failure honesty."""

    def setUp(self):
        import verify_personal_rules as fixture
        self._p = fixture.Personal('test_scope')
        self._p.setUp()
        self.addCleanup(self._p.doCleanups)
        self.addCleanup(self._p.tearDown)
        self.db = self._p.db
        self.now = self._p.now

    def test_4056_01_ai_context_strict_boundary_zero_out_of_scope_leak(self):
        import ai_assistant as ai
        import memory_engine as ME
        import reply_style_engine as rse
        ME.install_memory_tables(self.db)
        with self.db:
            # Historical self phrases outside latest_batch / current_only
            self.db.execute(
                "INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) "
                "VALUES(30,1,10,'self','老兄这边刚忙完稍等哈',30,'snapshot','k-4056-30',0)"
            )
            self.db.execute(
                "INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) "
                "VALUES(31,1,10,'self','已排除的私密口头禅',31,'snapshot','k-4056-31',0)"
            )
            self.db.execute(
                "INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) "
                "VALUES(40,1,11,'other','在吗？',40,'snapshot','k-4056-40',0)"
            )
            # Mark event #31 as exclude_ai in event_memory_marks
            self.db.execute(
                "INSERT OR REPLACE INTO event_memory_marks(room_id,event_id,flag_type,flag_value,updated_at) VALUES(1,31,'exclude_ai',1,CURRENT_TIMESTAMP)"
            )

        # 1) latest_batch & current_only MUST NOT leak ANY historical self phrase (#30 or #31) into cloud user_prompt!
        for mode in ('latest_batch', 'current_only'):
            b = ai.build_unified_context(self.db, 1, context_mode=mode, selected_event_ids=[40])
            self.assertEqual(b['included_event_ids'], [40])
            up = b['payload']['user_prompt']
            self.assertNotIn('老兄这边刚忙完稍等哈', up, f'mode={mode} leaked out-of-scope self event #30!')
            self.assertNotIn('已排除的私密口头禅', up, f'mode={mode} leaked excluded event #31!')
            self.assertEqual(b['style_meta']['prompt_recent_self_avoid'], [])

        # 2) Even in local-only collector, event #31 marked exclude_ai MUST be excluded!
        local_avoid = rse.collect_recent_self_avoid_phrases(self.db, 1, before_event_id=40, room_kind='direct')
        self.assertIn('老兄这边刚忙完稍等哈', local_avoid)
        self.assertNotIn('已排除的私密口头禅', local_avoid)

        # 3) Explicit exclude_event_ids=[30] in recent_20 MUST exclude #30 from BOTH included AND user_prompt!
        b_exc = ai.build_unified_context(self.db, 1, context_mode='recent_20', exclude_event_ids=[30, 31])
        self.assertNotIn(30, b_exc['included_event_ids'])
        self.assertNotIn('老兄这边刚忙完稍等哈', b_exc['payload']['user_prompt'])

        # 4) never_remember_person=True MUST suppress private-chat contact role injection into cloud prompt!
        modes.rp.set_contact_execution_policy(self.db, 2, role='领导')
        ME.save_memory_preferences(self.db, {'never_remember_person': 1}, scope_type='person', scope_id=2)
        b_nr = ai.build_unified_context(self.db, 1, context_mode='latest_batch', selected_event_ids=[40])
        self.assertNotIn('对方是领导', b_nr['payload']['user_prompt'])
        self.assertEqual(b_nr['style_meta']['contact_role'], '')

        # 5) Reset never_remember and verify local post-generation backstop STILL diversifies repetitive reply
        #    while cloud user_prompt in latest_batch stays 100% free of out-of-scope historical text!
        ME.save_memory_preferences(self.db, {'never_remember_person': 0}, scope_type='person', scope_id=2)
        with self.db:
            self.db.execute(
                "INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) "
                "VALUES(32,1,10,'self','在的，想聊什么呀？',32,'snapshot','k-4056-32',0)"
            )
        b_lb = ai.build_unified_context(self.db, 1, context_mode='latest_batch', selected_event_ids=[40])
        self.assertNotIn('在的，想聊什么呀？', b_lb['payload']['user_prompt'])
        local_av = rse.collect_recent_self_avoid_phrases(self.db, 1, before_event_id=40, room_kind='direct')
        self.assertIn('在的，想聊什么呀？', local_av)
        div_txt, was_div = rse.diversify_repetitive_reply(
            '在的，想聊什么呀？', ['在吗？'], local_av, style='natural', role='同事', dialogue=True, db=self.db,
        )
        self.assertTrue(was_div)
        self.assertNotEqual(div_txt, '在的，想聊什么呀？')

        # 6) Group chat MUST NEVER inject private contact role guidance!
        with self.db:
            self.db.execute("INSERT INTO conversations(id,platform,account_id,kind,title,identity_status) VALUES(77,'dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),'group','测试工作群','confirmed')")
            self.db.execute("INSERT INTO identities(id,room,label,person,sender_type,confidence) VALUES(770,77,'测试联系人甲',2,'other','confirmed')")
            self.db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(771,77,770,'other','@我 在吗',1,'snapshot','k-771',0)")
        b_grp = ai.build_unified_context(self.db, 77, context_mode='latest_batch', selected_event_ids=[771])
        self.assertNotIn('对方是领导', b_grp['payload']['user_prompt'])
        self.assertEqual(b_grp['style_meta']['contact_role'], '')

    def test_4056_02_manual_review_and_ledger_strict_consistency(self):
        import autopilot
        import desk_rules
        import message_ledger as ml
        import review_handoff as rh
        self._p.natural()
        ml.install_ledger(self.db)
        now = time.time()
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(51,1,11,'other','转5000',51,'snapshot','k-51',0)")
            self.db.execute("INSERT OR IGNORE INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(52,1,11,'other','签合同',52,'snapshot','k-52',0)")
            self.db.execute("INSERT OR IGNORE INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(53,1,11,'other','报价多少',53,'snapshot','k-53',0)")
            self.db.execute("INSERT OR IGNORE INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(54,1,11,'other','确认付款',54,'snapshot','k-54',0)")
            for eid in (51, 52, 53, 54):
                self.db.execute(
                    "INSERT OR REPLACE INTO inbox_review(tail,room,reason,opened,handled) VALUES(?,1,'risk',?,NULL)",
                    (eid, now - 10),
                )
                ml.upsert_ledger_entry(
                    self.db, room_id=1, tail_event_id=eid, trigger_event_ids=[eid],
                    person_id=2, terminal_state='待人工审核', terminal_reason='high_risk', now_ts=now - 10,
                )

        # Case A: User clicks「已处理」(desk_rules.handle_review) -> ledger MUST become `已取消 / user_marked_handled`!
        desk_rules.handle_review(self.db, 51)
        row51 = self.db.execute(
            "SELECT terminal_state, terminal_reason FROM message_processing_ledger WHERE tail_event_id=51"
        ).fetchone()
        self.assertEqual(row51, ('已取消', 'user_marked_handled'))

        # Case B: Popup「确认发送」path (desk_rules.handle_review with sent_by_user_popup) -> `已人工回复 / sent_by_user_popup`!
        desk_rules.handle_review(self.db, 52, ledger_state='已人工回复', ledger_reason='sent_by_user_popup', receipt_id='RCP-POP-52')
        row52 = self.db.execute(
            "SELECT terminal_state, terminal_reason, receipt_id FROM message_processing_ledger WHERE tail_event_id=52"
        ).fetchone()
        self.assertEqual(row52, ('已人工回复', 'sent_by_user_popup', 'RCP-POP-52'))

        # Case C: User manually replies in DingTalk -> review_handoff._settle closes review AND updates ledger to `已人工回复`!
        rh._ensure_handoff_table(self.db)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO review_handoffs(tail,room,created,state) VALUES(53,1,?,'filled')", (now - 5,))
            self.db.execute(
                "INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible,captured_at) "
                "VALUES(55,1,10,'self','我已核对报价',55,'snapshot','k-55',0,datetime(?,'unixepoch'))",
                (now,),
            )
            self.db.execute("INSERT OR REPLACE INTO snapshots(id,room,digest,batch,status) VALUES(550,1,'d550','[]','saved')")
            self.db.execute("INSERT OR REPLACE INTO capture_links(snapshot_id,event_id,row_index,method) VALUES(550,53,0,'test'),(550,55,1,'test')")
        rh._settle(self.db, 1)
        row53 = self.db.execute(
            "SELECT terminal_state, terminal_reason FROM message_processing_ledger WHERE tail_event_id=53"
        ).fetchone()
        self.assertEqual(row53, ('已人工回复', 'user_replied_in_dingtalk'))

        # Case D: Historical drift (inbox_review.handled IS NOT NULL while ledger stuck at 待人工审核) -> reconcile fixes!
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO inbox_review(tail,room,reason,opened,handled) VALUES(54,1,'risk',?,?)", (now - 10, now))
            self.db.execute("UPDATE message_processing_ledger SET terminal_state='待人工审核', terminal_reason='high_risk' WHERE tail_event_id=54")
        rec = ml.reconcile_review_ledger_consistency(self.db)
        self.assertTrue(rec['ok'])
        self.assertEqual(rec['fixed_closed'], 1)
        row54 = self.db.execute(
            "SELECT terminal_state, terminal_reason FROM message_processing_ledger WHERE tail_event_id=54"
        ).fetchone()
        self.assertEqual(row54, ('已取消', 'user_marked_handled'))
        # Zero drift rows remain!
        drift = self.db.execute(
            """SELECT count(*) FROM inbox_review v
               JOIN message_processing_ledger l ON l.tail_event_id=v.tail AND l.room_id=v.room
               WHERE v.handled IS NOT NULL AND l.terminal_state='待人工审核'"""
        ).fetchone()[0]
        self.assertEqual(drift, 0)

    def test_4056_03_wal_checkpoint_no_false_ok_and_passive_nonblocking(self):
        import inspect
        import tempfile
        import db_resilience as dbr

        # 1) Default mode MUST be non-blocking PASSIVE with short busy_timeout_ms!
        sig = inspect.signature(dbr.checkpoint_wal)
        self.assertEqual(sig.parameters['mode'].default, 'PASSIVE')
        self.assertLessEqual(sig.parameters['busy_timeout_ms'].default, 500)
        bs_src = (Path(__file__).resolve().parent / 'background_sync.py').read_text(encoding='utf-8')
        self.assertIn("mode='PASSIVE'", bs_src)

        # 2) When another connection holds an active read snapshot across WAL writes, checkpoint CANNOT complete
        #    -> MUST return ok=False (NEVER false ok=True!) in both PASSIVE and TRUNCATE modes!
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / 'wal_busy.sqlite3'
            c_writer = sqlite3.connect(str(dbp))
            c_writer.execute('PRAGMA journal_mode=WAL')
            c_writer.execute('CREATE TABLE items(id INTEGER PRIMARY KEY, val TEXT)')
            c_writer.execute("INSERT INTO items VALUES(1, 'init')")
            c_writer.commit()

            # Reader opens a read transaction BEFORE new writes, pinning WAL snapshot!
            c_reader = sqlite3.connect(str(dbp))
            c_reader.execute('BEGIN')
            c_reader.execute('SELECT count(*) FROM items').fetchone()

            # Writer appends substantial WAL frames while reader holds old snapshot
            for i in range(2, 120):
                c_writer.execute('INSERT INTO items VALUES(?, ?)', (i, 'y' * 300))
            c_writer.commit()
            try:
                # Non-blocking PASSIVE must detect partial/incomplete frames -> ok=False!
                ck_p = dbr.checkpoint_wal(dbp, max_wal_bytes=1, force=True, mode='PASSIVE', busy_timeout_ms=100)
                self.assertFalse(ck_p['ok'], f'PASSIVE falsely claimed ok=True while reader held snapshot: {ck_p}')
                self.assertIn(ck_p['status'], ('busy_blocked', 'partial'))

                # TRUNCATE with short timeout must detect busy_blocked -> ok=False quickly (non-hanging)!
                t0 = time.monotonic()
                ck_t = dbr.checkpoint_wal(dbp, max_wal_bytes=1, force=True, mode='TRUNCATE', busy_timeout_ms=100)
                dt = time.monotonic() - t0
                self.assertFalse(ck_t['ok'], f'TRUNCATE falsely claimed ok=True while reader held snapshot: {ck_t}')
                self.assertLess(dt, 2.0)
            finally:
                c_reader.commit()
                c_reader.close()
                c_writer.close()

            # Once reader releases snapshot, PASSIVE completes cleanly -> ok=True!
            ck_ok = dbr.checkpoint_wal(dbp, max_wal_bytes=1, force=True, mode='PASSIVE', busy_timeout_ms=250)
            self.assertTrue(ck_ok['ok'], ck_ok)
            self.assertEqual(ck_ok['status'], 'completed')

    def test_4056_04_diagnostics_export_no_false_ok_on_write_failure(self):
        import tempfile
        import autopilot

        with tempfile.TemporaryDirectory() as td:
            # Point output_dir to a regular file path so mkdir/open MUST fail with OSError!
            blocker_file = Path(td) / 'not_a_directory'
            blocker_file.write_text('occupied', encoding='utf-8')
            rep_fail = autopilot.export_desensitized_diagnostics(
                self.db,
                health={'heartbeat': time.time(), 'pid': 1234, 'host_pid': 10286, 'state': 'ok', 'draft_access': 'ready', 'code_build_version': '4056'},
                write_file=True,
                output_dir=str(blocker_file),
            )
            self.assertFalse(rep_fail['ok'], f'must NOT report ok=True when write_file=True fails: {rep_fail}')
            self.assertFalse(rep_fail['file_written'])
            self.assertEqual(rep_fail['report_path'], '')
            self.assertTrue(bool(rep_fail.get('write_error')))
            self.assertIn('失败', rep_fail.get('message', ''))

            # Memory-only mode (write_file=False) succeeds with file_written=False, ok=True
            rep_mem = autopilot.export_desensitized_diagnostics(
                self.db,
                health={'heartbeat': time.time(), 'pid': 1234, 'host_pid': 10286, 'state': 'ok', 'draft_access': 'ready', 'code_build_version': '4056'},
                write_file=False,
            )
            self.assertTrue(rep_mem['ok'])
            self.assertFalse(rep_mem['file_written'])

            # Valid writable directory succeeds with ok=True, file_written=True, non-empty JSON file
            rep_ok = autopilot.export_desensitized_diagnostics(
                self.db,
                health={'heartbeat': time.time(), 'pid': 1234, 'host_pid': 10286, 'state': 'ok', 'draft_access': 'ready', 'code_build_version': '4056'},
                write_file=True,
                output_dir=str(Path(td) / 'diag_out'),
            )
            self.assertTrue(rep_ok['ok'])
            self.assertTrue(rep_ok['file_written'])
            self.assertTrue(Path(rep_ok['report_path']).is_file())
            self.assertGreater(Path(rep_ok['report_path']).stat().st_size, 100)

        # Workbench UI checks BOTH ok && file_written && report_path.length > 0 before claiming success!
        wb_src = (Path(__file__).resolve().parent / 'workbench4.m').read_text(encoding='utf-8')
        self.assertIn('file_written', wb_src)


class TestPhase6Build4057ConcurrencyAndScheduling(unittest.TestCase):
    """Build 4057: 6 independent P0 concurrency, global pool, scheduler starvation,
    per-contact exclusivity, continuous merge/invalidation, and review isolation tests."""

    def setUp(self):
        import verify_personal_rules as fixture
        self._p = fixture.Personal('test_scope')
        self._p.setUp()
        self.addCleanup(self._p.doCleanups)
        self.addCleanup(self._p.tearDown)
        self.db = self._p.db
        self.now = self._p.now
        inbox.wait_for_pool(timeout=5.0)
        inbox.reset_pool_stats()

    def tearDown(self):
        inbox.wait_for_pool(timeout=5.0)

    def test_4057_01_generating_job_survives_10_reschedules_during_30s_gpt(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / 't01.sqlite3'
            con = sqlite3.connect(str(dbp), timeout=5)
            inbox.install(con)
            now = time.time()
            # Plant 1 active job (tail=101, room=11) + 1 genuinely orphaned generating job (tail=999, room=99)
            with con:
                con.execute(
                    "INSERT INTO inbox_draft_jobs VALUES(101,11,'[101]','current',?,'pending_analysis',NULL,NULL,?,1)",
                    (now, now - 1),
                )
                con.execute(
                    "INSERT INTO inbox_draft_jobs VALUES(999,99,'[999]','current',?,'generating',NULL,NULL,?,1)",
                    (now - 60, now - 60),
                )

            in_gen = threading.Event()
            release_gen = threading.Event()
            sim_clock = [now]

            def fake_advance(c, job):
                tail, rid, _raw, _created, epoch = job
                db_k = inbox._db_key(c)
                if not inbox._acquire_contact_slot(db_k, rid, None, tail):
                    return 'not_claimed'
                try:
                    with c:
                        c.execute("UPDATE inbox_draft_jobs SET status='generating' WHERE tail=?", (tail,))
                    inbox._mark_inflight_generating(db_k, rid, None, tail)
                    in_gen.set()
                    release_gen.wait(timeout=5.0)
                    return inbox.finish_job(c, tail, 'draft_ready', expected_epoch=epoch, claimed=True)
                finally:
                    inbox._release_contact_slot(db_k, rid, None, tail)

            with patch.object(inbox, 'advance', side_effect=fake_advance):
                inbox.start_worker(con)
                self.assertTrue(in_gen.wait(timeout=3.0), 'worker failed to enter generating state')
                # Orphan tail=999 MUST be recovered as interrupted_check_manually, while LIVE tail=101 stays generating!
                self.assertEqual(con.execute("SELECT status FROM inbox_draft_jobs WHERE tail=999").fetchone()[0], 'interrupted_check_manually')
                self.assertEqual(con.execute("SELECT status FROM inbox_draft_jobs WHERE tail=101").fetchone()[0], 'generating')

                # Repeat scheduling 10 times across a simulated 30-second GPT generation window (+3s each tick)
                for step in range(10):
                    sim_clock[0] += 3.0
                    with patch('time.time', return_value=sim_clock[0]):
                        inbox.start_worker(con)
                    st = con.execute("SELECT status FROM inbox_draft_jobs WHERE tail=101").fetchone()[0]
                    self.assertEqual(st, 'generating', f'tick {step+1}/10 falsely interrupted live generating job: {st}')

                release_gen.set()
                self.assertTrue(inbox.wait_for_pool(timeout=5.0))

            self.assertEqual(con.execute("SELECT status FROM inbox_draft_jobs WHERE tail=101").fetchone()[0], 'draft_ready')
            self.assertIsNone(con.execute("SELECT 1 FROM inbox_review WHERE tail=101").fetchone())
            con.close()

    def test_4057_02_global_concurrency_pool_20_contacts_never_exceeds_4(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / 't02_pool20.sqlite3'
            con = sqlite3.connect(str(dbp), timeout=5)
            con.execute('PRAGMA journal_mode=WAL')
            inbox.install(con)
            now = time.time()
            # Enqueue 20 distinct contacts/rooms across waves while repeatedly calling start_worker!
            active_now = [0]
            peak_observed = [0]
            completed_rooms = []
            lock = threading.Lock()

            def fake_advance(c, job):
                tail, rid, _raw, _created, epoch = job
                with lock:
                    active_now[0] += 1
                    peak_observed[0] = max(peak_observed[0], active_now[0])
                time.sleep(0.06)
                inbox.finish_job(c, tail, 'draft_ready', expected_epoch=epoch)
                with lock:
                    completed_rooms.append(rid)
                    active_now[0] -= 1
                return 'draft_ready'

            inbox.reset_pool_stats()
            with patch.object(inbox, 'advance', side_effect=fake_advance):
                # Continuously add 20 contacts in batches and hammer start_worker repeatedly
                for idx in range(1, 21):
                    rid = 100 + idx
                    tail = 1000 + idx
                    with con:
                        con.execute(
                            "INSERT INTO inbox_draft_jobs VALUES(?,?,?,'current',?,'pending_analysis',NULL,NULL,?,1)",
                            (tail, rid, json.dumps([tail]), now, now - 1),
                        )
                    if idx % 3 == 0 or idx == 20:
                        inbox.start_worker(con)
                self.assertTrue(inbox.wait_for_pool(timeout=15.0))

            stats = inbox.get_pool_stats()
            self.assertEqual(len(set(completed_rooms)), 20, f'expected all 20 contacts processed, got {len(completed_rooms)}')
            self.assertGreaterEqual(peak_observed[0], 2, 'pool must actually run contacts in parallel')
            self.assertLessEqual(peak_observed[0], 4, f'global concurrency exceeded 4: peak={peak_observed[0]}')
            self.assertLessEqual(stats['peak_concurrency'], 4, stats)
            self.assertEqual(stats['alive_workers'], 0)
            self.assertEqual(inbox._room_threads, {})
            con.close()

    def test_4057_03_scheduler_never_starves_valid_tasks_behind_invalid_tasks(self):
        import tempfile
        import auto_sync as _as
        import background_ops as _bgo
        import scoped_reply as _sr

        # (A) inbox_pipeline.start_worker: 15 invalid/disabled earlier rows MUST NOT starve valid room #16!
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / 't03_inb.sqlite3'
            con = sqlite3.connect(str(dbp), timeout=5)
            inbox.install(con)
            now = time.time()
            with con:
                for i in range(1, 16):
                    con.execute(
                        "INSERT INTO inbox_draft_jobs VALUES(?,?,?,'current',?,'pending_analysis',NULL,NULL,?,1)",
                        (i, i, json.dumps([i]), now - 100 + i, now - 100 + i),
                    )
                # Valid room 16 sits AFTER 15 earlier rows (past old LIMIT 12!)
                con.execute(
                    "INSERT INTO inbox_draft_jobs VALUES(16,16,'[16]','current',?,'pending_analysis',NULL,NULL,?,1)",
                    (now, now - 1),
                )
            seen_rooms = []

            def fake_adv(c, job):
                seen_rooms.append(job[1])
                st = 'stale_or_incomplete' if job[1] <= 15 else 'draft_ready'
                return inbox.finish_job(c, job[0], st, expected_epoch=job[4])

            with patch.object(inbox, 'advance', side_effect=fake_adv):
                inbox.start_worker(con)
                self.assertTrue(inbox.wait_for_pool(timeout=10.0))
            self.assertIn(16, seen_rooms, f'valid room 16 was starved behind 15 invalid rows: {seen_rooms}')
            self.assertEqual(con.execute("SELECT status FROM inbox_draft_jobs WHERE tail=16").fetchone()[0], 'draft_ready')
            con.close()

        # (B) scoped_reply.pending_auto_send_rooms: 15 claimed/invalid earlier rows MUST NOT starve valid room #1!
        self._p.natural()
        now = time.time()
        with self.db:
            for i in range(200, 215):
                self.db.execute(
                    "INSERT OR IGNORE INTO conversations(id,platform,account_id,kind,title,identity_status) VALUES(?,'dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),'direct',?,'confirmed')",
                    (i, f'无效联系人{i}'),
                )
                self.db.execute(
                    "INSERT OR REPLACE INTO inbox_draft_jobs VALUES(?,?,?,'current',?,'draft_ready',NULL,NULL,?,1)",
                    (i, i, json.dumps([i]), now, now),
                )
        pend = _sr.pending_auto_send_rooms(self.db, now_ts=self.now + 12)
        self.assertTrue(any(x['room_id'] == 1 for x in pend), f'valid room 1 starved behind 15 invalid draft_ready rows: {pend}')

        # (C) auto_sync.execute_pending_sync_cycle: 12 earlier backoff/exhausted/origin tasks MUST NOT starve valid task #13!
        import discover_sessions as _disc
        _disc.ensure_tables(self.db)
        _as.ensure_tables(self.db)
        _bgo.install_background_ops_tables(self.db)
        _bgo.update_background_policy(self.db, {
            'background_mode': 'foreground_assisted', 'idle_threshold_sec': 30,
            'allow_change_unread': True, 'allow_activate_dingtalk': True, 'allow_move_mouse': True,
        })
        _as.save_sync_config(self.db, {
            'mode': 'idle_auto_sync', 'idle_threshold_sec': 30,
            'read_state_warning_acked': True, 'auto_restore_origin': False, 'paused': False,
        })
        with self.db:
            for i in range(1, 13):
                rh = f'h-bad-{i}'
                self.db.execute(
                    "INSERT INTO session_sync_tasks(id,source,room_id,room_hash,title,unread,preview_hash,preview_text,task_state,awaiting_new_event,priority) "
                    "VALUES(?,'session_list',?,?,?,5,'ph','hi','awaiting_open',1,1)",
                    (700 + i, 200 + i, rh, f'无效联系人{200+i}'),
                )
                self.db.execute(
                    "INSERT INTO session_sync_batches(task_id,room_id,room_hash,title,batch_state,integrity_status,next_retry_at,attempt_count,max_retries) "
                    "VALUES(?,?,?,?,'failed','failed',?,5,3)",
                    (700 + i, 200 + i, rh, f'无效联系人{200+i}', time.time() + 3600),
                )
            # Valid task #13 sits at lower priority behind 12 invalid/backoff tasks (past old LIMIT 9!)
            self.db.execute(
                "INSERT INTO session_sync_tasks(id,source,room_id,room_hash,title,unread,preview_hash,preview_text,task_state,awaiting_new_event,priority) "
                "VALUES(799,'session_list',1,'h-valid-1','测试联系人甲',1,'ph-v','在吗','awaiting_open',1,5)"
            )
        selected_titles = []
        rep_as = _as.execute_pending_sync_cycle(
            type('_S', (), {'db': self.db, 'last_room_id': 1, 'last_resolution': {'status': 'resolved', 'room_id': 1},
                            'put': lambda *a, **kw: None, 't': type('_T', (), {'resolve_pending': lambda _s, room_id=None: 0})()})(),
            origin_room_title='当前会话',
            max_tasks_per_cycle=2,
            inspect_fn=lambda: {
                'ok': True, 'idle_seconds': 60.0, 'keyboard_idle_seconds': 60.0,
                'scroll_idle_seconds': 60.0, 'mouse_click_idle_seconds': 60.0, 'right_click_idle_seconds': 60.0,
                'mouse_x': 100.0, 'mouse_y': 100.0, 'frontmost_bundle_id': 'com.google.Chrome',
                'app_active': False, 'input_has_draft': False, 'modal_active': False,
                'call_or_file_dialog_active': False, 'window_frame': [0, 0, 1200, 800],
            },
            select_fn=lambda title, min_idle=25.0, synthetic_context=None: (selected_titles.append(title) or {'ok': True, 'method': 'ax'}),
            read_page_fn=lambda: ('测试联系人甲', [['k-4', 'other', '测试联系人甲', '在吗']], {}, {'room_id': 1}),
        )
        self.assertIn('测试联系人甲', selected_titles, f'valid task #13 starved behind 12 backoff tasks: {rep_as}')

        # (D) background_ops.run_multi_contact_batch_view: 6 disabled tasks MUST NOT exhaust max_rooms_per_batch=2 and starve valid task #7!
        _bgo.update_background_policy(self.db, {'background_mode': 'user_idle', 'idle_threshold_sec': 30, 'allow_change_unread': True})
        with self.db:
            self.db.execute("DELETE FROM background_task_queue")
            for i in range(1, 7):
                _bgo.enqueue_background_task(
                    self.db, room_id=None, room_title='', task_type='select_session', priority=1, window_number=55,
                )
            _bgo.enqueue_background_task(
                self.db, room_id=1, room_title='测试联系人甲', task_type='select_session', priority=5, window_number=55,
                payload={'unread_before': 1},
            )
        read_valid = []
        rep_bv = _bgo.run_multi_contact_batch_view(
            self.db,
            origin_room_title='当前会话',
            window_number=55,
            max_rooms_per_batch=2,
            bridge_fn=lambda args: {'ok': True, 'method': 'ax', 'zero_interference_confirmed': True, 'origin_restored': True, 'chat_title': '测试联系人甲', 'switched': True},
            read_and_ingest_fn=lambda *, room_id, room_title: (read_valid.append(room_id) or {'ok': True, 'verified_target': True, 'room_id': room_id, 'inserted': 1, 'new_event_ids': [4], 'first_event_id': 4, 'last_event_id': 4}),
            env_state={'window_mode_7': 'background_occluded', 'frontmost_bundle': 'com.google.Chrome', 'user_idle_sec': 60.0},
        )
        self.assertIn(1, read_valid, f'valid task #7 starved behind 6 invalid tasks: {rep_bv}')

    def test_4057_04_same_contact_exclusive_no_duplicate_generation(self):
        import ai_assistant as ai
        self._p.natural()
        # Reset existing room 1 job to pending_analysis (past 5s wait window) so two threads race on the EXACT same contact & batch!
        with self.db:
            self.db.execute("UPDATE inbox_draft_jobs SET status='pending_analysis', draft_id=NULL, created=?, next_check=0 WHERE tail=4", (self.now - 10,))
            self.db.execute("UPDATE dm_job_rules SET first_at=?, due=? WHERE tail=4", (self.now - 10, self.now - 5))
            self.db.execute("UPDATE inbox_draft_grants SET granted_at=? WHERE epoch=(SELECT consent_epoch FROM inbox_draft_jobs WHERE tail=4)", (self.now - 20,))
            self.db.execute("UPDATE dm_preferences SET changed=? WHERE room=1", (self.now - 20,))
            self.db.execute("UPDATE ack_grants SET granted=? WHERE room=1", (self.now - 20,))
            self.db.execute("UPDATE events SET captured_at=datetime(?,'unixepoch') WHERE room=1 AND id IN (3,4)", (self.now - 10,))
        job = self.db.execute("SELECT tail,room,event_ids,created,consent_epoch FROM inbox_draft_jobs WHERE tail=4").fetchone()
        call_count = [0]
        active_same = [0]
        peak_same = [0]
        lock = threading.Lock()
        entered = threading.Event()
        release = threading.Event()
        orig_analyze = ai.analyze_and_draft

        def slow_analyze(db, room_id, **kw):
            with lock:
                call_count[0] += 1
                active_same[0] += 1
                peak_same[0] = max(peak_same[0], active_same[0])
            entered.set()
            release.wait(timeout=3.0)
            try:
                return {'ok': True, 'draft_id': '1'}
            finally:
                with lock:
                    active_same[0] -= 1

        results = []
        path = self.db.execute('PRAGMA database_list').fetchone()[2]

        def runner():
            con = sqlite3.connect(path, timeout=5)
            try:
                results.append(inbox.advance(con, job, mock=True))
            finally:
                con.close()

        with patch.object(ai, 'analyze_and_draft', side_effect=slow_analyze):
            t1 = threading.Thread(target=runner)
            t2 = threading.Thread(target=runner)
            t1.start()
            self.assertTrue(entered.wait(timeout=3.0))
            t2.start()
            t2.join(timeout=3.0)
            release.set()
            t1.join(timeout=3.0)

        self.assertEqual(call_count[0], 1, f'same contact generated duplicate replies: calls={call_count[0]}, results={results}')
        self.assertEqual(peak_same[0], 1)
        self.assertIn('not_claimed', results)

    def test_4057_05_continuous_merge_and_old_generating_task_invalidated(self):
        import ai_assistant as ai
        import scoped_reply as _sr
        self._p.natural()
        # Reset tail=4 (Msg 1) to pending_analysis (past 5s wait window) so we can hold it in `generating` while Msg 2 (tail=5) arrives!
        with self.db:
            self.db.execute("UPDATE inbox_draft_jobs SET status='pending_analysis', draft_id=NULL, created=?, next_check=0 WHERE tail=4", (self.now - 10,))
            self.db.execute("UPDATE dm_job_rules SET first_at=?, due=? WHERE tail=4", (self.now - 10, self.now - 5))
            self.db.execute("UPDATE inbox_draft_grants SET granted_at=? WHERE epoch=(SELECT consent_epoch FROM inbox_draft_jobs WHERE tail=4)", (self.now - 20,))
            self.db.execute("UPDATE dm_preferences SET changed=? WHERE room=1", (self.now - 20,))
            self.db.execute("UPDATE ack_grants SET granted=? WHERE room=1", (self.now - 20,))
            self.db.execute("UPDATE events SET captured_at=datetime(?,'unixepoch') WHERE room=1 AND id IN (3,4)", (self.now - 10,))
        job1 = self.db.execute("SELECT tail,room,event_ids,created,consent_epoch FROM inbox_draft_jobs WHERE tail=4").fetchone()
        path = self.db.execute('PRAGMA database_list').fetchone()[2]
        in_gpt = threading.Event()
        allow_gpt_return = threading.Event()
        old_draft_id = '1'
        res_holder = []

        def mid_gen_analyze(db, room_id, **kw):
            in_gpt.set()
            allow_gpt_return.wait(timeout=5.0)
            # Simulate GPT finishing and returning draft for OLD Msg 1 AFTER Msg 2 already arrived!
            return {'ok': True, 'draft_id': old_draft_id}

        def run_old():
            con = sqlite3.connect(path, timeout=5)
            try:
                res_holder.append(inbox.advance(con, job1, mock=True))
            finally:
                con.close()

        with patch.object(ai, 'analyze_and_draft', side_effect=mid_gen_analyze):
            t1 = threading.Thread(target=run_old)
            t1.start()
            self.assertTrue(in_gpt.wait(timeout=3.0))

            # While Msg 1 (tail=4) is STILL `generating`, Msg 2 (tail=5) arrives from the same contact!
            with self.db:
                max_p = int(self.db.execute("SELECT max(position) FROM events WHERE room=1").fetchone()[0] or 0)
                self.db.execute(
                    "INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible,captured_at) "
                    "VALUES(5,1,11,'other','补充一句：发PDF版就行',?,'snapshot','k-msg2-5',0,datetime(?,'unixepoch'))",
                    (max_p + 1, self.now + 10),
                )
            enq2 = inbox.enqueue_draft(self.db, 1, [5], source='current')
            self.assertTrue(enq2['ok'], enq2)

            # 1) New message tail=5 respects claimed boundary ([5]) AND immediately supersedes in-flight tail=4!
            row5 = self.db.execute("SELECT event_ids, status FROM inbox_draft_jobs WHERE tail=5").fetchone()
            self.assertEqual(json.loads(row5[0]), [5], f'tail=5 should not reclaim already-claimed paid batch: {row5}')
            self.assertEqual(self.db.execute("SELECT status FROM inbox_draft_jobs WHERE tail=4").fetchone()[0], 'superseded_by_new_message')

            # 2) A follow-up continuous message tail=6 arriving while tail=5 is pending MUST merge into [5, 6]!
            with self.db:
                max_p2 = int(self.db.execute("SELECT max(position) FROM events WHERE room=1").fetchone()[0] or 0)
                self.db.execute(
                    "INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible,captured_at) "
                    "VALUES(6,1,11,'other','另外顺便抄送一下小张',?,'snapshot','k-msg3-6',0,datetime(?,'unixepoch'))",
                    (max_p2 + 1, self.now + 11),
                )
            enq3 = inbox.enqueue_draft(self.db, 1, [6], source='current')
            self.assertTrue(enq3['ok'], enq3)
            row6 = self.db.execute("SELECT event_ids, status FROM inbox_draft_jobs WHERE tail=6").fetchone()
            self.assertEqual(json.loads(row6[0]), [5, 6], f'continuous follow-up messages must merge into [5, 6]: {row6}')
            self.assertEqual(self.db.execute("SELECT status FROM inbox_draft_jobs WHERE tail=5").fetchone()[0], 'merged_into_next')

            # Release old GPT generation — it MUST finalize as `draft_stale`, invalidate old draft, and NEVER send!
            allow_gpt_return.set()
            t1.join(timeout=5.0)

        self.assertEqual(res_holder, ['draft_stale'])
        self.assertEqual(self.db.execute("SELECT status FROM inbox_draft_jobs WHERE tail=4").fetchone()[0], 'draft_stale')
        self.assertEqual(self.db.execute("SELECT validity_state FROM ai_reply_drafts WHERE id=?", (old_draft_id,)).fetchone()[0], 'stale_new_message')
        # Zero bogus inbox_review card opened for superseded Msg 1 (so Msg 2 is NOT blocked!)
        self.assertIsNone(self.db.execute("SELECT 1 FROM inbox_review WHERE tail=4").fetchone())
        # Old draft MUST NOT be eligible for auto-send!
        self.assertIsNone(_sr.candidate(self.db, 1, self.now + 15))

    def test_4057_06_manual_review_isolated_from_other_contacts_analysis_and_send(self):
        import auto_sync as _as
        import background_ops as _bgo
        import scoped_reply as _sr
        self._p.natural()
        now = time.time()

        # Contact A (room 2, person 3) has an active OPEN `inbox_review` AND high-risk manual_review!
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO inbox_review(tail,room,reason,opened,handled) VALUES(901,2,'finance',?,NULL)", (now,))

        # 1) Contact B (room 1, person 2) MUST NOT be blocked by Contact A's open review — candidate() & safe send work!
        self.assertFalse(dm.prior_review(self.db, 1, 4))
        cand_b = _sr.candidate(self.db, 1, self.now + 12)
        self.assertIsNotNone(cand_b, 'Contact B auto-send candidate was blocked by Contact A manual review!')
        self.assertEqual(cand_b['room_id'], 1)

        # 2) Multi-room idle cycle: Contact A hits `manual_review_notified_nonblocking` (leaving draft in Contact A's
        #    composer `input_has_draft=True`), yet Contact B STILL gets read, analyzed, auto-replied, AND origin restored!
        import discover_sessions as _disc2
        _disc2.ensure_tables(self.db)
        _as.ensure_tables(self.db)
        _bgo.install_background_ops_tables(self.db)
        _bgo.update_background_policy(self.db, {
            'background_mode': 'foreground_assisted', 'idle_threshold_sec': 30,
            'allow_change_unread': True, 'allow_activate_dingtalk': True, 'allow_move_mouse': True,
        })
        _as.save_sync_config(self.db, {
            'mode': 'idle_auto_sync', 'idle_threshold_sec': 30,
            'read_state_warning_acked': True, 'auto_restore_origin': True, 'paused': False,
        })
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO conversations(id,platform,account_id,kind,title,identity_status) VALUES(99,'dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),'direct','原办公会话','confirmed')")
            self.db.execute("INSERT OR IGNORE INTO identities(id,room,label,person,sender_type,confidence) VALUES(901,99,'我',1,'self','confirmed')")
            self.db.execute("INSERT OR IGNORE INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(900,99,901,'self','原锚点',1,'snapshot','k-orig-4057',0)")
            # Ensure room 2 has a verified baseline event (id=60) just like room 1 (id=4)
            mp2 = int(self.db.execute("SELECT coalesce(max(position),0) FROM events WHERE room=2").fetchone()[0] or 0)
            self.db.execute("INSERT OR IGNORE INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(60,2,20,'self','好的',?,'snapshot','k-4057-60',0)", (mp2 + 1,))
            self.db.execute(
                "INSERT INTO session_sync_tasks(id,source,room_id,room_hash,title,unread,preview_hash,preview_text,task_state,awaiting_new_event,priority) "
                "VALUES(801,'session_list',2,'h-r2','测试联系人乙',1,'ph-a','转5000元','awaiting_open',1,1),"
                "(802,'session_list',1,'h-r1','测试联系人甲',1,'ph-b','在吗？','awaiting_open',1,2)"
            )
            _as.record_incoming_batch(self.db, 801, 2, 'h-r2', '测试联系人乙', 1, 'ph-a', '转5000元', explicit_baseline_event_id=60)
            _as.record_incoming_batch(self.db, 802, 1, 'h-r1', '测试联系人甲', 1, 'ph-b', '在吗？', explicit_baseline_event_id=4)

        st = {'room': '原办公会话', 'frontmost': 'com.google.Chrome', 'composer_draft_by_room': {}, 'synced_outcomes': []}

        class _Store2:
            def __init__(self, db):
                self.db = db
                self.last_room_id = None
                self.last_resolution = None
                self.t = type('_T', (), {'resolve_pending': lambda _s, room_id=None: 0})()

            def put(self, title, rows, evidence=None, mode='history', room_meta=None):
                rid = 2 if title == '测试联系人乙' else 1
                self.last_room_id = rid
                self.last_resolution = {'status': 'resolved', 'room_id': rid}
                eid = 961 if rid == 2 else 962
                base_eid = 60 if rid == 2 else 4
                auth = 21 if rid == 2 else 11
                body = '转5000元' if rid == 2 else '在吗？'
                with self.db:
                    mp = int(self.db.execute("SELECT coalesce(max(position),0) FROM events WHERE room=?", (rid,)).fetchone()[0] or 0)
                    self.db.execute(
                        "INSERT OR IGNORE INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(?,?,?,'other',?,?,'snapshot',?,0)",
                        (eid, rid, auth, body, mp + 1, f'k-4057-{eid}'),
                    )
                    self.db.execute("INSERT OR IGNORE INTO snapshots(id,room,digest,batch,status) VALUES(?,?,?,'[]','saved')", (1600 + rid, rid, f'd{eid}'))
                    self.db.execute(
                        "INSERT OR IGNORE INTO capture_links(snapshot_id,event_id,row_index,method) VALUES(?,?,0,'t'),(?,?,1,'t')",
                        (1600 + rid, base_eid, 1600 + rid, eid),
                    )

        def _inspect():
            import hashlib
            cur_draft = st['composer_draft_by_room'].get(st['room']) or ''
            cur_title = str(st['room'] or '')
            return {
                'ok': True, 'idle_seconds': 50.0, 'keyboard_idle_seconds': 50.0,
                'scroll_idle_seconds': 50.0, 'mouse_click_idle_seconds': 50.0, 'right_click_idle_seconds': 50.0,
                'mouse_x': 200.0, 'mouse_y': 200.0, 'frontmost_bundle_id': st['frontmost'],
                'app_active': (st['frontmost'] == 'com.alibaba.DingTalkMac'),
                'current_chat_title': cur_title,
                'current_chat_title_sha256': (hashlib.sha256(cur_title.encode('utf-8')).hexdigest() if cur_title else ''),
                'input_has_draft': bool(cur_draft),
                'draft_sha256': (hashlib.sha256(cur_draft.encode('utf-8')).hexdigest() if cur_draft else ''),
                'modal_active': False, 'call_or_file_dialog_active': False, 'window_frame': [0, 0, 1200, 800],
            }

        def _select(title, min_idle=25.0, synthetic_context=None):
            st['room'] = title
            st['frontmost'] = 'com.alibaba.DingTalkMac'
            return {'ok': True, 'method': 'ax_click', 'saved_mouse_x': 200.0, 'saved_mouse_y': 200.0}

        def _read():
            if st['room'] == '原办公会话':
                return ('原办公会话', [['k-orig-4057', 'self', '我', '原锚点']], {}, {'room_id': 99})
            if st['room'] == '测试联系人乙':
                return ('测试联系人乙', [['k-4057-60', 'self', '我', '好的'], ['k-4057-961', 'other', '测试联系人乙', '转5000元']], {}, {'room_id': 2})
            return ('测试联系人甲', [['k-4', 'other', '测试联系人甲', '文档能发吗'], ['k-4057-962', 'other', '测试联系人甲', '在吗？']], {}, {'room_id': 1})

        def _restore_app(bundle_id, synthetic_context=None):
            st['frontmost'] = bundle_id
            return {'ok': True, 'bundle_id': bundle_id}

        def _on_synced(*, room_id, room_title, new_event_ids, is_user_active_fn):
            if room_id == 2:
                # Contact A enters manual review AND fills its verified assistant review draft into Contact A's composer!
                import review_handoff as _rh
                _rh._ensure_handoff_table(self.db)
                review_body = '收到，5000元款项我先核实后再确认回复您。'
                with self.db:
                    self.db.execute("INSERT OR REPLACE INTO inbox_review(tail,room,reason,opened,handled) VALUES(961,2,'finance',?,NULL)", (time.time(),))
                    self.db.execute("INSERT OR REPLACE INTO review_handoffs(tail,room,created,state,filled_body) VALUES(961,2,?,'filled',?)", (time.time(), review_body))
                st['composer_draft_by_room'][room_title] = review_body
                st['synced_outcomes'].append((room_id, 'manual_review_notified_nonblocking'))
                return 'manual_review_notified_nonblocking'
            # Contact B MUST still run cleanly and auto-reply!
            st['synced_outcomes'].append((room_id, 'auto_replied'))
            return 'auto_replied'

        rep = _as.execute_pending_sync_cycle(
            _Store2(self.db),
            origin_room_title='原办公会话',
            origin_room_id=99,
            max_tasks_per_cycle=5,
            inspect_fn=_inspect,
            select_fn=_select,
            read_page_fn=_read,
            restore_app_fn=_restore_app,
            on_room_synced_fn=_on_synced,
        )
        self.assertEqual(
            st['synced_outcomes'],
            [(2, 'manual_review_notified_nonblocking'), (1, 'auto_replied')],
            f'Contact B was blocked after Contact A manual review: {rep}',
        )
        self.assertTrue(rep.get('restored_origin'), rep)
        self.assertFalse(rep.get('aborted_by_user'), rep)
        self.assertEqual(st['room'], '原办公会话')


class TestPhase6Build4058ReworkSixItems(unittest.TestCase):
    """Build 4058: 6 P0/P1 rework stress & integration tests covering:
    P0-01 100x GPT completion vs background scan race,
    P0-02 cryptographic assistant-draft SHA-256 switch + draft preservation,
    P0-03 multi-path invisible sidebar locate + safe wait recording,
    P1-01 3 appended messages during GPT generation semantic merge,
    P1-02 FIFO GPT request queue (no false timeout, no double billing),
    P1-03 post-window-recovery chat bottom evidence re-verification."""

    def setUp(self):
        import verify_personal_rules as fixture
        self._p = fixture.Personal('test_scope')
        self._p.setUp()
        self.addCleanup(self._p.doCleanups)
        self.addCleanup(self._p.tearDown)
        self.db = self._p.db
        self.now = self._p.now
        inbox.wait_for_pool(timeout=5.0)
        inbox.reset_pool_stats()

    def tearDown(self):
        inbox.wait_for_pool(timeout=5.0)

    def test_4058_01_gpt_finish_vs_background_scan_100x_race_stress(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / 'race100.sqlite3'
            con_main = sqlite3.connect(str(dbp), timeout=10)
            con_main.execute('PRAGMA journal_mode=WAL')
            inbox.install(con_main)
            con_scan = sqlite3.connect(str(dbp), timeout=10, check_same_thread=False)
            con_work = sqlite3.connect(str(dbp), timeout=10, check_same_thread=False)
            now = time.time()
            db_k = inbox._db_key(con_main)
            try:
                # Plant 1 genuinely orphaned generating row (tail=9999) — MUST be recovered!
                with con_main:
                    con_main.execute(
                        "INSERT INTO inbox_draft_jobs VALUES(9999,999,'[9999]','current',?,'generating',NULL,NULL,?,1)",
                        (now - 120, now - 120),
                    )
                inbox.start_worker(con_scan)
                self.assertEqual(
                    con_main.execute("SELECT status FROM inbox_draft_jobs WHERE tail=9999").fetchone()[0],
                    'interrupted_check_manually',
                )

                # Repeat exact finish-vs-scan race 100 times on two concurrent SQLite connections!
                overwrites = 0
                for i in range(1, 101):
                    tail = 1000 + i
                    rid = 200 + (i % 10)
                    draft_id = f'D-4058-{i}'
                    with con_main:
                        con_main.execute(
                            "INSERT INTO inbox_draft_jobs VALUES(?,?,?,'current',?,'generating',1,NULL,?,1)",
                            (tail, rid, json.dumps([tail]), now, now - 1),
                        )
                    barrier = threading.Barrier(2)
                    errs = []

                    def _finisher():
                        try:
                            inbox._acquire_contact_slot(db_k, rid, None, tail)
                            inbox._mark_inflight_generating(db_k, rid, None, tail)
                            barrier.wait(timeout=3.0)
                            inbox.finish_job(con_work, tail, 'draft_ready', decision=1, draft=draft_id, expected_epoch=1, claimed=True)
                            inbox._release_contact_slot(db_k, rid, None, tail)
                        except Exception as e:
                            errs.append(e)

                    def _scanner():
                        try:
                            barrier.wait(timeout=3.0)
                            inbox.start_worker(con_scan)
                            # Also try direct unguarded orphan call right after finish!
                            inbox.finish_job(con_scan, tail, 'interrupted_check_manually', only_from_statuses=('generating',))
                        except Exception as e:
                            errs.append(e)

                    t1 = threading.Thread(target=_finisher)
                    t2 = threading.Thread(target=_scanner)
                    t1.start(); t2.start()
                    t1.join(timeout=5.0); t2.join(timeout=5.0)
                    self.assertEqual(errs, [], f'iter {i} raised: {errs}')
                    st, did = con_main.execute("SELECT status, draft_id FROM inbox_draft_jobs WHERE tail=?", (tail,)).fetchone()
                    if st != 'draft_ready' or did != draft_id:
                        overwrites += 1
                    self.assertIsNone(con_main.execute("SELECT 1 FROM inbox_review WHERE tail=?", (tail,)).fetchone())
                self.assertEqual(overwrites, 0, f'completed drafts overwritten {overwrites}/100 times!')
            finally:
                con_work.close(); con_scan.close(); con_main.close()

    def test_4058_02_assistant_review_draft_sha256_allows_switch_and_preserves_draft(self):
        import hashlib
        import auto_sync as _as
        import background_ops as _bgo
        import discover_sessions as _disc
        import review_handoff as _rh
        self._p.natural()
        _disc.ensure_tables(self.db)
        _as.ensure_tables(self.db)
        _bgo.install_background_ops_tables(self.db)
        _rh._ensure_handoff_table(self.db)
        _bgo.update_background_policy(self.db, {
            'background_mode': 'foreground_assisted', 'idle_threshold_sec': 30,
            'allow_change_unread': True, 'allow_activate_dingtalk': True, 'allow_move_mouse': True,
        })
        _as.save_sync_config(self.db, {
            'mode': 'idle_auto_sync', 'idle_threshold_sec': 30,
            'read_state_warning_acked': True, 'auto_restore_origin': True, 'paused': False,
        })

        review_body = '好的，稍后核对示例数据。'
        review_sha = hashlib.sha256(review_body.encode('utf-8')).hexdigest()
        user_edited_sha = hashlib.sha256((review_body + '补充').encode('utf-8')).hexdigest()

        with self.db:
            self.db.execute("INSERT OR REPLACE INTO inbox_review(tail,room,reason,opened,handled) VALUES(60,2,'finance',?,NULL)", (time.time(),))
            self.db.execute("INSERT OR REPLACE INTO review_handoffs(tail,room,created,state,filled_body) VALUES(60,2,?,'filled',?)", (time.time(), review_body))
            mp2 = int(self.db.execute("SELECT coalesce(max(position),0) FROM events WHERE room=2").fetchone()[0] or 0)
            self.db.execute("INSERT OR IGNORE INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(60,2,21,'other','请转5000元',?,'snapshot','k-4058-60',0)", (mp2 + 1,))
            self.db.execute(
                "INSERT INTO session_sync_tasks(id,source,room_id,room_hash,title,unread,preview_hash,preview_text,task_state,awaiting_new_event,priority) "
                "VALUES(902,'session_list',1,'h-4058-r1','测试联系人甲',1,'ph-b','在吗？','awaiting_open',1,1)"
            )
            _as.record_incoming_batch(self.db, 902, 1, 'h-4058-r1', '测试联系人甲', 1, 'ph-b', '在吗？', explicit_baseline_event_id=4)

        # 1) Binding helper returns exact room-bound `<title_sha256>:<body_sha256>` (zero plaintext!)
        hashes = _as.get_active_filled_review_draft_hashes(self.db)
        self.assertEqual(hashes, [review_sha])
        title_b_sha = hashlib.sha256('测试联系人乙'.encode('utf-8')).hexdigest()
        expected_binding = f'{title_b_sha}:{review_sha}'
        bindings = _as.get_active_filled_review_draft_bindings(self.db)
        self.assertEqual(bindings, [expected_binding])

        # 2) Guard ALLOWS unmodified assistant review draft IN ITS BOUND ROOM WITH VERIFIED ROOM OWNERSHIP,
        #    BLOCKS user-edited draft AND BLOCKS legacy hash-only / bare-flag contexts without verified room!
        base_env = {
            'ok': True, 'idle_seconds': 50.0, 'keyboard_idle_seconds': 50.0,
            'scroll_idle_seconds': 50.0, 'mouse_click_idle_seconds': 50.0, 'right_click_idle_seconds': 50.0,
            'mouse_x': 200.0, 'mouse_y': 200.0, 'frontmost_bundle_id': 'com.google.Chrome',
            'app_active': False, 'current_chat_title': '测试联系人乙', 'current_chat_title_sha256': title_b_sha,
            'input_has_draft': True, 'draft_sha256': review_sha,
            'modal_active': False, 'call_or_file_dialog_active': False, 'window_frame': [0, 0, 1200, 800],
        }
        verified_ctx = _as.review_draft_binding_context(self.db, 2)
        ok_unmod, why_unmod = _as.check_operation_guards(base_env, _as.get_sync_config(self.db), synthetic_context=verified_ctx)
        self.assertTrue(ok_unmod, why_unmod)
        ok_legacy_no_room, why_legacy_no_room = _as.check_operation_guards(base_env, _as.get_sync_config(self.db), synthetic_context={'allowed_review_draft_bindings': bindings})
        self.assertFalse(ok_legacy_no_room)
        self.assertEqual(why_legacy_no_room, 'unsent_draft_present')
        ok_edited, why_edited = _as.check_operation_guards(dict(base_env, draft_sha256=user_edited_sha), _as.get_sync_config(self.db), synthetic_context=verified_ctx)
        self.assertFalse(ok_edited)
        self.assertEqual(why_edited, 'unsent_draft_present')

        # 3) default_select_title passes `--allow-assistant-draft-binding <tsha:dsha>` ONLY with verified room context (ZERO plaintext on CLI!)
        captured_cmd = []
        with patch('subprocess.run', side_effect=lambda cmd, **kw: (captured_cmd.extend(cmd) or type('_P', (), {'stdout': '{"ok":true,"method":"mouse_click","preserved_assistant_review_draft":true}', 'returncode': 0})())):
            sr = _as.default_select_title('测试联系人甲', min_idle=25.0, synthetic_context=verified_ctx)
        self.assertTrue(sr['ok'])
        self.assertIn('--allow-assistant-draft-binding', captured_cmd)
        self.assertIn(expected_binding, captured_cmd)
        self.assertNotIn(review_body, ' '.join(captured_cmd))
        self.assertNotIn('测试联系人乙', ' '.join(captured_cmd))

        # 4) End-to-end cycle starting ON Contact A (with review draft in composer!) processes Contact B AND preserves Contact A's draft!
        composers = {'测试联系人乙': review_body, '测试联系人甲': ''}
        st = {'room': '测试联系人乙', 'frontmost': 'com.google.Chrome', 'replied': []}

        class _StoreA:
            def __init__(self, db):
                self.db = db
                self.last_room_id = 1
                self.last_resolution = {'status': 'resolved', 'room_id': 1}
                self.t = type('_T', (), {'resolve_pending': lambda _s, room_id=None: 0})()

            def put(self, title, rows, evidence=None, mode='history', room_meta=None):
                with self.db:
                    mp = int(self.db.execute("SELECT coalesce(max(position),0) FROM events WHERE room=1").fetchone()[0] or 0)
                    self.db.execute("INSERT OR IGNORE INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(980,1,11,'other','在吗？',?,'snapshot','k-4058-980',0)", (mp + 1,))
                    self.db.execute("INSERT OR IGNORE INTO snapshots(id,room,digest,batch,status) VALUES(1980,1,'d980','[]','saved')")
                    self.db.execute("INSERT OR IGNORE INTO capture_links(snapshot_id,event_id,row_index,method) VALUES(1980,4,0,'t'),(1980,980,1,'t')")

        def _insp():
            cur_draft = composers.get(st['room'], '')
            tsha = hashlib.sha256(st['room'].encode('utf-8')).hexdigest()
            return {
                'ok': True, 'idle_seconds': 50.0, 'keyboard_idle_seconds': 50.0,
                'scroll_idle_seconds': 50.0, 'mouse_click_idle_seconds': 50.0, 'right_click_idle_seconds': 50.0,
                'mouse_x': 200.0, 'mouse_y': 200.0, 'frontmost_bundle_id': st['frontmost'],
                'app_active': (st['frontmost'] == 'com.alibaba.DingTalkMac'),
                'current_chat_title': st['room'], 'current_chat_title_sha256': tsha,
                'input_has_draft': bool(cur_draft),
                'draft_sha256': (hashlib.sha256(cur_draft.encode('utf-8')).hexdigest() if cur_draft else ''),
                'modal_active': False, 'call_or_file_dialog_active': False, 'window_frame': [0, 0, 1200, 800],
            }

        def _sel(title, min_idle=25.0, synthetic_context=None):
            # Emulate native session_switch.m strict room-bound cryptographic check!
            cur_draft = composers.get(st['room'], '')
            if cur_draft:
                pair = f"{hashlib.sha256(st['room'].encode('utf-8')).hexdigest()}:{hashlib.sha256(cur_draft.encode('utf-8')).hexdigest()}"
                if pair not in ((synthetic_context or {}).get('allowed_review_draft_bindings') or []):
                    return {'ok': False, 'reason': 'unsent_draft_present'}
            st['room'] = title
            st['frontmost'] = 'com.alibaba.DingTalkMac'
            return {'ok': True, 'method': 'mouse_click', 'preserved_assistant_review_draft': bool(cur_draft), 'saved_mouse_x': 200.0, 'saved_mouse_y': 200.0}

        def _rd():
            if st['room'] == '测试联系人乙':
                return ('测试联系人乙', [['k-4058-60', 'other', '测试联系人乙', '请转5000元']], {}, {'room_id': 2})
            return ('测试联系人甲', [['k-4', 'other', '测试联系人甲', '文档能发吗'], ['k-4058-980', 'other', '测试联系人甲', '在吗？']], {}, {'room_id': 1})

        rep = _as.execute_pending_sync_cycle(
            _StoreA(self.db),
            origin_room_title='测试联系人乙',
            origin_room_id=2,
            inspect_fn=_insp,
            select_fn=_sel,
            read_page_fn=_rd,
            restore_app_fn=lambda b, synthetic_context=None: (st.__setitem__('frontmost', b) or {'ok': True}),
            on_room_synced_fn=lambda **kw: (st['replied'].append(kw['room_id']) or 'auto_replied'),
        )
        self.assertEqual(st['replied'], [1], rep)
        self.assertTrue(rep.get('restored_origin'), rep)
        self.assertEqual(composers['测试联系人乙'], review_body, 'Contact A review draft MUST remain 100% preserved!')

    def test_4058_03_invisible_sidebar_multipath_locate_and_safe_wait_recording(self):
        import auto_sync as _as
        import background_ops as _bgo
        import discover_sessions as _disc
        v4_dir = Path(__file__).resolve().parent
        sw_src = (v4_dir / 'session_switch.m').read_text(encoding='utf-8')
        self.assertIn('sidebar_ax_scroll', sw_src)
        self.assertIn('target_not_found_after_sidebar_scan', sw_src)
        self.assertIn('safe_wait_reason', sw_src)
        self.assertIn('--allow-assistant-draft-sha256', sw_src)
        self.assertIn('--probe-sidebar', sw_src)
        self.assertTrue((v4_dir / 'session_switch').is_file())

        _disc.ensure_tables(self.db)
        _as.ensure_tables(self.db)
        _bgo.install_background_ops_tables(self.db)
        _bgo.update_background_policy(self.db, {
            'background_mode': 'foreground_assisted', 'idle_threshold_sec': 30,
            'allow_change_unread': True, 'allow_activate_dingtalk': True, 'allow_move_mouse': True,
        })
        _as.save_sync_config(self.db, {
            'mode': 'idle_auto_sync', 'idle_threshold_sec': 30,
            'read_state_warning_acked': True, 'auto_restore_origin': False, 'paused': False,
        })
        with self.db:
            self.db.execute(
                "INSERT INTO session_sync_tasks(id,source,room_id,room_hash,title,unread,preview_hash,preview_text,task_state,awaiting_new_event,priority) "
                "VALUES(911,'session_list',2,'h-off-2','测试联系人乙',1,'ph-o','不在可见侧栏','awaiting_open',1,1),"
                "(912,'session_list',1,'h-vis-1','测试联系人甲',1,'ph-v','在吗？','awaiting_open',1,2)"
            )
            _as.record_incoming_batch(self.db, 912, 1, 'h-vis-1', '测试联系人甲', 1, 'ph-v', '在吗？', explicit_baseline_event_id=4)

        selected = []
        st = {'frontmost': 'com.google.Chrome'}

        def _sel_multi(title, min_idle=25.0, synthetic_context=None):
            selected.append(title)
            if title == '测试联系人乙':
                return {
                    'ok': False,
                    'reason': 'target_not_found_after_sidebar_scan',
                    'locate_paths_tried': ['visible_sidebar', 'sidebar_ax_scroll'],
                    'scroll_steps': 8,
                    'safe_wait_reason': 'target_not_visible_waiting_natural_open',
                }
            st['frontmost'] = 'com.alibaba.DingTalkMac'
            return {'ok': True, 'method': 'mouse_click', 'locate_path': 'sidebar_ax_scroll', 'scroll_steps': 3, 'saved_mouse_x': 100.0, 'saved_mouse_y': 100.0}

        rep = _as.execute_pending_sync_cycle(
            type('_S', (), {'db': self.db, 'last_room_id': 1, 'last_resolution': {'status': 'resolved', 'room_id': 1},
                            'put': lambda *a, **kw: None, 't': type('_T', (), {'resolve_pending': lambda _s, room_id=None: 0})()})(),
            origin_room_title='当前会话',
            max_tasks_per_cycle=5,
            inspect_fn=lambda: {
                'ok': True, 'idle_seconds': 50.0, 'keyboard_idle_seconds': 50.0,
                'scroll_idle_seconds': 50.0, 'mouse_click_idle_seconds': 50.0, 'right_click_idle_seconds': 50.0,
                'mouse_x': 100.0, 'mouse_y': 100.0, 'frontmost_bundle_id': st['frontmost'],
                'app_active': (st['frontmost'] == 'com.alibaba.DingTalkMac'), 'input_has_draft': False,
                'modal_active': False, 'call_or_file_dialog_active': False, 'window_frame': [0, 0, 1200, 800],
            },
            select_fn=_sel_multi,
            read_page_fn=lambda: ('测试联系人甲', [['k-4', 'other', '测试联系人甲', '在吗？']], {}, {'room_id': 1}),
        )
        # Task 1 recorded explicit safe-wait state AND did NOT starve Task 2!
        self.assertEqual(selected, ['测试联系人乙', '测试联系人甲'], rep)
        b_row = self.db.execute(
            "SELECT batch_state, integrity_status, gap_reason FROM session_sync_batches WHERE task_id=911 ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(b_row, ('waiting_target_visible', 'waiting_target_visible', 'target_not_visible_waiting_natural_open'))
        t_res = self.db.execute("SELECT last_result FROM session_sync_tasks WHERE id=911").fetchone()[0]
        self.assertEqual(t_res, 'target_not_visible_waiting_natural_open')

    def test_4058_04_continuous_3_appended_messages_semantic_merge_preserves_main_request(self):
        import ai_assistant as ai
        self._p.natural()
        # Msg 1 (tail=4) asks main work question about Q4项目进度表; hold in `generating` while 3 follow-up messages arrive!
        with self.db:
            self.db.execute("UPDATE events SET body='帮我查一下Q4项目进度表发给小张了没有？', captured_at=datetime(?,'unixepoch') WHERE id=4", (self.now - 10,))
            self.db.execute("UPDATE events SET captured_at=datetime(?,'unixepoch') WHERE id=3", (self.now - 11,))
            self.db.execute("UPDATE inbox_draft_jobs SET status='pending_analysis', draft_id=NULL, created=?, next_check=0 WHERE tail=4", (self.now - 10,))
            self.db.execute("UPDATE dm_job_rules SET first_at=?, due=? WHERE tail=4", (self.now - 10, self.now - 5))
            self.db.execute("UPDATE inbox_draft_grants SET granted_at=? WHERE epoch=(SELECT consent_epoch FROM inbox_draft_jobs WHERE tail=4)", (self.now - 30,))
            self.db.execute("UPDATE dm_preferences SET changed=? WHERE room=1", (self.now - 30,))
            self.db.execute("UPDATE ack_grants SET granted=? WHERE room=1", (self.now - 30,))
            self.db.execute("INSERT OR REPLACE INTO sync_state(key,value) VALUES('allow_high_risk_gpt_draft','1')")

        job1 = self.db.execute("SELECT tail,room,event_ids,created,consent_epoch FROM inbox_draft_jobs WHERE tail=4").fetchone()
        path = self.db.execute('PRAGMA database_list').fetchone()[2]
        in_gpt = threading.Event()
        rel_gpt = threading.Event()

        def hold_gpt(db, room_id, **kw):
            in_gpt.set()
            rel_gpt.wait(timeout=5.0)
            return {'ok': True, 'draft_id': '1'}

        t1 = threading.Thread(target=lambda: (lambda c: (inbox.advance(c, job1, mock=True), c.close()))(sqlite3.connect(path, timeout=5)))
        with patch.object(ai, 'analyze_and_draft', side_effect=hold_gpt):
            t1.start()
            self.assertTrue(in_gpt.wait(timeout=3.0))
            # Append 3 consecutive follow-up messages DURING GPT generation!
            followups = [
                (5, '顺便看一下版本号'),
                (6, '最好带含税价'),
                (7, '今天下班前发我就行'),
            ]
            for eid, txt in followups:
                with self.db:
                    mp = int(self.db.execute("SELECT max(position) FROM events WHERE room=1").fetchone()[0] or 0)
                    self.db.execute(
                        "INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible,captured_at) "
                        "VALUES(?,1,11,'other',?,?,'snapshot',?,0,datetime(?,'unixepoch'))",
                        (eid, txt, mp + 1, f'k-app-{eid}', self.now - 8),
                    )
                self.assertTrue(inbox.enqueue_draft(self.db, 1, [eid], source='current')['ok'])
            rel_gpt.set()
            t1.join(timeout=5.0)

        # Old job tail=4 MUST be draft_stale, and new tail=7 currently holds [5, 6, 7]
        self.assertEqual(self.db.execute("SELECT status FROM inbox_draft_jobs WHERE tail=4").fetchone()[0], 'draft_stale')
        with self.db:
            self.db.execute("UPDATE inbox_draft_jobs SET created=?, next_check=0 WHERE tail=7", (self.now - 8,))
            self.db.execute("UPDATE dm_job_rules SET first_at=?, due=? WHERE tail=7", (self.now - 8, self.now - 5))
        job7 = self.db.execute("SELECT tail,room,event_ids,created,consent_epoch FROM inbox_draft_jobs WHERE tail=7").fetchone()

        captured_sel = []
        captured_prompts = []
        orig_analyze = ai.analyze_and_draft

        def spy_analyze(db, room_id, **kw):
            captured_sel.append(list(kw.get('selected_event_ids') or []))
            b = ai.build_unified_context(db, room_id, context_mode='latest_batch', selected_event_ids=kw.get('selected_event_ids'), strict_inbox=True, cross_room=False, desensitize=True)
            if b.get('ok'):
                captured_prompts.append(b['payload']['user_prompt'])
            return {'ok': True, 'draft_id': '1'}

        # Advance tail=7 -> MUST semantically carry over unanswered Msg 1 ([3, 4]) + 3 follow-ups ([5, 6, 7])!
        with patch.object(ai, 'analyze_and_draft', side_effect=spy_analyze):
            st7 = inbox.advance(self.db, job7, mock=True)
        self.assertIn(st7, ('mock_draft', 'manual_review', 'draft_ready'), st7)
        self.assertEqual(captured_sel, [[3, 4, 5, 6, 7]], f'expected full semantic batch [3,4,5,6,7], got {captured_sel}')
        self.assertTrue(captured_prompts)
        full_prompt = captured_prompts[0]
        for must_have in ('Q4项目进度表', '版本号', '含税价', '今天下班前'):
            self.assertIn(must_have, full_prompt, f'missing requirement {must_have!r} in prompt:\n{full_prompt}')

    def test_4058_05_real_gpt_fifo_queue_concurrent_no_false_timeout_no_double_billing(self):
        import base64
        import queue as _q

        # Build a lightweight Session using a fake in-memory pipe (no real WandDraft subprocess / $0 cost)
        sess = ds.Session.__new__(ds.Session)
        sess.scope = (1, 2, 'nl-fifo', 1, time.time() + 300)
        sess.identity = None
        sess.restore = True
        sess.direct = False
        sess.had_choice = False
        sess.remember = False
        sess.ready_at = time.time() - 5
        sess.status = 'ready'
        sess.responses = _q.Queue()
        sess.lock = threading.Lock()
        sess._queue_cond = threading.Condition(sess.lock)
        sess._queue = ds.deque()
        sess._next_ticket = 0
        sess._active_ticket = None
        sess._queue_completed = 0
        sess._queue_cancelled = 0

        order = []
        write_count = [0]

        class _FakeStdin:
            def write(self, data):
                raw = base64.b64decode(data.strip())
                req_id = json.loads(raw.decode('utf-8'))['req_id']
                order.append(req_id)
                write_count[0] += 1
                def _reply():
                    time.sleep(0.05)
                    resp = json.dumps({'ok': True, 'req_id': req_id}).encode('utf-8')
                    sess.responses.put(b'ok:' + base64.b64encode(resp))
                threading.Thread(target=_reply, daemon=True).start()
            def flush(self):
                pass

        sess.proc = type('_P', (), {'stdin': _FakeStdin(), 'poll': lambda _s: None})()

        results = {}
        ev_never = threading.Event()
        ev_cancel5 = threading.Event()

        def call_one(idx, cancel_ev):
            body = json.dumps({'req_id': idx}).encode('utf-8')
            results[idx] = sess.request(body, cancel_ev)

        threads = []
        for i in range(1, 5):
            t = threading.Thread(target=call_one, args=(i, ev_never))
            threads.append(t)
            t.start()
            time.sleep(0.01)  # deterministic FIFO arrival order 1 -> 2 -> 3 -> 4
        # 5th caller enters queue and cancels BEFORE its turn -> MUST incur 0 attempts / 0 billing!
        t5 = threading.Thread(target=call_one, args=(5, ev_cancel5))
        threads.append(t5)
        t5.start()
        time.sleep(0.015)
        ev_cancel5.set()

        for t in threads:
            t.join(timeout=5.0)

        self.assertEqual(order, [1, 2, 3, 4], f'FIFO order violated: {order}')
        self.assertEqual(write_count[0], 4, 'strictly 4 writes — zero duplicate billing, zero write for cancelled #5!')
        for i in range(1, 5):
            dec, err, att = results[i]
            self.assertIsNone(err, results[i])
            self.assertEqual(att, 1)
            self.assertEqual(json.loads(dec)['req_id'], i)
        self.assertEqual(results[5], (None, 'cancelled', 0))
        qst = sess.queue_stats()
        self.assertEqual(qst['completed'], 4)
        self.assertEqual(qst['cancelled_before_send'], 1)
        self.assertEqual(qst['queued'], 0)
        self.assertIsNone(qst['active_ticket'])

    def test_4058_06_window_recovery_refreshes_bottom_evidence_honestly(self):
        import window_recovery as wr
        self._p.natural()
        tail_key = self.db.execute("SELECT message_key, body FROM events WHERE id=4").fetchone()
        h = {
            'active_room_id': 1, 'window_mode_7': 'window_minimized', 'window_bound': False,
            'bottom_evidence_trusted': False, 'session_verified': False, 'in_history_browse_mode': True,
            '_force_bottom_reverify': True,
        }
        # 1) After window restores and shows latest DB tail (k-4) -> bottom_evidence_trusted cleanly becomes True!
        r_ok = wr.refresh_post_restore_evidence(
            self.db, h, room_id=1,
            window_state_fn=lambda: {
                'ok': True, 'state': 'background_occluded', 'window_mode_7': 'background_occluded',
                'window_bound': True, 'number': 12750, 'dingtalk_pid': 54190, 'chat_window_count': 1,
                'input_box_verified': True, 'input_box_empty': True, 'user_typing': False, 'ime_composing': False,
            },
            read_fn=lambda meta: (meta.update({'scroll_cursor': 1.0}) or ('测试联系人甲', [[tail_key[0], 'other', '测试联系人甲', tail_key[1]]])),
        )
        self.assertTrue(r_ok['ok'], r_ok)
        self.assertTrue(h['bottom_evidence_trusted'])
        self.assertFalse(h['in_history_browse_mode'])
        self.assertEqual(h['visible_tail_event_id'], 4)
        self.assertEqual(h['window_mode_7'], 'background_occluded')
        self.assertFalse(h['_force_bottom_reverify'])

        # 2) If restored window is STILL scrolled up into history (scroll_cursor=0.4) -> MUST honestly remain False!
        r_hist = wr.refresh_post_restore_evidence(
            self.db, h, room_id=1,
            window_state_fn=lambda: {'ok': True, 'state': 'background_occluded', 'window_mode_7': 'background_occluded', 'window_bound': True},
            read_fn=lambda meta: (meta.update({'scroll_cursor': 0.4}) or ('测试联系人甲', [[tail_key[0], 'other', '测试联系人甲', tail_key[1]]])),
        )
        self.assertFalse(r_hist['ok'])
        self.assertFalse(h['bottom_evidence_trusted'])
        self.assertTrue(h['in_history_browse_mode'])

        # 3) Verify wiring in reply_execution.py and background_sync.py
        v4_dir = Path(__file__).resolve().parent
        self.assertIn('refresh_post_restore_evidence', (v4_dir / 'reply_execution.py').read_text(encoding='utf-8'))
        self.assertIn('_force_bottom_reverify', (v4_dir / 'background_sync.py').read_text(encoding='utf-8'))


class TestPhase6Build4059FinalP0(unittest.TestCase):
    """Build 4059 final 3 P0 sign-off regression tests:
    - P0-01: Legacy invisible-target batch reactivation (e.g. Room 18) & bounded multi-path sidebar scan
    - P0-02: Strict room-bound review draft ownership (same text in different room / 1-char edit / unverified room -> blocked)
    - P0-03: Window recovery zero-window truthfulness & post-restore room title + chat bottom verification
    """

    def setUp(self):
        import verify_personal_rules as fixture
        self._p = fixture.Personal('test_scope')
        self._p.setUp()
        self.addCleanup(self._p.doCleanups)
        self.addCleanup(self._p.tearDown)
        self.db = self._p.db
        self.now = self._p.now

    def test_4059_01_legacy_invisible_target_reactivation_and_bounded_retry(self):
        import auto_sync as _as
        import background_ops as _bgo
        import discover_sessions as _disc
        _disc.ensure_tables(self.db)
        _as.ensure_tables(self.db)
        _bgo.install_background_ops_tables(self.db)
        _bgo.update_background_policy(self.db, {
            'background_mode': 'foreground_assisted', 'idle_threshold_sec': 30,
            'allow_change_unread': True, 'allow_activate_dingtalk': True, 'allow_move_mouse': True,
        })
        _as.save_sync_config(self.db, {
            'mode': 'idle_auto_sync', 'idle_threshold_sec': 30,
            'read_state_warning_acked': True, 'auto_restore_origin': False, 'paused': False,
        })
        # Reproduce exact Room 18 legacy state: exhausted failed batch (attempt_count=5 == max_retries=5)
        # whose last_error was `select_error_TimeoutExpired` / `target_row_not_visible_in_sidebar`!
        with self.db:
            self.db.execute("INSERT INTO conversations(id,platform,account_id,kind,title,identity_status) VALUES(18,'dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),'direct','演示应用助手','inferred')")
            self.db.execute(
                "INSERT INTO session_sync_tasks(id,source,room_id,room_hash,title,unread,preview_hash,preview_text,task_state,awaiting_new_event,priority) "
                "VALUES(9,'session_list',18,'h-room-18','演示应用助手',0,'ph-18','演示功能月报','waiting_recheck',1,0)"
            )
            self.db.execute(
                """INSERT INTO session_sync_batches(
                    id,task_id,room_id,room_hash,title,latest_preview_hash,preview_history_json,
                    batch_state,integrity_status,attempt_count,max_retries,last_error,next_retry_at,history_isolated)
                   VALUES(133,9,18,'h-room-18','演示应用助手','ph-18','["ph-18"]',
                          'failed','failed',5,5,'select_error_TimeoutExpired',?,0)""",
                (self.now + 3600.0,),
            )
            for a_no, a_err in (
                (1, 'target_row_not_visible_in_sidebar'),
                (2, 'target_row_not_visible_in_sidebar'),
                (3, 'target_row_not_visible_in_sidebar'),
                (4, 'target_row_not_visible_in_sidebar'),
                (5, 'select_error_TimeoutExpired'),
            ):
                self.db.execute(
                    "INSERT INTO session_sync_attempts(batch_id,attempt_no,sync_mode,started_at,finished_at,stage,ok,failure_reason) "
                    "VALUES(133,?,'idle_auto_sync',?,?,'select_target',0,?)",
                    (a_no, self.now - 100 + a_no, self.now - 100 + a_no, a_err),
                )

        selected = []
        def _sel_scan(title, min_idle=25.0, synthetic_context=None):
            selected.append(title)
            return {
                'ok': False,
                'reason': 'target_not_found_after_sidebar_scan',
                'locate_paths_tried': ['visible_sidebar', 'sidebar_ax_scroll'],
                'scroll_steps': 11,
                'safe_wait_reason': 'target_not_visible_waiting_natural_open',
            }

        fake_store = type('_S', (), {
            'db': self.db, 'last_room_id': 18, 'last_resolution': {'status': 'resolved', 'room_id': 18},
            'put': lambda *a, **kw: None, 't': type('_T', (), {'resolve_pending': lambda _s, room_id=None: 0})(),
        })()
        insp = lambda: {
            'ok': True, 'idle_seconds': 50.0, 'keyboard_idle_seconds': 50.0,
            'scroll_idle_seconds': 50.0, 'mouse_click_idle_seconds': 50.0, 'right_click_idle_seconds': 50.0,
            'mouse_x': 100.0, 'mouse_y': 100.0, 'frontmost_bundle_id': 'com.google.Chrome',
            'app_active': False, 'input_has_draft': False, 'modal_active': False,
            'call_or_file_dialog_active': False, 'window_frame': [0, 0, 1200, 800],
        }

        # Cycle 1: Legacy Room 18 batch #133 MUST be reactivated once (+2 retries -> max_retries=7) and evaluated!
        rep1 = _as.execute_pending_sync_cycle(
            fake_store, origin_room_title='我（测试本人）', inspect_fn=insp, select_fn=_sel_scan,
            read_page_fn=lambda: ('演示应用助手', [], {}, {}), now_ts=self.now,
        )
        self.assertEqual(selected, ['演示应用助手'], rep1)
        self.assertTrue(rep1.get('reactivated_invisible_batches'), rep1)
        b1 = self.db.execute(
            "SELECT batch_state, integrity_status, attempt_count, max_retries, gap_reason FROM session_sync_batches WHERE id=133"
        ).fetchone()
        self.assertEqual(b1, ('waiting_target_visible', 'waiting_target_visible', 6, 7, 'target_not_visible_waiting_natural_open'))

        # Cycle 2 (after backoff expires): 7th attempt runs; then bounded cap (7/7) prevents infinite re-reactivation!
        rep2 = _as.execute_pending_sync_cycle(
            fake_store, origin_room_title='我（测试本人）', inspect_fn=insp, select_fn=_sel_scan,
            read_page_fn=lambda: ('演示应用助手', [], {}, {}), now_ts=self.now + 7200.0,
        )
        self.assertEqual(len(selected), 2, rep2)
        self.assertFalse(rep2.get('reactivated_invisible_batches'))
        rep3 = _as.execute_pending_sync_cycle(
            fake_store, origin_room_title='我（测试本人）', inspect_fn=insp, select_fn=_sel_scan,
            read_page_fn=lambda: ('演示应用助手', [], {}, {}), now_ts=self.now + 14400.0,
        )
        self.assertEqual(len(selected), 2, 'MUST stop at bounded max_retries=7 without infinite loop!')
        self.assertEqual(rep3.get('skipped_reason'), 'tasks_in_retry_backoff_or_exhausted')

    def test_4059_02_review_draft_strict_room_ownership_blocks_same_text_other_room_and_1char_edit(self):
        import hashlib
        import auto_sync as _as
        import review_handoff as _rh
        _as.ensure_tables(self.db)
        _rh._ensure_handoff_table(self.db)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO conversations(id,platform,account_id,kind,title,identity_status) VALUES(2,'dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),'direct','测试联系人乙','confirmed')")
            self.db.execute("INSERT OR IGNORE INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(61,2,21,'other','请确认5000元报价',9,'snapshot','k-4059-61',0)")
            self.db.execute("INSERT OR REPLACE INTO inbox_review(tail,room,reason,opened,handled) VALUES(61,2,'risk',?,NULL)", (self.now,))
            review_body = '收到，5000元报价我先核对一下再回您'
            self.db.execute(
                "INSERT OR REPLACE INTO review_handoffs(tail,room,created,state,filled_body) VALUES(61,2,?,'filled',?)",
                (self.now, review_body),
            )
        bindings = _as.get_active_filled_review_draft_bindings(self.db)
        draft_sha = hashlib.sha256(review_body.encode('utf-8')).hexdigest()
        edit_1char_sha = hashlib.sha256((review_body + '。').encode('utf-8')).hexdigest()
        title_a_sha = hashlib.sha256('测试联系人乙'.encode('utf-8')).hexdigest()
        title_other_sha = hashlib.sha256('测试联系人甲'.encode('utf-8')).hexdigest()
        self.assertEqual(bindings, [f'{title_a_sha}:{draft_sha}'])

        cfg = _as.get_sync_config(self.db)
        base_env = {
            'ok': True, 'idle_seconds': 60.0, 'keyboard_idle_seconds': 60.0,
            'scroll_idle_seconds': 60.0, 'mouse_click_idle_seconds': 60.0, 'right_click_idle_seconds': 60.0,
            'mouse_x': 200.0, 'mouse_y': 200.0, 'frontmost_bundle_id': 'com.google.Chrome',
            'app_active': False, 'input_has_draft': True, 'draft_sha256': draft_sha,
            'modal_active': False, 'call_or_file_dialog_active': False, 'window_frame': [0, 0, 1200, 800],
        }
        ctx = _as.review_draft_binding_context(self.db, 2)

        # 1) Exact same draft text in a DIFFERENT chat (测试联系人甲) -> MUST BE BLOCKED!
        ok_diff, why_diff = _as.check_operation_guards(
            dict(base_env, current_chat_title='测试联系人甲', current_chat_title_sha256=title_other_sha),
            cfg, synthetic_context=ctx,
        )
        self.assertFalse(ok_diff)
        self.assertEqual(why_diff, 'unsent_draft_present')

        # 2) User changes even 1 character in the SAME chat (测试联系人乙) -> MUST BE BLOCKED!
        ok_1ch, why_1ch = _as.check_operation_guards(
            dict(base_env, current_chat_title='测试联系人乙', current_chat_title_sha256=title_a_sha, draft_sha256=edit_1char_sha),
            cfg, synthetic_context=ctx,
        )
        self.assertFalse(ok_1ch)
        self.assertEqual(why_1ch, 'unsent_draft_present')

        # 3) Missing / unverified current_chat_title -> MUST BE BLOCKED!
        ok_notitle, why_notitle = _as.check_operation_guards(
            dict(base_env, current_chat_title='', current_chat_title_sha256=''),
            cfg, synthetic_context=ctx,
        )
        self.assertFalse(ok_notitle)
        self.assertEqual(why_notitle, 'unsent_draft_present')

        # 4) Unmodified draft in its EXACT bound room (测试联系人乙) -> ALLOWED!
        ok_exact, why_exact = _as.check_operation_guards(
            dict(base_env, current_chat_title='测试联系人乙', current_chat_title_sha256=title_a_sha),
            cfg, synthetic_context=ctx,
        )
        self.assertTrue(ok_exact, why_exact)

        # 5) Verify native session_switch.m enforces `--allow-assistant-draft-binding` (room_title_sha256:draft_sha256)
        sw_src = (Path(__file__).resolve().parent / 'session_switch.m').read_text(encoding='utf-8')
        self.assertIn('--allow-assistant-draft-binding', sw_src)
        self.assertIn('current_chat_title_sha256', sw_src)
        self.assertIn('kAXVisibleRowsAttribute', sw_src)

    def test_4059_03_window_recovery_zero_windows_never_ok_and_real_bottom_verification(self):
        import background_ops as _bgo
        import background_sync as _bs
        import window_recovery as _wr
        _bgo.install_background_ops_tables(self.db)
        _bgo.update_background_policy(self.db, {
            'background_mode': 'foreground_assisted', 'idle_threshold_sec': 30,
            'allow_change_unread': True, 'allow_activate_dingtalk': True, 'allow_move_mouse': True,
        })
        # 1) Native window_recovery.m MUST guard against window_count==0 / AXIsProcessTrusted
        wr_src = (Path(__file__).resolve().parent / 'window_recovery.m').read_text(encoding='utf-8')
        self.assertIn('if (winCountBefore == 0)', wr_src)
        self.assertIn('window_count_after', wr_src)
        self.assertIn('visible_non_minimized_after', wr_src)
        self.assertIn('AXIsProcessTrusted()', wr_src)

        # 2) attempt_restore MUST return ok=False, restored=False when window_count_after==0 or mode_after=='window_not_found'
        ready_guard = {'ok': True, 'reason': 'ready', 'frontmost_before': 'com.google.Chrome', 'policy': {'ok': True}, 'env': {'idle_seconds': 60.0}}
        with patch.object(_wr, 'evaluate_guards', return_value=ready_guard), \
             patch.object(_wr, '_restore_frontmost', return_value=True), \
             patch.object(_wr, '_run', side_effect=[
                 {'ok': False, 'reason': 'window_not_found', 'window_count': 0, 'minimized_count': 0},
                 {'ok': False, 'restored': False, 'reason': 'window_not_found', 'window_count_after': 0, 'visible_non_minimized_after': 0, 'minimized_before': 0, 'minimized_after': 0},
                 {'ok': False, 'window_mode_7': 'window_not_found', 'zero_interference_confirmed': True, 'frontmost_bundle': 'com.google.Chrome'},
             ]):
            r_zero = _wr.attempt_restore(self.db, now_ts=self.now)
        self.assertFalse(r_zero['ok'], r_zero)
        self.assertFalse(r_zero['restored'], r_zero)
        self.assertEqual(r_zero['reason'], 'window_not_found')

        # Even if a buggy binary claimed restored=True while cap_after says window_not_found -> STILL False!
        with patch.object(_wr, 'evaluate_guards', return_value=ready_guard), \
             patch.object(_wr, '_restore_frontmost', return_value=True), \
             patch.object(_wr, '_run', side_effect=[
                 {'ok': True, 'window_count': 1, 'minimized_count': 1},
                 {'ok': True, 'restored': True, 'window_count_after': 1, 'visible_non_minimized_after': 1, 'minimized_before': 1, 'minimized_after': 0},
                 {'ok': True, 'window_mode_7': 'window_not_found', 'zero_interference_confirmed': True, 'web_area_readable': False, 'has_chat_title': False, 'frontmost_bundle': 'com.google.Chrome'},
             ]):
            r_fake = _wr.attempt_restore(self.db, now_ts=self.now + 300.0)
        self.assertFalse(r_fake['ok'], r_fake)
        self.assertFalse(r_fake['restored'], r_fake)
        self.assertEqual(r_fake['reason'], 'window_not_found')

        # 3) refresh_post_restore_evidence rejects zero windows & room title mismatch, and verifies matching latest tail!
        self._p.natural()
        tail_key, tail_body = self.db.execute("SELECT message_key, body FROM events WHERE id=4").fetchone()
        h = {'active_room_id': 1, 'bottom_evidence_trusted': False}
        r_nw = _wr.refresh_post_restore_evidence(
            self.db, h, room_id=1,
            window_state_fn=lambda: {'ok': True, 'state': 'window_not_found', 'window_mode_7': 'window_not_found', 'window_count': 0},
            read_fn=lambda meta: ('测试联系人甲', [[tail_key, 'other', '测试联系人甲', tail_body]]),
        )
        self.assertFalse(r_nw['ok'])
        self.assertFalse(h['bottom_evidence_trusted'])

        r_mm = _wr.refresh_post_restore_evidence(
            self.db, h, room_id=1,
            window_state_fn=lambda: {'ok': True, 'state': 'background_occluded', 'window_mode_7': 'background_occluded', 'window_count': 1, 'window_bound': True},
            read_fn=lambda meta: ('完全不同的会话标题', [[tail_key, 'other', '完全不同的会话标题', tail_body]]),
        )
        self.assertFalse(r_mm['ok'])
        self.assertEqual(r_mm['reason'], 'post_restore_room_title_mismatch')
        self.assertFalse(h['bottom_evidence_trusted'])

        # Unanchored visible key reports truthful `visible_tail_unmatched` (NOT misleading `missing_key_and_scroll_cursor`)!
        b_un = _bs.verify_visible_chat_bottom(self.db, 1, [['message-999999999', 'other', '测试联系人甲', '未入库新消息', None]], scroll_cursor=None)
        self.assertFalse(b_un['bottom_evidence_trusted'])
        self.assertEqual(b_un['bottom_evidence_reason'], 'visible_tail_unmatched')

        # Matching latest tail key with matching room title -> honestly trusted!
        r_good = _wr.refresh_post_restore_evidence(
            self.db, h, room_id=1,
            window_state_fn=lambda: {'ok': True, 'state': 'background_occluded', 'window_mode_7': 'background_occluded', 'window_count': 1, 'window_bound': True},
            read_fn=lambda meta: ('测试联系人甲', [[tail_key, 'other', '测试联系人甲', tail_body]]),
        )
        self.assertTrue(r_good['ok'], r_good)
        self.assertTrue(h['bottom_evidence_trusted'])
        self.assertEqual(h['visible_tail_event_id'], 4)


if __name__ == '__main__':
    unittest.main(verbosity=2)

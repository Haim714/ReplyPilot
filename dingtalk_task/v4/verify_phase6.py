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
import personal_rules as dm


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
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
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
                VALUES('BGQ-demo000001','dingtalk','default',84,11,'测试旧称','select_session',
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
                VALUES('BGQ-demo000002','dingtalk','default',84,11,'测试新称','select_session',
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
                VALUES('BGQ-hold','dingtalk','default',84,11,'测试新称','select_session',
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

        # Code build version bumped cleanly to 4054
        self.assertEqual(bv.CODE_BUILD_VERSION, '4054')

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
                'CFBundleShortVersionString': '4.0',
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
        d_ok = dfa.collect_version_details({'pid': 123, 'host_pid': 456, 'code_build_version': bv.CODE_BUILD_VERSION}, app_bundle=bundle, runtime_file=rt)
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
                ) VALUES('CONF-test-4053','dingtalk','default',1,'direct',2,'single_test',
                    ?,?,?,'consumed',1,1,?,?,'task-test-4053')""",
                (bhash, len(self_body), self_body[:20], time.time(), time.time() + 300),
            )
            self.db.execute(
                """INSERT INTO real_send_receipts(
                    receipt_id,task_id,confirmation_id,platform,account_id,room_id,room_kind,person_id,
                    reply_kind,body_hash,body_len,body_safe_summary,submitted_at_ts,final_status,
                    platform_message_key,is_simulated,anomaly,needs_manual_check,self_event_id
                ) VALUES('RCP-test-4053','task-test-4053','CONF-test-4053','dingtalk','default',1,'direct',2,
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

        # 2) Live window probe failed -> MUST NOT fabricate fresh window_probe_ts!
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
            self.db.execute("INSERT INTO conversations(id,platform,account_id,kind,title,identity_status) VALUES(99,'dingtalk','default','group','测试群99','confirmed')")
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
                "VALUES(12,1,10,'self','在呢，怎么啦？',12,'snapshot','k-12',0,datetime(?,'unixepoch'))",
                (now - 5,),
            )
            bhash = hashlib.sha256('在呢，怎么啦？'.encode('utf-8')).hexdigest()[:20]
            self.db.execute(
                """INSERT INTO real_send_receipts(
                    receipt_id,task_id,confirmation_id,platform,account_id,room_id,room_kind,person_id,
                    trigger_event_ids_json,reply_kind,is_simulated,body_hash,body_len,body_safe_summary,
                    submitted_at_ts,final_status,self_event_id)
                   VALUES('RCP-race-12','ack-1-11','CONF-race-12','dingtalk','default',1,'direct',2,
                          '[11]','scoped_ack',0,?,7,'在呢，怎么啦？',?,'SUBMITTING',NULL)""",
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
            self.db.execute("INSERT INTO conversations(id,platform,account_id,kind,title,identity_status) VALUES(99,'dingtalk','default','direct','原办公会话','confirmed')")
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
                "VALUES(20,1,10,'self','在呢，怎么啦？',20,'snapshot','k-ai-20',0)"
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
                          '[4]','scoped_ack',0,'h20',7,'在呢，怎么啦？',?,'CONFIRMED_LOCAL',20)""",
                (time.time(),),
            )
        rep = ME.learn_communication_styles(self.db)
        self.assertTrue(rep.get('ok'), rep)
        self.assertGreaterEqual(rep.get('excluded_counts', {}).get('ai_auto_sent', 0), 1)
        st = ME._fetch_style_row(self.db, 'person', '2')
        self.assertIsNotNone(st)
        self.assertNotIn('在呢，怎么啦？', st.get('examples') or [])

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
            self.db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(30,1,10,'self','在呢，怎么啦？',30,'snapshot','k-30',0)")
            self.db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(31,1,10,'self','已给王总转5000元',31,'snapshot','k-31',0)")
            self.db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(32,1,10,'self','验证码是889900',32,'snapshot','k-32',0)")
            self.db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(33,1,10,'self','https://internal.example.com/a',33,'snapshot','k-33',0)")
            self.db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(40,1,11,'other','在吗？',40,'snapshot','k-40',0)")
        avoid = rse.collect_recent_self_avoid_phrases(self.db, 1, before_event_id=40)
        self.assertIn('在呢，怎么啦？', avoid)
        self.assertNotIn('其他会话的措辞', avoid)
        for bad in ('5000', '889900', 'internal.example.com'):
            self.assertFalse(any(bad in x for x in avoid), avoid)
        # latest_batch bundle MUST keep included_event_ids == [40] strictly (preserves scoped_receipt!)
        bundle = ai.build_unified_context(self.db, 1, context_mode='latest_batch', selected_event_ids=[40])
        self.assertEqual(bundle['included_event_ids'], [40])
        self.assertIn('近期我方已发措辞', bundle['payload']['user_prompt'])
        self.assertIn('在呢，怎么啦？', bundle['payload']['user_prompt'])

    def test_4055_04_near_verbatim_repeat_detection_and_style_role_diversification(self):
        import reply_style_engine as rse
        # Near-verbatim repeat detection
        self.assertTrue(rse.is_repetitive_reply('在呢，怎么啦？', ['在呢，怎么啦？']))
        self.assertTrue(rse.is_repetitive_reply('在呢，怎么了？', ['在呢，怎么啦？']))
        self.assertTrue(rse.is_repetitive_reply('在的，咋啦！', ['在呢，怎么啦？']))
        self.assertFalse(rse.is_repetitive_reply('刚看到，什么事呀？', ['在呢，怎么啦？']))

        # 5 consecutive casual pings MUST diversify without repeating any prior phrase & pass permits/risk
        recent = ['在呢，怎么啦？']
        seen = set(recent)
        for _ in range(5):
            alt, changed = rse.diversify_repetitive_reply('在呢，怎么啦？', ['在吗？'], recent, style='natural', role='同事', dialogue=True, db=self.db)
            self.assertTrue(changed)
            self.assertNotIn(alt, seen)
            self.assertIsNone(dm.risk([alt], db=self.db))
            self.assertTrue(dm.permits(['在吗？'], alt, 'natural', dialogue=True))
            seen.add(alt)
            recent.insert(0, alt)

        # Leader role MUST produce respectful wording without casual particles (呀/啦/~)
        alt_l, ch_l = rse.diversify_repetitive_reply('在呢，怎么啦？', ['在吗？'], ['在呢，怎么啦？'], style='natural', role='领导', dialogue=True, db=self.db)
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
        with self.db:
            self.db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES(60,1,10,'self','金额和付款信息我先核对一下，确认后再回复你。',60,'snapshot','k-60',0)")
        d_nat = rh.compose_safe_review_draft(self.db, 1, 2, 'finance', 'finance', ['能转5000吗'], style='natural')
        self.assertNotEqual(d_nat, '金额和付款信息我先核对一下，确认后再回复你。')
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


if __name__ == '__main__':
    unittest.main(verbosity=2)

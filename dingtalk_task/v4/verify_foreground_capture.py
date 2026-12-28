#!/usr/bin/env python3
"""Regression suite for authorized A+B capture (notification-triggered guarded foreground read)."""
import json
import os
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import foreground_capture as FC
import notification_watcher as NW


def _db(policy=True, aad=1, amm=1, auc=0, idle=180):
    db = sqlite3.connect(':memory:')
    FC.install_audit_table(db)
    NW.install_multichannel_tables(db)
    db.execute("""CREATE TABLE IF NOT EXISTS background_op_policies(
        id INTEGER PRIMARY KEY, background_mode TEXT, idle_threshold_sec INTEGER,
        history_backfill_scope TEXT, allow_change_unread INTEGER,
        allow_activate_dingtalk INTEGER, allow_move_mouse INTEGER,
        allow_use_clipboard INTEGER, updated_at TEXT)""")
    db.execute("INSERT OR REPLACE INTO background_op_policies VALUES(1,'foreground_assisted',?,'smart',1,?,?,?,'2026-12-23')",
               (idle, aad, amm, auc))
    db.execute("CREATE TABLE IF NOT EXISTS conversations(id INTEGER PRIMARY KEY, title TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY)")
    return db


SAFE_ENV = {
    'cap': {'ok': True, 'frontmost_bundle': 'com.openai.codex', 'window_mode_7': 'background_occluded',
            'covered_ratio': 1, 'flat_chat_header_title': '原会话',
            'session_list_flat_selected_title': '原会话', 'zero_interference_confirmed': 1},
    'insp': {'ok': True, 'idle_seconds': 240.0, 'keyboard_idle_seconds': 240.0,
             'mouse_click_idle_seconds': 240.0, 'mouse_move_idle_seconds': 240.0,
             'scroll_idle_seconds': 240.0, 'right_click_idle_seconds': 240.0,
             'input_has_draft': False, 'modal_active': False,
             'call_or_file_dialog_active': False, 'extra_chat_windows': 0,
             'mouse_x': 100.0, 'mouse_y': 200.0},
}


class ForegroundCaptureTests(unittest.TestCase):
    def test_policy_gate_defaults_and_clipboard_forbidden(self):
        db = _db(aad=0, amm=0)
        self.assertEqual(FC.policy_gate(db)['reason'], 'foreground_capture_not_authorized')
        db.execute('UPDATE background_op_policies SET allow_activate_dingtalk=1, allow_move_mouse=1, allow_use_clipboard=1')
        self.assertEqual(FC.policy_gate(db)['reason'], 'clipboard_authorization_forbidden')
        db.execute('UPDATE background_op_policies SET allow_use_clipboard=0')
        self.assertTrue(FC.policy_gate(db)['ok'])
        self.assertGreaterEqual(FC.policy_gate(db)['min_idle_sec'], 180.0)

    def test_rate_limit(self):
        db = _db()
        ok, reason, _ = FC.rate_limit(db, 1000.0)
        self.assertTrue(ok)
        db.execute('INSERT INTO foreground_capture_runs(started_at,status,reason) VALUES(?,?,?)',
                   (900.0, 'ok', 'ok'))
        ok, reason, _ = FC.rate_limit(db, 1000.0)
        self.assertFalse(ok)
        self.assertEqual(reason, 'cooldown_active')

    def test_candidate_selection_requires_unmatched_real_preview(self):
        db = _db()
        db.execute("INSERT INTO conversations VALUES(1,'目标会话')")
        db.execute("""INSERT INTO multichannel_candidates(candidate_id,channel,room_id,room_candidate,
                      preview_text,detected_at,status) VALUES('c1','notification_banner',1,'目标会话',
                      '张三: 正文预览',1000.0,'WAITING_FULL_BODY')""")
        db.execute("""INSERT INTO multichannel_candidates(candidate_id,channel,room_id,room_candidate,
                      preview_text,detected_at,status) VALUES('c2','notification_banner',1,'目标会话',
                      '您有 1 条新消息',1001.0,'NOTIFICATION_DETECTED')""")
        cands = FC.pending_notification_targets(db, 1005.0, origin_title='原会话')
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]['title'], '目标会话')
        self.assertEqual(FC.pending_notification_targets(db, 1005.0, origin_title='目标会话'), [])

    def test_guards_and_dry_run_never_activate(self):
        db = _db()
        db.execute("INSERT INTO conversations VALUES(1,'目标会话')")
        db.execute("""INSERT INTO multichannel_candidates(candidate_id,channel,room_id,room_candidate,
                      preview_text,detected_at,status) VALUES('c1','notification_banner',1,'目标会话',
                      '张三: 正文预览',1000.0,'WAITING_FULL_BODY')""")
        with mock.patch.object(FC, 'screen_locked', return_value=False), \
             mock.patch.object(FC, '_snapshot_env', return_value=SAFE_ENV), \
             mock.patch.object(FC, '_run') as mrun:
            g = FC.evaluate_guards(db, now_ts=1005.0)
            self.assertTrue(g['ok'], g)
            self.assertEqual(g['target']['title'], '目标会话')
            st = FC.run_foreground_capture_tick(db, {}, now_ts=1005.0, dry_run=True)
            self.assertTrue(st['ok'])
            self.assertTrue(st['dry_run'])
            mrun.assert_not_called()
            self.assertEqual(db.execute('SELECT count(*) FROM foreground_capture_runs').fetchone()[0], 0)

    def test_guards_reject_all_unsafe_states(self):
        db = _db()
        db.execute("INSERT INTO conversations VALUES(1,'目标会话')")
        db.execute("""INSERT INTO multichannel_candidates(candidate_id,channel,room_id,room_candidate,
                      preview_text,detected_at,status) VALUES('c1','notification_banner',1,'目标会话',
                      '张三: 正文预览',1000.0,'WAITING_FULL_BODY')""")
        cases = [
            ('screen_locked', {'screen': True, 'env': SAFE_ENV}),
            ('user_not_idle_idle_seconds', {'screen': False, 'env': {**SAFE_ENV, 'insp': {**SAFE_ENV['insp'], 'idle_seconds': 5.0}}}),
            ('draft_modal_or_call_active', {'screen': False, 'env': {**SAFE_ENV, 'insp': {**SAFE_ENV['insp'], 'input_has_draft': True}}}),
            ('extra_chat_windows_present', {'screen': False, 'env': {**SAFE_ENV, 'insp': {**SAFE_ENV['insp'], 'extra_chat_windows': 1}}}),
            ('origin_chat_title_unverified', {'screen': False, 'env': {**SAFE_ENV, 'cap': {**SAFE_ENV['cap'], 'session_list_flat_selected_title': '别的会话'}}}),
            ('precondition_interference_detected', {'screen': False, 'env': {**SAFE_ENV, 'cap': {**SAFE_ENV['cap'], 'zero_interference_confirmed': 0}}}),
            ('window_unreadable_in_other_space', {'screen': False, 'env': {**SAFE_ENV, 'cap': {**SAFE_ENV['cap'], 'window_mode_7': 'other_space'}}}),
        ]
        for expected, case in cases:
            with mock.patch.object(FC, 'screen_locked', return_value=case['screen']), \
                 mock.patch.object(FC, '_snapshot_env', return_value=case['env']):
                g = FC.evaluate_guards(db, now_ts=1005.0)
                self.assertFalse(g['ok'], expected)
                self.assertEqual(g['reason'], expected)

    def test_non_foreground_modes_never_inspect_or_switch(self):
        db = _db()
        with mock.patch.object(FC,'_snapshot_env') as env, mock.patch.object(FC,'_run') as run:
            for mode in ('user_idle','zero_interference','listen_suggest_only'):
                db.execute('UPDATE background_op_policies SET background_mode=?',(mode,))
                status=FC.run_foreground_capture_tick(db,{},target_title='target')
                self.assertFalse(status['ok'])
            env.assert_not_called()
            run.assert_not_called()
        self.assertEqual(db.execute('SELECT count(*) FROM foreground_capture_runs').fetchone()[0],0)

    def test_policy_rechecked_after_origin_read(self):
        db=_db()
        db.execute('CREATE TABLE sync_state(key PRIMARY KEY,value)')
        for sql in ("UPDATE background_op_policies SET background_mode='zero_interference'",
                    'UPDATE background_op_policies SET allow_change_unread=0',
                    '''INSERT INTO sync_state VALUES('sync_mode_config','{"paused":true}')'''):
            db.execute("UPDATE background_op_policies SET background_mode='foreground_assisted',allow_change_unread=1")
            def revoke():
                db.execute(sql)
                return {'ok':True,'room':'原会话'}
            with mock.patch.object(FC,'screen_locked',return_value=False), \
                 mock.patch.object(FC,'_snapshot_env',return_value=SAFE_ENV), \
                 mock.patch.object(FC,'_read_body',side_effect=revoke), mock.patch.object(FC,'_run') as run:
                status=FC.run_foreground_capture_tick(db,{},target_title='target')
                self.assertEqual(status['reason'],'foreground_authorization_changed')
                run.assert_not_called()

    def test_full_capture_restores_chat_frontmost_mouse(self):
        db = _db()
        db.execute("INSERT INTO conversations VALUES(1,'目标会话')")
        db.execute("""INSERT INTO multichannel_candidates(candidate_id,channel,room_id,room_candidate,
                      preview_text,detected_at,status) VALUES('c1','notification_banner',1,'目标会话',
                      '张三: 正文预览',1000.0,'WAITING_FULL_BODY')""")
        seq = {'phase': 'before'}
        def fake_read():
            if seq['phase'] == 'before' or seq['phase'] == 'after':
                return {'ok': True, 'room': '原会话', 'rows': [['a'], ['b']],
                        'digest': 'D0', 'meta': {}}
            return {'ok': True, 'room': '目标会话', 'rows': [['a'], ['b'], ['c']],
                    'digest': 'D1', 'meta': {}}
        def fake_run(exe, args=(), timeout=8):
            a = [str(x) for x in args]
            if a and a[0] == '--select-title':
                seq['phase'] = 'target' if a[1] == '目标会话' else 'after'
                return {'ok': True, 'reason': 'selected'}
            if a and a[0] == '--restore-app':
                return {'ok': True, 'reason': 'restored_frontmost_app'}
            if a and a[0] == '--inspect':
                return {'ok': True, 'mouse_x': 100.0, 'mouse_y': 200.0}
            return {'ok': True, 'frontmost_bundle': 'com.openai.codex', 'zero_interference_confirmed': 1}
        with mock.patch.object(FC, 'screen_locked', return_value=False), \
             mock.patch.object(FC, '_snapshot_env', return_value=SAFE_ENV), \
             mock.patch.object(FC, '_run', side_effect=fake_run), \
             mock.patch.object(FC, '_read_body', side_effect=fake_read), \
             mock.patch('background_sync.reconcile') as mrec, \
             mock.patch('notification_watcher.reconcile_multichannel_with_events') as mmc:
            st = FC.run_foreground_capture_tick(db, {}, now_ts=1005.0, store=mock.Mock())
            self.assertTrue(st['ok'], st)
            self.assertFalse(st['clipboard_accessed'])
            self.assertTrue(st['restore_verified'])
            self.assertEqual(st['reason'], 'ok')
            mrec.assert_called_once()
            mmc.assert_called_once()
            self.assertEqual(len(st['restore_steps']), 2)
            self.assertEqual(db.execute('SELECT status FROM foreground_capture_runs').fetchone()[0], 'ok')

    def test_failed_restore_is_honestly_reported(self):
        db = _db()
        with mock.patch.object(FC, 'screen_locked', return_value=False), \
             mock.patch.object(FC, '_snapshot_env', return_value=SAFE_ENV), \
             mock.patch.object(FC, '_run', return_value={'ok': True, 'reason': 'selected',
                                                         'mouse_x': 100.0, 'mouse_y': 200.0,
                                                         'frontmost_bundle': 'com.alibaba.DingTalkMac'}), \
             mock.patch.object(FC, '_read_body', return_value={'ok': True, 'room': '原会话',
                                                               'rows': [['a']], 'digest': 'D0', 'meta': {}}):
            st = FC.run_foreground_capture_tick(db, {}, now_ts=1005.0, target_title='目标会话')
            self.assertFalse(st['ok'])
            self.assertFalse(st['restore_verified'])
            self.assertEqual(db.execute('SELECT status FROM foreground_capture_runs').fetchone()[0], 'failed')

    def test_source_has_no_clipboard_write_or_send(self):
        src = (HERE / 'foreground_capture.py').read_text(encoding='utf-8')
        for forbidden in ('pbpaste','pbcopy', 'CGEventPost', 'AXUIElementPerformAction', 'real_send', 'ai_config'):
            self.assertNotIn(forbidden, src)


if __name__ == '__main__':
    unittest.main(verbosity=2)

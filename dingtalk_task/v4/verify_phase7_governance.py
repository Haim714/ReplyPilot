"""逻辑增量 4061: 七项专项整改回归（隔离内存 SQLite；不导航、不发送、不调用云端）。"""
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import auto_sync
import background_sync as bgs
import build_version
import history_governance as hg
import message_ledger
import sync


class Phase7Governance(unittest.TestCase):
    def setUp(self):
        import test_account_fixture as _taf
        self.t = sync.Timeline(':memory:', account_id='11111111-1111-4111-8111-111111111111')
        _taf.stamp_test_db(self.t.db, '11111111-1111-4111-8111-111111111111')
        self.db = self.t.db
        auto_sync.ensure_tables(self.db)
        hg.ensure_tables(self.db)
        message_ledger.install_ledger(self.db)
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS session_sync_tasks(
                id INTEGER PRIMARY KEY, source TEXT, room_hash TEXT, room_id INTEGER, title TEXT,
                preview_version INTEGER, preview_hash TEXT, preview_text TEXT, preview_sender TEXT,
                preview_time TEXT, unread INTEGER DEFAULT 0, change_kinds TEXT, priority INTEGER,
                task_state TEXT, outcome_category TEXT, retry_count INTEGER DEFAULT 0,
                linked_event_id INTEGER, first_discovered_at TEXT, last_changed_at TEXT,
                last_processed_at TEXT, completed_at TEXT, last_result TEXT,
                last_confirmed_event_id INTEGER, last_confirmed_message_key TEXT,
                last_confirmed_preview_version INTEGER, awaiting_new_event INTEGER DEFAULT 0)""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS inbox_draft_jobs(
                tail INTEGER, room INTEGER, event_ids TEXT, status TEXT, decision_id INTEGER,
                draft_id TEXT, next_check REAL, consent_epoch INTEGER, created REAL)""")

    def tearDown(self):
        self.assertEqual(self.db.execute('pragma foreign_key_check').fetchall(), [])
        self.db.close()

    def test_01_independent_bottom_probe_contract_and_no_self_trust(self):
        ib = {'ok': True, 'independent_bottom_evidence': True, 'reason': 'ax_content_bottom_geometry',
              'jump_hint': False, 'has_content_geometry': True, 'at_bottom_geometry': True, 'room': '甲'}
        rows = [['message-1000000000001', 'self', '', '正文甲', None]]
        self.db.execute("insert into conversations(id,title,source_key,platform,account_id) values(1,'甲','甲','dingtalk','11111111-1111-4111-8111-111111111111')")
        self.db.execute("insert into events(room,direction,body,position,source,message_key,eligible) values(1,'self','正文甲',0,'live','message-1000000000001',0)")
        good = bgs.verify_visible_chat_bottom(self.db, 1, rows, independent_bottom=ib)
        self.assertTrue(good['bottom_evidence_trusted'])
        self.assertTrue(good['independent_bottom_evidence'])
        bad = dict(ib, independent_bottom_evidence=False, reason='no_independent_bottom_evidence',
                   has_content_geometry=False, at_bottom_geometry=False)
        self.assertFalse(bgs.verify_visible_chat_bottom(self.db, 1, rows, independent_bottom=bad)['bottom_evidence_trusted'])
        self.assertEqual(bgs.verify_visible_chat_bottom(self.db, 1, rows, independent_bottom=bad)['bottom_evidence_reason'],
                         'no_independent_bottom_evidence')
        self.assertTrue(Path(__file__).with_name('bottom_geometry_probe').is_file())
        # The offline suite must never depend on the current DingTalk window.
        for reason in ('ax_content_bottom_geometry', 'ax_scrollbar_at_bottom', 'native_scrollbar_geometry'):
            payload = dict(ok=True, reason=reason, independent_bottom_evidence=True)
            with patch.object(bgs.subprocess, 'run') as run:
                run.return_value.stdout = json.dumps(payload).encode()
                self.assertEqual(bgs.independent_bottom_probe(), payload)
        with patch.object(bgs.subprocess, 'run') as run:
            run.return_value.stdout = b'{"ok": false, "reason": "session_unverified"}'
            self.assertFalse(bgs.independent_bottom_probe()['independent_bottom_evidence'])

    def test_03_invisible_room18_bounded_reactivation_and_new_message_reschedule(self):
        import background_ops as _bgo
        import discover_sessions as _disc
        db = self.db
        _disc.ensure_tables(db)
        _bgo.install_background_ops_tables(db)
        _bgo.update_background_policy(db, {
            'background_mode': 'foreground_assisted', 'idle_threshold_sec': 30,
            'allow_change_unread': True, 'allow_activate_dingtalk': True, 'allow_move_mouse': True,
        })
        auto_sync.save_sync_config(db, {
            'mode': 'idle_auto_sync', 'idle_threshold_sec': 30,
            'read_state_warning_acked': True, 'auto_restore_origin': False, 'paused': False,
        })
        with db:
            db.execute("insert into conversations(id,title,source_key,platform,account_id) values(18,'演示应用助手','演示应用助手','dingtalk','11111111-1111-4111-8111-111111111111')")
            db.execute("""insert into session_sync_tasks(id,source,room_hash,room_id,title,unread,task_state,
                outcome_category,retry_count,awaiting_new_event,last_result)
                values(9,'session_list','h18',18,'演示应用助手',0,'waiting_recheck','preview_only',162,1,
                'target_not_visible_waiting_natural_open')""")
            db.execute("""insert into session_sync_batches(id,task_id,room_id,room_hash,title,batch_state,
                integrity_status,gap_reason,attempt_count,max_retries)
                values(133,9,18,'h18','演示应用助手','waiting_target_visible','waiting_target_visible',
                'target_not_visible_waiting_natural_open',7,7)""")
        now = time.time()
        rep = auto_sync.execute_pending_sync_cycle(
            type('_S', (), {'db': db, 'last_room_id': 1, 'last_resolution': None,
                            'put': lambda *a, **kw: None,
                            't': type('_T', (), {'resolve_pending': lambda _s, room_id=None: 0})()})(),
            origin_room_title='其他会话', now_ts=now,
            inspect_fn=lambda: {'ok': True, 'idle_seconds': 50.0, 'keyboard_idle_seconds': 50.0,
                                'scroll_idle_seconds': 50.0, 'mouse_click_idle_seconds': 50.0,
                                'right_click_idle_seconds': 50.0, 'mouse_x': 100.0, 'mouse_y': 100.0,
                                'frontmost_bundle_id': 'com.google.Chrome', 'app_active': False,
                                'input_has_draft': False, 'modal_active': False,
                                'call_or_file_dialog_active': False, 'window_frame': [0, 0, 1200, 800]},
            select_fn=lambda title, **kw: {'ok': False, 'reason': 'target_row_not_visible_in_sidebar'},
            read_page_fn=lambda: ('演示应用助手', [], {}, {}),
        )
        self.assertTrue(rep.get('reactivated_invisible_batches'), rep)
        b = db.execute('select batch_state,attempt_count,max_retries from session_sync_batches where id=133').fetchone()
        self.assertEqual(b[0], 'waiting_target_visible')
        self.assertGreaterEqual(b[2], b[1] + 2)
        # Real new message arrives for Room 18 -> batch reopens and can be rescheduled.
        bid = auto_sync.record_incoming_batch(
            db, 9, 18, 'h18', '演示应用助手', 1, 'new_preview_hash_4059', '新来信预览',
            linked_event_id=None, now_ts=now + 60,
        )
        self.assertEqual(bid, 133)
        reopened = db.execute('select batch_state,next_retry_at,max_retries,latest_preview_hash from session_sync_batches where id=133').fetchone()
        self.assertEqual(reopened[0], 'open')
        self.assertIsNone(reopened[1])
        self.assertEqual(reopened[3], 'new_preview_hash_4059')

    def test_04_same_title_same_body_different_room_draft_isolation(self):
        import hashlib
        db = self.db
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS inbox_review(tail INTEGER, room INTEGER, handled INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS review_handoffs(tail INTEGER, room INTEGER, state TEXT, filled_body TEXT)")
            db.execute("insert into conversations(id,title,source_key,platform,account_id) values(1,'重名会话','r1','dingtalk','11111111-1111-4111-8111-111111111111')")
            db.execute("insert into conversations(id,title,source_key,platform,account_id) values(2,'重名会话','r2','dingtalk','11111111-1111-4111-8111-111111111111')")
            for room, tail in ((1, 11), (2, 22)):
                db.execute('insert into inbox_review(tail,room,handled) values(?,?,NULL)', (tail, room))
                db.execute("insert into review_handoffs(tail,room,state,filled_body) values(?,?,'filled','完全相同的草稿正文')", (tail, room))
        expected = (f"{hashlib.sha256('重名会话'.encode()).hexdigest()}:"
                    f"{hashlib.sha256('完全相同的草稿正文'.encode()).hexdigest()}")
        # Two different actual rooms with identical title AND body MUST NOT produce an allowlist
        # entry (otherwise the assistant draft could be misidentified as belonging to the other room).
        self.assertEqual(auto_sync.get_active_filled_review_draft_bindings(db), [])
        # A single room's filled draft still yields its strict room-bound pairing.
        db.execute("delete from review_handoffs where room=2")
        db.execute("delete from inbox_review where room=2")
        self.assertEqual(auto_sync.get_active_filled_review_draft_bindings(db), [expected])
        # Adding a 1-character edit in another room produces a distinct binding.
        db.execute('insert into inbox_review(tail,room,handled) values(22,2,NULL)')
        db.execute("insert into review_handoffs(tail,room,state,filled_body) values(22,2,'filled','完全相同的草稿正文。')")
        self.assertEqual(len(auto_sync.get_active_filled_review_draft_bindings(db)), 2)

    def test_05_06_07_governance_classification_audit_and_ledger_backfill(self):
        db = self.db
        with db:
            db.execute("insert into conversations(id,title,source_key,platform,account_id) values(3,'甲','甲','dingtalk','11111111-1111-4111-8111-111111111111')")
            db.execute("insert into events(room,direction,body,position,source,message_key,eligible) values(3,'other','新消息',0,'live','message-3000000000001',1)")
            for i, (state, outcome, unread, awaiting, changed) in enumerate([
                ('awaiting_open', 'platform_limited', 0, 0, '2026-12-01 10:00:00'),
                ('waiting_recheck', 'preview_only', 0, 1, '2026-12-28 10:00:00'),
            ], 1):
                db.execute("""insert into session_sync_tasks(id,source,room_hash,room_id,title,unread,task_state,
                    outcome_category,awaiting_new_event,last_changed_at) values(?,?,?,?,?,?,?,?,?,?)""",
                    (i, 'session_list', f'h{i}', 3, '甲', unread, state, outcome, awaiting, changed))
            db.execute("""insert into session_sync_batches(id,task_id,room_id,room_hash,title,batch_state,
                integrity_status,attempt_count,max_retries) values(50,2,3,'h2','甲','waiting_target_visible',
                'waiting_target_visible',7,7)""")
            db.execute("insert into pending(room,batch) values(3,?)", (json.dumps([[None, 'other', '', '[表情]', None]], ensure_ascii=False),))
            db.execute("insert into pending_meta(room,batch,status,reason) values(3,?,'waiting_anchor','ui_toolbar_and_mention_fragments')",
                       (json.dumps([[None, 'other', '', '[表情]', None]], ensure_ascii=False),))
            db.execute("""insert into sync_gaps(id,room,started_at,state,reason,last_trusted_event_id,last_trusted_position)
                values(7,3,?, 'open','no_unique_overlap_anchor_cannot_confirm_no_loss',0,-1)""", (time.time(),))
            db.execute("insert into inbox_draft_jobs(tail,room,event_ids,status,decision_id,created) values(1,3,'[1]','manual_review',11,100.0)")
            db.execute("insert into inbox_draft_jobs(tail,room,event_ids,status,decision_id,created) values(2,3,'[2]','manual_review',12,101.0)")
            db.execute("""insert into message_processing_ledger(room_id,tail_event_id,trigger_event_ids_json,
                received_at,terminal_state,updated_at) values(3,1,'[1]',100.0,'manual_review',100.0)""")
        report = hg.run_history_governance(db, now_ts=time.time())
        self.assertEqual(report['waiting_tasks']['total'], 2)
        self.assertEqual(report['waiting_tasks']['archived_observations_only'], 1)
        self.assertEqual(report['pending_backlog']['total_batches'], 1)
        self.assertEqual(report['pending_backlog']['total_rows'], 1)
        self.assertEqual(report['pending_backlog']['by_category'], {'ui_fragment_or_split': 1})
        self.assertEqual(len(report['sync_gaps']['resolved']), 1)
        self.assertEqual(report['review_ledger']['inserted'], 1)
        self.assertEqual(report['review_ledger']['tails'], [2])
        self.assertEqual(db.execute('select count(*) from message_processing_ledger').fetchone()[0], 2)
        self.assertEqual(db.execute('select count(*) from pending').fetchone()[0], 1, 'raw pending evidence must be preserved')
        self.assertEqual(db.execute("select category from waiting_task_audit where task_id=2").fetchone()[0],
                         'invisible_target_reactivation_ready')
        # Idempotent re-run
        report2 = hg.run_history_governance(db, now_ts=time.time() + 1)
        self.assertEqual(report2['review_ledger']['inserted'], 0)
        self.assertEqual(len(report2['sync_gaps']['resolved']), 0)

    def test_07_diagnostic_short_write_never_reports_success_and_version_unified(self):
        import autopilot
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            with patch.object(autopilot.os, 'write', return_value=0):
                rep = autopilot.export_desensitized_diagnostics(self.db, write_file=True, output_dir=str(out))
            self.assertFalse(rep['ok'])
            self.assertFalse(rep['file_written'])
            self.assertIn('short_write', rep['write_error'])
            self.assertEqual(list(out.glob('diag_*.json')), [])
            real_replace = os.replace
            def truncated_replace(src, dst):
                data = Path(src).read_bytes()
                Path(dst).write_bytes(data[:len(data) // 2])
                Path(src).unlink(missing_ok=True)
            with patch.object(autopilot.os, 'replace', side_effect=truncated_replace):
                rep2 = autopilot.export_desensitized_diagnostics(self.db, write_file=True, output_dir=str(out))
            self.assertFalse(rep2['ok'])
            self.assertFalse(rep2['file_written'])
            self.assertIn('size_mismatch', rep2['write_error'])
            self.assertEqual(list(out.glob('diag_*.json')), [])
            rep_ok = autopilot.export_desensitized_diagnostics(self.db, write_file=True, output_dir=str(out))
            self.assertTrue(rep_ok['ok'])
            self.assertTrue(rep_ok['file_written'])
            self.assertGreater(Path(rep_ok['report_path']).stat().st_size, 100)
            self.assertIsInstance(json.loads(Path(rep_ok['report_path']).read_text()), dict)
        self.assertTrue(int(build_version.CODE_BUILD_VERSION) >= 4059)
        self.assertIn('4061', build_version.INCREMENT_LABELS)
        popup_m = (Path(__file__).with_name('review_popup.m')).read_text()
        self.assertIn(f'XINJIAN_POPUP_BUILD "{build_version.CODE_BUILD_VERSION}"', popup_m)


if __name__ == '__main__':
    unittest.main(verbosity=2)

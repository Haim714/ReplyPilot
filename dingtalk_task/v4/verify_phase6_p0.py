#!/usr/bin/env python3
"""Phase 6 P0 regression: minimised-window recovery, per-contact concurrency,
and human-review isolation. Pure in-memory / mocked tests; no live UI actions,
no paid API calls, no real sends, no access to the production database."""
import json
import sqlite3
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import background_sync as BS
import inbox_pipeline as IP
import window_recovery as WR


def _db():
    db = sqlite3.connect(':memory:', timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE background_op_policies(
        id INTEGER PRIMARY KEY, background_mode TEXT, idle_threshold_sec INTEGER,
        history_backfill_scope TEXT, allow_change_unread INTEGER,
        allow_activate_dingtalk INTEGER, allow_move_mouse INTEGER,
        allow_use_clipboard INTEGER, updated_at TEXT)""")
    return db


def _set_policy(db, mode='foreground_assisted', idle=30, aad=1, amm=1, auc=0):
    db.execute('DELETE FROM background_op_policies')
    db.execute('INSERT INTO background_op_policies VALUES(1,?,?,?,?,?,?,?,?)',
               (mode, idle, 'smart', 1, aad, amm, auc, '2026-12-28'))


class TestP001MinimizedRecovery(unittest.TestCase):
    def test_policy_gate_requires_foreground_assisted_and_no_clipboard(self):
        db = _db()
        _set_policy(db, mode='zero_interference')
        self.assertEqual(WR.policy_gate(db)['reason'], 'passive_only')
        _set_policy(db, aad=0)
        self.assertEqual(WR.policy_gate(db)['reason'], 'window_restore_not_authorized')
        _set_policy(db, auc=1)
        self.assertEqual(WR.policy_gate(db)['reason'], 'clipboard_authorization_forbidden')
        _set_policy(db)
        gate = WR.policy_gate(db)
        self.assertTrue(gate['ok'])
        self.assertEqual(gate['min_idle_sec'], 30.0)
        _set_policy(db, idle=180)
        self.assertEqual(WR.policy_gate(db)['min_idle_sec'], 180.0)

    def test_cooldown_and_hourly_limit(self):
        db = _db()
        WR.install_audit_table(db)
        now = time.time()
        ok, why, wait = WR.rate_limit(db, now)
        self.assertTrue(ok)
        db.execute('INSERT INTO window_recovery_runs(started_at) VALUES(?)', (now - 30,))
        ok, why, wait = WR.rate_limit(db, now)
        self.assertFalse(ok)
        self.assertEqual(why, 'cooldown_active')
        db.execute('DELETE FROM window_recovery_runs')
        for i in range(WR.MAX_RUNS_PER_HOUR):
            db.execute('INSERT INTO window_recovery_runs(started_at) VALUES(?)', (now - 200 - i,))
        ok, why, _ = WR.rate_limit(db, now)
        self.assertFalse(ok)
        self.assertEqual(why, 'hourly_limit_reached')

    def test_guards_reject_locked_and_busy_user(self):
        db = _db()
        _set_policy(db)
        WR.install_audit_table(db)
        fake_cap = {'ok': True, 'window_mode_7': 'window_minimized',
                    'frontmost_bundle': 'com.google.Chrome', 'zero_interference_confirmed': 1}
        fake_insp = {'ok': True, 'idle_seconds': 120.0, 'keyboard_idle_seconds': 120.0,
                     'mouse_click_idle_seconds': 120.0, 'mouse_move_idle_seconds': 120.0,
                     'scroll_idle_seconds': 120.0, 'right_click_idle_seconds': 120.0,
                     'input_has_draft': False, 'modal_active': False,
                     'call_or_file_dialog_active': False, 'extra_chat_windows': 0}
        with mock.patch.object(WR, '_snapshot_env', return_value={'cap': fake_cap, 'insp': fake_insp, 'idle': 120.0}), \
             mock.patch.object(WR, 'screen_locked', return_value=True):
            self.assertEqual(WR.evaluate_guards(db)['reason'], 'screen_locked')
        with mock.patch.object(WR, '_snapshot_env', return_value={'cap': fake_cap, 'insp': fake_insp, 'idle': 120.0}), \
             mock.patch.object(WR, 'screen_locked', return_value=False):
            g = WR.evaluate_guards(db)
            self.assertTrue(g['ok'], g)
        busy = dict(fake_insp, input_has_draft=True)
        with mock.patch.object(WR, '_snapshot_env', return_value={'cap': fake_cap, 'insp': busy, 'idle': 120.0}), \
             mock.patch.object(WR, 'screen_locked', return_value=False):
            self.assertEqual(WR.evaluate_guards(db)['reason'], 'draft_modal_or_call_active')
        idle_low = dict(fake_insp, idle_seconds=2.0)
        with mock.patch.object(WR, '_snapshot_env', return_value={'cap': fake_cap, 'insp': idle_low, 'idle': 2.0}), \
             mock.patch.object(WR, 'screen_locked', return_value=False):
            self.assertEqual(WR.evaluate_guards(db)['reason'], 'user_not_idle_idle_seconds')
        visible = dict(fake_cap, window_mode_7='background_occluded')
        with mock.patch.object(WR, '_snapshot_env', return_value={'cap': visible, 'insp': fake_insp, 'idle': 120.0}), \
             mock.patch.object(WR, 'screen_locked', return_value=False):
            self.assertEqual(WR.evaluate_guards(db)['reason'], 'window_not_minimized')

    def test_restore_is_wired_into_listener_and_countdown(self):
        bs_src = (HERE / 'background_sync.py').read_text(encoding='utf-8')
        self.assertIn('def _try_recover_minimized_window', bs_src)
        self.assertIn("if reason == 'window_minimized' and _try_recover_minimized_window(h):", bs_src)
        re_src = (HERE / 'reply_execution.py').read_text(encoding='utf-8')
        self.assertIn('import window_recovery as _wr', re_src)
        self.assertIn('rec = _wr.attempt_restore(db, now_ts=ts)', re_src)
        self.assertTrue((HERE / 'window_recovery').is_file())


class TestP002PerContactConcurrency(unittest.TestCase):
    def test_start_worker_runs_rooms_in_parallel(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            self._parallel_rooms(Path(td) / 'jobs.sqlite3')

    def _parallel_rooms(self, path):
        db = sqlite3.connect(str(path), timeout=5)
        db.row_factory = sqlite3.Row
        IP.install(db)
        now = time.time()
        for room in (11, 12):
            db.execute("""INSERT INTO inbox_draft_jobs
                (room,event_ids,source,created,status,consent_epoch,next_check)
                VALUES(?,?,?,?,?,?,?)""", (room, json.dumps([room * 10]), 'current', now, 'pending_analysis', 1, now - 1))
        entered = []
        peak = [0]
        lock = threading.Lock()
        def fake_advance(con, job):
            with lock:
                entered.append(job[1])
                peak[0] = max(peak[0], len(entered))
            time.sleep(0.15)
            with lock:
                entered.remove(job[1])
        with mock.patch.object(IP, 'advance', side_effect=fake_advance):
            IP.start_worker(db)
            self.assertIsNotNone(IP._worker)
            deadline = time.time() + 5.0
            while time.time() < deadline:
                with IP._room_worker_lock:
                    live = [t for t in IP._room_threads.values() if t.is_alive()]
                if not live and not IP._room_threads:
                    break
                for t in live:
                    t.join(0.2)
                time.sleep(0.02)
        self.assertEqual(peak[0], 2, 'two contact rooms must overlap, not serialize')
        self.assertEqual(IP._room_threads, {})

    def test_multi_contact_followup_tick_is_rate_limited(self):
        h = {}
        with mock.patch.object(IP, 'start_worker') as sw, \
             mock.patch('autopilot.dispatch_new_review_popups', return_value=0):
            r1 = BS.run_multi_contact_followup_tick(_db(), h, now_ts=1000.0)
            self.assertTrue(r1['ok'])
            self.assertEqual(sw.call_count, 1)
            r2 = BS.run_multi_contact_followup_tick(_db(), h, now_ts=1001.0)
            self.assertEqual(sw.call_count, 1, 'must respect min interval')
            BS.run_multi_contact_followup_tick(_db(), h, now_ts=1008.0)
            self.assertEqual(sw.call_count, 2)

    def test_yield_deadline_when_other_contacts_pending(self):
        src = (HERE / 'background_sync.py').read_text(encoding='utf-8')
        self.assertIn('deadline = time.time() + 60.0', src)
        self.assertIn('effective_deadline = min(deadline, time.time() + 8.0) if other_pending else deadline', src)
        self.assertIn('while time.time() < effective_deadline:', src)


class TestP003ReviewIsolation(unittest.TestCase):
    def test_review_callback_does_not_pin_chat(self):
        src = (HERE / 'auto_sync.py').read_text(encoding='utf-8')
        self.assertIn("elif cb_res == 'manual_review_popup_blocking':", src)
        self.assertIn("elif cb_res in ('manual_review_popup', 'manual_review_notified_nonblocking'):", src)
        self.assertIn("report['manual_review_nonblocking'] = True", src)
        self.assertNotIn("elif cb_res == 'manual_review_popup':\n                                    # User requirement", src)
        bs_src = (HERE / 'background_sync.py').read_text(encoding='utf-8')
        self.assertEqual(bs_src.count("return 'manual_review_notified_nonblocking'"), 2)
        self.assertNotIn("return 'manual_review_popup'", bs_src)

    def test_review_popup_dispatch_does_not_switch_rooms(self):
        ap_src = (HERE / 'autopilot.py').read_text(encoding='utf-8')
        self.assertIn('def dispatch_new_review_popups', ap_src)
        self.assertNotIn('select_session', ap_src.split('def dispatch_new_review_popups')[1].split('\ndef ')[0])


if __name__ == '__main__':
    unittest.main(verbosity=2)

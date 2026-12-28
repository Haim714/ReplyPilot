#!/usr/bin/env python3
"""Build 4037 increment (app build stays 4034) regression suite.

Covers the seven priority fixes: 62px/21px 11.5px row-band offset,
round-trip script parameters/body verification, historical complete batch
overriding a newer incomplete batch, GPT consent re-authorization, honest
real background round-trip evidence, notification/multi-path capture, and
unified version + privacy-sanitised fixtures.
"""
import json
import os
import re
import sqlite3
import subprocess
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import background_ops as ops
import build_version as BV
import inbox_pipeline as pipeline
import notification_watcher as NW
import auto_sync
import reply_policy
import real_send_executor


def _db():
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    ops.install_background_ops_tables(db)
    auto_sync.ensure_tables(db)
    NW.install_multichannel_tables(db)
    db.executescript('''
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, room INTEGER, position INTEGER,
            direction TEXT, body TEXT, message_key TEXT);
        CREATE TABLE IF NOT EXISTS context_events AS SELECT * FROM events WHERE 0;
        CREATE TABLE IF NOT EXISTS conversations(id INTEGER PRIMARY KEY, title TEXT, source_key TEXT,
            kind TEXT, identity_status TEXT, account_id TEXT, platform TEXT);
        CREATE TABLE IF NOT EXISTS session_sync_tasks(id INTEGER PRIMARY KEY, source TEXT, room_hash TEXT,
            room_id INTEGER, title TEXT, preview_version INTEGER, preview_hash TEXT, preview_text TEXT,
            preview_sender TEXT, preview_time TEXT, unread INTEGER, change_kinds TEXT, priority INTEGER,
            task_state TEXT, outcome_category TEXT, retry_count INTEGER, linked_event_id INTEGER,
            first_discovered_at TEXT, last_changed_at TEXT, last_processed_at TEXT, completed_at TEXT,
            last_result TEXT, last_confirmed_event_id INTEGER, last_confirmed_message_key TEXT,
            last_confirmed_preview_version INTEGER, awaiting_new_event INTEGER);
    ''')
    return db


class TestRowBandOffset(unittest.TestCase):
    """Priority 1: real 62px row / 21px title centre offset is 11.5px."""
    def test_real_geometry_offset(self):
        row = (190, 767, 584, 62)
        title = (252, 776, 30, 21)
        dy = abs((row[1] + row[3] / 2) - (title[1] + title[3] / 2))
        self.assertAlmostEqual(dy, 11.5, places=1)
        tol = 62 * 0.34
        self.assertGreater(tol, dy, '11.5px offset must fit the band tolerance')
        self.assertLess(tol, 62 / 2, 'neighbour row must never fit')
        preview_dy = abs((364 + 22 / 2) - (title[1] + title[3] / 2))
        self.assertGreater(preview_dy, tol, 'preview centre must be outside title band')
        self.assertGreaterEqual(62 * 0.20, 11.5, 'phase tolerance absorbs the 11.5px drift')

    def test_live_probe_selected_title_matches(self):
        exe = os.path.join(HERE, 'bg_ops_bridge')
        if not os.path.exists(exe):
            self.skipTest('bridge not built')
        raw = ops.run_bg_ops_bridge(['--probe-capabilities'])
        self.assertTrue(raw.get('ok'))
        self.assertTrue(raw.get('zero_interference_confirmed'))
        self.assertFalse(raw.get('focus_stole'))
        self.assertFalse(raw.get('mouse_moved'))
        self.assertFalse(raw.get('clipboard_touched'))
        if raw.get('session_list_axrows'):
            self.assertTrue(raw.get('session_list_selected_matches_chat'),
                            '11.5px offset must no longer break selected-title matching')
            self.assertTrue(raw.get('session_list_flat_selected_title'))
            sel = raw.get('flat_selected_geometry') or []
            self.assertEqual(len(sel), 1)
            self.assertEqual(sel[0].get('h'), 62)


class TestRoundTripScript(unittest.TestCase):
    """Priority 2: parameters and body verification."""
    def test_helpers(self):
        import verify_phase5_roundtrip as rt
        p = rt.mouse_position()
        self.assertTrue(p is None or (len(p) == 2 and all(isinstance(x, float) for x in p)))
        with open(os.path.join(HERE, 'verify_phase5_roundtrip.py'), encoding='utf-8') as f: src = f.read()
        self.assertIn('discovery.parse_sessions(payload)', src)
        self.assertNotIn("parse_sessions(payload, 'session_list'", src)
        self.assertIn("sqlite3.connect(':memory:')", src)
        self.assertIn("report['target_body_changed']", src)
        self.assertIn("report['origin_body_restored']", src)
        self.assertIn("env0['mouse'] == env1['mouse']", src)

    def test_probe_geometry_privacy(self):
        raw = ops.run_bg_ops_bridge(['--probe-capabilities'])
        tg = raw.get('flat_title_geometry') or []
        self.assertTrue(all(isinstance(x.get('w'), (int, float)) for x in tg))
        self.assertTrue(all(x.get('w', 0) < 450 for x in tg), 'preview column must be excluded')


class TestBatchOverrideGuard(unittest.TestCase):
    """Priority 3: newer incomplete batch overrides historical complete batch."""
    def _batches(self, db, *, newer_incomplete=False):
        db.execute("""INSERT INTO session_sync_batches(id,task_id,room_id,room_hash,title,
            baseline_event_id,batch_state,integrity_status,expected_incoming_count,
            verified_incoming_count,fetched_other_count,tail_preview_matched,
            baseline_bridge_verified,has_gap,created_at,updated_at)
            VALUES(27,43,11,'rh','t',198,'completed','complete_verified',3,3,3,1,1,0,'2026-01-01','2026-01-01')""")
        if newer_incomplete:
            db.execute("""INSERT INTO session_sync_batches(id,task_id,room_id,room_hash,title,
                batch_state,integrity_status,created_at,updated_at)
                VALUES(31,43,11,'rh','t','open','waiting_evidence','2026-01-02','2026-01-02')""")
        db.execute("INSERT INTO events VALUES(201,11,31,'other','incoming','message-a')")

    def test_guard_detects_newer_incomplete(self):
        db = _db()
        self._batches(db, newer_incomplete=True)
        self.assertTrue(ops.newer_incomplete_batch_exists(db, 11, 27))
        self.assertFalse(ops.newer_incomplete_batch_exists(db, 11, 31))
        ok, why = ops._incoming_superseded_evidence(db, 43, 11, 3, 201)
        self.assertFalse(ok)
        self.assertEqual(why, 'newer_incomplete_batch_overrides_historical_complete')

    def test_guard_allows_clean_history(self):
        db = _db()
        self._batches(db, newer_incomplete=False)
        self.assertFalse(ops.newer_incomplete_batch_exists(db, 11, 27))
        ok, why = ops._incoming_superseded_evidence(db, 43, 11, 3, 201)
        self.assertTrue(ok, why)
        self.assertEqual(why, 'complete_verified_incoming')

    def test_sql_guard_used_in_pipeline(self):
        with open(os.path.join(HERE, 'inbox_pipeline.py'), encoding='utf-8') as f: src = f.read()
        self.assertGreaterEqual(src.count('ops._NEWER_INCOMPLETE_SQL'), 2)


class TestConsentReauthorization(unittest.TestCase):
    """Priority 4: idempotent grant + re-authorization, no retroactive grant."""
    def _jobs(self, db, epoch):
        pipeline.install(db)
        db.execute("INSERT OR IGNORE INTO inbox_draft_jobs VALUES(?,?,?,?,?,'awaiting_cloud_consent',NULL,NULL,?,?)",
                   (900, 11, '[900]', 'natural_open', epoch, epoch, epoch))

    def test_idempotent_reconfirm(self):
        db = _db()
        with mock.patch('ai_config.load_unified_config',
                                 return_value={'base_url_valid': True, 'model': 'm', 'base_url': 'u'}):
            a = pipeline.set_consent(db, True)
            self._jobs(db, a['epoch'])
            b = pipeline.set_consent(db, True)
        self.assertTrue(b['idempotent'])
        self.assertEqual(a['epoch'], b['epoch'])
        self.assertEqual(db.execute('SELECT consent_epoch FROM inbox_draft_jobs').fetchone()[0], a['epoch'])

    def test_revoke_and_reauthorize(self):
        db = _db()
        with mock.patch('ai_config.load_unified_config',
                                 return_value={'base_url_valid': True, 'model': 'm', 'base_url': 'u'}):
            a = pipeline.set_consent(db, True)
            self._jobs(db, a['epoch'])
            db.execute("INSERT OR IGNORE INTO inbox_draft_jobs VALUES(901,11,'[901]','natural_open',100.0,'awaiting_cloud_consent',NULL,NULL,100.0,0)")
            pipeline.set_consent(db, False)
            self.assertEqual(pipeline.consent(db)[0], 0)
            c = pipeline.set_consent(db, True)
        self.assertNotEqual(c['epoch'], a['epoch'])
        self.assertEqual(c['rebound'], 0)
        rows = {r[0]: (r[1], r[2]) for r in db.execute('SELECT tail,status,consent_epoch FROM inbox_draft_jobs')}
        self.assertEqual(rows[900], ('awaiting_cloud_consent', a['epoch']))
        self.assertEqual(rows[901], ('awaiting_cloud_consent', 0.0),
                         'never-authorized job must NOT inherit a later grant')


class TestNotificationMultiPath(unittest.TestCase):
    """Priority 6: session_list channel evidence + stream fallback poll."""
    def test_session_list_channel_wired(self):
        with open(os.path.join(HERE, 'background_ops.py'), encoding='utf-8') as f: src = f.read()
        self.assertIn("channel='session_list'", src)
        self.assertIn('NW.record_channel_candidate', src)
        with open(os.path.join(HERE, 'notification_watcher.py'), encoding='utf-8') as f: nw = f.read()
        self.assertIn('_last_probe_fallback_at', nw)
        self.assertIn('probe_notifications(summary_only=False)', nw)

    def test_fallback_poll_is_fixture_safe(self):
        # The fallback is gated on the REAL production clock (now_ts is None),
        # never on fixture-driven ticks, so existing stream tests stay exact.
        import notification_watcher as watcher
        import time as _t
        self.assertIsInstance(watcher._last_probe_fallback_at, float)
        self.assertGreater(watcher._last_probe_fallback_at, 1_700_000_000.0)
        with open(os.path.join(HERE, 'notification_watcher.py'), encoding='utf-8') as f: src = f.read()
        self.assertIn('probe_bin is None and now_ts is None', src)
        self.assertIn('ts - _last_probe_fallback_at >= 10.0', src)
        db = _db()
        rep = watcher.run_notification_poll_tick(db, probe_bin='/nonexistent/notification_probe', now_ts=103.0)
        self.assertIn('ok', rep)


class TestVersionAndPrivacy(unittest.TestCase):
    """Priority 7: single build-version source + sanitised fixtures."""
    def test_single_version_source(self):
        self.assertEqual(auto_sync.CODE_BUILD_VERSION, BV.CODE_BUILD_VERSION)
        self.assertEqual(reply_policy.EXECUTION_BUILD_VERSION, BV.CODE_BUILD_VERSION)
        self.assertEqual(real_send_executor.PHASE5_BUILD_VERSION, BV.CODE_BUILD_VERSION)
        self.assertEqual(BV.CODE_BUILD_VERSION, '4034')
        self.assertIn('4037', BV.INCREMENT_LABELS)
        with open(os.path.join(HERE, 'background_ops.py'), encoding='utf-8') as f: src = f.read()
        self.assertIn("'build_version': BV.CODE_BUILD_VERSION", src)

    def test_fixture_sanitised(self):
        with open(os.path.join(HERE, 'verify_phase5_r6.py'), encoding='utf-8') as f: src = f.read()
        for secret in ('测试旧称', '测试本人', '示例测试群', '钉钉ONE', '示例专题', '长消息测试', 'AI小钉'):
            self.assertNotIn(secret, src, f'privacy leak: {secret}')
        self.assertGreaterEqual(src.count('会话标题'), 5)
        self.assertGreaterEqual(src.count('预览内容'), 4)


if __name__ == '__main__':
    unittest.main(verbosity=2)

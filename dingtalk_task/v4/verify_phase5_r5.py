"""Build 4035 P0-01/P0-04 isolated verification: flat AXTable capability probing
and stale background task lifecycle reconciliation (no deletions, no fabricated success)."""
import datetime, json, os, sqlite3, sys, tempfile, unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import background_ops as ops


def _db():
    db = sqlite3.connect(':memory:')
    ops.install_background_ops_tables(db)
    db.executescript('''
        CREATE TABLE session_sync_tasks(id INTEGER PRIMARY KEY, room_id INTEGER, title TEXT,
            task_state TEXT, outcome_category TEXT, linked_event_id INTEGER, unread INTEGER,
            awaiting_new_event INTEGER, last_result TEXT);
        CREATE TABLE events(id INTEGER PRIMARY KEY, room INTEGER, position INTEGER, direction TEXT, body TEXT, message_key TEXT);
        CREATE TABLE session_sync_batches(id INTEGER PRIMARY KEY, task_id INTEGER, room_id INTEGER,
            integrity_status TEXT, superseded_by_batch_id INTEGER, expected_incoming_count INTEGER DEFAULT 0,
            verified_incoming_count INTEGER DEFAULT 0, fetched_other_count INTEGER DEFAULT 0,
            tail_preview_matched INTEGER DEFAULT 1, baseline_bridge_verified INTEGER DEFAULT 1,
            has_gap INTEGER DEFAULT 0);
    ''')
    return db


def _queue(db, tid, rid, state='QUEUED', reason='waiting_full_body_on_open', payload=None,
           created_at=None):
    created_at = created_at or ops._now_iso()
    with db:
        db.execute('''INSERT INTO background_task_queue(task_id,platform,account_id,window_number,room_id,
            room_title,task_type,priority,state,reason,lease_owner,payload_json,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (tid, 'dingtalk', 'default', 12750, rid, 'room', 'select_session', 60, state, reason,
             '', json.dumps(payload or {}, ensure_ascii=False), created_at, created_at))


class FlatCapabilityTest(unittest.TestCase):
    def test_flat_ax_table_detected(self):
        db = _db()
        probe = {'ok': True, 'window_mode_7': 'background_occluded', 'window_number': 12750,
                 'web_area_readable': True, 'has_chat_title': True,
                 'sidebar_containers_found': 2, 'session_list_role': 'AXTable',
                 'session_list_axrows': 77, 'session_list_flat_title_found': True,
                 'session_list_selected_matches_chat': True, 'flat_session_rows_settable': True,
                 'sidebar_row_axselected_settable': True, 'sidebar_selected_rows_settable': True,
                 'composer_unique': True, 'composer_value_settable': True,
                 'send_button_unique': True, 'send_button_axpress': True}
        rep = ops.probe_and_record_capabilities(db, bridge_fn=lambda args: probe)
        self.assertEqual(rep['capabilities']['supports_background_select']['status'], 'controls_detected')
        self.assertIn('扁平AXTable', rep['capabilities']['supports_background_select']['detail_zh'])
        self.assertEqual(rep['capabilities']['supports_background_read']['status'], 'verified')
        self.assertEqual(rep['capabilities']['supports_background_write']['status'], 'awaiting_user_authorization')

    def test_flat_selected_does_not_match_chat(self):
        db = _db()
        probe = {'ok': True, 'window_mode_7': 'background_occluded', 'window_number': 12750,
                 'web_area_readable': True, 'has_chat_title': True,
                 'session_list_axrows': 77, 'session_list_selected_matches_chat': False,
                 'flat_session_rows_settable': True, 'sidebar_selected_rows_settable': True}
        rep = ops.probe_and_record_capabilities(db, bridge_fn=lambda args: probe)
        self.assertEqual(rep['capabilities']['supports_background_select']['status'], 'unsupported')

    def test_live_probe_zero_interference(self):
        exe = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'bg_ops_bridge')
        if not os.path.exists(exe):
            self.skipTest('bg_ops_bridge not built')
        raw = ops.run_bg_ops_bridge(['--probe-capabilities'])
        if raw.get('reason') == 'accessibility_not_trusted':
            self.skipTest('accessibility not trusted')
        self.assertTrue(raw.get('zero_interference_confirmed'), 'probe must not steal focus or move mouse')
        self.assertFalse(raw.get('focus_stole'))
        self.assertFalse(raw.get('mouse_moved'))
        self.assertFalse(raw.get('clipboard_touched'))
        if raw.get('ok') and raw.get('session_list_axrows'):
            self.assertTrue(raw.get('session_list_selected_matches_chat'))
            self.assertTrue(raw.get('flat_session_rows_settable') or raw.get('sidebar_row_axselected_settable'))


class StaleLifecycleTest(unittest.TestCase):
    def test_superseded_by_completed_full_body_keeps_row(self):
        db = _db()
        with db:
            db.execute("""INSERT INTO session_sync_tasks VALUES(42,10,'group','completed_full_body',
                'full_body_synced',201,0,0,'unique_tail_body_match')""")
            db.execute("""INSERT INTO events VALUES(201,10,35,'other','真实来信','message-201')""")
            db.execute("""INSERT INTO session_sync_batches VALUES(30,42,10,'complete_verified',NULL,1,1,1,1,1,0)""")
        _queue(db, 'BGQ-old', 10, payload={'source_key': 'session:42:18', 'unread_before': 1})
        before = db.execute('SELECT created_at FROM background_task_queue WHERE task_id=?', ('BGQ-old',)).fetchone()[0]
        rep = ops.reconcile_stale_background_tasks(db, now_ts=1798010500)
        self.assertEqual(rep['superseded'], 1)
        row = db.execute('SELECT state,reason,created_at,payload_json FROM background_task_queue WHERE task_id=?', ('BGQ-old',)).fetchone()
        self.assertEqual(row[0], 'DONE')
        self.assertEqual(row[1], 'superseded_by_completed_full_body')
        self.assertEqual(row[2], before)
        self.assertEqual(json.loads(row[3])['superseded_by_event_id'], 201)
        self.assertEqual(db.execute('SELECT count(*) FROM background_task_queue').fetchone()[0], 1)

    def test_unread_zero_waiting_evidence_not_incoming(self):
        db = _db()
        with db:
            db.execute("""INSERT INTO session_sync_tasks VALUES(1,6,'self','waiting_recheck',
                'preview_only',NULL,0,1,'no_new_messages_and_no_tail_match_evidence')""")
            db.execute("""INSERT INTO session_sync_batches VALUES(29,1,6,'waiting_evidence',NULL,0,0,0,0,0,0)""")
        _queue(db, 'BGQ-ev', 6, payload={'source_key': 'session:1:2', 'unread_before': 0})
        rep = ops.reconcile_stale_background_tasks(db, now_ts=1798010500)
        self.assertEqual(rep['waiting_evidence'], 1)
        row = db.execute('SELECT state,reason,payload_json FROM background_task_queue WHERE task_id=?', ('BGQ-ev',)).fetchone()
        self.assertEqual(row[0], 'CANCELLED')
        self.assertEqual(row[1], 'waiting_evidence_only_no_incoming')
        self.assertEqual(json.loads(row[2])['evidence_required'], 1)

    def test_active_unread_task_untouched(self):
        db = _db()
        with db:
            db.execute("""INSERT INTO session_sync_tasks VALUES(43,11,'dm','waiting_recheck',
                'preview_only',198,3,1,'waiting')""")
        _queue(db, 'BGQ-live', 11, payload={'source_key': 'session:43:26', 'unread_before': 3})
        rep = ops.reconcile_stale_background_tasks(db, now_ts=1798010500)
        self.assertEqual((rep['superseded'], rep['waiting_evidence'], rep['expired'], rep['reopened'], rep['held_incoming']), (0, 0, 0, 0, 0))
        self.assertEqual(db.execute("SELECT state FROM background_task_queue WHERE task_id='BGQ-live'").fetchone()[0], 'QUEUED')

    def test_stale_24h_expired_without_evidence(self):
        db = _db()
        old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=2)).isoformat()
        _queue(db, 'BGQ-old', 8, payload={'source_key': 'session:999:1', 'unread_before': 0}, created_at=old)
        rep = ops.reconcile_stale_background_tasks(db, now_ts=1798010500)
        self.assertEqual(rep['expired'], 1)
        self.assertEqual(db.execute("SELECT reason FROM background_task_queue WHERE task_id='BGQ-old'").fetchone()[0],
                         'stale_task_expired_no_evidence')

    def test_idempotent(self):
        db = _db()
        with db:
            db.execute("""INSERT INTO session_sync_tasks VALUES(42,10,'group','completed_full_body',
                'full_body_synced',201,0,0,'unique_tail_body_match')""")
            db.execute("""INSERT INTO events VALUES(201,10,35,'other','真实来信','message-201')""")
            db.execute("""INSERT INTO session_sync_batches VALUES(30,42,10,'complete_verified',NULL,1,1,1,1,1,0)""")
        _queue(db, 'BGQ-old', 10, payload={'source_key': 'session:42:18', 'unread_before': 1})
        first = ops.reconcile_stale_background_tasks(db)
        second = ops.reconcile_stale_background_tasks(db)
        self.assertEqual(first['superseded'], 1)
        self.assertEqual(second['superseded'], 0)
        self.assertEqual(db.execute('SELECT count(*) FROM background_task_queue').fetchone()[0], 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)

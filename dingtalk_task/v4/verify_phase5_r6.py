"""Build 4036 isolated verification for the five next-round priorities:
1. never mark a background task DONE without incoming (other-side) evidence;
2. bind valid GPT consent already granted at natural-open handoff (no retroactive grant);
3. window-state transitions must not repeatedly clear the negative switch guard;
4. strict separation of session title from message preview in flat AXTable;
5. live zero-interference probe when the DingTalk chat window is readable.
"""
import datetime, json, os, re, sqlite3, sys, tempfile, time, unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import background_ops as ops
import inbox_pipeline as pipeline
import verify_inbox_pipeline as vip


FLAT_AX_SAMPLE = """TABLE [189,332 586x36954]
ROWS=77 SEL=1
 0 AXImage        sel=0 [760,336 11x11] font=                         cls=                                                   v=
 1 AXImage        sel=0 [203,342 43x43] font=                         cls=                                                   v=
 2 AXStaticText   sel=0 [252,342 75x21] font=                         cls=                                                   v=会话标题01
 3 AXStaticText   sel=0 [252,364 485x22] font=                         cls=                                                   v=预览内容01
 4 AXImage        sel=0 [252,366 2x2] font=                         cls=                                                   v=
 5 AXStaticText   sel=0 [738,345 29x15] font=                         cls=                                                   v=00:00
 6 AXImage        sel=0 [760,398 11x11] font=                         cls=                                                   v=
 7 AXImage        sel=0 [203,404 43x43] font=                         cls=                                                   v=
 8 AXStaticText   sel=0 [252,404 266x21] font=                         cls=                                                   v=会话标题02
 9 AXImage        sel=0 [522,407 32x15] font=                         cls=                                                   v=
10 AXStaticText   sel=0 [252,426 485x22] font=                         cls=                                                   v=
11 AXImage        sel=0 [252,428 2x2] font=                         cls=                                                   v=
12 AXStaticText   sel=0 [719,407 48x15] font=                         cls=                                                   v=00:00
13 AXImage        sel=0 [560,407 22x15] font=                         cls=                                                   v=
14 AXImage        sel=0 [760,460 11x11] font=                         cls=                                                   v=
15 AXImage        sel=0 [203,466 43x43] font=                         cls=                                                   v=
16 AXStaticText   sel=0 [252,466 44x21] font=                         cls=                                                   v=会话标题03
17 AXImage        sel=0 [300,469 32x15] font=                         cls=                                                   v=
18 AXStaticText   sel=0 [252,488 485x22] font=                         cls=                                                   v=预览内容02
19 AXImage        sel=0 [252,490 2x2] font=                         cls=                                                   v=
20 AXStaticText   sel=0 [738,469 29x15] font=                         cls=                                                   v=00:00
21 AXImage        sel=0 [338,469 22x15] font=                         cls=                                                   v=
22 AXImage        sel=0 [760,522 11x11] font=                         cls=                                                   v=
23 AXImage        sel=0 [203,528 43x43] font=                         cls=                                                   v=
24 AXStaticText   sel=0 [252,528 114x21] font=                         cls=                                                   v=会话标题04
25 AXImage        sel=0 [370,531 32x15] font=                         cls=                                                   v=
26 AXStaticText   sel=0 [252,550 485x22] font=                         cls=                                                   v=预览内容03
27 AXImage        sel=0 [252,552 2x2] font=                         cls=                                                   v=
28 AXStaticText   sel=0 [734,531 33x15] font=                         cls=                                                   v=00:00
29 AXImage        sel=0 [408,531 22x15] font=                         cls=                                                   v=
30 AXImage        sel=0 [760,584 11x11] font=                         cls=                                                   v=
31 AXImage        sel=0 [203,590 43x43] font=                         cls=                                                   v=
32 AXStaticText   sel=0 [252,590 100x21] font=                         cls=                                                   v=会话标题05
33 AXImage        sel=0 [356,593 32x15] font=                         cls=                                                   v=
34 AXStaticText   sel=0 [252,612 485x22] font=                         cls=                                                   v=预览内容04
35 AXImage        sel=0 [252,614 2x2] font=                         cls=                                                   v=
"""


def _db():
    db = sqlite3.connect(':memory:')
    ops.install_background_ops_tables(db)
    db.executescript('''
        CREATE TABLE events(id INTEGER PRIMARY KEY, room INTEGER, position INTEGER,
            direction TEXT, body TEXT, message_key TEXT);
        CREATE TABLE session_sync_tasks(id INTEGER PRIMARY KEY, room_id INTEGER, title TEXT,
            task_state TEXT, outcome_category TEXT, linked_event_id INTEGER, unread INTEGER,
            awaiting_new_event INTEGER, last_result TEXT);
        CREATE TABLE session_sync_batches(id INTEGER PRIMARY KEY, task_id INTEGER, room_id INTEGER,
            integrity_status TEXT, superseded_by_batch_id INTEGER, expected_incoming_count INTEGER DEFAULT 0,
            verified_incoming_count INTEGER DEFAULT 0, fetched_other_count INTEGER DEFAULT 0,
            tail_preview_matched INTEGER DEFAULT 1, baseline_bridge_verified INTEGER DEFAULT 1,
            has_gap INTEGER DEFAULT 0);
    ''')
    return db


def _queue(db, tid, rid, state='QUEUED', reason='waiting_full_body_on_open', payload=None, created_at=None):
    created_at = created_at or ops._now_iso()
    with db:
        db.execute('''INSERT INTO background_task_queue(task_id,platform,account_id,window_number,room_id,
            room_title,task_type,priority,state,reason,lease_owner,payload_json,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (tid, 'dingtalk', 'default', 12750, rid, 'room', 'select_session', 60, state, reason,
             '', json.dumps(payload or {}, ensure_ascii=False), created_at, created_at))


def _seed(db, direction, other_count, expected=None):
    with db:
        db.execute("INSERT INTO events VALUES(201,10,35,?,'消息正文','message-201')", (direction,))
        db.execute("""INSERT INTO session_sync_batches VALUES(30,42,10,'complete_verified',NULL,?,?,?,1,1,0)""",
                   (expected if expected is not None else other_count, other_count, other_count))


def db_status(db, tail):
    return db.execute('SELECT status FROM inbox_draft_jobs WHERE tail=?', (tail,)).fetchone()[0]


class CompletionEvidenceTest(unittest.TestCase):
    def test_self_only_batch_must_not_close_incoming_task(self):
        db = _db()
        with db:
            db.execute("""INSERT INTO session_sync_tasks VALUES(42,10,'group','completed_full_body',
                'full_body_synced',201,0,0,'unique_tail_body_match')""")
        _seed(db, 'self', 0, 0)
        _queue(db, 'BGQ-x', 10, payload={'source_key': 'session:42:18', 'unread_before': 1})
        rep = ops.reconcile_stale_background_tasks(db)
        self.assertEqual(rep['superseded'], 0)
        self.assertEqual(rep['held_incoming'], 1)
        row = db.execute('SELECT state,reason,payload_json FROM background_task_queue WHERE task_id=?', ('BGQ-x',)).fetchone()
        self.assertEqual((row[0], row[1]), ('QUEUED', 'waiting_full_body_on_open'))
        self.assertEqual(json.loads(row[2])['lifecycle_hold_reason'], 'linked_event_not_other')

    def test_wrongly_closed_task_is_reopened_without_altering_created_at(self):
        db = _db()
        with db:
            db.execute("""INSERT INTO session_sync_tasks VALUES(42,10,'group','completed_full_body',
                'full_body_synced',201,0,0,'unique_tail_body_match')""")
        _seed(db, 'self', 0, 0)
        _queue(db, 'BGQ-84', 10, state='DONE', reason='superseded_by_completed_full_body',
               payload={'source_key': 'session:42:18', 'unread_before': 1, 'superseded_by_event_id': 201})
        before = db.execute('SELECT created_at FROM background_task_queue WHERE task_id=?', ('BGQ-84',)).fetchone()[0]
        rep = ops.reconcile_stale_background_tasks(db)
        self.assertEqual(rep['reopened'], 1)
        row = db.execute('SELECT state,reason,created_at,payload_json FROM background_task_queue WHERE task_id=?', ('BGQ-84',)).fetchone()
        self.assertEqual((row[0], row[1]), ('DEGRADED_UNSUPPORTED', 'waiting_incoming_body_evidence'))
        self.assertEqual(row[2], before)
        self.assertEqual(json.loads(row[3])['lifecycle_reopen_reason'], 'linked_event_not_other')

    def test_verified_other_batch_closes_task(self):
        db = _db()
        with db:
            db.execute("""INSERT INTO session_sync_tasks VALUES(42,10,'group','completed_full_body',
                'full_body_synced',201,0,0,'unique_tail_body_match')""")
        _seed(db, 'other', 1, 1)
        _queue(db, 'BGQ-ok', 10, payload={'source_key': 'session:42:18', 'unread_before': 1})
        rep = ops.reconcile_stale_background_tasks(db)
        self.assertEqual(rep['superseded'], 1)
        self.assertEqual(db.execute('SELECT state FROM background_task_queue WHERE task_id=?', ('BGQ-ok',)).fetchone()[0], 'DONE')

    def test_unread_task_never_expires_on_age(self):
        db = _db()
        old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=3)).isoformat()
        _queue(db, 'BGQ-unread', 10, payload={'source_key': 'session:999:1', 'unread_before': 2}, created_at=old)
        rep = ops.reconcile_stale_background_tasks(db, now_ts=1798010500)
        self.assertEqual((rep['expired'], rep['superseded']), (0, 0))
        self.assertEqual(db.execute('SELECT state FROM background_task_queue WHERE task_id=?', ('BGQ-unread',)).fetchone()[0], 'QUEUED')


class NaturalOpenConsentTest(unittest.TestCase):
    def _case(self, method):
        t = vip.Inbox(method)
        t.setUp()
        self.addCleanup(t.doCleanups)
        return t

    def test_natural_open_binds_existing_valid_consent(self):
        t = self._case('test_restore_and_mock_draft')
        pipeline.set_consent(t.db, True)
        grant = pipeline.consent(t.db)[1]
        t.notify(); t.fail = 'highlight'; t.tick()
        t.store.put(t.target, t.rows, expected_room_id=2)
        self.assertTrue(pipeline.reconcile_natural_open(t.db, 2, [11], t.rows))
        job = t.jobs()[0]
        self.assertEqual(job[4], grant)
        self.assertEqual(db_status(t.db, job[0]), 'pending_analysis')

    def test_handoff_observed_window_binds_existing_valid_consent(self):
        t = self._case('test_restore_and_mock_draft')
        pipeline.set_consent(t.db, True)
        grant = pipeline.consent(t.db)[1]
        t.notify(); t.fail = 'highlight'; t.tick()
        t.store.put(t.target, t.rows, expected_room_id=2)
        self.assertTrue(pipeline.handoff_observed_window(t.db, 2, t.rows, [11], None))
        job = t.jobs()[0]
        self.assertEqual(job[4], grant)

    def test_later_consent_is_not_retroactive(self):
        t = self._case('test_restore_and_mock_draft')
        t.notify(); t.fail = 'highlight'; t.tick()
        t.store.put(t.target, t.rows, expected_room_id=2)
        self.assertTrue(pipeline.reconcile_natural_open(t.db, 2, [11], t.rows))
        self.assertEqual(t.jobs()[0][4], 0)
        pipeline.set_consent(t.db, True)
        with patch('time.time', return_value=time.time() + 40):
            self.assertEqual(pipeline.advance(t.db, t.jobs()[0]), 'awaiting_cloud_consent')


class FailureGuardTest(unittest.TestCase):
    def _probe(self, args):
        return {'ok': True, 'window_mode_7': 'background_occluded', 'window_number': 12750,
                'web_area_readable': True, 'has_chat_title': True, 'sidebar_containers_found': 2,
                'session_list_role': 'AXTable', 'session_list_axrows': 77,
                'session_list_selected_matches_chat': True, 'flat_session_rows_settable': True,
                'sidebar_row_axselected_settable': True, 'sidebar_selected_rows_settable': True,
                'composer_unique': True, 'composer_value_settable': True,
                'send_button_unique': True, 'send_button_axpress': True,
                'focus_stole': False, 'mouse_moved': False, 'clipboard_touched': False,
                'zero_interference_confirmed': True}

    def test_window_state_changes_cannot_repeatedly_clear_guard(self):
        db = _db()
        h = {'window_number': 12750, 'window_mode_7': 'background_occluded',
             'dingtalk_pid': 54190, '_highlight_only_window': (54190, 12750),
             '_flat_retry_signatures': [], '_flat_retry_at': 0.0}
        # First new control shape earns one bounded retry.
        with patch.object(ops, 'mark_passive_wait'), patch.object(ops, 'enqueue_from_pending_sources', return_value={'ok': True, 'enqueued': 0, 'deduplicated': 0, 'source_errors': 0}), \
             patch.object(ops, 'probe_and_record_capabilities',
                          side_effect=lambda d, bridge_fn=None: {'capabilities': {
                              'supports_background_select': {'status': 'controls_detected'}}, 'probe': self._probe([])}):
            ops.run_background_ops_tick(db, h, window_number=12750, allow_live_window_ops=False,
                                        env_state={'window_mode_7': 'background_occluded'})
        self.assertIsNone(h['_highlight_only_window'])
        self.assertEqual(len(h['_flat_retry_signatures']), 1)
        # The retry failed again; restore guard, then alternate window states repeatedly.
        h['_highlight_only_window'] = (54190, 12750)
        for mode in ('background_visible', 'background_occluded', 'background_visible', 'background_occluded'):
            with patch.object(ops, 'mark_passive_wait'), patch.object(ops, 'enqueue_from_pending_sources', return_value={'ok': True, 'enqueued': 0, 'deduplicated': 0, 'source_errors': 0}), \
                 patch.object(ops, 'probe_and_record_capabilities',
                              side_effect=lambda d, bridge_fn=None: {'capabilities': {
                                  'supports_background_select': {'status': 'controls_detected'}}, 'probe': self._probe([])}):
                rep = ops.run_background_ops_tick(db, h, window_number=12750, allow_live_window_ops=False,
                                                  env_state={'window_mode_7': mode})
            self.assertEqual(h['_highlight_only_window'], (54190, 12750))
            self.assertTrue(rep['selection_highlight_only'])
            self.assertEqual(len(h['_flat_retry_signatures']), 1)
        # A genuinely new DingTalk process/window may earn one fresh bounded retry.
        h['dingtalk_pid'] = 54191
        with patch.object(ops, 'mark_passive_wait'), patch.object(ops, 'enqueue_from_pending_sources', return_value={'ok': True, 'enqueued': 0, 'deduplicated': 0, 'source_errors': 0}), \
             patch.object(ops, 'probe_and_record_capabilities',
                          side_effect=lambda d, bridge_fn=None: {'capabilities': {
                              'supports_background_select': {'status': 'controls_detected'}}, 'probe': self._probe([])}):
            ops.run_background_ops_tick(db, h, window_number=12750, allow_live_window_ops=False,
                                        env_state={'window_mode_7': 'background_occluded'})
        self.assertIsNone(h['_highlight_only_window'])
        self.assertEqual(len(h['_flat_retry_signatures']), 2)


class TitlePreviewGeometryTest(unittest.TestCase):
    def test_live_flat_ax_sample_separates_title_and_preview(self):
        # Real read-only AXTable sample captured from DingTalk on 2026-12-23 (77 flat AXRows).
        m = None
        rows = []
        for line in FLAT_AX_SAMPLE.splitlines():
            if line.startswith('TABLE '):
                m = re.search(r'\[(\d+),(\d+) (\d+)x(\d+)\]', line)
                rows = []
            elif m:
                g = re.match(r'^\s*\d+\s+AXStaticText\s+sel=\d+\s+\[(\d+),(\d+) (\d+)x(\d+)\].*?v=(.*)$', line.rstrip('\n'))
                if g:
                    x, y, w, h, v = int(g[1]), int(g[2]), int(g[3]), int(g[4]), g[5]
                    rows.append((x, y, w, h, v))
        self.assertGreater(len(rows), 10, 'flat title/preview sample too small')
        tx, ty, tw, _th = map(int, m.groups())
        titles = [r for r in rows if 17 <= r[3] <= 24 and r[2] < 450 and 35 <= r[0] - tx <= 220]
        previews = [r for r in rows if r[2] >= 450]
        self.assertGreaterEqual(len(titles), 5)
        self.assertGreaterEqual(len(previews), 5)
        ys = sorted({r[1] for r in titles})
        pitch = min(b - a for a, b in zip(ys, ys[1:]) if 40 <= b - a <= 120)
        base = ys[0]
        for r in titles:
            phase = (r[1] - base) % pitch
            self.assertTrue(phase <= 6 or pitch - phase <= 6, f'title phase failed: {r}')
        for r in previews:
            phase = (r[1] - base) % pitch
            self.assertFalse(phase <= 6 or pitch - phase <= 6, f'preview leaked into title band: {r}')

    def test_live_probe_zero_interference(self):
        exe = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'bg_ops_bridge')
        if not os.path.exists(exe):
            self.skipTest('bg_ops_bridge not built')
        raw = ops.run_bg_ops_bridge(['--probe-capabilities'])
        self.assertTrue(raw.get('zero_interference_confirmed'))
        self.assertFalse(raw.get('focus_stole'))
        self.assertFalse(raw.get('mouse_moved'))
        self.assertFalse(raw.get('clipboard_touched'))
        if raw.get('ok') and raw.get('session_list_axrows'):
            self.assertTrue(raw.get('session_list_selected_matches_chat'))
            self.assertTrue(raw.get('flat_session_rows_settable'))
            self.assertEqual(raw.get('session_list_role'), 'AXTable')


if __name__ == '__main__':
    unittest.main(verbosity=2)

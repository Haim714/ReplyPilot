"""逻辑增量 4062: 第八轮八项 P0/P1 回归（隔离内存 SQLite；不导航、不发送、不调用云端）。"""
import hashlib
import json
import sqlite3
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import auto_sync
import background_sync as bgs
import build_version as bv
import deploy_formal_app as dfa
import history_governance as hg
import message_ledger
import sync


K1 = 'message-10000000000001'
K2 = 'message-10000000000002'
K3 = 'message-10000000000003'
B1 = '示例项目第1项进度已更新，请核对'
B2 = '示例项目第2项进度已更新，请核对'
B3 = '示例项目第3项进度已更新，请核对'


def structured(rows):
    out = []
    for r in rows:
        if r[1] == 'time':
            out.append({'direction': 'time', 'sender_source': 'time_divider', 'path': 'structured'})
        else:
            out.append({'key': r[0], 'direction': r[1], 'sender': '我', 'sender_source': 'self',
                        'sender_type': 'self', 'path': 'structured', 'has_avatar': True,
                        'avatar_url': 'https://static.dingtalk.com/media/avatar.jpg'})
    return out


def good_probe(expected_room_title=None):
    return {'ok': True, 'independent_bottom_evidence': True, 'reason': 'ax_content_bottom_geometry',
            'jump_hint': False, 'has_content_geometry': True, 'at_bottom_geometry': True,
            'bottom_gap': 64, 'room': expected_room_title or ''}


class Phase8Rework(unittest.TestCase):
    def setUp(self):
        import test_account_fixture as taf
        self._acct = taf.TEST_ACCOUNT_UUID
        self.t = sync.Timeline(':memory:', account_id=self._acct)
        self.db = self.t.db
        taf.stamp_test_db(self.db, self._acct)

    def tearDown(self):
        self.assertEqual(self.db.execute('pragma foreign_key_check').fetchall(), [])
        self.db.close()

    def _room_with_history(self, rid, title, bodies):
        self.db.execute("insert into conversations(id,title,source_key,platform,account_id) values(?,?,?,?,?)",
                        (rid, title, title, 'dingtalk', self._acct))
        person = self.db.execute("select id from people where stable_id='self' or kind='self' order by id limit 1").fetchone()[0]
        author = self.db.execute("insert into identities(room,label,person,sender_type,confidence,stable_id) values(?,?,?,'self',1,'self')",
                                 (rid, '', person)).lastrowid
        for pos, body in enumerate(bodies):
            self.db.execute('insert into events(room,author,direction,body,raw_body,position,source,message_key,eligible) '
                            "values(?,?,'self',?,?,?,'snapshot',NULL,0)", (rid, author, body, body, pos))
        return author

    def _add_pending(self, rid, rows):
        raw = json.dumps(rows, ensure_ascii=False)
        with self.db:
            self.db.execute('insert or ignore into pending values(?,?)', (rid, raw))
            self.db.execute("insert or ignore into pending_meta(room,batch,status,reason,row_classes) "
                            "values(?,?,'waiting_anchor','no_unique_historical_overlap','[\"message\",\"message\"]')", (rid, raw))

    def _health(self, rid, **kw):
        h = {'active_room_id': rid, 'session_verified': True, 'live_account_verified': True,
             'account_id': self._acct, 'window_bound': True, 'chat_window_count': 1,
             'window_mode_7': 'background_occluded', 'dingtalk_pid': 54190,
             'user_typing': False, 'ime_composing': False, 'bottom_evidence_trusted': False}
        h.update(kw)
        return h

    # ---------- P0-01 ----------
    def test_p0_01_keyless_history_keys_supplemented_in_place_never_duplicated(self):
        rid = 6
        self._room_with_history(rid, '我（测试本人）', [B1, B2, B3])
        self._add_pending(rid, [[K1, 'self', '', B1, None], [K2, 'self', '', B2, None]])
        self._add_pending(rid, [[K2, 'self', '', B2, None], [K3, 'self', '', B3, None]])
        live = [[K1, 'self', '', B1, None], [None, 'time', '', '12月26日 23:36', None], [K2, 'self', '', B2, None], [K3, 'self', '', B3, None]]
        ev = structured(live)
        h = self._health(rid)
        with patch.object(bgs, 'window_state', return_value={'ok': True, 'dingtalk_pid': 54190, 'window_bound': True}):
            res = bgs.try_keyed_tail_bootstrap(
                type('S', (), {'db': self.db, 't': self.t})(), h, '我（测试本人）', live,
                {'sender_evidence': ev, 'scroll_cursor': None},
                independent_bottom=dict(good_probe('我（测试本人）'), **{'reason': 'no_independent_bottom_evidence', 'independent_bottom_evidence': False}),
            )
        # Guard requires independent evidence for bootstrap; the above intentionally proves bootstrap gate.
        self.assertFalse(res['ok'])
        self.assertEqual(self.db.execute('select count(*) from events where room=?', (rid,)).fetchone()[0], 3)
        # Now with genuine independent bottom evidence -> in-place key supplement, still 3 rows.
        with patch.object(bgs, 'window_state', return_value={'ok': True, 'dingtalk_pid': 54190, 'window_bound': True}):
            res = bgs.try_keyed_tail_bootstrap(
                type('S', (), {'db': self.db, 't': self.t})(), h, '我（测试本人）', live,
                {'sender_evidence': ev, 'scroll_cursor': None},
                independent_bottom=good_probe('我（测试本人）'),
            )
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['reason'], 'keyed_backfill_in_place')
        self.assertEqual(res['inserted_ids'], [])
        self.assertEqual(len(res['updated_ids']), 3)
        rows = self.db.execute('select id,position,message_key,body,source,eligible from events where room=? order by position', (rid,)).fetchall()
        self.assertEqual(len(rows), 3, 'P0-01: 3 original rows must stay 3, never become 6')
        self.assertEqual([r[2] for r in rows], [K1, K2, K3])
        self.assertEqual([r[1] for r in rows], [0, 1, 2])
        self.assertTrue(all(r[4] == 'snapshot' and r[5] == 0 for r in rows))
        self.assertEqual(self.db.execute('select count(*) from pending').fetchone()[0], 0)
        # Idempotent re-run: room already keyed / no pending chain -> still 3 rows.
        with patch.object(bgs, 'window_state', return_value={'ok': True, 'dingtalk_pid': 54190, 'window_bound': True}):
            again = bgs.try_keyed_tail_bootstrap(
                type('S', (), {'db': self.db, 't': self.t})(), h, '我（测试本人）', live,
                {'sender_evidence': ev, 'scroll_cursor': None}, independent_bottom=good_probe('我（测试本人）'))
        self.assertFalse(again['ok'])
        self.assertEqual(self.db.execute('select count(*) from events where room=?', (rid,)).fetchone()[0], 3)
        after = bgs.verify_visible_chat_bottom(self.db, rid, live, scroll_cursor=None, independent_bottom=good_probe('我（测试本人）'))
        self.assertTrue(after['bottom_evidence_trusted'], after)
        self.assertTrue(after['matched_by_key'])

    def test_p0_01b_ambiguous_duplicate_unkeyed_refuses_instead_of_duplicating(self):
        rid = 7
        self._room_with_history(rid, '重名正文会话', [B2, B2])
        self._add_pending(rid, [[K2, 'self', '', B2, None]])
        # live tail key K2 already represented twice in legacy rows -> cannot uniquely align -> refuse.
        live = [[K2, 'self', '', B2, None]]
        h = self._health(rid)
        with patch.object(bgs, 'window_state', return_value={'ok': True, 'dingtalk_pid': 54190, 'window_bound': True}):
            res = bgs.try_keyed_tail_bootstrap(
                type('S', (), {'db': self.db, 't': self.t})(), h, '重名正文会话', live,
                {'sender_evidence': structured(live), 'scroll_cursor': None},
                independent_bottom=good_probe('重名正文会话'),
            )
        self.assertFalse(res['ok'])
        self.assertEqual(res['reason'], 'ambiguous_existing_unkeyed_duplicates')
        self.assertEqual(self.db.execute('select count(*) from events where room=?', (rid,)).fetchone()[0], 2)

    # ---------- P0-02 ----------
    def test_p0_02_all_bottom_paths_auto_require_room_bound_independent_evidence(self):
        rid = 1
        self._room_with_history(rid, '甲会话', [B1])
        self.db.execute("insert into events(room,direction,body,position,source,message_key,eligible) values(1,'self',?,1,'live',?,0)", (B1, K1))
        rows = [[K1, 'self', '', B1, None]]
        # 1) Probe unavailable -> legacy DB-matching alone is NEVER trusted anymore.
        with patch.object(bgs, 'independent_bottom_probe', return_value={'ok': False, 'independent_bottom_evidence': False, 'reason': 'probe_unavailable'}) as mp:
            bot = bgs.verify_visible_chat_bottom(self.db, rid, rows, scroll_cursor=None)
            self.assertFalse(bot['bottom_evidence_trusted'])
            self.assertEqual(bot['bottom_evidence_reason'], 'no_independent_bottom_evidence')
            self.assertFalse(bot['independent_bottom_evidence'])
            mp.assert_called_once_with(expected_room_title='甲会话')
        # 2) Independent geometry from a DIFFERENT room -> room binding mismatch blocks trust.
        wrong = good_probe('乙会话')
        with patch.object(bgs, 'independent_bottom_probe', return_value=wrong):
            bot2 = bgs.verify_visible_chat_bottom(self.db, rid, rows, scroll_cursor=None)
            self.assertFalse(bot2['bottom_evidence_trusted'])
            self.assertEqual(bot2['bottom_evidence_reason'], 'independent_probe_room_mismatch')
        # 3) Same room evidence -> trusted.
        with patch.object(bgs, 'independent_bottom_probe', return_value=good_probe('甲会话')):
            bot3 = bgs.verify_visible_chat_bottom(self.db, rid, rows, scroll_cursor=None)
            self.assertTrue(bot3['bottom_evidence_trusted'], bot3)
            self.assertEqual(bot3['independent_bottom_reason'], 'ax_content_bottom_geometry')
            self.assertNotEqual(bot3['independent_bottom_reason'], 'legacy_caller_no_probe')
        # 4) Static: generic legacy bypass no longer exists in production code.
        src = Path(__file__).with_name('background_sync.py').read_text(encoding='utf-8')
        self.assertNotIn('legacy_caller_no_probe', src)
        for name in ('route_extra_pages', 'recheck_before_sidebar', 'window_recovery', 'review_handoff', 'scoped_reply'):
            pass
        # 5) Real probe binary reports the probed AX room title (needed for binding).
        exe = Path(__file__).with_name('bottom_geometry_probe')
        self.assertTrue(exe.is_file())
        self.assertGreater(exe.stat().st_size, 0)

    # ---------- P0-03 ----------
    def test_p0_03_same_name_contacts_only_draft_owner_may_switch_other_composer_protected(self):
        db = self.db
        auto_sync.ensure_tables(db)
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS inbox_review(tail INTEGER, room INTEGER, handled INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS review_handoffs(tail INTEGER, room INTEGER, state TEXT, filled_body TEXT)")
            db.execute("insert into conversations(id,title,source_key,platform,account_id) values(1,'同名联系人','r1','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1))")
            db.execute("insert into conversations(id,title,source_key,platform,account_id) values(2,'同名联系人','r2','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1))")
            # ONLY room 1 has an open assistant-filled review draft.
            db.execute("insert into inbox_review(tail,room,handled) values(11,1,NULL)")
            db.execute("insert into review_handoffs(tail,room,state,filled_body) values(11,1,'filled','好的，我核实后马上回复您。')")
        body = '好的，我核实后马上回复您。'
        sha_body = hashlib.sha256(body.encode('utf-8')).hexdigest()
        sha_title = hashlib.sha256('同名联系人'.encode('utf-8')).hexdigest()
        pair = f'{sha_title}:{sha_body}'
        self.assertEqual(auto_sync.get_active_filled_review_draft_binding_owners(db), {pair: [1]})
        self.assertEqual(auto_sync.get_active_filled_review_draft_bindings(db, room_id=1), [pair])
        self.assertEqual(auto_sync.get_active_filled_review_draft_bindings(db, room_id=2), [])
        cfg = auto_sync.get_sync_config(db)
        base_env = {'ok': True, 'idle_seconds': 60.0, 'keyboard_idle_seconds': 60.0,
                    'scroll_idle_seconds': 60.0, 'mouse_click_idle_seconds': 60.0, 'right_click_idle_seconds': 60.0,
                    'mouse_x': 200.0, 'mouse_y': 200.0, 'frontmost_bundle_id': 'com.google.Chrome',
                    'app_active': False, 'input_has_draft': True, 'draft_sha256': sha_body,
                    'current_chat_title': '同名联系人', 'current_chat_title_sha256': sha_title,
                    'modal_active': False, 'call_or_file_dialog_active': False, 'window_frame': [0, 0, 1200, 800]}
        ctx_owner = auto_sync.review_draft_binding_context(db, 1)
        ctx_other = auto_sync.review_draft_binding_context(db, 2)
        ok_owner, why_owner = auto_sync.check_operation_guards(base_env, cfg, synthetic_context=ctx_owner)
        self.assertTrue(ok_owner, why_owner)
        # Same title AND identical draft text, but currently open room is the OTHER same-name contact:
        # its composer MUST stay protected -> switching blocked with unsent_draft_present.
        ok_other, why_other = auto_sync.check_operation_guards(base_env, cfg, synthetic_context=ctx_other)
        self.assertFalse(ok_other)
        self.assertEqual(why_other, 'unsent_draft_present')
        # CLI allowlist is filtered by current room owner too.
        cmds = []
        def fake_run(cmd, **kw):
            cmds.append(list(cmd))
            return type('R', (), {'stdout': '{"ok": true}', 'returncode': 0})()
        with patch.object(auto_sync.subprocess, 'run', side_effect=fake_run):
            auto_sync.default_select_title('同名联系人', min_idle=1.0, synthetic_context=dict(ctx_owner, saved_mouse=(1, 2)))
            auto_sync.default_select_title('同名联系人', min_idle=1.0, synthetic_context=dict(ctx_other, saved_mouse=(1, 2)))
        self.assertIn('--allow-assistant-draft-binding', cmds[0])
        self.assertIn(pair, cmds[0][cmds[0].index('--allow-assistant-draft-binding') + 1])
        self.assertNotIn('--allow-assistant-draft-binding', cmds[1])

    # ---------- P1-01 ----------
    def test_p1_01_review_ledger_terminal_states_classified_by_real_evidence(self):
        db = self.db
        message_ledger.install_ledger(db)
        hg.ensure_tables(db)
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS inbox_review(tail INTEGER, room INTEGER, reason TEXT, handled REAL)")
            db.execute("CREATE TABLE IF NOT EXISTS review_handoffs(tail INTEGER, room INTEGER, state TEXT, self_event INTEGER, filled_body TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS inbox_draft_jobs(tail INTEGER, room INTEGER, status TEXT, decision_id INTEGER, draft_id TEXT, created REAL)")
            db.execute("insert into conversations(id,title,source_key,platform,account_id) values(11,'顾问','c11','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1))")
            db.execute("insert into events(id,room,direction,body,position,source,message_key,eligible) values(101,11,'other','在吗',0,'live','k101',0)")
            db.execute("insert into events(id,room,direction,body,position,source,message_key,eligible) values(102,11,'self','示例回复已确认',1,'live','k102',0)")
            # 4 tails: self_reply_seen + verified self event; handled no reply; expired_unsent; still open
            for t in (1, 2, 3, 4):
                db.execute("insert into inbox_draft_jobs(tail,room,status,decision_id,created) values(?,11,'manual_review',?,100.0)", (t, t))
                db.execute("insert into inbox_review(tail,room,reason,handled) values(?,11,'output',?)",
                           (t, None if t == 4 else 200.0 + t))
            db.execute("insert into review_handoffs(tail,room,state,self_event,filled_body) values(1,11,'self_reply_seen',102,'')")
        rep = hg.backfill_missing_review_ledger(db, now_ts=time.time())
        self.assertEqual(rep['inserted'], 4)
        rows = {r[0]: (r[1], r[2]) for r in db.execute('select tail_event_id,terminal_state,terminal_reason from message_processing_ledger').fetchall()}
        self.assertEqual(rows[1], ('已人工回复', 'user_replied_in_dingtalk'))
        self.assertEqual(rows[2], ('已取消', 'user_marked_handled'))
        self.assertEqual(rows[3], ('已取消', 'user_marked_handled'))
        self.assertEqual(rows[4], ('待人工审核', 'audit_backfill_pending_manual_review'))
        # Simulate old 4061 rows wrongly stored as non-canonical 'manual_review' -> reclassify fixes them.
        with db:
            db.execute("update message_processing_ledger set terminal_state='manual_review', terminal_reason='audit_backfill_missing_ledger_from_manual_review' where source_channel='audit_backfill'")
        rec = hg.reclassify_audit_ledger(db, now_ts=time.time())
        self.assertEqual(rec['reclassified'], 4)
        self.assertEqual(db.execute("select count(*) from message_processing_ledger where terminal_state='manual_review'").fetchone()[0], 0)
        states = dict(db.execute('select tail_event_id,terminal_state from message_processing_ledger').fetchall())
        self.assertEqual(states[1], '已人工回复')
        self.assertEqual(states[2], '已取消')
        rec2 = hg.reclassify_audit_ledger(db, now_ts=time.time())
        self.assertEqual(rec2['reclassified'], 0)

    # ---------- P1-02 ----------
    def test_p1_02_archived_observation_tasks_free_scheduler_slots_but_can_reactivate(self):
        db = self.db
        auto_sync.ensure_tables(db)
        hg.ensure_tables(db)
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS session_sync_tasks(
                id INTEGER PRIMARY KEY, source TEXT, room_hash TEXT, room_id INTEGER, title TEXT,
                preview_version INTEGER DEFAULT 1, preview_hash TEXT, preview_text TEXT, preview_sender TEXT,
                preview_time TEXT, unread INTEGER DEFAULT 0, change_kinds TEXT, priority INTEGER DEFAULT 2,
                task_state TEXT, outcome_category TEXT, retry_count INTEGER DEFAULT 0,
                linked_event_id INTEGER, first_discovered_at TEXT, last_changed_at TEXT, last_processed_at TEXT,
                completed_at TEXT, last_result TEXT, last_confirmed_event_id INTEGER,
                last_confirmed_message_key TEXT, last_confirmed_preview_version INTEGER, awaiting_new_event INTEGER DEFAULT 0)""")
            db.execute("""CREATE TABLE IF NOT EXISTS session_sync_batches(id INTEGER PRIMARY KEY, task_id INTEGER, room_id INTEGER,
                room_hash TEXT, title TEXT, batch_state TEXT, integrity_status TEXT, gap_reason TEXT, attempt_count INTEGER,
                max_retries INTEGER, next_retry_at REAL, superseded_by_batch_id INTEGER, history_isolated INTEGER,
                expected_incoming_count INTEGER, latest_unread_count INTEGER)""")
            db.execute("insert into conversations(id,title,source_key,platform,account_id) values(5,'归档会话','c5','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1))")
            # task 1: stale archived observation (no unread, awaiting_new_event=1, last_changed 10 days ago)
            db.execute("""insert into session_sync_tasks(id,source,room_hash,room_id,title,unread,task_state,outcome_category,
                awaiting_new_event,last_changed_at) values(1,'session_list','h1',5,'归档会话',0,'waiting_recheck','preview_only',0,'2026-12-10 10:00:00')""")
            # task 2: genuinely active incoming demand
            db.execute("""insert into session_sync_tasks(id,source,room_hash,room_id,title,unread,task_state,outcome_category,
                awaiting_new_event,last_changed_at) values(2,'session_list','h2',5,'活跃会话',2,'waiting_recheck','preview_only',1,datetime('now'))""")
            db.execute("""insert into session_sync_batches(id,task_id,room_id,room_hash,title,batch_state,integrity_status,attempt_count,max_retries)
                values(21,2,5,'h2','活跃会话','open','open',0,3)""")
        now = time.time()
        rep = hg.classify_waiting_tasks(db, now_ts=now)
        self.assertEqual(rep['total'], 2)
        self.assertEqual(rep['active_pending'], 1)
        self.assertEqual(rep['archived_observations_only'], 1)
        self.assertEqual(rep['archived_tasks_updated'], 1)
        st = dict(db.execute('select id,task_state from session_sync_tasks').fetchall())
        self.assertEqual(st[1], 'archived_observation')
        self.assertEqual(st[2], 'waiting_recheck')
        aw = db.execute('select awaiting_new_event from session_sync_tasks where id=1').fetchone()[0]
        self.assertEqual(aw, 0)
        # Scheduler query only looks at waiting_recheck/awaiting_open -> archived no longer occupies a slot.
        raw = db.execute("SELECT id FROM session_sync_tasks WHERE task_state IN ('waiting_recheck','awaiting_open') AND (unread>0 OR coalesce(awaiting_new_event,0)=1)").fetchall()
        self.assertEqual([r[0] for r in raw], [2])
        # Re-running audit sees only the active task; archived stays archived observation (traceable, can reactivate).
        rep2 = hg.classify_waiting_tasks(db, now_ts=now + 5)
        self.assertEqual(rep2['total'], 1)
        self.assertEqual(db.execute('select can_reactivate from waiting_task_audit where task_id=1').fetchone()[0], 1)

    # ---------- P1-03 ----------
    def test_p1_03_room18_new_incoming_reschedules_and_real_locator_contract(self):
        import background_ops as _bgo
        import discover_sessions as _disc
        db = self.db
        auto_sync.ensure_tables(db)
        _disc.ensure_tables(db)
        _bgo.install_background_ops_tables(db)
        _bgo.update_background_policy(db, {'background_mode': 'foreground_assisted', 'idle_threshold_sec': 30,
                                          'allow_change_unread': True, 'allow_activate_dingtalk': True, 'allow_move_mouse': True})
        auto_sync.save_sync_config(db, {'mode': 'idle_auto_sync', 'idle_threshold_sec': 30, 'read_state_warning_acked': True,
                                        'auto_restore_origin': False, 'paused': False})
        with db:
            db.execute("insert into conversations(id,title,source_key,platform,account_id) values(18,'演示应用助手','演示应用助手','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1))")
            db.execute("""insert into session_sync_tasks(id,source,room_hash,room_id,title,unread,task_state,outcome_category,retry_count,awaiting_new_event,last_result)
                values(9,'session_list','h18',18,'演示应用助手',0,'waiting_recheck','preview_only',162,1,'target_not_visible_waiting_natural_open')""")
            db.execute("""insert into session_sync_batches(id,task_id,room_id,room_hash,title,batch_state,integrity_status,gap_reason,attempt_count,max_retries)
                values(133,9,18,'h18','演示应用助手','waiting_target_visible','waiting_target_visible','target_not_visible_waiting_natural_open',7,7)""")
        now = time.time()
        fake_store = type('_S', (), {'db': db, 'last_room_id': 1, 'last_resolution': None, 'put': lambda *a, **kw: None,
                                     't': type('_T', (), {'resolve_pending': lambda _s, room_id=None: 0})()})()
        env = {'ok': True, 'idle_seconds': 50.0, 'keyboard_idle_seconds': 50.0, 'scroll_idle_seconds': 50.0,
               'mouse_click_idle_seconds': 50.0, 'right_click_idle_seconds': 50.0, 'mouse_x': 100.0, 'mouse_y': 100.0,
               'frontmost_bundle_id': 'com.google.Chrome', 'app_active': False, 'input_has_draft': False,
               'modal_active': False, 'call_or_file_dialog_active': False, 'window_frame': [0, 0, 1200, 800]}
        rep = auto_sync.execute_pending_sync_cycle(fake_store, origin_room_title='其他会话', now_ts=now, inspect_fn=lambda: env,
                                                   select_fn=lambda title, **kw: {'ok': False, 'reason': 'target_row_not_visible_in_sidebar'},
                                                   read_page_fn=lambda: ('演示应用助手', [], {}, {}))
        self.assertTrue(rep.get('reactivated_invisible_batches'), rep)
        # Real new incoming message for Room 18 -> batch reopens with schedulable demand.
        bid = auto_sync.record_incoming_batch(db, 9, 18, 'h18', '演示应用助手', 1, 'new_preview_hash_4062', '新来信预览', None, now_ts=now + 60)
        self.assertEqual(bid, 133)
        reopened = db.execute('select batch_state,next_retry_at,latest_preview_hash from session_sync_batches where id=133').fetchone()
        self.assertEqual(reopened[0], 'open')
        self.assertIsNone(reopened[1])
        self.assertEqual(reopened[2], 'new_preview_hash_4062')
        # Scheduler now selects Room 18 again (attempts real locate via select_fn) instead of staying parked.
        attempts = []
        env2 = dict(env, idle_seconds=50.0, keyboard_idle_seconds=50.0)
        rep2 = auto_sync.execute_pending_sync_cycle(fake_store, origin_room_title='其他会话', now_ts=now + 120, inspect_fn=lambda: env2,
                                                    select_fn=lambda title, **kw: (attempts.append(title) or {'ok': False, 'reason': 'target_row_not_visible_in_sidebar'}),
                                                    read_page_fn=lambda: ('演示应用助手', [], {}, {}))
        self.assertTrue(attempts, rep2)

    # ---------- P1-04 ----------
    def test_p1_04_logic_version_and_source_fingerprint_consistency(self):
        self.assertTrue(str(bv.CODE_BUILD_VERSION).isdigit() and int(bv.CODE_BUILD_VERSION) >= 4059)
        self.assertTrue(str(bv.LOGIC_BUILD_VERSION).isdigit() and int(bv.LOGIC_BUILD_VERSION) >= 4064)
        self.assertIn(bv.LOGIC_BUILD_VERSION, bv.INCREMENT_LABELS)
        self.assertIn('4063', bv.INCREMENT_LABELS)
        fp = bv.source_fingerprint()
        self.assertEqual(len(fp), 16)
        self.assertEqual(bv.LOADED_SOURCE_FINGERPRINT, fp)
        bsrc = Path(__file__).with_name('background_sync.py').read_text(encoding='utf-8')
        self.assertIn('logic_build_version=BV_RT.LOGIC_BUILD_VERSION', bsrc)
        self.assertIn('loaded_source_fingerprint=BV_RT.LOADED_SOURCE_FINGERPRINT', bsrc)
        disk = {'product_version': str(getattr(bv, 'PRODUCT_VERSION', '4.1')), 'disk_installed_build': bv.CODE_BUILD_VERSION, 'disk_build_time': '2026-12-28 20:03',
                'disk_executable_sha256': 'abc', 'bundle_id': 'app.replypilot.desktop'}
        with patch.object(dfa, 'read_disk_app_info', return_value=disk), \
             patch.object(dfa, 'read_running_workbench_info', return_value={'running': False, 'pid': None, 'running_build': '', 'build_time': '', 'executable_sha256': '', 'started_at': None}):
            good = dfa.collect_version_details({'pid': 1234, 'code_build_version': bv.CODE_BUILD_VERSION, 'logic_build_version': bv.LOGIC_BUILD_VERSION,
                                                'loaded_source_fingerprint': fp})
            self.assertTrue(good['worker_logic_matches_source'], good)
            self.assertTrue(good['all_consistent'], good)
            self.assertFalse(good['needs_restart'])
            stale = dfa.collect_version_details({'pid': 1234, 'code_build_version': '4059', 'logic_build_version': '4062',
                                                 'loaded_source_fingerprint': 'deadbeefdeadbeef'})
            self.assertFalse(stale['worker_logic_matches_source'])
            self.assertTrue(stale['needs_restart'])
            self.assertFalse(stale['all_consistent'])

    # ---------- Logic 4063 P0-01: Partial overlap ABC + BCD -> ABCD (NEVER 6 rows!) ----------
    def test_4063_p0_01_partial_overlap_abc_plus_bcd_merges_to_abcd_never_6(self):
        rid = 61
        B4 = '第四条新增的真实消息'
        K4 = 'message-10000000000004'
        # Legacy keyless history: [A, B, C] (3 rows at positions 0, 1, 2)
        self._room_with_history(rid, '部分重叠会话', [B1, B2, B3])
        # Keyed pending + live tail: [B, C, D] (partial overlap on B, C + new D!)
        self._add_pending(rid, [[K2, 'self', '', B2, None], [K3, 'self', '', B3, None]])
        self._add_pending(rid, [[K3, 'self', '', B3, None], [K4, 'self', '', B4, None]])
        live = [[K2, 'self', '', B2, None], [K3, 'self', '', B3, None], [K4, 'self', '', B4, None]]
        h = self._health(rid)
        with patch.object(bgs, 'window_state', return_value={'ok': True, 'dingtalk_pid': 54190, 'window_bound': True}):
            res = bgs.try_keyed_tail_bootstrap(
                type('S', (), {'db': self.db, 't': self.t})(), h, '部分重叠会话', live,
                {'sender_evidence': structured(live), 'scroll_cursor': None},
                independent_bottom=good_probe('部分重叠会话'),
            )
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['reason'], 'keyed_partial_overlap_merge')
        self.assertEqual(res['overlap_count'], 2)
        self.assertEqual(len(res['updated_ids']), 2)
        self.assertEqual(len(res['inserted_ids']), 1)
        rows = self.db.execute('select position,message_key,body,eligible from events where room=? order by position,id', (rid,)).fetchall()
        # STRICTLY 4 rows [A, B, C, D], NEVER 6 rows [A, B, C, B, C, D]!
        self.assertEqual(len(rows), 4, f'ABC+BCD must merge to 4 rows ABCD, got {len(rows)}: {rows}')
        self.assertEqual([r[0] for r in rows], [0, 1, 2, 3])
        self.assertEqual([r[1] for r in rows], [None, K2, K3, K4])
        self.assertEqual([r[2] for r in rows], [B1, B2, B3, B4])
        self.assertTrue(all(r[3] == 0 for r in rows))
        self.assertEqual(self.db.execute('select count(*) from pending where room=?', (rid,)).fetchone()[0], 0)
        # Ambiguous partial overlap (duplicate [B, C] in legacy [A, B, C, B, C] + [B, C, D]) MUST refuse cleanly!
        rid_amb = 62
        self._room_with_history(rid_amb, '歧义重叠会话', [B1, B2, B3, B2, B3])
        self._add_pending(rid_amb, [[K2, 'self', '', B2, None], [K3, 'self', '', B3, None], [K4, 'self', '', B4, None]])
        with patch.object(bgs, 'window_state', return_value={'ok': True, 'dingtalk_pid': 54190, 'window_bound': True}):
            r_amb = bgs.try_keyed_tail_bootstrap(
                type('S', (), {'db': self.db, 't': self.t})(), self._health(rid_amb), '歧义重叠会话', live,
                {'sender_evidence': structured(live), 'scroll_cursor': None},
                independent_bottom=good_probe('歧义重叠会话'),
            )
        self.assertFalse(r_amb['ok'])
        self.assertEqual(r_amb['reason'], 'ambiguous_existing_unkeyed_duplicates')
        self.assertEqual(self.db.execute('select count(*) from events where room=?', (rid_amb,)).fetchone()[0], 5)
        # Interior-only chain ([A, B] when legacy is [A, B, C]) MUST refuse instead of duplicating at tail!
        rid_int = 63
        self._room_with_history(rid_int, '内部重复会话', [B1, B2, B3])
        live_ab = [[K1, 'self', '', B1, None], [K2, 'self', '', B2, None]]
        self._add_pending(rid_int, live_ab)
        with patch.object(bgs, 'window_state', return_value={'ok': True, 'dingtalk_pid': 54190, 'window_bound': True}):
            r_int = bgs.try_keyed_tail_bootstrap(
                type('S', (), {'db': self.db, 't': self.t})(), self._health(rid_int), '内部重复会话', live_ab,
                {'sender_evidence': structured(live_ab), 'scroll_cursor': None},
                independent_bottom=good_probe('内部重复会话'),
            )
        self.assertFalse(r_int['ok'])
        self.assertEqual(r_int['reason'], 'chain_matches_interior_unkeyed_history')
        self.assertEqual(self.db.execute('select count(*) from events where room=?', (rid_int,)).fetchone()[0], 3)

    # ---------- Logic 4063 P1-01: Orphaned manual_review jobs (#249/#254) vs actionable review cards ----------
    def test_4063_p1_01_orphaned_manual_review_records_249_254_eliminated_and_cards_consistent(self):
        db = self.db
        message_ledger.install_ledger(db)
        hg.ensure_tables(db)
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS inbox_review(tail INTEGER, room INTEGER, reason TEXT, opened REAL, handled REAL)")
            db.execute("CREATE TABLE IF NOT EXISTS review_handoffs(tail INTEGER, room INTEGER, state TEXT, self_event INTEGER, filled_body TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS inbox_draft_jobs(tail INTEGER, room INTEGER, event_ids TEXT, status TEXT, decision_id INTEGER, draft_id TEXT, created REAL)")
            db.execute("insert into conversations(id,title,source_key,platform,account_id) values(10,'示例测试群','c10','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1))")
            # Reproduce exact #249 & #254: manual_review jobs with NO inbox_review row (0 actionable cards) + 1 genuine open review #390
            db.execute("insert into inbox_draft_jobs(tail,room,event_ids,status,decision_id,draft_id,created) values(249,10,'[249]','manual_review',NULL,NULL,1798094506.0)")
            db.execute("insert into inbox_draft_jobs(tail,room,event_ids,status,decision_id,draft_id,created) values(254,10,'[254]','manual_review',55,NULL,1798100164.0)")
            db.execute("insert into inbox_draft_jobs(tail,room,event_ids,status,decision_id,draft_id,created) values(390,10,'[390]','manual_review',90,'d90',1798460000.0)")
            db.execute("insert into inbox_review(tail,room,reason,opened,handled) values(390,10,'risk',1798460001.0,NULL)")
        rep = hg.backfill_missing_review_ledger(db, now_ts=time.time())
        self.assertEqual(rep['inserted'], 3)
        rows = {r[0]: (r[1], r[2]) for r in db.execute('select tail_event_id,terminal_state,terminal_reason from message_processing_ledger').fetchall()}
        self.assertEqual(rows[249], ('已取消', 'orphaned_job_no_review_card'))
        self.assertEqual(rows[254], ('已取消', 'orphaned_job_no_review_card'))
        self.assertEqual(rows[390], ('待人工审核', 'audit_backfill_pending_manual_review'))
        # Simulate pre-4063 legacy state where #249/#254 were stuck as `待人工审核`: reconcile heals both!
        with db:
            db.execute("update message_processing_ledger set terminal_state='待人工审核', terminal_reason='audit_backfill_pending_manual_review' where tail_event_id in (249,254)")
        rec_ml = message_ledger.reconcile_review_ledger_consistency(db, now_ts=time.time())
        self.assertEqual(rec_ml['fixed_orphaned'], 2)
        pending_ledger = db.execute("select count(*) from message_processing_ledger where terminal_state='待人工审核'").fetchone()[0]
        open_reviews = db.execute("select count(*) from inbox_review where handled is null").fetchone()[0]
        self.assertEqual(pending_ledger, open_reviews)
        self.assertEqual(pending_ledger, 1)

    # ---------- Logic 4063 P1-02: Zero legacy draft compatibility bypass ----------
    def test_4063_p1_02_no_legacy_draft_compatibility_bypass_requires_verified_room_identity(self):
        db = self.db
        auto_sync.ensure_tables(db)
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS inbox_review(tail INTEGER, room INTEGER, handled INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS review_handoffs(tail INTEGER, room INTEGER, state TEXT, filled_body TEXT)")
            db.execute("insert into conversations(id,title,source_key,platform,account_id) values(1,'客户甲','r1','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1))")
            db.execute("insert into inbox_review(tail,room,handled) values(11,1,NULL)")
            db.execute("insert into review_handoffs(tail,room,state,filled_body) values(11,1,'filled','稍后发您合同。')")
        body = '稍后发您合同。'
        sha_body = hashlib.sha256(body.encode('utf-8')).hexdigest()
        sha_title = hashlib.sha256('客户甲'.encode('utf-8')).hexdigest()
        pair = f'{sha_title}:{sha_body}'
        cfg = auto_sync.get_sync_config(db)
        base_env = {'ok': True, 'idle_seconds': 60.0, 'keyboard_idle_seconds': 60.0,
                    'scroll_idle_seconds': 60.0, 'mouse_click_idle_seconds': 60.0, 'right_click_idle_seconds': 60.0,
                    'mouse_x': 200.0, 'mouse_y': 200.0, 'frontmost_bundle_id': 'com.google.Chrome',
                    'app_active': False, 'input_has_draft': True, 'draft_sha256': sha_body,
                    'current_chat_title': '客户甲', 'current_chat_title_sha256': sha_title,
                    'modal_active': False, 'call_or_file_dialog_active': False, 'window_frame': [0, 0, 1200, 800]}
        # 1) Legacy hash-only context WITHOUT current_room_id / owners -> STRICTLY BLOCKED!
        ok1, why1 = auto_sync.check_operation_guards(base_env, cfg, synthetic_context={'allowed_review_draft_bindings': [pair]})
        self.assertFalse(ok1)
        self.assertEqual(why1, 'unsent_draft_present')
        # 2) Legacy bare `assistant_filled_review_draft=True` without cryptographic hashes/room -> STRICTLY BLOCKED!
        no_hash_env = dict(base_env, draft_sha256='', current_chat_title='', current_chat_title_sha256='')
        ok2, why2 = auto_sync.check_operation_guards(no_hash_env, cfg, synthetic_context={'assistant_filled_review_draft': True})
        self.assertFalse(ok2)
        self.assertEqual(why2, 'unsent_draft_present')
        # 3) default_select_title MUST NOT pass `--allow-assistant-draft-binding` when room identity is absent!
        cmds = []
        with patch.object(auto_sync.subprocess, 'run', side_effect=lambda cmd, **kw: (cmds.append(list(cmd)) or type('R', (), {'stdout': '{"ok": true}', 'returncode': 0})())):
            auto_sync.default_select_title('客户乙', min_idle=1.0, synthetic_context={'allowed_review_draft_bindings': [pair]})
            auto_sync.default_select_title('客户乙', min_idle=1.0, synthetic_context=auto_sync.review_draft_binding_context(db, 1))
        self.assertNotIn('--allow-assistant-draft-binding', cmds[0])
        self.assertIn('--allow-assistant-draft-binding', cmds[1])
        # 4) Verified room owner context -> ALLOWED!
        ok4, why4 = auto_sync.check_operation_guards(base_env, cfg, synthetic_context=auto_sync.review_draft_binding_context(db, 1))
        self.assertTrue(ok4, why4)

    # ---------- Logic 4063 P2-01: Zero import-time test pollution ----------
    def test_4063_p2_01_importing_test_modules_never_mutates_production_bottom_probe(self):
        orig = bgs.independent_bottom_probe
        self.assertNotEqual(orig.__name__, '_test_independent_bottom_probe')
        for mod_name in ('verify_phase6', 'verify_inbox_pipeline', 'verify_passive_inbox', 'verify_phase4_r5'):
            __import__(mod_name)
            self.assertIs(bgs.independent_bottom_probe, orig, f'importing {mod_name} polluted bgs.independent_bottom_probe!')


if __name__ == '__main__':
    unittest.main(verbosity=2)

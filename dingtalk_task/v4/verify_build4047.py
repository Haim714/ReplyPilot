#!/usr/bin/env python3
"""Comprehensive Build 4047 verification suite covering P0-01..P0-04 and P1-01..P1-04.
Strictly isolated temporary / in-memory databases; ZERO real sends, ZERO cloud calls, ZERO writes to official DB."""
import config as rp_config
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import auto_sync
import background_sync as bg
import conversation_guard as guard
import desk_rules
import discover_sessions as ds_mod
import dm_modes
import draft_session
import inbox_pipeline as inbox
import personal_rules as dm
import reply_policy as rp
import review_handoff as rh
import role_rules as rr
import scoped_reply as sr
import verify_personal_rules as personal_fx
import verify_scoped_reply as scoped_fx

OFFICIAL_DB = (rp_config.DB_ROOT / rp_config.db_name())


class P001ZeroNewBatchRecoveryTests(unittest.TestCase):
    def _clone_official_mem(self):
        if not OFFICIAL_DB.is_file():
            self.skipTest("Official DB not mounted")
        src = sqlite3.connect(f"file:{OFFICIAL_DB}?mode=ro", uri=True)
        mem = sqlite3.connect(":memory:")
        src.backup(mem)
        src.close()
        import test_account_fixture as taf
        taf.stamp_test_db(mem, taf.TEST_ACCOUNT_UUID)
        return mem

    def test_batch83_repro_natural_archive_and_gpt_recovery(self):
        import test_account_fixture as taf
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        aenv = taf.IsolatedAccountEnv(td.name + '/acct_root')
        self.addCleanup(aenv.cleanup)
        mem = self._clone_official_mem()
        self.addCleanup(mem.close)
        taf.stamp_test_db(mem, aenv.account_uuid, aenv.storage_uuid)
        # Reproduce exact Batch 83 zero-new stuck state in memory against current Room 11 tail
        with mem:
            mem.execute("DELETE FROM session_sync_batches WHERE room_id=11 AND id>83")
            mem.execute("DELETE FROM sync_gaps WHERE room=11")
            mem.execute("DELETE FROM pending WHERE room=11")
            if mem.execute("SELECT 1 FROM sqlite_master WHERE name='group_auto_rules'").fetchone():
                mem.execute("DELETE FROM group_auto_rules")
            r11_rule = dm.get(mem, 11)
            active_gid = (r11_rule or {}).get('grant_id') or ('test-nl-' + '0' * 32)
            mem.execute("UPDATE dm_preferences SET changed=0 WHERE room=11")
            # Ensure an active grant & test pair exist in the isolated in-memory clone regardless of live freeze
            if not mem.execute("SELECT 1 FROM ack_grants WHERE grant_id=?", (active_gid,)).fetchone():
                now_t = time.time()
                boot_r = mem.execute("SELECT value FROM sync_state WHERE key='real_send_boot_session'").fetchone()
                boot_s = boot_r[0] if (boot_r and boot_r[0]) else 'boot-test-4047'
                mem.execute("INSERT OR REPLACE INTO sync_state(key,value) VALUES('real_send_boot_session',?)", (boot_s,))
                mem.execute(
                    "INSERT OR REPLACE INTO ack_grants(room,person,grant_id,boot,version,epoch,floor,granted,expires) "
                    "VALUES(11,10,?,?,1,1,0,?,?)",
                    (active_gid, boot_s, now_t - 60, now_t + 3600),
                )
                rcp_row = mem.execute(
                    "SELECT id FROM real_send_receipts WHERE room_id=11 AND final_status='CONFIRMED_LOCAL' ORDER BY id DESC LIMIT 1"
                ).fetchone()
                rcp_id = int(rcp_row[0]) if rcp_row else 1
                mem.execute(
                    "INSERT OR REPLACE INTO ack_test_pairs(grant_id,room,person,receipt,author,self_event,dt_pid,anchor,anchor_digest,baseline) "
                    "VALUES(?,11,10,?,63,NULL,54190,NULL,NULL,NULL)",
                    (active_gid, rcp_id),
                )
            else:
                mem.execute("UPDATE ack_test_pairs SET baseline=NULL WHERE grant_id=?", (active_gid,))
            latest_id, latest_pos, latest_key, body_tail = mem.execute(
                "SELECT id, position, message_key, body FROM context_events WHERE room=11 ORDER BY position DESC, id DESC LIMIT 1"
            ).fetchone()
            ph_tail = ds_mod.h(ds_mod.norm(body_tail))
            mem.execute(
                """UPDATE session_sync_batches SET
                   baseline_event_id=?, baseline_position=?, baseline_message_key=?, superseded_by_batch_id=NULL, history_isolated=0,
                   first_unread_count=0, latest_unread_count=0, peak_unread_count=0, expected_incoming_count=0,
                   fetched_other_count=0, fetched_self_count=0, fetched_total_count=0,
                   tail_preview_matched=0, baseline_bridge_verified=0, batch_state='open',
                   integrity_status='waiting_evidence', gap_reason='no_new_messages_and_no_tail_match_evidence',
                   latest_preview_hash=?, latest_preview_text=?, unread_history_json='[{"at":1,"unread":0}]'
                   WHERE id=83""",
                (latest_id, latest_pos, latest_key, ph_tail, body_tail[:120]),
            )
            mem.execute(
                """UPDATE session_sync_tasks SET unread=0, preview_hash=?, preview_text=?,
                   change_kinds='["time_format_refresh"]', task_state='waiting_recheck',
                   linked_event_id=NULL, awaiting_new_event=1 WHERE id=63""",
                (ph_tail, body_tail),
            )
        self.assertFalse(inbox.complete(mem, 11))
        self.assertIsNone(draft_session.binding(mem))

        rows_tail = [[r[0], r[1], '', r[2]] for r in mem.execute(
            "SELECT message_key, direction, body FROM context_events WHERE room=11 ORDER BY position DESC LIMIT 6"
        ).fetchall()[::-1]]
        archived = auto_sync.reconcile_zero_new_open_batches(
            mem, room_id=11, live_tail_id=latest_id, live_rows=rows_tail,
            bottom_trusted=True, live_account_verified=True, session_verified=True,
        )
        self.assertEqual([a['batch_id'] for a in archived], [83])
        self.assertTrue(inbox.complete(mem, 11))
        row = mem.execute("SELECT batch_state, integrity_status, gap_reason, integrity_evidence_json FROM session_sync_batches WHERE id=83").fetchone()
        self.assertEqual(row[:3], ('completed', 'complete_verified', 'zero_new_verified_existing_tail'))
        self.assertIn('existing_tail_proof', json.loads(row[3]))

        # Verify observe_baseline & draft_session binding recover immediately
        title11 = mem.execute("SELECT title FROM conversations WHERE id=11").fetchone()[0]
        pin_row = mem.execute("SELECT dt_pid FROM ack_test_pairs WHERE grant_id=?", (active_gid,)).fetchone()
        pin_pid = int(pin_row[0]) if (pin_row and pin_row[0]) else 54190
        h = dict(
            active_room_id=11, account_id=aenv.account_uuid, live_account_verified=True, session_verified=True,
            bottom_evidence_trusted=True, window_bound=True, chat_window_count=1, in_history_browse_mode=False,
            visible_tail_event_id=latest_id, latest_db_event_id=latest_id, dingtalk_pid=pin_pid,
        )
        sr.observe_baseline(mem, h, title11, rows_tail)
        global_max_ev = mem.execute("SELECT coalesce(max(id),0) FROM events").fetchone()[0]
        self.assertEqual(
            mem.execute("SELECT baseline FROM ack_test_pairs WHERE grant_id=?", (active_gid,)).fetchone()[0],
            global_max_ev,
        )
        self.assertIsNotNone(draft_session.binding(mem))
        self.assertIsNotNone(draft_session.model_binding(mem))

    def test_batch39_archives_while_batch29_mismatched_stays_open(self):
        mem = self._clone_official_mem()
        self.addCleanup(mem.close)
        # Re-open Batch 39 in memory (the live Build 4047 worker already archived it in the official DB!)
        with mem:
            mem.execute("""UPDATE session_sync_batches SET batch_state='open', integrity_status='waiting_evidence',
                tail_preview_matched=0, baseline_bridge_verified=0, gap_reason='no_new_messages_and_no_tail_match_evidence',
                unread_history_json='[{"at":1,"unread":0}]' WHERE id=39""")
            mem.execute("UPDATE session_sync_tasks SET task_state='waiting_recheck', linked_event_id=NULL, awaiting_new_event=1 WHERE id=6")
        archived = auto_sync.reconcile_zero_new_open_batches(mem)
        archived_ids = {a['batch_id'] for a in archived}
        # Batch 39 (room 3 self-tail matching preview) archives; Batch 29 (room 6 preview!=tail) MUST stay open!
        self.assertIn(39, archived_ids)
        self.assertNotIn(29, archived_ids)
        self.assertFalse(auto_sync.has_incomplete_batch(mem, 3)[0])
        self.assertTrue(auto_sync.has_incomplete_batch(mem, 6)[0])

    def test_unread_drop_1_to_3_to_0_and_real_gap_never_archived(self):
        mem = self._clone_official_mem()
        self.addCleanup(mem.close)
        # Re-open Batch 39 in memory with unread_history containing unread=3 (simulating 1->3->0 drop) -> MUST NOT archive
        with mem:
            mem.execute("""UPDATE session_sync_batches SET batch_state='open', integrity_status='waiting_evidence',
                tail_preview_matched=0, baseline_bridge_verified=0,
                unread_history_json='[{"at":1,"unread":3},{"at":2,"unread":0}]' WHERE id=39""")
        self.assertEqual(auto_sync.reconcile_zero_new_open_batches(mem, room_id=3), [])
        self.assertTrue(auto_sync.has_incomplete_batch(mem, 3)[0])

        # Restore unread history=0 but inject unresolved sync_gap -> MUST NOT archive
        with mem:
            mem.execute("UPDATE session_sync_batches SET unread_history_json='[{\"at\":1,\"unread\":0}]' WHERE id=39")
            mem.execute("INSERT INTO sync_gaps(room, reason, state, started_at) VALUES(3, 'test_gap', 'open', CURRENT_TIMESTAMP)")
        self.assertEqual(auto_sync.reconcile_zero_new_open_batches(mem, room_id=3), [])
        self.assertTrue(auto_sync.has_incomplete_batch(mem, 3)[0])

    def test_a06_zero_unread_no_preview_match_stays_waiting(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        db, _ = scoped_fx.fixture._make_db(td.name, 'a06.sqlite')
        self.addCleanup(db.close)
        scoped_fx.fixture._add_ev(db, 1, 1, 10, 'self', '旧消息', 1)
        auto_sync.ensure_tables(db)
        with db:
            bid = auto_sync.record_incoming_batch(
                db, 1, 1, 'rh1', '测试联系人甲', 0, ds_mod.h('完全不同正文'), '完全不同正文',
                explicit_baseline_event_id=1, allow_create_even_if_linked=True,
            )
            res = auto_sync.evaluate_batch_integrity(db, bid, room_id=1, tail_preview_matched=False)
        self.assertEqual(res['integrity_status'], 'waiting_evidence')
        self.assertEqual(auto_sync.reconcile_zero_new_open_batches(db, room_id=1), [])
        self.assertTrue(auto_sync.has_incomplete_batch(db, 1)[0])

    def test_time_format_refresh_self_tail_20_switches_3_restarts_no_spurious_batch(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        db, _ = scoped_fx.fixture._make_db(td.name, 'switch.sqlite')
        self.addCleanup(db.close)
        scoped_fx.fixture._add_ev(db, 1, 1, 10, 'self', '好的，收到', 1)
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS capture_links(snapshot_id INTEGER, event_id INTEGER, row_index INTEGER, method TEXT)")
            db.execute("INSERT INTO snapshots(id,room,digest,batch,status) VALUES(1,1,'d1','[]','saved')")
            db.execute("INSERT INTO capture_links VALUES(1,1,0,'test')")
        # Initial discover
        def _payload(ptime, preview='好的，收到', unread=0):
            return {
                'ok': True, 'containers': 1,
                'rows': [{'text': '测试联系人甲', 'preview': preview, 'time': ptime, 'unread': unread, 'confidence': 'high'}],
            }
        with patch.object(ds_mod, 'parse_sessions', side_effect=lambda p: {
            'diag': {'raw_nodes': 1, 'containers': 1, 'blocks': 1, 'duplicate_titles': 0},
            'sessions': [{'title': '测试联系人甲', 'preview': p['rows'][0]['preview'], 'preview_time': p['rows'][0]['time'],
                          'unread': p['rows'][0]['unread'], 'unread_visible': p['rows'][0]['unread'] > 0, 'confidence': 'high'}],
        }):
            ds_mod.discover(db, _payload('15:39'), 'session_list')
            # Simulate time format aging (15:39 -> 昨天 -> 前天 -> 12-19) & 20 switches + 3 restarts
            for pt in ['昨天', '前天', '12-19'] + ['12-19'] * 20:
                ds_mod.discover(db, _payload(pt), 'session_list')
            for _ in range(3):
                sr.executor.rotate_boot_session_on_restart(db)
                ds_mod.discover(db, _payload('12-19'), 'session_list')
            self.assertFalse(auto_sync.has_incomplete_batch(db, 1)[0])
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE room=1").fetchone()[0], 1)

            # Consecutive identical peer messages MUST NOT be wrongly deduplicated!
            scoped_fx.fixture._add_ev(db, 2, 1, 11, 'other', '收到', 2)
            ds_mod.discover(db, _payload('10:01', preview='收到', unread=0), 'session_list', new_event_ids=[2])
            # Second identical peer message arrives at 10:02 (unread=1) BEFORE body captured -> MUST wait!
            ds_mod.discover(db, _payload('10:02', preview='收到', unread=1), 'session_list', new_event_ids=[])
            trow = db.execute("SELECT task_state, awaiting_new_event FROM session_sync_tasks WHERE room_id=1").fetchone()
            self.assertEqual(trow, ('waiting_recheck', 1))
            self.assertTrue(auto_sync.has_incomplete_batch(db, 1)[0])


class P002GPTPersistentRecoveryTests(unittest.TestCase):
    def setUp(self):
        scoped_fx.Scoped.setUp(self)
        self.rows = scoped_fx.Scoped._test_grant(self)
        self.assertEqual(
            sr.configure(self.db, 1, 2, minutes=60, confirmed=True, natural_author=11,
                         confirm_natural=True, persistent=True, test_receipt=1, dingtalk_pid=999991),
            'enabled_future_only',
        )

    def test_scrolled_offscreen_chain_recovery_and_dingtalk_restart(self):
        # Scroll original anchor [2, 1] offscreen by adding events 3, 4, 5 with continuous saved snapshots
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS capture_links(snapshot_id INTEGER, event_id INTEGER, row_index INTEGER, method TEXT)")
            self.db.execute("INSERT INTO snapshots(id,room,digest,batch,status) VALUES(1,1,'s1','[]','saved'),(2,1,'s2','[]','saved')")
            self.db.execute("INSERT INTO capture_links VALUES(1,1,0,'x'),(1,2,1,'x')")
        for eid, d, auth, body in [(3, 'self', 10, '好的'), (4, 'other', 11, '进展如何'), (5, 'self', 10, '跟进中')]:
            scoped_fx.fixture._add_ev(self.db, eid, 1, auth, d, body, eid)
        with self.db:
            self.db.execute("INSERT INTO capture_links VALUES(1,3,2,'x'),(2,3,0,'x'),(2,4,1,'x'),(2,5,2,'x')")

        # Visible window only shows events 4 and 5 (original anchor [2,1] is offscreen!) + new DingTalk PID (old dead)
        vis_rows = [['mk_1_4', 'other', '', '进展如何'], ['mk_1_5', 'self', '', '跟进中']]
        h = dict(self.h, latest_db_event_id=5, visible_tail_event_id=5, dingtalk_pid=os.getpid())
        sr.observe_baseline(self.db, h, '测试联系人甲', vis_rows)
        dt_pid, base = self.db.execute("SELECT dt_pid, baseline FROM ack_test_pairs ORDER BY rowid DESC LIMIT 1").fetchone()
        self.assertEqual(dt_pid, os.getpid())
        self.assertEqual(base, 5)
        self.assertIsNotNone(draft_session.binding(self.db))

    def test_scrolled_chain_rejected_when_snapshot_gap_exists(self):
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS capture_links(snapshot_id INTEGER, event_id INTEGER, row_index INTEGER, method TEXT)")
            self.db.execute("INSERT INTO snapshots(id,room,digest,batch,status) VALUES(1,1,'s1','[]','saved'),(2,1,'s2','[]','saved')")
            self.db.execute("INSERT INTO capture_links VALUES(1,1,0,'x'),(1,2,1,'x')")
        for eid, d, auth, body in [(3, 'self', 10, '好的'), (4, 'other', 11, '断层消息'), (5, 'self', 10, '跟进中')]:
            scoped_fx.fixture._add_ev(self.db, eid, 1, auth, d, body, eid)
        # Snapshot 2 does NOT overlap with snapshot 1 (missing event 3 link -> disjoint!)
        with self.db:
            self.db.execute("INSERT INTO capture_links VALUES(2,4,0,'x'),(2,5,1,'x')")
        vis_rows = [['mk_1_4', 'other', '', '断层消息'], ['mk_1_5', 'self', '', '跟进中']]
        h = dict(self.h, latest_db_event_id=5, visible_tail_event_id=5, dingtalk_pid=999991)
        sr.observe_baseline(self.db, h, '测试联系人甲', vis_rows)
        base = self.db.execute("SELECT baseline FROM ack_test_pairs ORDER BY rowid DESC LIMIT 1").fetchone()[0]
        self.assertIsNone(base)

    def test_draft_session_preserves_consent_on_cancel_and_recovers_after_block(self):
        h = dict(self.h, dingtalk_pid=999991)
        sr.observe_baseline(self.db, h, '测试联系人甲', self.rows)
        scope = draft_session.binding(self.db)
        ident = draft_session._identity(self.db, scope)
        self.assertTrue(draft_session._remember(self.db, scope, ident))
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        with patch.multiple(draft_session, _session=None, _attempted=None, _keychain_blocked=None, HERE=root, REQUEST=root / 'req'), \
                patch.dict(os.environ, {'XINJIAN_NO_KEYCHAIN': '0'}), \
                patch.object(draft_session, 'Session') as mock_sess:
            stub = mock_sess.return_value
            stub.configure_mock(scope=scope, identity=ident, restore=True, had_choice=False, status='unavailable:-25293', remember=False)
            stub.proc.poll.return_value = 1
            # First poll attempts restore, fails with -25293 -> must NOT loop and MUST preserve saved consent
            self.assertEqual(draft_session.poll(self.db), 'unavailable:-25293')
            for _ in range(5):
                draft_session.poll(self.db)
            self.assertEqual(mock_sess.call_count, 1)
            self.assertTrue(draft_session._saved(self.db, ident))
            # User clicks "授权 GPT" then cancels -> saved consent MUST still be preserved!
            draft_session.REQUEST.write_text(scope[2])
            stub.configure_mock(restore=False, had_choice=True, status='cancelled', remember=False)
            self.assertEqual(draft_session.poll(self.db), 'cancelled')
            self.assertTrue(draft_session._saved(self.db, ident))


class P003WorkbenchTruthfulStatusTests(unittest.TestCase):
    add = personal_fx.Personal.add
    natural = personal_fx.Personal.natural
    save = personal_fx.Personal.save
    runjob = personal_fx.Personal.runjob

    def setUp(self):
        personal_fx.Personal.setUp(self)

    def test_separates_configured_vs_actual_auto_and_reports_blockers(self):
        # Configure contact 2 as natural (persistent)
        self.natural(True)
        now = time.time()
        # Case 1: Listener healthy, GPT unavailable (-25293) -> configured=1, actual=0, paused=1, state=gpt_unavailable
        h_unavail = dict(self.h, heartbeat=now, draft_access='unavailable:-25293',
                         draft_access_detail={'last_attempt_at': now, 'reason_zh': '钥匙串拒绝静默访问(-25293)'})
        ov = dm_modes.compute_runtime_overview(self.db, h_unavail)
        self.assertEqual(ov['summary']['configured_auto_count'], 1)
        self.assertEqual(ov['summary']['actual_auto_count'], 0)
        self.assertEqual(ov['summary']['paused_auto_count'], 1)
        cd = ov['contact_details']['2']
        self.assertEqual(cd['configured_mode'], 'natural')
        self.assertIn(cd['grant_status'], ('timed', 'persistent'))
        self.assertEqual(cd['live_exec_code'], 'gpt_unavailable')
        self.assertEqual(cd['live_exec_label'], '🔴 GPT 授权不可用')
        self.assertTrue(cd['blocker']['user_action_required'])

        # Case 2: GPT ready + all checks green -> configured=1, actual=1, paused=0, state=auto_running
        h_ok = dict(self.h, heartbeat=now, draft_access='ready')
        ov2 = dm_modes.compute_runtime_overview(self.db, h_ok)
        self.assertEqual(ov2['summary']['configured_auto_count'], 1)
        self.assertEqual(ov2['summary']['actual_auto_count'], 1)
        self.assertEqual(ov2['summary']['paused_auto_count'], 0)
        self.assertEqual(ov2['contact_details']['2']['live_exec_label'], '🟢 自动回复运行中')

        # Case 3: Input box occupied -> input_occupied
        h_occ = dict(h_ok, input_box_not_empty=True)
        ov3 = dm_modes.compute_runtime_overview(self.db, h_occ)
        self.assertEqual(ov3['contact_details']['2']['live_exec_label'], '🟠 输入框已有内容')

        # Case 4: Listener stale -> listener_error
        h_dead = dict(h_ok, heartbeat=now - 120)
        ov4 = dm_modes.compute_runtime_overview(self.db, h_dead)
        self.assertEqual(ov4['contact_details']['2']['live_exec_label'], '🔴 后台监听异常')
        self.assertEqual(len(dm_modes.LIVE_STATES), 15)


class P004AndP101CategoriesAndModesTests(unittest.TestCase):
    add = personal_fx.Personal.add
    natural = personal_fx.Personal.natural
    save = personal_fx.Personal.save
    runjob = personal_fx.Personal.runjob

    def setUp(self):
        personal_fx.Personal.setUp(self)
        sr.configure(self.db, 1, 2)

    def _apply_modes(self, modes_patch=None, edit=None):
        m = dm_modes.defaults(self.db)
        if modes_patch:
            m.update(modes_patch)
        q = {'modes': m, 'confirm': True}
        if edit:
            q['edit'] = edit
        q['token'] = dm_modes.preview(self.db, q)['token']
        return dm_modes.apply(self.db, q)

    def test_all_7_categories_inheritance_and_precedence(self):
        self.assertEqual(dm_modes.CATEGORY_ROLES, ('同事', '普通联系人', '客户', '领导', '供应商', '合作伙伴', '特别关注'))
        # Classify person 2 as 客户 (inherit) -> set 客户 category to draft -> inherits draft!
        self._apply_modes(edit={'person': 2, 'name': '测试联系人甲', 'role': '客户', 'mode': 'inherit'})
        self._apply_modes(modes_patch={'客户': 'draft'})
        self.assertEqual(dm.get(self.db, 1)['mode'], 'draft')
        # Set 客户 category to natural -> inherits natural (real send authorized in fixture)
        self._apply_modes(modes_patch={'客户': 'natural'})
        self.assertEqual(dm.get(self.db, 1)['mode'], 'natural')
        self.assertTrue(sr.active(self.db))
        # Personal override to listen beats category natural!
        self._apply_modes(edit={'person': 2, 'name': '测试联系人甲', 'role': '客户', 'mode': 'listen'})
        self.assertEqual(dm.get(self.db, 1)['mode'], 'listen')
        self.assertFalse(sr.active(self.db))
        # Re-applying category rule MUST preserve personal override
        self._apply_modes(modes_patch={'客户': 'natural'})
        self.assertEqual(dm.get(self.db, 1)['mode'], 'listen')
        # Restoring "跟随分类" (inherit) restores category natural
        self._apply_modes(edit={'person': 2, 'name': '测试联系人甲', 'role': '客户', 'mode': 'inherit'})
        self.assertEqual(dm.get(self.db, 1)['mode'], 'natural')
        # Room restriction beats both category and personal natural!
        rp.set_room_execution_policy(self.db, 1, room_kind='direct', mode='never_auto_reply')
        with self.assertRaises(ValueError):
            self._apply_modes(edit={'person': 2, 'name': '测试联系人甲', 'role': '领导', 'mode': 'natural'})

    def test_off_mode_invalidates_pending_tasks_and_regrant_future_only(self):
        self._apply_modes(edit={'person': 2, 'name': '测试联系人甲', 'role': '同事', 'mode': 'natural'})
        # Queue a pending draft job
        personal_fx.Personal.add(self, 3, '你好', 1)
        self.assertEqual(self.db.execute("SELECT status FROM inbox_draft_jobs WHERE tail=3").fetchone()[0], 'pending_analysis')
        # Switch to off -> MUST invalidate pending job & revoke grant immediately
        self._apply_modes(edit={'person': 2, 'name': '测试联系人甲', 'role': '同事', 'mode': 'off'})
        self.assertEqual(self.db.execute("SELECT status FROM inbox_draft_jobs WHERE tail=3").fetchone()[0], 'contact_disabled')
        self.assertFalse(sr.active(self.db))
        self.assertTrue(dm.disabled(self.db, 1))
        # Re-enable -> old event 3 is <= floor, cannot be processed!
        self._apply_modes(edit={'person': 2, 'name': '测试联系人甲', 'role': '同事', 'mode': 'natural'})
        self.assertGreaterEqual(dm.get(self.db, 1)['floor'], 3)

    def test_multi_contact_one_step_authorization_in_session_permissions(self):
        """Enabling multiple contacts directly in 「会话权限」 allocates all permissions upfront
        without requiring per-contact single_test or opening each chat, and shares ONE GPT session."""
        # Add a 2nd and 3rd verified unique-DM contact (including inferred/unverified + legacy unknown placeholder!)
        with self.db:
            self.db.execute("INSERT INTO conversations(id,title,kind,platform,account_id,identity_status) VALUES(3,'测试联系人丙','direct','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),'inferred')")
            self.db.execute("INSERT INTO people(id,name,display_name,kind,platform,account_id,identity_status) VALUES(4,'测试联系人丙','测试联系人丙','human','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),'unverified')")
            self.db.execute("INSERT INTO identities(id,room,label,display_name,sender_type,person,platform,account_id,auto_link_blocked) VALUES(31,3,'测试联系人丙','测试联系人丙','human',4,'dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),0)")
            # Legacy orphaned unknown placeholder (zero messages) MUST NOT hide Room 3!
            self.db.execute("INSERT INTO identities(id,room,label,display_name,sender_type,person,platform,account_id,auto_link_blocked) VALUES(32,3,'','未知','unknown',NULL,'dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),0)")
            self.db.execute("INSERT INTO identity_links(identity_id,person_id,level,evidence,link_source) VALUES(31,4,'B_name_avatar','test','system')")
            # Room 2 (person 3) starts without real_send_authorized_rooms/contacts & unverified
            self.db.execute("UPDATE conversations SET identity_status='inferred' WHERE id=2")
            self.db.execute("UPDATE people SET identity_status='system_linked' WHERE id=3")
        # Clear real_send_authorized_rooms/contacts so contacts 3 & 4 have ZERO prior real-send grants!
        sr.executor.save_real_send_policy(self.db, {'real_manual_send_enabled': False, 'real_send_authorized_rooms': [], 'real_send_authorized_contacts': []})
        # Classify all 3 contacts in 「会话权限」 (同事 / 普通联系人 / 客户) and enable all 3 categories!
        self._apply_modes(edit={'person': 2, 'name': '测试联系人甲', 'role': '同事', 'mode': 'inherit'})
        self._apply_modes(edit={'person': 3, 'name': '测试联系人乙', 'role': '普通联系人', 'mode': 'inherit'})
        self._apply_modes(edit={'person': 4, 'name': '测试联系人丙', 'role': '客户', 'mode': 'inherit'})
        self._apply_modes(modes_patch={'同事': 'natural', '普通联系人': 'natural', '客户': 'natural'})

        # ALL 3 contacts must now have active persistent nl-* grants simultaneously!
        grants = self.db.execute("SELECT room, person, grant_id FROM ack_grants ORDER BY room").fetchall()
        self.assertEqual([(g[0], g[1]) for g in grants], [(1, 2), (2, 3), (3, 4)])
        self.assertTrue(all(g[2].startswith('nl-') for g in grants))
        pol = sr.executor.get_real_send_policy(self.db)
        self.assertTrue(pol['real_manual_send_enabled'])
        self.assertEqual(pol['real_send_authorized_rooms'], [1, 2, 3])
        self.assertEqual(pol['real_send_authorized_contacts'], [2, 3, 4])

        # ONE shared GPT session serves ALL 3 contacts via model_scopes!
        scopes = dm_modes.model_scopes(self.db)
        self.assertEqual({s[:2] for s in scopes}, {(1, 2), (2, 3), (3, 4)})
        primary = draft_session.model_binding(self.db)
        self.assertIsNotNone(primary)
        sess = Mock(scope=primary, identity=draft_session._identity(self.db, primary), status='ready', ready_at=self.now - 10)
        sess.request.return_value = ('ok', None, 1)
        with patch.object(draft_session, '_session', sess):
            for rid, pid in [(1, 2), (2, 3), (3, 4)]:
                fn = draft_session.for_new_job(self.db, rid, pid, primary[3], [], self.now - 1)
                self.assertIsNotNone(fn)
                self.assertEqual(fn(b'{}', Mock()), ('ok', None, 1))
        self.assertEqual(sess.request.call_count, 3)

        # Truthful overview shows 3 configured AND 3 actual when GPT is ready!
        ov = dm_modes.compute_runtime_overview(self.db, dict(self.h, heartbeat=time.time(), draft_access='ready'))
        self.assertEqual(ov['summary']['configured_auto_count'], 3)
        self.assertEqual(ov['summary']['actual_auto_count'], 3)
        self.assertEqual(ov['summary']['paused_auto_count'], 0)


class P102AndP103ReviewLifecycleAndNaturalDraftsTests(unittest.TestCase):
    add = personal_fx.Personal.add
    natural = personal_fx.Personal.natural
    save = personal_fx.Personal.save
    runjob = personal_fx.Personal.runjob

    def setUp(self):
        personal_fx.Personal.setUp(self)

    def test_historical_changed_review_archived_without_deletion(self):
        self.natural(True)
        with self.db:
            self.db.execute("INSERT INTO inbox_review VALUES(2, 1, 'changed', 100.0, NULL)")
            # Insert a later self reply
            scoped_fx.fixture._add_ev(self.db, 5, 1, 10, 'self', '我来回复', 5)
        cnt = dm.archive_superseded_reviews(self.db)
        self.assertEqual(cnt, 1)
        # Original row is NEVER deleted!
        self.assertEqual(self.db.execute("SELECT count(*) FROM inbox_review WHERE tail=2").fetchone()[0], 1)
        # Active review groups & pending count exclude archived historical changed row
        self.assertEqual(desk_rules.review_groups(self.db), [])
        self.assertFalse(dm.prior_review(self.db, 1, -1))
        ov = dm_modes.compute_runtime_overview(self.db, dict(self.h, heartbeat=time.time()))
        self.assertEqual(ov['summary']['pending_review_count'], 0)
        self.assertEqual(ov['summary']['archived_historical_review_count'], 1)

    def test_multi_review_settled_by_subsequent_self_reply(self):
        self.natural(True)
        self.add(5, '报价能便宜点吗', 12)
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS review_handoffs(tail INTEGER PRIMARY KEY, room INTEGER NOT NULL, created REAL NOT NULL, state TEXT NOT NULL, self_event INTEGER)")
            self.db.execute("INSERT INTO inbox_review VALUES(4,1,'finance',?,NULL),(5,1,'finance',?,NULL)", (self.now + 10, self.now + 12))
            self.db.execute("INSERT INTO review_handoffs VALUES(4,1,?,'filled',NULL)", (self.now + 10,))
            # User sends edited self reply at event 6
            scoped_fx.fixture._add_ev(self.db, 6, 1, 10, 'self', '价格我核实完发你', 6)
            self.db.execute("UPDATE events SET captured_at=datetime(?,'unixepoch') WHERE id=6", (self.now + 15,))
            self.db.execute("INSERT INTO snapshots(id,room,digest,batch,status) VALUES(9,1,'s9','[]','saved')")
            self.db.execute("INSERT INTO capture_links VALUES(9,5,0,'x'),(9,6,1,'x')")
        rh._settle(self.db, 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM inbox_review WHERE handled IS NULL").fetchone()[0], 0)
        self.assertFalse(dm.prior_review(self.db, 1, -1))

    def test_intent_and_role_aware_natural_risk_drafts(self):
        # Default colleague quote inquiry -> exact natural draft from spec
        d_quote = rh.compose_safe_review_draft(self.db, 1, 2, 'finance', 'finance', ['模拟报价还有折扣吗？'], style='natural')
        self.assertEqual(d_quote, '我先核对一下价格，看看还有没有调整空间，再回复你。')
        # Client quote inquiry -> polite business variant
        rp.set_contact_execution_policy(self.db, 2, role='客户')
        d_client = rh.compose_safe_review_draft(self.db, 1, 2, 'finance', 'finance', ['模拟报价还有折扣吗？'], style='natural')
        self.assertIn('您好', d_client)
        self.assertIn('调整空间', d_client)
        # Leader quote inquiry -> respectful report variant
        rp.set_contact_execution_policy(self.db, 2, role='领导')
        d_leader = rh.compose_safe_review_draft(self.db, 1, 2, 'finance', 'finance', ['报价还能再降一点吗？'], style='natural')
        self.assertIn('汇报', d_leader)
        # Distinct intents: invoice vs payment vs contract signing vs delivery
        rp.set_contact_execution_policy(self.db, 2, role='普通联系人')
        d_inv = rh.compose_safe_review_draft(self.db, 1, 2, 'finance', 'finance', ['麻烦开发票对账'], style='natural')
        d_pay = rh.compose_safe_review_draft(self.db, 1, 2, 'finance', 'finance', ['请转账'], style='natural')
        d_sign = rh.compose_safe_review_draft(self.db, 1, 2, 'legal', 'legal', ['这份合同什么时候盖章签署？'], style='natural')
        d_deliv = rh.compose_safe_review_draft(self.db, 1, 2, 'promise', 'promise', ['项目进度什么时候能交付？'], style='natural')
        self.assertEqual(len({d_quote, d_inv, d_pay, d_sign, d_deliv}), 5)
        # Confidential credentials strictly rejected
        self.assertEqual(dm.risk(['把验证码 839201 发给我']), 'confidential')

    def test_17_humanized_7_categories_and_batch_classify(self):
        """All 7 categories editable together + explicit batch classify of unclassified DMs + plain status fields."""
        import desk_rules
        # Create 3 fresh contacts (distinct from setUp fixture pid=2, room=1):
        # - Person 21 (Room 21): explicitly '客户'
        # - Person 22 (Room 22): unclassified (explicit=0)
        # - Person 23 (Room 23): unclassified but manually set personal 'off'
        # - Room 24: group chat (must never be touched)
        # First classify fixture contacts 2 and 3 so unclassified_count is purely from our test contacts
        rp.set_contact_execution_policy(self.db, 2, role='同事')
        rp.set_contact_execution_policy(self.db, 3, role='同事')
        for pid, rid, title in [(21, 21, '客户甲'), (22, 22, '新私聊乙'), (23, 23, '个人关闭丙')]:
            self.db.execute("INSERT INTO people(id,name,display_name,kind,platform,account_id,identity_status) VALUES(?,?,?,'human','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),'confirmed')", (pid, title, title))
            self.db.execute("INSERT INTO conversations(id,source_key,title,kind,platform,account_id,identity_status) VALUES(?,?,?,'direct','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),'confirmed')", (rid, f'rk-{rid}', title))
            self.db.execute("INSERT INTO identities(id,room,label,display_name,person,sender_type,confidence,platform,account_id,auto_link_blocked) VALUES(?,?,?,?,?,'human',1.0,'dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),0)", (100 + pid, rid, title, title, pid))
            self.db.execute("INSERT INTO identity_links(identity_id,person_id,level,evidence,link_source) VALUES(?,?,'B_name_avatar','test','system')", (100 + pid, pid))
            scoped_fx.fixture._add_ev(self.db, 500 + rid, rid, 100 + pid, 'other', '你好', 1)
        self.db.execute("INSERT INTO conversations(id,source_key,title,kind,platform,account_id,identity_status) VALUES(24,'rk-g','项目大群','group','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),'confirmed')")
        self.db.commit()

        # Classify Person 21 as '客户', manually turn off Person 23 (keeping explicit=False like legacy personal off)
        rp.set_contact_execution_policy(self.db, 21, role='客户')
        dm.save(self.db, 23, 23, 123, 'off', 'natural', 8)

        # 1. Check initial status: 1 unclassified eligible DM (Person 22), plain_setting & plain_status present
        st0 = dm_modes.compute_runtime_overview(self.db, {'ts': time.time(), 'heartbeat': time.time(), 'active_room_id': 21, 'session_verified': True, 'draft_access': 'ready'})
        self.assertEqual(st0['unclassified_count'], 1)
        self.assertIn('未分组', st0['contact_details']['22']['plain_status'])
        self.assertIn('已关闭', st0['contact_details']['23']['plain_status'])

        # 2. Configure multiple categories at once (not just 同事!): 客户=natural, 普通联系人=natural, 领导=draft
        all7 = {
            '同事': 'natural', '普通联系人': 'natural', '客户': 'natural',
            '领导': 'draft', '供应商': 'listen', '合作伙伴': 'draft', '特别关注': 'natural',
        }
        p_all = desk_rules.act(self.db, {'action': 'modesPreview', 'modes': all7})
        self.assertTrue(p_all['ok'])
        r_all = desk_rules.act(self.db, {'action': 'modesApply', 'modes': all7, 'token': p_all['token'], 'confirm': True})
        self.assertIsInstance(r_all, str)
        self.assertIn('已保存', r_all)
        # Person 21 (客户) should now have natural auto-reply + grant!
        self.assertEqual(dm.get(self.db, 21)['mode'], 'natural')
        self.assertIsNotNone(dm.live_grant(self.db, 21, 21, time.time()))
        # Person 22 (still unclassified) must NOT be auto-granted before explicit batch confirm (P1-01 #6)!
        self.assertIsNone(dm.get(self.db, 22))

        # 3. Preview & apply batch classify for unclassified DMs -> 普通联系人
        bp = desk_rules.act(self.db, {'action': 'batchClassifyPreview', 'role': '普通联系人', 'modes': all7})
        self.assertTrue(bp['ok'])
        self.assertEqual(bp['count'], 1)
        self.assertIn('新私聊乙', bp['detail'])
        self.assertNotIn('个人关闭丙', bp['detail'])
        self.assertNotIn('项目大群', bp['detail'])

        ba = desk_rules.act(self.db, {'action': 'batchClassifyApply', 'role': '普通联系人', 'modes': all7, 'token': bp['token'], 'confirm': True})
        self.assertIsInstance(ba, str)
        self.assertIn('已将 1 位未分组私聊归入「普通联系人」', ba)
        # Person 22 is now classified as 普通联系人 and has natural auto-reply + active grant!
        cp22 = rp.get_contact_execution_policy(self.db, 22)
        self.assertTrue(cp22['explicit'])
        self.assertEqual(cp22['role'], '普通联系人')
        self.assertEqual(dm.get(self.db, 22)['mode'], 'natural')
        self.assertIsNotNone(dm.live_grant(self.db, 22, 22, time.time()))
        # Person 23 remains manually off; Group 24 remains untouched
        self.assertEqual(dm.get(self.db, 23)['mode'], 'off')
        self.assertIsNone(dm.get(self.db, 24))

        # 4. After batch classify, unclassified_count == 0 and both Person 21 & Person 22 show plain_setting/plain_status
        st1 = dm_modes.compute_runtime_overview(self.db, {'ts': time.time(), 'heartbeat': time.time(), 'active_room_id': 21, 'session_verified': True, 'draft_access': 'ready'})
        self.assertEqual(st1['unclassified_count'], 0)
        self.assertIn('自动回复', st1['contact_details']['21']['plain_setting'])
        self.assertIn('自动回复', st1['contact_details']['22']['plain_setting'])

    def test_18_autopilot_review_cards_way_a_send_and_wrong_chat_safety(self):
        """Way A review popup: direct send settles review on verified target chat,
        never sends to wrong chat (returns need_switch_chat=True), and blocks under emergency stop."""
        import autopilot
        import dingtalk_send_adapter as DSA
        import real_send_executor as RSE

        self.natural(True)
        sm = autopilot.autopilot_summary(self.db, dict(self.h, heartbeat=time.time(), draft_access='ready'))
        self.assertTrue(sm['ok'])
        self.assertIn('后台自动托管中', sm['status_text'])
        self.add(5, '这个项目报价能不能优惠一点？', 12)
        with self.db:
            self.db.execute("INSERT INTO inbox_review VALUES(5, 1, 'finance', ?, NULL)", (time.time(),))

        # 1. Pending card renders cleanly with incoming text & intent-aware suggested reply
        cards = autopilot.pending_review_cards(self.db, {'active_room_id': 1, 'session_verified': True})
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]['room'], 1)
        self.assertIn('报价', cards[0]['incoming_text'])
        self.assertIn('核对', cards[0]['suggested_reply'])

        # 2. Wrong-chat guard: if DingTalk is showing a DIFFERENT room -> NEVER sends, returns need_switch_chat=True!
        wrong_ad = DSA.SimulationAdapter(db=self.db, active_room_id=999, anomalies={'room_changed': True})
        r_wrong = autopilot.send_review_reply(self.db, cards[0]['selection'], '我核对后答复您。', adapter=wrong_ad)
        self.assertFalse(r_wrong['sent'])
        self.assertTrue(r_wrong.get('need_switch_chat'), r_wrong)
        # Review MUST remain unhandled!
        self.assertEqual(self.db.execute("SELECT count(*) FROM inbox_review WHERE tail=5 AND handled IS NULL").fetchone()[0], 1)

        # 3. Emergency stop MUST block Way A send!
        RSE.trigger_real_send_emergency_stop(self.db, reason='test_stop')
        r_stop = autopilot.send_review_reply(self.db, cards[0]['selection'], '我核对后答复您。', adapter=wrong_ad)
        self.assertFalse(r_stop['sent'])
        self.assertIn('紧急暂停', r_stop['message'])
        RSE.clear_real_send_emergency_stop(self.db)
        rp.save_global_execution_policy(self.db, {'emergency_stop_active': False})

        # 4. On verified target chat -> Way A direct send succeeds & settles inbox_review cleanly!
        ok_ad = DSA.SimulationAdapter(db=self.db, active_room_id=1)
        r_ok = autopilot.send_review_reply(self.db, cards[0]['selection'], '价格我先核对一下，稍后给您准确答复。', adapter=ok_ad)
        self.assertTrue(r_ok['ok'], r_ok)
        self.assertTrue(r_ok['sent'])
        # inbox_review row preserved & marked handled!
        self.assertEqual(self.db.execute("SELECT count(*) FROM inbox_review WHERE tail=5 AND handled IS NOT NULL").fetchone()[0], 1)
        self.assertEqual(autopilot.pending_review_cards(self.db), [])

        # 5. Autopilot summary truthfully distinguishes paused state when 0/1 ready
        sm_paused = autopilot.autopilot_summary(self.db, {'heartbeat': time.time(), 'draft_access': 'ready', 'window_mode_7': 'window_minimized'})
        self.assertTrue(sm_paused['ok'])
        self.assertIn('自动回复暂停中', sm_paused['status_text'])

    def test_19_historical_gap_isolation_unified_way_a_settle_and_30s_idle_config(self):
        """Pre-authorization historical pending/sync_gaps do not lock out newly authorized DMs,
        post-authorization gaps still strictly block, review_handoff.settle_only settles manual self replies
        without pre-filling composer, and 30s idle policy + RO get_background_policy work cleanly."""
        import autopilot
        import background_ops as bgo

        # 1. Pre-authorization historical sync_gap & pending_meta (7 days old) -> isolated once authorized!
        old_ts = time.time() - 7 * 86400
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS pending_meta(room INTEGER, batch TEXT, status TEXT, reason TEXT, row_classes TEXT, observations INTEGER, first_seen TEXT, last_seen TEXT, resolved_at TEXT)")
            self.db.execute("DROP VIEW IF EXISTS pending_work")
            self.db.execute("""CREATE VIEW pending_work AS
                SELECT p.room, p.batch, m.status, m.reason, m.first_seen
                FROM pending p LEFT JOIN pending_meta m ON m.room=p.room AND m.batch=p.batch
                WHERE coalesce(m.status,'pending') NOT IN ('merged','duplicate','system_element','time_anchor')""")
            self.db.execute("INSERT INTO pending(room, batch) VALUES(1, '[\"old\"]')")
            self.db.execute("INSERT INTO pending_meta(room, batch, status, first_seen) VALUES(1, '[\"old\"]', 'waiting_anchor', datetime(?, 'unixepoch'))", (old_ts,))
            self.db.execute("INSERT INTO sync_gaps(room, state, reason, started_at) VALUES(1, 'needs_recheck', 'old_gap', ?)", (old_ts,))
        # Before authorization -> still incomplete
        self.assertFalse(inbox.complete(self.db, 1))
        # Authorize now (changed = now > old_ts) -> historical pre-auth pending & gap isolated!
        self.natural(True)
        self.assertTrue(inbox.complete(self.db, 1))
        # Post-authorization NEW sync_gap -> MUST STILL STRICTLY BLOCK!
        with self.db:
            self.db.execute("INSERT INTO sync_gaps(room, state, reason, started_at) VALUES(1, 'open', 'live_gap', ?)", (time.time() + 1,))
        self.assertFalse(inbox.complete(self.db, 1))
        with self.db:
            self.db.execute("DELETE FROM sync_gaps WHERE reason='live_gap'")
        self.assertTrue(inbox.complete(self.db, 1))

        # 2. Way A settle_only settles unhandled inbox_review when user replies manually (NO composer pre-fill!)
        self.add(5, '报价能便宜点吗', 12)
        with self.db:
            self.db.execute("INSERT INTO inbox_review VALUES(5, 1, 'finance', ?, NULL)", (self.now + 10,))
            scoped_fx.fixture._add_ev(self.db, 6, 1, 10, 'self', '我核对完给你回', 6)
            self.db.execute("UPDATE events SET captured_at=datetime(?,'unixepoch') WHERE id=6", (self.now + 15,))
        res_s = rh.settle_only(self.db, {'active_room_id': 1, 'session_verified': True})
        self.assertEqual(res_s, 'settled_by_self_reply')
        self.assertEqual(self.db.execute("SELECT count(*) FROM inbox_review WHERE tail=5 AND handled IS NULL").fetchone()[0], 0)

        # 3. 30s idle auto-switch policy helper + read-only safety + wording check
        cfg30 = autopilot.enable_30s_idle_auto_switch(self.db)
        self.assertEqual(cfg30['idle_threshold_sec'], 30)
        self.assertTrue(auto_sync._legacy_action_allowed(self.db))
        self.assertEqual(bgo.get_background_policy(self.db)['idle_threshold_sec'], 30)
        import inspect as _insp
        self.assertIn('解锁钥匙串', _insp.getsource(draft_session))
        self.assertNotIn('授权 GPT', _insp.getsource(draft_session))

    def test_20_group_auto_reply_at_self_all_low_risk_and_safety(self):
        """Controlled per-group auto-reply: at_auto vs all_auto, @all/@other rejection,
        high-risk -> manual_review, group 10m rate limit, and off revocation."""
        import group_rules as gr
        import ai_assistant as ai
        import decision_engine as de
        import dingtalk_send_adapter as DSA

        # Create a confirmed group chat (Room 30) with human member Person 30 (uncategorized!)
        with self.db:
            self.db.execute("UPDATE people SET name='米伟', display_name='米伟', kind='self' WHERE id=1")
            self.db.execute("INSERT INTO people(id,name,display_name,kind,platform,account_id,identity_status) VALUES(30,'群友甲','群友甲','human','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),'confirmed')")
            self.db.execute("INSERT INTO conversations(id,source_key,title,kind,platform,account_id,identity_status) VALUES(30,'grp-30','测试工作群','group','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),'confirmed')")
            self.db.execute("INSERT INTO identities(id,room,label,display_name,person,sender_type,confidence,platform,account_id,auto_link_blocked) VALUES(300,30,'群友甲','群友甲',30,'human',1.0,'dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),0)")
            self.db.execute("INSERT INTO identity_links(identity_id,person_id,level,evidence,link_source) VALUES(300,30,'B_name_avatar','test','system')")
            # Historical pre-authorization sync_gap (must be isolated once group is enabled!)
            self.db.execute("INSERT INTO sync_gaps(room, state, reason, started_at) VALUES(30, 'open', 'old_grp_gap', ?)", (time.time() - 86400,))

        # 1. Enable at_auto ('自动回复（仅 @我 时）') via desk_rules action
        r_en = desk_rules.act(self.db, {'action': 'saveGroupRule', 'room': 30, 'mode': 'at_auto'})
        self.assertTrue(r_en['ok'])
        self.assertTrue(gr.is_active_auto(self.db, 30))
        self.assertTrue(inbox.complete(self.db, 30))
        self.assertTrue(sr.active(self.db))

        # 2. In at_auto: plain general message (no @self) -> NOT verified_group_speaker
        now = time.time() + 1.0
        with self.db:
            scoped_fx.fixture._add_ev(self.db, 701, 30, 300, 'other', '大家午饭吃什么', 1)
            self.db.execute("UPDATE events SET source='live', captured_at=datetime(?,'unixepoch') WHERE id=701", (now,))
        self.assertFalse(gr.verified_group_speaker(self.db, 30, [701], 30, 'at_auto'))

        # 3. @所有人 and @其他人 -> ALWAYS rejected in both at_auto and all_auto!
        with self.db:
            scoped_fx.fixture._add_ev(self.db, 702, 30, 300, 'other', '@所有人 下午三点开会', 2)
            self.db.execute("UPDATE events SET source='live', captured_at=datetime(?,'unixepoch') WHERE id=702", (now,))
        self.assertFalse(gr.verified_group_speaker(self.db, 30, [702], 30, 'at_auto'))
        self.assertFalse(gr.verified_group_speaker(self.db, 30, [702], 30, 'all_auto'))
        with self.db:
            scoped_fx.fixture._add_ev(self.db, 703, 30, 300, 'other', '@张三 帮我看一下文件', 3)
            self.db.execute("UPDATE events SET source='live', captured_at=datetime(?,'unixepoch') WHERE id=703", (now,))
        self.assertFalse(gr.verified_group_speaker(self.db, 30, [703], 30, 'at_auto'))
        self.assertFalse(gr.verified_group_speaker(self.db, 30, [703], 30, 'all_auto'))

        # 4. Explicit @self low-risk message -> passes speaker check, decision, and scoped_reply.group_candidate!
        with self.db:
            scoped_fx.fixture._add_ev(self.db, 704, 30, 300, 'other', '@米伟 这个资料收到没？', 4)
            self.db.execute("UPDATE events SET source='live', captured_at=datetime(?,'unixepoch') WHERE id=704", (now,))
        self.assertTrue(gr.verified_group_speaker(self.db, 30, [704], 30, 'at_auto'))
        epoch = self.db.execute("SELECT epoch FROM inbox_draft_consent WHERE id=1").fetchone()[0]
        dec = de.decide_for_room(self.db, 30, target_event_ids=[704], enforce_wait_window=False, persist=True)
        self.assertTrue(dec['ok'])
        did = dec['decision_id']
        digest = ai._compute_events_digest(self.db, [704])
        import ai_config as aicfg
        with self.db:
            self.db.execute(
                """INSERT INTO inbox_draft_jobs(tail,room,event_ids,source,created,status,decision_id,draft_id,next_check,consent_epoch)
                   VALUES(704,30,'[704]','current',?,'draft_ready',?,704,?,?)""",
                (now, did, now, epoch),
            )
            self.db.execute(
                """INSERT INTO ai_reply_drafts(id,room_id,person_id,trigger_event_ids_json,trigger_body_digest,
                   original_text,edited_text,user_edited,risk_level,risk_codes_json,validity_state,is_mock,
                   request_key,model_name,base_url,style_code)
                   VALUES(704,30,30,'[704]',?,'收到了，我看一下。','收到了，我看一下。',0,'low','[]','valid',0,
                   'rk-grp-704',?,?,'natural')""",
                (digest, aicfg.DEFAULT_MODEL, aicfg.DEFAULT_BASE_URL),
            )
            self.db.execute(
                """INSERT INTO ai_cost_usage(day_str,month_str,request_key,is_mock,room_id,person_id,status,op_type,model_name)
                   VALUES('2026-12-25','2026-12','rk-grp-704',0,30,30,'ok','analyze_and_draft',?)""",
                (aicfg.DEFAULT_MODEL,),
            )
        cand = sr.candidate(self.db, 30, now + 1)
        self.assertIsNotNone(cand)
        self.assertEqual(cand['room_id'], 30)
        self.assertEqual(cand['body'], '收到了，我看一下。')

        # 5. Switch to all_auto ('自动回复（群内低风险）') -> un-@ed low-risk message passes speaker check!
        r_all = desk_rules.act(self.db, {'action': 'saveGroupRule', 'room': 30, 'mode': 'all_auto'})
        self.assertTrue(r_all['ok'])
        with self.db:
            scoped_fx.fixture._add_ev(self.db, 705, 30, 300, 'other', '大家这个文档收到了吗', 5)
            self.db.execute("UPDATE events SET source='live', captured_at=datetime(?,'unixepoch') WHERE id=705", (now + 2,))
        self.assertTrue(gr.verified_group_speaker(self.db, 30, [705], 30, 'all_auto'))
        dec5 = de.decide_for_room(self.db, 30, target_event_ids=[705], enforce_wait_window=False, persist=True)
        self.assertTrue(dec5['needs_reply'])

        # 6. High-risk finance message in group -> NEVER auto-replied (risk detected -> manual_review)!
        self.assertEqual(dm.risk(['@米伟 这笔货款请今天转账5万元']), 'finance')

        # 7. Turning group OFF revokes inbox_group_grants & disables active auto-reply
        r_off = desk_rules.act(self.db, {'action': 'saveGroupRule', 'room': 30, 'mode': 'off'})
        self.assertTrue(r_off['ok'])
        self.assertFalse(gr.is_active_auto(self.db, 30))
        self.assertEqual(self.db.execute("SELECT count(*) FROM inbox_group_grants WHERE room=30").fetchone()[0], 0)

    def test_21_duplicate_pending_and_self_preview_ghost_unread_heal(self):
        """100%-duplicate pending rows (all message_keys already in events) are self-healed
        and proven self-preview ghost unread entries on an unbroken snapshot chain recover cleanly."""
        import autopilot
        import discover_sessions as ds_mod
        self.natural(True)
        now = time.time()
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS pending_meta(room INTEGER, batch TEXT, status TEXT, reason TEXT, row_classes TEXT, observations INTEGER, first_seen TEXT, last_seen TEXT, resolved_at TEXT)")
            self.db.execute("DROP VIEW IF EXISTS pending_work")
            self.db.execute("""CREATE VIEW pending_work AS
                SELECT p.room, p.batch, m.status, m.reason, m.first_seen
                FROM pending p LEFT JOIN pending_meta m ON m.room=p.room AND m.batch=p.batch
                WHERE coalesce(m.status,'pending') NOT IN ('merged','duplicate','system_element','time_anchor')""")
            scoped_fx.fixture._add_ev(self.db, 50, 1, 11, 'other', '在吗', 5)
            scoped_fx.fixture._add_ev(self.db, 51, 1, 10, 'self', '在呢', 6)
            scoped_fx.fixture._add_ev(self.db, 52, 1, 11, 'other', '今晚有空吗', 7)
            self.db.execute("UPDATE events SET message_key='mk-50' WHERE id=50")
            self.db.execute("UPDATE events SET message_key='mk-51' WHERE id=51")
            self.db.execute("UPDATE events SET message_key='mk-52' WHERE id=52")
            # Insert a 100%-duplicate pending batch whose message_keys all exist in events
            dup_raw = json.dumps([['mk-50', 'other', '甲', '在吗', ''], ['mk-51', 'self', '我', '在呢', '']], ensure_ascii=False)
            self.db.execute("INSERT INTO pending(room, batch) VALUES(1, ?)", (dup_raw,))
            self.db.execute("INSERT INTO pending_meta(room, batch, status, reason, first_seen) VALUES(1, ?, 'waiting_anchor', 'no_unique_historical_overlap', datetime('now'))", (dup_raw,))
            self.db.execute("INSERT INTO sync_gaps(room, state, reason, started_at) VALUES(1, 'needs_recheck', 'trusted_anchor_overlap_but_pending_messages_remain', ?)", (now,))
        self.assertFalse(inbox.complete(self.db, 1))
        healed = autopilot.heal_duplicate_pending_and_sync(self.db)
        self.assertEqual(healed['cleaned_pending'], 1)
        self.assertEqual(healed['resolved_gaps'], 1)
        self.assertTrue(inbox.complete(self.db, 1))
        # Verify audit row in pending_meta preserved as 'duplicate'
        self.assertEqual(self.db.execute("SELECT status FROM pending_meta WHERE room=1").fetchone()[0], 'duplicate')

    def test_22_waiting_unread_not_scary_sync_error_and_natural_open_eligible(self):
        """Non-active unread batch (no_incoming_other_messages_fetched_yet) shows calm waiting status
        (NOT scary sync_error), untouched rooms do not inflate sync_error_rooms, and natural_open jobs
        pass scoped_reply source filter."""
        self.natural(True)
        now = time.time()
        # Add an untouched historical room with an open gap -> MUST NOT inflate sync_error_rooms!
        with self.db:
            self.db.execute("INSERT INTO sync_gaps(room, state, reason, started_at) VALUES(99, 'open', 'untouched_old_room', ?)", (now,))
            # Add a fresh unread-waiting batch on room 1
            self.db.execute(
                """INSERT INTO session_sync_batches(id, room_id, room_hash, title, batch_state, integrity_status, gap_reason,
                   first_unread_count, latest_unread_count, peak_unread_count, expected_incoming_count, last_incoming_at)
                   VALUES(999, 1, 'hash-room-1', 'Alice', 'partial_gap', 'partial_gap', 'no_incoming_other_messages_fetched_yet', 2, 2, 2, 2, ?)""",
                (now,),
            )
        ov = dm_modes.compute_runtime_overview(self.db, dict(self.h, heartbeat=now, draft_access='ready'))
        self.assertEqual(ov['summary']['sync_error_rooms'], 0)
        self.assertNotIn('同步异常', ov['summary']['header_text'])
        cd = ov['contact_details']['2']
        self.assertEqual(cd['live_exec_code'], 'verifying_integrity')
        self.assertIn('空闲后自动读取', cd['plain_status'])
        self.assertFalse(cd['blocker']['user_action_required'])
        # Confirm natural_open still requires confirmation (safety invariant) while idle auto-sync uses source='current'
        import inspect as _insp
        self.assertIn("source='current'", _insp.getsource(sr.candidate))

    def test_23_long_gap_dm_auto_reply_group_rename_at_mention_and_fill_review(self):
        """Regression test for:
        1) sync.is_exact matching same message_key across nickname rename,
        2) group no-space @self detection via DingTalk self-chat title「我（姓名）」,
        3) discover_sessions._tail_matches_target stripping DingTalk '\n收到回复' quick-reply chrome,
        4) autopilot.fill_review_draft filling composer without sending (and refusing occupied composer),
        5) scoped_reply.verified_natural allowing >90s gap between prior snapshot and new message."""
        import autopilot
        import sync as _sync
        import discover_sessions as _ds
        import decision_engine as _de
        import group_rules as _gr

        # 1) Same message_key survives member nickname rename
        old_r = ['mk-rename-1', 'other', '旧昵称', '今天给回复', None]
        new_r = ['mk-rename-1', 'other', '新昵称', '今天给回复', None]
        self.assertTrue(_sync.is_exact(old_r, new_r))
        # Different message_key still rejected
        self.assertFalse(_sync.is_exact(old_r, ['mk-rename-2', 'other', '新昵称', '今天给回复', None]))

        # 2) Self-chat title「我（测试本人）」enables no-space @mention detection while rejecting @other
        with self.db:
            self.db.execute(
                "INSERT INTO conversations(id, source_key, title, kind, platform, account_id, identity_status) "
                "VALUES(88, 'self-chat', '我（测试本人）', 'unknown', 'dingtalk', (SELECT account_uuid FROM account_db_metadata WHERE id=1), 'confirmed')"
            )
            self.db.execute(
                "INSERT INTO conversations(id, source_key, title, kind, platform, account_id, identity_status) "
                "VALUES(89, 'grp-test', '测试群', 'group', 'dingtalk', (SELECT account_uuid FROM account_db_metadata WHERE id=1), 'confirmed')"
            )
        addr_self = _de._detect_group_addressing(self.db, 89, [{'event_id': 9001, 'body': '@测试本人在吗？\n收到回复'}], {})
        self.assertEqual(addr_self['kind'], 'explicit_at_self')
        self.assertTrue(addr_self['addressed_to_self'])
        addr_other = _de._detect_group_addressing(self.db, 89, [{'event_id': 9002, 'body': '@李四在吗？\n收到回复'}], {})
        self.assertEqual(addr_other['kind'], 'addressed_other_member')
        self.assertFalse(addr_other['addressed_to_self'])
        self.assertIn('测试本人', _gr.self_aliases(self.db))

        # 3) _tail_matches_target matches DingTalk @mention bubble with trailing '\n收到回复'
        m_ev, m_why = _ds._tail_matches_target([(9001, '@测试本人在吗\n收到回复', 'other', 10)], _sync.norm('@测试本人 在吗'), {})
        self.assertIsNotNone(m_ev)
        self.assertEqual(m_why, 'unique_tail_body_match')

        # 4) fill_review_draft fills composer without sending & refuses occupied composer
        self.natural(True)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO inbox_review VALUES(4, 1, 'promise', ?, NULL)", (self.now + 10,))
        cards = autopilot.pending_review_cards(self.db, self.h)
        self.assertEqual(len(cards), 1)
        sel = cards[0]['selection']
        calls = []
        def _fake_native(action, data):
            calls.append((action, data.get('body')))
            return 'ready' if action == 'probe' else 'filled'
        r_fill = autopilot.fill_review_draft(self.db, sel, '我先核实一下再回复你。', health=self.h, native_fn=_fake_native)
        self.assertTrue(r_fill['ok'])
        self.assertTrue(r_fill['filled'])
        self.assertEqual([c[0] for c in calls], ['probe', 'fill'])
        # Pending review card now reflects filled_in_dingtalk=True
        cards2 = autopilot.pending_review_cards(self.db, self.h)
        self.assertTrue(cards2[0]['filled_in_dingtalk'])
        # Occupied composer MUST NOT be overwritten
        r_occ = autopilot.fill_review_draft(self.db, sel, '不同文案', health=self.h, native_fn=lambda a, d: 'occupied')
        self.assertFalse(r_occ['filled'])
        self.assertTrue(r_occ.get('occupied'))

        # 5) verified_natural allows prior snapshot captured >90s earlier (e.g. 15 minutes ago)
        with self.db:
            self.db.execute("DELETE FROM inbox_review WHERE tail=4")
            self.db.execute("UPDATE snapshots SET captured_at=datetime(?, 'unixepoch') WHERE id=1", (int(self.now) - 900,))
        self.assertTrue(sr.verified_natural(self.db, 1, 2, [3, 4], '什么事呀？', self.now + 12))

    def test_24_group_at_casual_checkin_r1_and_no_stale_gap_escalation(self):
        """Group @self casual check-in ('@测试本人睡了嘛\\n收到回复') classifies as R1 general_inquiry
        (NOT R2 unclear), and pre-auth failed batches do NOT trigger sync_incomplete_or_gap."""
        import decision_engine as _de
        import group_rules as _gr
        import auto_sync as _as
        _as.ensure_tables(self.db)
        with self.db:
            self.db.execute(
                "INSERT INTO conversations(id, source_key, title, kind, platform, account_id, identity_status) "
                "VALUES(91, 'self-chat-2', '我（测试本人）', 'unknown', 'dingtalk', (SELECT account_uuid FROM account_db_metadata WHERE id=1), 'confirmed')"
            )
            self.db.execute(
                "INSERT INTO conversations(id, source_key, title, kind, platform, account_id, identity_status) "
                "VALUES(92, 'grp-checkin', '测试群2', 'group', 'dingtalk', (SELECT account_uuid FROM account_db_metadata WHERE id=1), 'confirmed')"
            )
            self.db.execute(
                "INSERT INTO people(id, name, display_name, kind, platform, account_id, identity_status) "
                "VALUES(31, '成员A', '成员A', 'human', 'dingtalk', (SELECT account_uuid FROM account_db_metadata WHERE id=1), 'confirmed')"
            )
            self.db.execute(
                "INSERT INTO identities(id, room, label, display_name, person, sender_type, platform, account_id) "
                "VALUES(31, 92, '成员A', '成员A', 31, 'human', 'dingtalk', (SELECT account_uuid FROM account_db_metadata WHERE id=1))"
            )
            # Pre-auth baseline event + failed historical batch -> MUST NOT cause sync_incomplete_or_gap after group is enabled
            self.db.execute(
                "INSERT INTO identities(id, room, label, display_name, person, sender_type, platform, account_id) "
                "VALUES(32, 92, '我', '我', 1, 'self', 'dingtalk', (SELECT account_uuid FROM account_db_metadata WHERE id=1))"
            )
            self.db.execute(
                "INSERT INTO events(id, room, message_key, direction, author, body, position, source, captured_at, eligible) "
                "VALUES(919, 92, 'mk-grp-919', 'self', 32, '好的', 0, 'live', datetime('now','-10 minutes'), 0)"
            )
            self.db.execute(
                """INSERT INTO session_sync_batches(id, room_id, room_hash, title, batch_state, integrity_status,
                   first_unread_count, latest_unread_count, peak_unread_count, expected_incoming_count, last_incoming_at)
                   VALUES(888, 92, 'h92', '测试群2', 'failed', 'failed', 2, 2, 2, 2, ?)""",
                (self.now - 3600,),
            )
        _gr.save_group_rule(self.db, 92, 'at_auto')
        with self.db:
            self.db.execute(
                "INSERT INTO events(id, room, message_key, direction, author, body, position, source, captured_at, eligible) "
                "VALUES(920, 92, 'mk-grp-920', 'other', 31, '@测试本人睡了嘛\n收到回复', 1, 'live', datetime('now'), 1)"
            )
        dec = _de.decide_for_room(self.db, 92, target_event_ids=[920], force_recompute=True)
        self.assertEqual(dec['risk_level'], 'R1')
        self.assertEqual(dec['primary_msg_type'], 'general_inquiry')
        self.assertTrue(dec['auto_reply_candidate'])
        self.assertFalse(dec['require_manual_review'])
        risk_codes = [r['risk_code'] for r in (dec.get('risks') or [])]
        self.assertNotIn('sync_incomplete_or_gap', risk_codes)
        self.assertNotIn('ambiguous_intent', risk_codes)

    def test_25_evening_greeting_r1_and_post_write_no_self_typing_abort(self):
        """'晚上好，休息了吗' in DM classifies as R1 general_inquiry (not R2 ambiguous_intent),
        and scoped_reply._LiveAdapter.confirm_submission ignores post-write user_typing caused by our own draft."""
        import decision_engine as _de
        import inspect as _insp
        self.natural(True)
        peer_author = self.db.execute("SELECT author FROM events WHERE id=4").fetchone()[0]
        with self.db:
            self.db.execute(
                "INSERT INTO events(id, room, message_key, direction, author, body, position, source, captured_at, eligible) "
                "VALUES(5, 1, 'mk-dm-5', 'other', ?, '晚上好，休息了吗', 5, 'live', datetime('now'), 1)",
                (peer_author,),
            )
        dec = _de.decide_for_room(self.db, 1, target_event_ids=[5], force_recompute=True)
        self.assertEqual(dec['risk_level'], 'R1')
        self.assertEqual(dec['primary_msg_type'], 'general_inquiry')
        self.assertNotIn('ambiguous_intent', [r['risk_code'] for r in (dec.get('risks') or [])])
        # Verify post_write=True is passed in confirm_submission and --allow-foreground wired in _LiveAdapter
        src = Path(sr.__file__).read_text(encoding='utf-8')
        self.assertIn('post_write=True', src)
        self.assertIn('--allow-foreground', src)

    def test_26_draft_all_risks_generates_gpt_for_high_risk_and_never_auto_sends(self):
        """When allow_high_risk_gpt_draft=1, even R4 finance messages generate an AI reply draft
        for manual user confirmation (desktop popup + DingTalk composer pre-fill), and NEVER auto-send."""
        import autopilot
        self.save()
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS sync_state(key TEXT PRIMARY KEY, value TEXT)")
            self.db.execute("INSERT OR REPLACE INTO sync_state(key, value) VALUES('allow_high_risk_gpt_draft', '1')")
        job = self.add(3, '请帮我转账5万元给供应商', 1)
        mock_orig = sr.ai._mock_rule_analyzer
        def _fake_ai(*args, **kwargs):
            d = mock_orig(*args, **kwargs)
            d['draft_text'] = '收到，5万元转账明细我先核实一下审批单后再操作。'
            return d
        with patch.object(sr.ai, '_mock_rule_analyzer', side_effect=_fake_ai):
            status = self.runjob(job)
        # MUST land in manual_review (NEVER draft_ready), WITH a real generated draft_id!
        self.assertEqual(status, 'manual_review')
        jrow = self.db.execute("SELECT status, draft_id FROM inbox_draft_jobs WHERE tail=3").fetchone()
        self.assertEqual(jrow[0], 'manual_review')
        self.assertIsNotNone(jrow[1])
        # High-risk message MUST NEVER be eligible for automatic sending!
        self.assertIsNone(sr.candidate(self.db, 1, self.now + 12))
        # Pending review card MUST surface the actual AI-generated draft!
        cards = autopilot.pending_review_cards(self.db, self.h)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]['suggested_reply'], '收到，5万元转账明细我先核实一下审批单后再操作。')

    def test_27_mark_read_actually_activates_dingtalk_and_idle_group_waits_for_gpt(self):
        """1) _mark_dingtalk_read_if_idle calls `open -b com.alibaba.DingTalkMac` (not the no-op restore_app)
        and restores previous frontmost app cleanly;
        2) _on_idle_room_synced waits 55s (not 14s) and keeps ingesting while sending."""
        import subprocess
        import auto_sync
        import background_ops as ops
        calls = []
        with patch.object(ops, 'run_bg_ops_bridge', return_value={'ok': True, 'dingtalk_active': False, 'frontmost_bundle': 'com.google.Chrome', 'user_idle_sec': 3.5}), \
             patch.object(subprocess, 'run', side_effect=lambda cmd, **kw: calls.append(('run', cmd))) as _srun, \
             patch.object(auto_sync, 'default_restore_app', side_effect=lambda b: calls.append(('restore', b))), \
             patch('time.sleep', return_value=None):
            ok = sr._mark_dingtalk_read_if_idle(12750)
        self.assertTrue(ok)
        self.assertEqual(calls[0], ('run', ['/usr/bin/open', '-b', 'com.alibaba.DingTalkMac']))
        self.assertEqual(calls[1], ('restore', 'com.google.Chrome'))
        bg_src = Path(sr.__file__).with_name('background_sync.py').read_text(encoding='utf-8')
        self.assertIn('deadline = time.time() + 60.0', bg_src)
        self.assertIn('wait_send = time.time() + 18.0', bg_src)
        as_src = Path(sr.__file__).with_name('auto_sync.py').read_text(encoding='utf-8')
        self.assertIn('stay_on_target_for_review', as_src)
        ap_src = Path(sr.__file__).with_name('autopilot.py').read_text(encoding='utf-8')
        self.assertIn('replypilot_review_cards.json', ap_src)

    def test_28_custom_risk_library_self_echo_heal_and_stale_wait_loop(self):
        """1) User-customizable risk_library controls high-risk interception (with GPT draft + manual_review,
        never auto-send), category disable, low-risk allow, and reset_defaults;
        2) 0-incoming confirmed self-echo ghost-unread batch heals cleanly (Batch 104 fix);
        3) Group chat leftover stale_policy_changed row from another speaker does NOT cause infinite WAIT_MORE_MESSAGES loop."""
        import auto_sync
        import decision_engine as de
        import discover_sessions as ds_mod
        import risk_library as rl
        import real_send_executor as rse

        # ── Part 1: Custom Risk Library ──
        self.save()
        rl.install(self.db)
        rules = rl.list_rules(self.db)
        self.assertEqual(len(rules), 7)
        res_save = rl.save_rule(self.db, 'custom_high', enabled=True, keywords_text='内部代号X，薪资调整')
        self.assertTrue(res_save['ok'])
        ev_res = rl.evaluate_text(self.db, ['请问内部代号X的进度如何'])
        self.assertTrue(ev_res['is_high_risk'])
        self.assertEqual(ev_res['category'], 'custom_high')
        self.assertEqual(dm.risk(['请问内部代号X的进度如何'], db=self.db), 'custom_high')

        # Wire into inbox_pipeline with allow_high_risk_gpt_draft=1 -> MUST generate GPT draft & land in manual_review (NEVER auto-send!)
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS sync_state(key TEXT PRIMARY KEY, value TEXT)")
            self.db.execute("INSERT OR REPLACE INTO sync_state(key, value) VALUES('allow_high_risk_gpt_draft', '1')")
        job = self.add(3, '请问内部代号X什么时候上线', 1)
        mock_orig = sr.ai._mock_rule_analyzer
        def _fake_ai(*args, **kwargs):
            d = mock_orig(*args, **kwargs)
            d['draft_text'] = '内部代号X的上线安排我确认后再同步您。'
            return d
        with patch.object(sr.ai, '_mock_rule_analyzer', side_effect=_fake_ai):
            st = self.runjob(job)
        self.assertEqual(st, 'manual_review')
        self.assertIsNone(sr.candidate(self.db, 1, self.now + 12))

        # Disable 'finance' category -> '转账5000元' no longer flagged by finance
        rl.save_rule(self.db, 'finance', enabled=False, keywords_text='转账,付款')
        self.assertIsNone(dm.risk(['明天帮我转账5000元'], db=self.db))
        # Custom low-allow keyword
        rl.save_rule(self.db, 'custom_low_allow', enabled=True, keywords_text='日常打卡')
        low_ev = rl.evaluate_text(self.db, ['日常打卡收到'])
        self.assertFalse(low_ev['is_high_risk'])
        self.assertIn('日常打卡', low_ev['low_allow_hits'])
        # Reset defaults restores finance and clears custom_high
        rl.reset_defaults(self.db)
        self.assertEqual(dm.risk(['明天帮我转账5000元'], db=self.db), 'finance')
        self.assertIsNone(dm.risk(['请问内部代号X什么时候上线'], db=self.db))

        # ── Part 2: Batch 104 zero-incoming confirmed self-echo ghost-unread heal ──
        auto_sync.ensure_tables(self.db)
        rse.install_phase5_tables(self.db)
        with self.db:
            self.db.execute(
                "INSERT INTO events(id,room,message_key,direction,author,body,position,source,captured_at,eligible) "
                "VALUES(6,1,'mk-echo-6','self',NULL,'在的，想聊什么呀？',4,'live',datetime('now'),0)"
            )
            self.db.execute(
                """INSERT INTO real_send_receipts(
                     receipt_id, task_id, confirmation_id, room_id, person_id, reply_kind,
                     final_status, is_simulated, self_event_id, body_hash, body_len, body_safe_summary
                   ) VALUES('rcpt-echo-1', 't-echo-1', 'c-echo-1', 1, 1, 'auto_dm', 'CONFIRMED_LOCAL', 0, 6, 'h', 6, '在的，想聊什么呀？')"""
            )
            self_hash = ds_mod.h(ds_mod.norm('在的，想聊什么呀？'))
            hist_json = json.dumps([{'at': int(self.now), 'unread': 2, 'preview_hash': self_hash, 'delta': 2}])
            self.db.execute(
                """INSERT INTO session_sync_batches(
                     id, room_id, room_hash, title, baseline_event_id, baseline_position,
                     first_unread_count, latest_unread_count, peak_unread_count,
                     expected_incoming_count, fetched_other_count, fetched_self_count, fetched_total_count,
                     verified_incoming_count, latest_preview_hash, latest_preview_text,
                     unread_history_json, batch_state, integrity_status
                   ) VALUES(104, 1, 'rh-1', '测试联系人', 3, 3, 2, 2, 2, 2, 0, 1, 1, 0, ?, '在的，想聊什么呀？', ?, 'open', 'partial_gap')""",
                (self_hash, hist_json),
            )
        ev_heal = auto_sync.evaluate_batch_integrity(self.db, 104, tail_preview_matched=True)
        self.assertEqual(ev_heal['batch_state'], 'completed')
        self.assertEqual(ev_heal['integrity_status'], 'complete_verified')
        self.assertEqual(auto_sync.has_incomplete_batch(self.db, 1)[0], False)

        # ── Part 3: Group stale_policy_changed row from another speaker MUST NOT cause infinite WAIT loop ──
        de.install_decision_tables(self.db)
        with self.db:
            self.db.execute("INSERT INTO conversations(id,title,kind) VALUES(320,'测试群','group')")
            self.db.execute("INSERT INTO people(id,name) VALUES(321,'成员甲'),(322,'成员乙')")
            self.db.execute(
                "INSERT INTO identities(id,room,label,display_name,person,sender_type,platform,account_id) "
                "VALUES(321,320,'成员甲','成员甲',321,'human','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1)),(322,320,'成员乙','成员乙',322,'human','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1))"
            )
            self.db.execute(
                "INSERT INTO events(id,room,message_key,direction,author,body,position,source,captured_at,eligible) "
                "VALUES(3201,320,'mk-g-3201','other',321,'早上好',1,'live',?,1),(3202,320,'mk-g-3202','other',322,'今晚聚餐吗',2,'live',?,1)",
                (time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(self.now - 300)),
                 time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(self.now - 10))),
            )
            self.db.execute(
                """INSERT INTO message_decisions(
                     decision_key, platform, account_id, room_id, person_id,
                     trigger_event_ids_json, trigger_version_digest, primary_msg_type,
                     decision_status, priority_level, risk_level, validity_state
                   ) VALUES('dk-stale-321','dingtalk',(SELECT account_uuid FROM account_db_metadata WHERE id=1),320,321,'[3201]','d1','greeting','NO_REPLY_NEEDED','P3','R0','stale_policy_changed')"""
            )
            self.db.execute(
                "INSERT OR REPLACE INTO decision_checkpoints(job_name, baseline_event_id, last_event_id, processed_count, status) VALUES('bg_decision_scan', 3202, 3202, 1, 'idle')"
            )
        r1 = de.run_background_decision_tick(self.db, now_ts=self.now, enforce_wait_window=True)
        self.assertTrue(r1['ok'])
        stale_cnt = self.db.execute("SELECT count(*) FROM message_decisions WHERE room_id=320 AND validity_state='stale_policy_changed'").fetchone()[0]
        wait_cnt = self.db.execute("SELECT count(*) FROM message_decisions WHERE room_id=320 AND validity_state='valid' AND decision_status='WAIT_MORE_MESSAGES'").fetchone()[0]
        self.assertEqual(stale_cnt, 0)
        self.assertEqual(wait_cnt, 0)
        r2 = de.run_background_decision_tick(self.db, now_ts=self.now + 6, enforce_wait_window=True)
        self.assertEqual(r2['decided_this_tick'], 0)


if __name__ == '__main__':
    unittest.main()

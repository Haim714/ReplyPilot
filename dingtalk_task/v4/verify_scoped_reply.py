"""Offline only: synthetic database, synthetic billing record, simulated adapter."""
import tempfile
import time
import unittest
from unittest.mock import patch

import scoped_reply as ack
import verify_phase5_r1 as fixture


class Scoped(unittest.TestCase):
    def setUp(self):
        import test_account_fixture as taf
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self._acct_env = taf.IsolatedAccountEnv(td.name + '/acct_root')
        self.addCleanup(self._acct_env.cleanup)
        self._test_account_uuid = self._acct_env.account_uuid
        db, self.path = fixture._make_db(
            str(self._acct_env.db_path.parent),
            self._acct_env.db_path.name,
            account_uuid=self._acct_env.account_uuid,
            storage_uuid=self._acct_env.storage_uuid,
        )
        self.db = db
        self.addCleanup(db.close)
        self.adapter = ack.adapters.SimulationAdapter(db=db, active_room_id=1)
        adapter = patch.object(ack, '_LiveAdapter', return_value=self.adapter)
        adapter.start()
        self.addCleanup(adapter.stop)
        ack.reply_policy.set_room_execution_policy(db, 1, mode='allow_low_risk_auto_reply', room_kind='direct')
        ack.reply_policy.set_contact_execution_policy(db, 2, allow_auto_reply=True, require_manual_review=False)
        ack.executor.rotate_boot_session_on_restart(db)
        fixture._add_ev(db, 1, 1, 10, 'self', '早上好', 1)
        with patch('time.time', return_value=time.time()-5):
            epoch = ack.inbox.set_consent(db, True)['epoch']
            self.assertEqual(ack.configure(db, 1, 2, minutes=10, confirmed=True), 'verified_authorized_pair_required')
            ack.executor.save_real_send_policy(db, {'real_send_authorized_contacts':[2]})
            self.assertEqual(ack.configure(db, 1, 2, minutes=10), 'explicit_grant_required')
            self.assertEqual(ack.configure(db, 1, 2, minutes=10, confirmed=True), 'enabled_future_only')
        fixture._add_ev(db, 2, 1, 11, 'other', '测试通知，收到请回复。', 2)
        with db:
            db.execute('''INSERT INTO message_decisions(id,room_id,person_id,trigger_event_ids_json,
                validity_state,needs_reply,allow_draft,allow_cloud_analysis,auto_reply_candidate,require_manual_review,
                risk_level,has_work_item) VALUES(1,1,2,'[2]','valid',1,1,1,1,0,'R1',0)''')
            db.execute('''INSERT INTO ai_reply_drafts(id,room_id,person_id,original_text,edited_text,
                trigger_event_ids_json,risk_level,risk_codes_json,trigger_body_digest,model_name,base_url,request_key)
                SELECT 1,1,2,'收到。','收到。','[2]','low','[]',?,model,endpoint,'fixture' FROM inbox_draft_consent''',
                (ack.ai._compute_events_digest(db, [2]),))
            db.execute("INSERT INTO ai_cost_usage(request_key,room_id,person_id,day_str,month_str) VALUES('fixture',1,2,'x','x')")
            db.execute("INSERT INTO inbox_draft_jobs VALUES(2,1,'[2]','current',?,'draft_ready',1,'1',0,?)",(time.time(),epoch))
        self.h = dict(active_room_id=1, account_id=self._test_account_uuid, window_bound=True, session_verified=True,
            live_account_verified=True, storage_ok=True, bottom_evidence_trusted=True, window_number=101,
            dingtalk_pid=9001, chat_window_count=1, _live_account_read_at=time.time(), user_typing=False,
            ime_composing=False, latest_db_event_id=2, visible_tail_event_id=2, window_mode_7='background_visible')

    def test_covered_one_shot(self):
        self.h['window_mode_7']='background_occluded'
        ack.tick(self.db,self.h);ack.tick(self.db,self.h)
        self.assertEqual(self.adapter.submit_calls,1)
        self.assertEqual(self.adapter.real_messages_sent,0)

    def test_covered_refuses_unsafe_states(self):
        for mode in ('app_hidden','window_minimized','foreground_visible','other_space','unknown'):
            self.assertEqual(ack.tick(self.db,dict(self.h,window_mode_7=mode)),'waiting_verified_window')
        for field,value in [('user_typing',True),('ime_composing',True),('window_bound',False),
                            ('chat_window_count',2),('live_account_verified',False),('bottom_evidence_trusted',False)]:
            h=dict(self.h,window_mode_7='background_occluded');h[field]=value
            self.assertEqual(ack.tick(self.db,h),'waiting_verified_window')
        self.assertEqual(self.adapter.submit_calls,0)

    def test_preflight_no_claim(self):
        with patch.object(self.adapter,'is_simulator',False), patch.object(self.adapter,'validate_target',return_value={'ok':False}):
            self.assertEqual(ack.tick(self.db,self.h),'waiting_safe_target')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM ack_claims').fetchone()[0],0)
        ack.tick(self.db,self.h)
        self.assertEqual(self.adapter.submit_calls,1)

    def test_single_submit(self):
        with patch.object(ack, 'bound', wraps=ack.bound) as gates:
            status = ack.tick(self.db, self.h)
            self.assertEqual(self.adapter.submit_calls, 1, status)
            self.assertEqual(gates.call_count, 2)
        ack.tick(self.db, self.h)
        self.assertEqual(self.adapter.submit_calls, 1)
        self.assertEqual(self.adapter.real_messages_sent, 0)
        receipt = self.db.execute('SELECT reply_kind,is_simulated FROM real_send_receipts').fetchone()
        self.assertEqual(tuple(receipt), ('scoped_ack',1))

    def test_async_receipt_does_not_block_reader(self):
        import threading
        started, release = threading.Event(), threading.Event()
        def simulated(db, item):
            adapter = ack.adapters.SimulationAdapter(db=db, active_room_id=1)
            verify = adapter.verify_outgoing_message
            def wait_for_listener(*args):
                started.set()
                release.wait(3)
                return verify(*args)
            adapter.verify_outgoing_message = wait_for_listener
            return adapter
        with patch.object(ack, '_LiveAdapter', side_effect=simulated):
            self.assertEqual(ack.tick(self.db,self.h,dispatch=True),'send_in_progress')
            try:
                self.assertTrue(started.wait(3))
                self.assertTrue(ack.busy())
                with self.db:
                    self.db.execute('UPDATE events SET eligible=eligible WHERE id=1')
            finally:
                release.set()
                ack._sender.join(4)
        self.assertFalse(ack.busy())
        self.assertEqual(self.db.execute('SELECT final_status,is_simulated FROM real_send_receipts').fetchall(),
                         [('CONFIRMED_LOCAL',1)])

    def test_policy_read_keeps_lock(self):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            ack.reply_policy.get_global_execution_policy(self.db)
            self.assertTrue(self.db.in_transaction)
            self.assertIsNotNone(ack.candidate(self.db, 1, time.time()))
            self.assertTrue(self.db.in_transaction)

    def test_revoke_midflight(self):
        prepare = self.adapter.prepare_message
        def revoke(*args):
            result = prepare(*args)
            ack.configure(self.db, 1, 2)
            return result
        self.adapter.prepare_message = revoke
        ack.tick(self.db, self.h)
        self.assertEqual(self.adapter.prepare_calls, 1)
        self.assertEqual(self.adapter.submit_calls, 0)

    def test_self_reply_midflight(self):
        prepare = self.adapter.prepare_message
        def replied(*args):
            result = prepare(*args)
            fixture._add_ev(self.db, 3, 1, 10, 'self', '已阅', 3)
            return result
        self.adapter.prepare_message = replied
        ack.tick(self.db, self.h)
        self.assertEqual(self.adapter.prepare_calls, 1)
        self.assertEqual(self.adapter.submit_calls, 0)

    def test_switch_midflight(self):
        self.adapter.anomalies['room_switched_after_write'] = True
        ack.tick(self.db, self.h)
        self.assertEqual(self.adapter.prepare_calls, 1)
        self.assertEqual(self.adapter.submit_calls, 0)

    def test_hard_blocks(self):
        for change in ("UPDATE conversations SET kind='group'", "UPDATE people SET identity_status='unverified'",
                'UPDATE ai_reply_drafts SET user_edited=1', 'UPDATE ai_reply_drafts SET is_mock=1',
                "UPDATE ai_reply_drafts SET edited_text='可以',original_text='可以'",
                "UPDATE message_decisions SET risk_level='R2'", "UPDATE ai_reply_drafts SET risk_level='high'",'DELETE FROM ai_cost_usage',
                "UPDATE events SET source='history',eligible=0", 'UPDATE ack_grants SET floor=2',
                'UPDATE inbox_draft_consent SET enabled=0','UPDATE ack_grants SET expires=1'):
            with self.subTest(change=change):
                try:
                    self.db.execute(change)
                    self.assertIsNone(ack.candidate(self.db,1,time.time()), change)
                finally:
                    self.db.rollback()

    def test_restart_invalidates(self):
        ack.executor.rotate_boot_session_on_restart(self.db)
        self.assertEqual(ack.tick(self.db, self.h),'inactive')
        self.assertEqual(self.adapter.prepare_calls, 0)

    def _test_grant(self):
        db = self.db
        ack.executor.save_real_send_policy(db, {'real_send_authorized_contacts':[]})
        proof = ack.executor.create_manual_confirmation(db, room_id=1, person_id=2,
            body='早上好',mode='single_test')['confirmation']
        with db:
            db.execute("UPDATE real_send_authorizations SET status='consumed',use_count=1,consumed_task_id='test'")
            db.execute('''INSERT INTO real_send_receipts(receipt_id,task_id,confirmation_id,room_id,person_id,
                account_id,body_hash,reply_kind,final_status,platform_message_key,self_event_id,is_simulated)
                VALUES('fixture','test',?,1,2,?,?,'single_test','CONFIRMED_LOCAL','mk_1_1',1,0)''',
                (proof['confirmation_id'],self._test_account_uuid,proof['body_hash']))
            db.execute("UPDATE conversations SET identity_status='inferred' WHERE id=1")
            db.execute("UPDATE people SET identity_status='unverified',kind='human' WHERE id=2")
        with patch('time.time',return_value=time.time()-3):
            self.assertEqual(ack.configure(db,1,2,minutes=60,confirmed=True,test_receipt=1,dingtalk_pid=9001),
                             'enabled_future_only')
        return [['mk_1_1','self','','早上好'],['mk_1_2','other','','测试通知，收到请回复。']]

    def test_test_pair_needs_overlap(self):
        rows=self._test_grant()
        def observe():
            ack.observe_baseline(self.db,self.h,'测试联系人甲',rows)
            return self.db.execute('SELECT baseline FROM ack_test_pairs').fetchone()[0]
        rows[0][0]='different'
        self.assertIsNone(observe())
        rows[0][0]='mk_1_1'
        self.h['dingtalk_pid']=9002
        self.assertIsNone(observe())
        self.h['dingtalk_pid']=9001
        self.assertEqual(observe(),2)
        self.assertIsNone(ack.candidate(self.db,1,time.time()))
        self.assertEqual(ack.executor.get_real_send_policy(self.db)['real_send_authorized_contacts'],[])
        self.assertEqual(self.adapter.prepare_calls,0)

    def test_test_pair_only_new_events(self):
        rows=self._test_grant()
        ack.observe_baseline(self.db,self.h,'测试联系人甲',rows)
        fixture._add_ev(self.db,3,1,11,'other','例行通知：请回复一下收到。',3)
        with self.db:
            self.db.execute("UPDATE events SET source='snapshot',eligible=0 WHERE id=3")
            self.db.execute("CREATE TABLE IF NOT EXISTS capture_links(snapshot_id INTEGER,event_id INTEGER,row_index INTEGER,method TEXT)")
            self.db.execute("INSERT INTO snapshots(id,room,digest,batch,status) VALUES(1,1,'a','[]','saved'),(2,1,'b','[]','saved')")
            self.db.execute("INSERT INTO capture_links(snapshot_id,event_id,row_index,method) VALUES(1,2,0,'fixture'),(2,2,0,'fixture'),(2,3,1,'fixture')")
            self.db.execute("UPDATE inbox_draft_jobs SET tail=3,event_ids='[3]',created=?",(time.time(),))
            self.db.execute("UPDATE message_decisions SET trigger_event_ids_json='[3]'")
            self.db.execute("UPDATE ai_reply_drafts SET trigger_event_ids_json='[3]',trigger_body_digest=?",
                            (ack.ai._compute_events_digest(self.db,[3]),))
        self.h.update(latest_db_event_id=3,visible_tail_event_id=3)
        for sql in ("DELETE FROM capture_links WHERE snapshot_id=1", "UPDATE snapshots SET status='pending'",
                    "UPDATE real_send_receipts SET is_simulated=1", "UPDATE real_send_receipts SET anomaly=1",
                    "UPDATE identities SET person=3 WHERE id=11", "UPDATE conversations SET kind='group'",
                    "UPDATE conversations SET title='测试联系人甲' WHERE id=2", "UPDATE events SET body='变化' WHERE id=1"):
            with self.subTest(change=sql):
                try:
                    self.db.execute(sql)
                    self.assertIsNone(ack.candidate(self.db,1,time.time()))
                finally:
                    self.db.rollback()
        status=ack.tick(self.db,self.h)
        self.assertEqual(self.adapter.submit_calls,1,status)
        self.assertEqual(self.adapter.real_messages_sent,0)

    def test_notice_request(self):
        def classify(body):
            return ack.de.classify_message_batch(self.db,1,[dict(body=body,sender_type='human',direction='other')],
                                                 room_kind='direct')['primary_msg_type']
        self.assertEqual(classify('例行通知：请回复一下收到。'),'general_inquiry')
        self.assertEqual(classify('收到后请回复收到。'),'general_inquiry')
        for prefix in ('麻烦请','麻烦你','麻烦您'):
            self.assertEqual(classify(prefix+'回复收到。'),'general_inquiry')
            for extra in ('不要回复收到','转账再回复收到','回复收到即同意合同','回复收到，明天一定办好'):
                self.assertFalse(ack.de.RECEIPT_REQUEST_RE.fullmatch(prefix+extra))
        self.assertEqual(classify('测试通知，无需回复。'),'info_notice')
        for text in ('收到','通知，收到请回复收到，代表同意合同。','通知，无需回复收到','请转账，再回复收到'):
            self.assertFalse(ack.de.RECEIPT_REQUEST_RE.fullmatch(text))

    def test_isolated_history_only(self):
        import sqlite3
        db=sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE session_sync_batches(id,room_id,batch_state,is_initial_sync,history_isolated,integrity_status)')
        db.execute("INSERT INTO session_sync_batches VALUES(1,1,'partial_gap',1,1,'initial_boundary_unverified')")
        cols={r[1] for r in db.execute('PRAGMA table_info(session_sync_batches)')}
        self.assertIsNone(ack.de.blocking_sync_batch(db,1,cols,'batch_state'))
        for expr in ("is_initial_sync=0","history_isolated=0","integrity_status='snapshot_gap'","batch_state='open'"):
            db.execute('SAVEPOINT t')
            db.execute('UPDATE session_sync_batches SET '+expr)
            self.assertIsNotNone(ack.de.blocking_sync_batch(db,1,cols,'batch_state'))
            db.execute('ROLLBACK TO t')

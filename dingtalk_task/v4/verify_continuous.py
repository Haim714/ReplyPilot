"""Synthetic turns only. The send adapter is always a simulator."""
import json
import unittest
from unittest.mock import patch

import background_sync as bg
import conversation_guard as guard
import desk_rules
import draft_session
import passive_baseline
import scoped_reply as sr
import self_badge
import verify_badge_carry as badge
import verify_personal_rules as personal


class Turns(unittest.TestCase):
    setUp=personal.Personal.setUp
    natural=personal.Personal.natural
    add=personal.Personal.add
    runjob=personal.Personal.runjob

    def sent(self,n,ids,t=12):
        self.add(n,'什么事呀？',t,10)
        with self.db:
            self.db.execute('''INSERT INTO real_send_receipts(receipt_id,task_id,confirmation_id,room_id,person_id,
                body_hash,reply_kind,final_status,platform_message_key,self_event_id,is_simulated,
                submitted_at_ts,trigger_event_ids_json,context_version)
                SELECT ?,?,?,1,2,?,'scoped_ack','CONFIRMED_LOCAL',?,?,0,?,?,grant_id FROM ack_grants WHERE room=1''',
                (str(n),'ack-'+str(n),'test-'+str(n),sr.adapters.message_text_hash('什么事呀？'),
                 'mk_1_'+str(n),n,self.now+t,json.dumps(ids)))

    def reason(self,ids,t=30,task=''):
        return guard.check(self.db,1,2,ids,self.now+t,task=task)

    def test_second_turn_simulated_end_to_end(self):
        self.natural(True);self.sent(5,[3,4]);job=self.add(6,'在吗？',18)
        with self.db:
            self.db.execute("UPDATE events SET source='snapshot',eligible=0 WHERE id IN (5,6)")
            self.db.execute("INSERT INTO snapshots(id,room,digest,batch,status,captured_at) SELECT 3,1,'c','[]','saved',captured_at FROM events WHERE id=5")
            self.db.execute("INSERT INTO snapshots(id,room,digest,batch,status,captured_at) SELECT 4,1,'d','[]','saved',captured_at FROM events WHERE id=6")
            self.db.execute("INSERT INTO capture_links(snapshot_id,event_id,row_index,method) VALUES(3,4,0,'x'),(3,5,1,'x'),(4,5,0,'x'),(4,6,1,'x')")
            self.db.execute("UPDATE inbox_draft_jobs SET status='draft_ready',decision_id=1,draft_id='1' WHERE tail=6")
            self.db.execute('UPDATE message_decisions SET trigger_event_ids_json=?',(job[2],))
            self.db.execute('UPDATE ai_reply_drafts SET trigger_event_ids_json=?,trigger_body_digest=?',
                (job[2],sr.ai._compute_events_digest(self.db,[6])))
        self.h.update(latest_db_event_id=6,visible_tail_event_id=6,_live_account_read_at=self.now+30)
        with patch('time.time',return_value=self.now+30):
            self.assertEqual(sr.candidate(self.db,1,self.now+30)['trigger_event_ids'],[6])
            self.assertIn('草稿已生成',desk_rules.turn_label(self.db,1,2,self.now+30))
            first=sr.tick(self.db,self.h);sr.tick(self.db,self.h)
            self.assertEqual(self.adapter.submit_calls,1,first)
            self.assertEqual(self.adapter.real_messages_sent,0)

    def test_overlap_different_grant(self):
        self.natural();self.sent(5,[3,4]);self.add(6,'在吗？',18)
        with self.db:self.db.execute("UPDATE real_send_receipts SET context_version='older'")
        self.assertEqual(self.reason([3,6],900),'turn_duplicate')
        self.assertEqual(self.reason([6]),'')

    def test_new_message_during_prepare(self):
        self.natural()
        prepare=self.adapter.prepare_message
        def incoming(*args):
            ready=prepare(*args)
            personal.fixture.fixture._add_ev(self.db,5,1,11,'other','你好',5)
            return ready
        self.adapter.prepare_message=incoming
        with patch('time.time',return_value=self.now+12):sr.tick(self.db,self.h)
        self.assertEqual(self.adapter.prepare_calls,1)
        self.assertEqual(self.adapter.submit_calls,0)

    def test_claim_before_any_receipt(self):
        self.natural()
        with self.db:self.db.execute("INSERT INTO ack_claims VALUES(4,'old','task',1,'claimed')")
        self.assertEqual(self.reason([3,6]),'turn_duplicate')
        self.assertEqual(self.reason([3,4],task='other'),'turn_duplicate')
        self.assertEqual(self.reason([3,4],task='task'),'')

    def test_fail_closed(self):
        self.natural();self.sent(5,[3,4]);self.add(6,'在吗？',18)
        for change in ("final_status='OUTCOME_UNKNOWN'",'needs_manual_check=1','anomaly=1',
                       'person_id=3','self_event_id=NULL',"body_hash='bad'","platform_message_key='bad'"):
            self.db.execute('SAVEPOINT changed')
            self.db.execute('UPDATE real_send_receipts SET '+change)
            self.assertEqual(self.reason([6],900),'turn_unconfirmed',change)
            self.db.execute('ROLLBACK TO changed');self.db.execute('RELEASE changed')
        with self.db:self.db.execute("UPDATE real_send_receipts SET final_status='CANCELLED',anomaly=1")
        self.assertEqual(self.reason([6]),'')

    def test_inflight(self):
        self.natural();self.sent(5,[3,4]);self.add(6,'在吗？',18)
        for state in ('PREPARING','PREPARED','SUBMITTING'):
            with self.db:self.db.execute('UPDATE real_send_receipts SET final_status=?',(state,))
            self.assertEqual(self.reason([6]),'turn_busy')
            self.assertEqual(self.reason([3,4],task='ack-5'),'')

    def test_same_text_new_id_then_loop_without_count_cap(self):
        self.natural();self.sent(5,[4]);self.add(6,'在吗？',18)
        self.assertEqual(self.reason([6]),'')
        self.sent(7,[6],26);job=self.add(8,'在吗？',29)
        self.assertEqual(self.reason([8]),'turn_loop')
        self.assertEqual(self.runjob(job,40),'turn_loop')
        self.assertEqual(self.reason([8],180),'')
        self.sent(9,[8],42);self.add(10,'你好',50)
        self.assertEqual(self.reason([10],60),'')
        self.assertEqual(self.reason([10],700),'')

    def test_review_not_duplicated(self):
        self.natural();self.sent(5,[3,4]);job=self.add(6,'转账',20)
        self.assertEqual(self.runjob(job,30),'manual_review')
        self.assertEqual(self.runjob(self.add(7,'你好',40),50),'turn_prior_review')
        self.assertEqual(self.db.execute('SELECT count(*) FROM inbox_review').fetchone()[0],1)

    def expand(self):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            sr.dm.expand_current(self.db,1,2,11,sr.dm.get(self.db,1)['grant_id'],confirmed=True)

    def test_fourth_turn_independent_of_dialogue_scope(self):
        self.natural();self.expand();self.sent(5,[3,4])
        self.add(6,'在吗？',18);self.sent(7,[6],26);self.add(8,'你好',30);self.sent(9,[8],42)
        self.add(10,'能介绍一下流程吗？',50)
        self.assertEqual(self.reason([10],60),'')
        self.assertIsNone(sr.dm.expanded(self.db,1,2,[4]))
        self.assertIsNone(sr.dm.expanded(self.db,1,3,[10]))
        with self.db:self.db.execute("UPDATE dm_preferences SET revision='new'")
        self.assertIsNone(sr.dm.expanded(self.db,1,2,[10]))
        self.assertEqual(self.reason([10],60),'')

    def test_direct_repeated_turns_still_honor_global_budget(self):
        self.natural();self.sent(5,[3,4])
        for n in range(6,20,2):
            self.add(n,'你好'+str(n),n*5)
            self.assertEqual(self.reason([n],n*5+1),'')
            self.sent(n+1,[n],n*5+2)
        self.add(20,'最后一条',100)
        self.assertEqual(self.reason([20],101),'')
        guard.reply_policy.save_global_execution_policy(self.db,{'rate_limits':{'global_hour_max':8}})
        self.assertEqual(self.reason([20],101),'turn_limit')

    def test_dialogue_pipeline(self):
        self.natural(True);self.expand();self.sent(5,[3,4]);job=self.add(6,'想聊聊这份材料',18)
        with self.db:
            self.db.execute("UPDATE events SET source='snapshot',eligible=0 WHERE id IN (5,6)")
            self.db.execute("INSERT INTO snapshots(id,room,digest,batch,status,captured_at) SELECT 3,1,'c','[]','saved',captured_at FROM events WHERE id=5")
            self.db.execute("INSERT INTO snapshots(id,room,digest,batch,status,captured_at) SELECT 4,1,'d','[]','saved',captured_at FROM events WHERE id=6")
            self.db.execute("INSERT INTO capture_links(snapshot_id,event_id,row_index,method) VALUES(3,4,0,'x'),(3,5,1,'x'),(4,5,0,'x'),(4,6,1,'x')")
        mock=sr.ai._mock_rule_analyzer
        def answer(*args,**kwargs):
            data=mock(*args,**kwargs);data['draft_text']='你更想讨论材料的内容还是格式？';return data
        with patch.object(sr.ai,'_mock_rule_analyzer',side_effect=answer):
            self.assertEqual(self.runjob(job,40),'mock_draft')
        did,draft=self.db.execute('SELECT decision_id,draft_id FROM inbox_draft_jobs WHERE tail=6').fetchone()
        level,auto,manual=self.db.execute('SELECT risk_level,auto_reply_candidate,require_manual_review FROM message_decisions WHERE id=?',(did,)).fetchone()
        self.assertEqual((level,auto,manual),('R2',1,0))
        output,codes=self.db.execute('SELECT risk_level,risk_codes_json FROM ai_reply_drafts WHERE id=?',(draft,)).fetchone()
        self.assertTrue(sr.dm.draft_allowed(self.db,1,2,[6],did,level,output,codes),codes)
        self.assertFalse(sr.dm.draft_allowed(self.db,1,2,[6],did,level,'high','["private_content_leaked"]'))
        with self.db:
            self.db.execute("UPDATE inbox_draft_jobs SET status='draft_ready' WHERE tail=6")
            self.db.execute("UPDATE ai_reply_drafts SET is_mock=0,request_key='fixture' WHERE id=?",(draft,))
        # Build 4076: Approved R2 daily discussion ('想聊聊这份材料') now resolves cleanly to 'medium' (not 'high')
        # so it passes auto-send directly, while an explicit 'high' draft STILL NEVER enters auto-send!
        self.assertIn(output, ('low', 'medium'), f'Approved R2 discussion draft should not inflate to high: {output} {codes}')
        self.assertIsNotNone(sr.candidate(self.db,1,self.now+41))
        with self.db:
            self.db.execute("UPDATE ai_reply_drafts SET risk_level='high' WHERE id=?",(draft,))
        self.assertIsNone(sr.candidate(self.db,1,self.now+41))
        with self.db:
            self.db.execute("UPDATE ai_reply_drafts SET risk_level='medium', risk_codes_json='[]' WHERE id=?",(draft,))
        self.assertIsNotNone(sr.candidate(self.db,1,self.now+41))
        with self.db:self.db.execute("UPDATE decision_risks SET risk_code='sync_incomplete_or_gap' WHERE decision_id=?",(did,))
        self.assertIsNone(sr.candidate(self.db,1,self.now+41))

    def test_dialogue_preserves_review(self):
        self.natural()
        with self.db:self.db.execute("INSERT INTO inbox_review VALUES(4,1,'changed',1,NULL)")
        self.expand(); self.assertFalse(sr.dm.prior_review(self.db,1,-1))
        with self.db:self.db.execute("UPDATE inbox_review SET reason='finance'")
        self.assertTrue(sr.dm.prior_review(self.db,1,-1))
        for answer in ('我同意。','保证明天完成','我会负责这个项目','密码是1234'):
            self.assertFalse(sr.dm.permits(['这份资料呢'],answer,'natural',dialogue=True))

    def test_extend_waiting_suffix(self):
        self.natural();self.sent(5,[3,4]);scope=(1,2,'g',1,2)
        for i in (6,7):personal.fixture.fixture._add_ev(self.db,i,1,11,'other','你好',i)
        pending=(1,6,self.now,5,(6,),101,9001,scope)
        h=dict(self.h,visible_tail_event_id=7,latest_db_event_id=7,draft_access='ready')
        def extend(h,t=10):return bg.continue_suffix(self.db,h,pending,1,6,[7],True,self.now+t)
        with patch.object(draft_session,'binding',return_value=scope):
            self.assertEqual(extend(h)[4],(6,7))
            self.assertIsNone(extend(h,46))
            self.assertIsNone(extend(dict(h,window_number=102)))
            self.assertIsNone(extend(dict(h,session_verified=False)))
            with self.db:self.db.execute("UPDATE events SET direction='self',eligible=0 WHERE id=7")
            self.assertIsNone(extend(h))

    def test_relay(self):
        self.natural(True);self.sent(5,[3,4])
        scope=draft_session.binding(self.db)
        with self.db:
            self.db.execute("INSERT INTO ack_claims SELECT 4,grant_id,'ack-5',1,'CONFIRMED_LOCAL' FROM ack_grants")
            self.db.execute("INSERT INTO snapshots(id,room,digest,batch,status,captured_at) VALUES(3,1,'c','[]','saved',datetime('now','-60 seconds'))")
            self.db.execute("INSERT INTO capture_links(snapshot_id,event_id,row_index,method) VALUES(3,4,0,'x'),(3,5,1,'x')")
        h=dict(self.h,visible_tail_event_id=5,latest_db_event_id=5,draft_access='ready',heartbeat=self.now)
        with patch.object(passive_baseline.listener_service,'STOP') as stop:
            stop.exists.return_value=False
            self.assertEqual(passive_baseline._prior(self.db,scope,h),(3,[4,5]))
            with self.db:self.db.execute('UPDATE real_send_receipts SET anomaly=1 WHERE self_event_id=5')
            self.assertNotEqual(passive_baseline._prior(self.db,scope,h),(3,[4,5]))


class Badge(unittest.TestCase):
    setUp=badge.Carry.setUp
    observe=badge.Carry.observe

    def test_first_anchor(self):
        self.observe(2,2)
        def proof():return self_badge._initial_carry(self.db,2,1,1,101)
        self.assertEqual(proof(),dict(carried=0,new=1,current_preview=2,current_snapshot=2))
        for change in ('has_gap=1','expected_incoming_count=2','history_backfill_count=1','verified_incoming_count=0'):
            self.db.execute('SAVEPOINT changed');self.db.execute('UPDATE session_sync_batches SET '+change+' WHERE id=1')
            self.assertIsNone(proof());self.db.execute('ROLLBACK TO changed');self.db.execute('RELEASE changed')
        with self.db:self.db.execute('DELETE FROM capture_links WHERE event_id=101')
        self.assertIsNone(proof())

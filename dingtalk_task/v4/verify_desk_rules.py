import time,unittest
from unittest.mock import patch
import personal_rules as dm, scoped_reply as sr,desk_rules as desk,verify_scoped_reply as fixture
class Desk(unittest.TestCase):
    def setUp(self):fixture.Scoped.setUp(self)
    def grant(self,**opt):
        return sr.configure(self.db,1,2,confirmed=True,minutes=60,natural_author=11,confirm_natural=True,persistent=True,**opt)
    def test_restart(self):
        self.assertEqual(self.grant(),'enabled_future_only');self.assertTrue(dm.plan(self.db,1)[1]);self.assertIsNone(dm.plan(self.db,2));sr.executor.rotate_boot_session_on_restart(self.db);self.assertTrue(sr.active(self.db));self.assertIsNone(sr.candidate(self.db,1,time.time()));desk.act(self.db,{'action':'stopAll'});sr.executor.rotate_boot_session_on_restart(self.db);self.assertFalse(sr.active(self.db))
    def test_time(self):
        self.assertEqual(self.grant(hours=('25:10','01:00')),'invalid_hours');self.assertEqual(self.grant(hours=('21:00','05:00')),'enabled_future_only')
        for hour,ok in [(21,True),(4,True),(5,False),(14,False)]:self.assertEqual(dm.in_hours(self.db,1,time.mktime((2026,12,20,hour,0,0,0,0,-1))),ok)
    def test_off(self):
        self.grant();sr.configure(self.db,1,2);sr.executor.rotate_boot_session_on_restart(self.db);self.assertFalse(sr.active(self.db))
    def greeting_reviews(self):
        self.assertEqual(self.grant(),'enabled_future_only')
        for n in (3,4):
            fixture.fixture._add_ev(self.db,n,1,11,'other','在吗？',n)
            with self.db:
                self.db.execute("INSERT INTO inbox_draft_jobs SELECT ?,1,?,'current',0,'manual_review',NULL,NULL,0,epoch FROM inbox_draft_consent",(n,f'[{n}]'))
                self.db.execute('INSERT INTO dm_job_rules SELECT ?,revision,1,2 FROM dm_preferences WHERE room=1',(n,))
                self.db.execute('INSERT INTO inbox_review VALUES(?,1,?,?,NULL)',(n,'output' if n==3 else 'prior',n))
        return desk.review_groups(self.db)[0]['selection']

    def test_explicit_review_group(self):
        selection=self.greeting_reviews()
        self.assertEqual(selection,'group:1:3,4')
        self.assertTrue(dm.prior_review(self.db,1,-1))
        with self.assertRaises(ValueError):desk.handle_review(self.db,3)
        self.assertIn('2 条',desk.act(self.db,dict(action='handled',tail=selection)))
        self.assertFalse(dm.prior_review(self.db,1,-1))
        self.assertEqual(self.db.execute("SELECT count(*) FROM inbox_draft_jobs WHERE status='manual_review'").fetchone()[0],2)
        with self.assertRaises(ValueError):desk.handle_review(self.db,selection)

    def test_review_group_revalidated(self):
        selection=self.greeting_reviews()
        for sql in ["UPDATE events SET body='请转账' WHERE id=4", "UPDATE events SET author=10 WHERE id=4",
                    "UPDATE inbox_review SET reason='finance' WHERE tail=3", "UPDATE inbox_review SET opened=9999 WHERE tail=4",
                    "UPDATE dm_job_rules SET revision='old' WHERE tail=4", "UPDATE inbox_draft_jobs SET event_ids='[3,4]' WHERE tail=4"]:
            self.db.execute('SAVEPOINT changed')
            self.db.execute(sql)
            self.assertEqual(len(desk.review_groups(self.db)),2,sql)
            self.db.execute('ROLLBACK TO changed');self.db.execute('RELEASE changed')
        with self.db:self.db.execute("UPDATE inbox_review SET reason='finance' WHERE tail=3")
        with self.assertRaises(ValueError):desk.handle_review(self.db,selection)
        self.assertEqual(self.db.execute('SELECT count(*) FROM inbox_review WHERE handled IS NULL').fetchone()[0],2)
    def test_consent(self):
        self.grant();sr.inbox.set_consent(self.db,False);sr.executor.rotate_boot_session_on_restart(self.db);self.assertFalse(sr.active(self.db))
    def test_pinned_restart(self):
        rows=fixture.Scoped._test_grant(self);self.assertEqual(self.grant(test_receipt=1,dingtalk_pid=9001),'enabled_future_only');sr.observe_baseline(self.db,self.h,'测试联系人甲',rows);self.assertTrue(desk.draft_session.binding(self.db));sr.executor.rotate_boot_session_on_restart(self.db);self.assertIsNone(desk.draft_session.binding(self.db));self.assertTrue(sr.active(self.db));sr.observe_baseline(self.db,self.h,'测试联系人甲',rows);self.assertTrue(desk.draft_session.binding(self.db))

    def test_receipt_status_scope(self):
        sr.tick(self.db,self.h)
        self.assertEqual(self.adapter.submit_calls,1)
        grant=self.db.execute('SELECT grant_id FROM ack_grants WHERE room=1').fetchone()[0]
        self.assertFalse(desk.last_send(self.db,1,2,grant))
        with self.db:
            self.db.execute("UPDATE real_send_receipts SET is_simulated=0,final_status='BLOCKED',submitted_at_ts=NULL,self_event_id=NULL,anomaly_reason='window_occluded',needs_manual_check=0")
            self.assertIn('窗口遮挡，未发送',desk.last_send(self.db,1,2,grant))
            self.assertFalse(desk.last_send(self.db,1,2,'previous'))
            self.assertFalse(desk.last_send(self.db,1,3,grant))
            self.assertFalse(desk.last_send(self.db,2,2,grant))
            self.db.execute("UPDATE real_send_receipts SET submitted_at_ts=1,final_status='OUTCOME_UNKNOWN'")
            self.assertIn('结果未确认',desk.last_send(self.db,1,2,grant))
            self.db.execute("UPDATE real_send_receipts SET final_status='CONFIRMED_LOCAL'")
            self.assertNotIn('已确认发送',desk.last_send(self.db,1,2,grant))
            self.db.execute('UPDATE real_send_receipts SET self_event_id=1')
            self.assertIn('本机已确认发送',desk.last_send(self.db,1,2,grant))

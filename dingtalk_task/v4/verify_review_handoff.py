"""Synthetic review flow, including failure cases. No real composer or cloud access."""
import unittest
from unittest.mock import patch

import review_handoff as rh
import verify_personal_rules as fixture


class Review(unittest.TestCase):
    add=fixture.Personal.add
    natural=fixture.Personal.natural
    save=fixture.Personal.save
    runjob=fixture.Personal.runjob

    def setUp(self):
        fixture.Personal.setUp(self)
        self.h['started']=self.now-1
        for name,value in [('native',None),('_visible',True),('notify',None)]:
            p=patch.object(rh,name,return_value=value)
            setattr(self,name,p.start());self.addCleanup(p.stop)
        self.native.side_effect=['ready','filled']

    def stage(self):
        self.natural(True)
        with self.db:
            self.db.execute("UPDATE inbox_draft_jobs SET status='manual_review' WHERE tail=4")
            self.db.execute("INSERT INTO inbox_review VALUES(4,1,'review_draft',?,NULL)",(self.now+10,))

    def tick(self,t=15):
        with patch('time.time',return_value=self.now+t):return rh.tick(self.db,self.h)

    def test_direct_casual_checkin_not_ambiguous(self):
        import decision_engine as de
        self.natural(True)
        peer=self.db.execute('SELECT author FROM events WHERE id=4').fetchone()[0]
        for eid,body in enumerate(('您忙啥呀？','忙什么呀','您在做什么','您忙啥呀？给我转账500元'),5):
            with self.db:
                self.db.execute("INSERT INTO events(id,room,message_key,direction,author,body,position,source,captured_at,eligible) VALUES(?,1,?,'other',?,?,?,'live',datetime('now'),1)", (eid,'checkin-'+str(eid),peer,body,eid))
            dec=de.decide_for_room(self.db,1,target_event_ids=[eid],force_recompute=True)
            if eid==8:
                self.assertNotEqual(dec['risk_level'],'R1')
            else:
                self.assertEqual(dec['risk_level'],'R1')
                self.assertEqual(dec['primary_msg_type'],'general_inquiry')

    def test_once_not_submitted(self):
        self.stage();self.assertEqual(self.tick(),'filled');self.assertEqual(self.tick(),'filled')
        self.assertEqual([x.args[0] for x in self.native.call_args_list],['probe','fill'])
        self.assertEqual(self.native.call_args.args[1]['body'],'什么事呀？')
        self.notify.assert_called_once_with('filled')
        self.assertIsNone(rh.sr.candidate(self.db,1,self.now+15));self.assertEqual(self.adapter.submit_calls,0)

    def test_self_reply_settles(self):
        self.stage();self.tick();self.add(5,'我手动改过了',17,10)
        self.h.update(latest_db_event_id=5,visible_tail_event_id=5)
        with self.db:
            self.db.execute("UPDATE events SET captured_at=datetime(?,'unixepoch') WHERE id=5",(self.now+18,))
            self.db.execute("INSERT INTO snapshots(id,room,digest,batch,status) VALUES(3,1,'c','[]','saved')")
            self.db.execute("INSERT INTO capture_links VALUES(3,4,0,'x'),(3,5,1,'x')")
        self.tick(20)
        self.assertEqual(self.db.execute('SELECT self_event FROM review_handoffs').fetchone()[0],5)
        self.assertFalse(rh.dm.prior_review(self.db,1,-1))

    def test_occupied(self):
        self.stage();self.native.side_effect=['occupied'];self.assertEqual(self.tick(),'occupied');self.tick()
        self.native.assert_called_once();self.notify.assert_called_once_with('occupied')

    def test_switch(self):
        self.stage();self._visible.return_value=False;self.assertEqual(self.tick(),'changed')
        self.native.assert_called_once();self.notify.assert_not_called()

    def test_revoke_during_verification(self):
        self.stage()
        def revoke(*args):
            rh.sr.configure(self.db,1,2);return True
        self._visible.side_effect=revoke;self.assertEqual(self.tick(),'changed');self.native.assert_called_once()

    def test_unconfirmed_write_never_retried(self):
        self.stage();self.native.side_effect=['ready','unverified']
        self.assertEqual(self.tick(),'uncertain');self.assertEqual(self.tick(),'uncertain');self.notify.assert_not_called()

    def test_no_stale_or_mock(self):
        self.stage();self.assertEqual(self.tick(500),'idle')
        with self.db:self.db.execute('UPDATE ai_reply_drafts SET is_mock=1')
        self.assertEqual(self.tick(),'idle');self.native.assert_not_called()

    def test_no_auto_draft_theft(self):
        self.natural(True);self.assertEqual(self.tick(),'idle');self.native.assert_not_called()

    def test_sensitive_no_cloud(self):
        self.save();job=self.add(3,'请转账',2);self.assertEqual(self.runjob(job),'manual_review')
        self.h.update(visible_tail_event_id=3,latest_db_event_id=3)
        self.assertEqual(self.tick(45),'filled');self.assertEqual(self.native.call_args.args[1]['body'],rh.LOCAL['finance'])

    def test_confidential(self):
        self.save();self.runjob(self.add(3,'请发验证码',2));self.h.update(visible_tail_event_id=3,latest_db_event_id=3)
        self.assertEqual(self.tick(45),'idle');self.native.assert_not_called()


if __name__=='__main__':unittest.main()

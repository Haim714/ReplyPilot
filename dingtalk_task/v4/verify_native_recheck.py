import unittest
from unittest.mock import patch,Mock
import scoped_reply as sr

class NativeRecheck(unittest.TestCase):
    def setUp(self):
        import sqlite3
        import test_account_fixture as taf
        self._db = sqlite3.connect(':memory:')
        self.addCleanup(self._db.close)
        taf.stamp_test_db(self._db, taf.TEST_ACCOUNT_UUID)
        self.h=dict(state='native_listening',reader_path='native_table',account_id=taf.TEST_ACCOUNT_UUID,account_verified=True,
            live_account_verified=True,account_evidence_source='user_reconfirmed_binding',storage_ok=True,db_identity='ok',
            dingtalk_pid=4,window_number=5,active_room_id=6,visible_tail_event_id=7,session_verified=True,
            heartbeat=99,_live_account_read_at=99,chat_window_count=1,window_count=1,window_bound=True,bottom_evidence_trusted=True)
        self.item=dict(room_id=6,trigger_event_ids=[7]); self.spec=dict(room_id=6,expected_dingtalk_pid=4,expected_window_number=5,task_id='test')
        self.a=sr._LiveAdapter(self._db,self.item);self.a._ax_binding=(4,5);self.a._matches=Mock(return_value=True)
        self.err={'ok':False,'code':'real_account_unverified'}
        def mock(name,**kw):
            p=patch(name,**kw);self.addCleanup(p.stop);return p.start()
        mock('time.time',return_value=100);mock('time.sleep');mock('background_sync.scrolling',return_value=False)
        mock('background_sync.STOP').exists.return_value=False
        self.load=mock('reply_execution._load_freshest_health_dict',return_value=self.h)
        self.check=mock('dingtalk_send_adapter.DingTalkRealSendAdapter.confirm_submission',side_effect=[self.err,{'ok':True}]);self.candidate=mock('scoped_reply.candidate',return_value=self.item)
        self.submit=mock('dingtalk_send_adapter.DingTalkRealSendAdapter.submit_once',side_effect=AssertionError('no submit'))
    def call(self,expires=120):
        return self.a.confirm_submission(self.spec,'test',dict(expires_at_ts=expires))['ok']
    def test_recheck(self):
        self.load.side_effect=[dict(self.h,account_verified=False),self.h]
        self.assertTrue(self.call());self.assertEqual(self.check.call_count,2);self.submit.assert_not_called()
    def test_persistent_failure(self):
        self.h['live_account_verified']=False;self.assertFalse(self.call());self.assertEqual(self.check.call_count,1)
    def test_reject_changed_context(self):
        for key,val in [('active_room_id',8),('window_number',9),('dingtalk_pid',99),('visible_tail_event_id',10),('heartbeat',80),('account_evidence_source','account_binding_expired'),('account_id','different'),('storage_ok',False),('window_count',2)]:
            self.check.side_effect=[self.err,{'ok':True}];self.load.return_value=dict(self.h,**{key:val});self.assertFalse(self.call(),key)
    def test_expired(self):self.assertFalse(self.call(100));self.load.assert_not_called()
    def test_refuse_changed_grant(self):self.candidate.return_value=None;self.assertFalse(self.call())
    def test_live_mismatch(self):self.a._matches.return_value=False;self.assertFalse(self.call());self.assertEqual(self.check.call_count,1)
    def test_other_error(self):self.check.side_effect=[dict(ok=False,code='account_mismatch')];self.assertFalse(self.call());self.load.assert_not_called()

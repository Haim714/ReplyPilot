"""Four-mode regression tests. Only temporary databases, no messages or network."""
import time
import unittest
from unittest.mock import patch
import dm_modes as modes
import draft_session as ds
import personal_rules as dm
import verify_personal_rules as fixture


class Modes(unittest.TestCase):
    add=fixture.Personal.add
    runjob=fixture.Personal.runjob

    def setUp(self):
        fixture.Personal.setUp(self)
        modes.sr.configure(self.db,1,2)
        self.contact=dict(person=2,name='测试联系人甲',role='同事')

    def apply(self,mode=None,category=None):
        q=dict(modes=modes.defaults(self.db),confirm=True)
        if category:q['modes']['同事']=category
        if mode:q['edit']=dict(self.contact,mode=mode)
        q['token']=modes.preview(self.db,q)['token']
        modes.apply(self.db,q)

    def test_auto_review(self):
        self.apply('natural'); self.assertTrue(modes.sr.active(self.db))
        self.assertTrue(dm.expanded(self.db,1,2))
        self.assertTrue(ds.model_binding(self.db))
        self.apply('draft');self.assertFalse(modes.sr.active(self.db));self.assertIsNone(ds.binding(self.db))
        scope=ds.model_binding(self.db);self.assertTrue(scope[2].startswith('draft-'))
        self.assertTrue(ds._remember(self.db,scope,ds._identity(self.db,scope)))
        self.assertEqual(self.runjob(self.add(3,'在吗？',1)),'mock_draft')
        self.assertEqual(self.adapter.submit_calls,0)
        self.apply('listen');self.assertIsNone(ds.model_binding(self.db))
        self.assertEqual(self.runjob(self.add(4,'报价多少',2)),'listen_only')
        self.assertFalse(dm.disabled(self.db,1))
        self.apply('off');self.assertTrue(dm.disabled(self.db,1))
        self.assertEqual(self.runjob(self.add(5,'你好',3)),'contact_disabled')
        self.assertEqual(self.db.execute('SELECT count(*) FROM inbox_review').fetchone()[0],0)
        self.assertFalse(modes.sr.active(self.db))

    def test_priority_and_restore(self):
        self.apply('inherit');self.apply(category='natural');self.assertTrue(modes.sr.active(self.db))
        self.apply('listen');self.apply(category='draft')
        self.assertEqual(dm.get(self.db,1)['mode'],'listen')
        self.apply('inherit');self.assertEqual(dm.get(self.db,1)['mode'],'draft')
        self.apply(category='off');self.assertTrue(dm.disabled(self.db,1))
        self.assertIsNone(dm.get(self.db,2))

    def test_manual_no_cloud_on_risk(self):
        self.apply('draft')
        with patch.object(modes.sr.ai,'analyze_and_draft',side_effect=AssertionError('no cloud')):
            self.assertEqual(self.runjob(self.add(3,'请确认合同',1)),'manual_review')
        self.assertEqual(self.adapter.submit_calls,0)

    def test_sensitive_priority(self):
        self.assertEqual(dm.risk(['报价能再低吗？','请把验证码给我']),'confidential')

    def test_draft_transport_with_no_send_grant(self):
        self.apply('draft')
        scope=ds.model_binding(self.db)
        from unittest.mock import Mock
        session=Mock(scope=scope,identity=ds._identity(self.db,scope),status='ready',ready_at=self.now-10)
        session.request.return_value=('local-test',None,1)
        with patch.object(ds,'_session',session):
            send=ds.for_new_job(self.db,1,2,scope[3],[2],self.now-1)
            self.assertEqual(send(b'',None),('local-test',None,1))
            self.apply('off')
            self.assertEqual(send(b'',None)[2],0)
            session.request.assert_called_once()
        self.assertFalse(modes.sr.active(self.db))

    def test_old_preview(self):
        q=dict(modes=modes.defaults(self.db),confirm=True,edit=dict(self.contact,mode='natural'))
        q['token']=modes.preview(self.db,q)['token'];self.apply('off')
        with self.assertRaises(ValueError):modes.apply(self.db,q)
        self.assertTrue(dm.disabled(self.db,1))

    def test_no_resurrection(self):
        self.apply('inherit');self.apply(category='natural');self.assertTrue(modes.sr.active(self.db))
        modes.sr.configure(self.db,1,2);self.apply(category='natural')
        self.assertFalse(modes.sr.active(self.db))

    def test_revocation(self):
        self.apply('draft');self.assertTrue(ds.model_binding(self.db))
        modes.sr.inbox.set_consent(self.db,False);self.assertIsNone(ds.model_binding(self.db))

    def test_mismatch(self):
        self.apply('draft')
        with self.db:self.db.execute("UPDATE people SET display_name='other' WHERE id=2")
        self.assertIsNone(ds.model_binding(self.db))
        with self.assertRaises(ValueError):self.apply('natural')
        self.assertFalse(modes.sr.active(self.db))

if __name__=='__main__':unittest.main()

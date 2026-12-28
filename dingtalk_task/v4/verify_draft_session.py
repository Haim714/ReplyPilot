import json
import sqlite3
import threading
import time
import unittest
from unittest.mock import Mock, patch

import ai_assistant as ai
import draft_session as ds


class Resume(unittest.TestCase):
    def setUp(self):
        import verify_scoped_reply as fixture
        import scoped_reply as sr
        import tempfile
        self.sr=sr
        fixture.Scoped.setUp(self)
        self.rows=fixture.Scoped._test_grant(self)
        self.assertEqual(sr.configure(self.db,1,2,minutes=60,confirmed=True,natural_author=11,
            confirm_natural=True,persistent=True,test_receipt=1,dingtalk_pid=9001),'enabled_future_only')
        sr.observe_baseline(self.db,self.h,'测试联系人甲',self.rows)
        self.scope=ds.binding(self.db);self.identity=ds._identity(self.db,self.scope)
        self.assertTrue(self.identity)
        folder=tempfile.TemporaryDirectory();self.addCleanup(folder.cleanup)
        root=ds.Path(folder.name)
        p=patch.multiple(ds,_session=None,_attempted=None,HERE=root,REQUEST=root/'request')
        p.start();self.addCleanup(p.stop)
        p=patch.object(ds,'Session');self.session=p.start();self.addCleanup(p.stop)
        p=patch.dict(ds.os.environ,{'XINJIAN_NO_KEYCHAIN':'0'});p.start();self.addCleanup(p.stop)
        self.stub=self.session.return_value
        self.stub.configure_mock(scope=self.scope,identity=self.identity,restore=True,status='restoring',remember=False)
        self.stub.proc.poll.return_value=None

    def test_explicit_and_restart(self):
        self.assertEqual(ds.poll(self.db),'idle');self.session.assert_not_called()
        ds.REQUEST.write_text(self.scope[2]);self.stub.configure_mock(restore=False,remember=True,status='ready')
        self.assertEqual(ds.poll(self.db),'ready');self.assertTrue(ds._saved(self.db,self.identity))
        ds._session=None; self.session.reset_mock()
        self.sr.executor.rotate_boot_session_on_restart(self.db)
        self.assertIsNone(ds.binding(self.db));ds.poll(self.db);self.session.assert_not_called()
        self.sr.observe_baseline(self.db,self.h,'测试联系人甲',self.rows)
        self.stub.configure_mock(restore=True,status='restoring')
        self.assertEqual(ds.poll(self.db),'restoring');ds.poll(self.db)
        self.session.assert_called_once_with(self.scope,self.identity,restore=True)
        self.stub.status='unavailable:-25308';self.stub.proc.poll.return_value=1
        for _ in range(8):ds.poll(self.db)
        self.assertEqual(self.session.call_count,1)

    def test_revoke(self):
        self.assertTrue(ds._remember(self.db,self.scope,self.identity));ds.poll(self.db)
        self.sr.configure(self.db,1,2);ds.poll(self.db)
        self.stub.stop.assert_called_once();self.assertFalse(ds._saved(self.db,self.identity))

    def test_cloud_off(self):
        self.assertTrue(ds._remember(self.db,self.scope,self.identity))
        self.sr.inbox.set_consent(self.db,False);ds.poll(self.db)
        self.session.assert_not_called();self.assertFalse(ds._saved(self.db,self.identity))

    def test_changed_identity_and_config(self):
        self.assertTrue(ds._remember(self.db,self.scope,self.identity))
        for stmt in ("UPDATE dm_preferences SET revision='changed'",'UPDATE dm_preferences SET author=99',
                     "UPDATE inbox_draft_consent SET model='other'",'UPDATE ack_test_pairs SET baseline=NULL',
                     'UPDATE real_send_receipts SET anomaly=1','UPDATE dm_schedule SET persistent=0'):
            self.db.execute('SAVEPOINT change');self.db.execute(stmt)
            ds.poll(self.db);self.session.assert_not_called()
            self.db.execute('ROLLBACK TO change');self.db.execute('RELEASE change')
        with patch.dict(ds.os.environ,{'XINJIAN_NO_KEYCHAIN':'1'}):ds.poll(self.db)
        self.session.assert_not_called()

    def test_current_preference(self):
        with patch.object(ds.subprocess,'run',return_value=Mock(stdout=b'panel_visible\nremember\n')) as panel:
            self.assertEqual(ds.preference(self.db,self.scope,self.identity),'remember')
            self.assertTrue(ds._saved(self.db,self.identity))
            panel.return_value.stdout=b'cancelled\n'
            self.assertEqual(ds.preference(self.db,self.scope,self.identity),'cancelled')
            self.assertTrue(ds._saved(self.db,self.identity))
            panel.return_value.stdout=b'once\n'
            self.assertEqual(ds.preference(self.db,self.scope,self.identity),'once')
            self.assertFalse(ds._saved(self.db,self.identity))
        self.session.assert_not_called()

    def test_unchanged_save(self):
        import desk_rules as desk
        self.assertTrue(ds._remember(self.db,self.scope,self.identity))
        rule=self.sr.dm.get(self.db,1)
        q=dict(action='save',room=1,person=2,author=11,title='测试联系人甲',mode='natural',confirm=True,
               duration=-1,start='',end='',style=rule['style'],gap=rule['gap'])
        with patch.object(desk.svc,'read_health',return_value=self.h),patch.object(desk,'state',return_value={'healthy':True}):
            self.assertIn('保留',desk.act(self.db,q))
        self.assertEqual(self.scope,ds.binding(self.db));self.assertTrue(ds._saved(self.db,self.identity))


class PrivateDraft(unittest.TestCase):
    def test_no_fallback_no_network(self):
        transport=Mock(return_value=(None,'keychain_confirmation_required',0))
        with patch.object(ai,'load_wandapi_config',side_effect=AssertionError('unexpected key lookup')), \
                patch.object(ai.CFG,'load_unified_config',return_value={}), \
                patch('urllib.request.urlopen',side_effect=AssertionError('unexpected HTTP')):
            def call(**opts):
                return ai._call_cloud_wandapi('draft','notice',ds.cfg.DEFAULT_MODEL,
                    base_url=opts.pop('base_url',ds.cfg.DEFAULT_BASE_URL),inbox_transport=transport,
                    cancel_event=threading.Event(),**opts)
            self.assertEqual(call(base_url='https://example.org')['attempts'],0)
            self.assertEqual(call(decision_gate={'block_cloud':True})['attempts'],0)
            transport.assert_not_called()
            self.assertEqual(call()['error_code'],'keychain_confirmation_required')
            self.assertEqual(transport.call_count,1)
            self.assertEqual(json.loads(transport.call_args.args[0])['model'],ds.cfg.DEFAULT_MODEL)

    def test_scope(self):
        db=sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE context_events(id,room,direction,captured_at)')
        db.execute("INSERT INTO context_events VALUES(1,2,'other',CURRENT_TIMESTAMP)")
        scope=(2,3,'temporary',4,time.time()+60)
        s=Mock(scope=scope,ready_at=time.time()-5,status='ready')
        with patch.object(ds,'binding',return_value=scope) as binding,patch.object(ds,'_session',s):
            job=ds.for_new_job(db,2,3,4,[1],time.time()-1)
            job(b'body',Mock())
            s.request.assert_called_once()
            self.assertIsNone(ds.for_new_job(db,3,3,4,[1],time.time()))
            self.assertEqual(ds.for_new_job(db,2,3,4,[1],time.time()-30)(b'',None)[2],0)
            binding.return_value=None
            self.assertEqual(job(b'',None)[2],0)
            s.request.assert_called_once()

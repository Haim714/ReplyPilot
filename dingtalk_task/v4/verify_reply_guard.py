"""Offline reply guards. No real API, display actions, or external sends."""
import time
import unittest
from unittest.mock import patch
import verify_inbox_pipeline as fixture
import inbox_pipeline as inbox


class GroupDraft(unittest.TestCase):
    def setUp(self):
        self.t=fixture.Inbox()
        self.addCleanup(self.t.doCleanups)
        self.t.setUp()
        self.db=self.t.db
        inbox.set_consent(self.db,True)
        # Authorize the group before the simulated window captures the new event.
        self.db.execute("UPDATE conversations SET kind='group' WHERE id=2")
        self.db.commit()
        self.assertTrue(inbox.set_group_consent(self.db,2,True)['ok'])
        with self.db:
            self.db.execute("UPDATE conversations SET kind='direct' WHERE id=2")
        self.t.discover()
        self.t.tick()
        self.job,=self.t.jobs()
        with self.db:
            self.db.execute("UPDATE conversations SET kind='group' WHERE id=2")
            self.db.execute('''CREATE TABLE IF NOT EXISTS message_relations(event_id,room,relation_type,target_person_id,active,confidence,evidence)''')
        self.person=self.db.execute('select i.person from events e join identities i on i.id=e.author where e.id=11').fetchone()[0]

    def add_mention(self):
        with self.db:
            self.db.execute("INSERT INTO message_relations(event_id,room,relation_type,target_person_id,active,confidence,evidence) SELECT 11,2,'mention',id,1,1.0,'fixture' FROM people WHERE kind='self'")

    def test_group_no_mention(self):
        with patch('time.time',return_value=time.time()+40):
            self.assertEqual(inbox.advance(self.db,self.job,mock=True),'manual_review')

    def test_group_mention_revoke(self):
        self.add_mention()
        self.assertTrue(inbox._draft_speaker(self.db,2,[11],'group',self.person))
        self.assertFalse(inbox._draft_speaker(self.db,2,[11],'group',999))
        self.db.execute('UPDATE message_relations SET confidence=0.85')
        self.assertFalse(inbox._draft_speaker(self.db,2,[11],'group',self.person))
        self.db.execute('UPDATE message_relations SET confidence=1,active=0')
        self.assertFalse(inbox._draft_speaker(self.db,2,[11],'group',self.person))

    def test_group_mention_draft(self):
        self.add_mention()
        with patch('time.time',return_value=time.time()+40):
            self.assertEqual(inbox.advance(self.db,self.job,mock=True),'mock_draft')
            self.assertEqual(inbox.advance(self.db,self.job,mock=True),'not_claimed')
        self.assertEqual(self.db.execute('SELECT count(*) FROM real_send_receipts').fetchone()[0],0)

    def test_group_revoke_regrant_not_retroactive(self):
        self.add_mention()
        self.assertTrue(inbox.set_group_consent(self.db,2,False)['ok'])
        self.assertTrue(inbox.set_group_consent(self.db,2,True)['ok'])
        self.assertEqual(inbox._capture_grant(self.db,2,[11]),0)
        with patch('time.time',return_value=time.time()+40):
            self.assertEqual(inbox.advance(self.db,self.job,mock=True),'awaiting_cloud_consent')

    def test_group_global_only_not_enough(self):
        self.add_mention()
        inbox.set_group_consent(self.db,2,False)
        self.assertEqual(inbox._capture_grant(self.db,2,[11]),0)
        self.assertEqual(inbox.advance(self.db,self.job,mock=True),'awaiting_cloud_consent')

    def test_real_send_stays_locked(self):
        import real_send_executor as executor
        self.assertFalse(executor.save_real_send_policy(self.db,{'real_auto_send_enabled':True})['ok'])
        self.assertFalse(executor.create_manual_confirmation(self.db,room_id=2,person_id=self.person,
            body='收到',mode='scoped_auto')['ok'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM real_send_receipts').fetchone()[0],0)


class CurrentSuffix(unittest.TestCase):
    def test_interleaved(self):
        rows=[(6,'other'),(7,'self'),(8,'other'),(9,'other')]
        with patch.object(inbox,'enqueue_draft',return_value={'ok':True}) as call:
            self.assertTrue(inbox.enqueue_current_suffix(None,3,rows,[6,7,8,9]))
            call.assert_called_once_with(None,3,[8,9],source='current')
            self.assertFalse(inbox.enqueue_current_suffix(None,3,rows,[6,7,9]))
            self.assertFalse(inbox.enqueue_current_suffix(None,3,rows[:2],[6,7]))
            self.assertFalse(inbox.enqueue_current_suffix(None,3,[(9,'unknown')],[9]))
            self.assertEqual(call.call_count,1)


class EmptyPopup(unittest.TestCase):
    def test_empty_popup_wakes_but_never_supplies_body(self):
        from notification_watcher import BannerStream
        stream=BannerStream()
        frame=dict(ok=True,dt_empty=1,dt_toasts_scanned=1,dt_no_children=1,notifications=[])
        with patch('time.monotonic',return_value=100):
            stream.capture(frame,100)
        self.assertEqual(stream.sidebar_signal_at,100)
        with patch('time.monotonic',return_value=101):
            stream.capture(frame,101)
        self.assertEqual(stream.sidebar_signal_at,100)
        with patch('time.monotonic',return_value=104):
            stream.capture(frame,104)
        self.assertEqual(stream.sidebar_signal_at,104)
        self.assertEqual(stream.counts['ding_frames'],0)

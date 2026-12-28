import unittest,sys,json,subprocess
from unittest.mock import patch
from pathlib import Path
import background_sync as sync
import verify_inbox_pipeline as fixture
import discover_sessions as discovery
import inbox_pipeline as pipeline
import notification_watcher as banners
class LongIncoming(fixture.Inbox):
 def test_multi_path_long(self):
  head='长消息的开头这里必须核对标记A701，'
  self.text=head+'…'; full=head+'\n'+('合同条款，供内部测试。'*125)+'\n末尾B702'
  self.rows[-1][3]=full
  self.discover();self.notify(); self.tick(False)
  self.assertFalse(self.jobs());self.assertEqual(self.db.execute('select max(id) from events').fetchone()[0],10)
  self.store.put(self.target,self.rows,expected_room_id=2)
  with self.db:discovery.reconcile_discovery(self.db,new_event_ids=[11],current_room=self.target)
  self.discover(0);banners.reconcile_multichannel_with_events(self.db,2)
  self.assertEqual(self.db.execute('select body from context_events where id=11').fetchone(),(full,))
  self.assertTrue(pipeline.reconcile_natural_open(self.db,2,[11],self.rows))
  self.assertFalse(pipeline.reconcile_natural_open(self.db,2,[11],self.rows))
  self.assertEqual(len(self.jobs()),1);self.assertEqual(self.jobs()[0][-1],0)
  self.assertEqual(self.db.execute('select matched_event_id from notification_events').fetchone(),(11,))
class Missing(unittest.TestCase):
 def test_incomplete(self):
  self.assertEqual(sync.READER_CODES[6],'incomplete_bubble')
  with patch.object(sync.subprocess,'run',return_value=subprocess.CompletedProcess([],6,b'',b'incomplete_bubble')):
   with self.assertRaises(sync.ReaderError) as result:sync.read({})
   self.assertEqual(result.exception.reason,'incomplete_bubble')
if __name__=='__main__':unittest.main()

"""Offline native turn guard regression. No application or model calls."""
import sqlite3
import unittest
import conversation_guard as guard


class NativeTurn(unittest.TestCase):
    def setUp(self):
        import test_account_fixture as _taf
        self.db = sqlite3.connect(':memory:')
        _taf.stamp_test_db(self.db, _taf.TEST_ACCOUNT_UUID)
        self.addCleanup(self.db.close)
        self.db.executescript('''
            CREATE TABLE ack_claims(tail,task,grant_id,outcome);
            INSERT INTO ack_claims VALUES(1,'task','grant','CONFIRMED_LOCAL');
            CREATE TABLE inbox_draft_jobs(tail,room,event_ids);
            INSERT INTO inbox_draft_jobs VALUES(1,7,'[1]');
            CREATE TABLE identities(id,room,sender_type,person);
            INSERT INTO identities VALUES(8,7,'human',9);
            CREATE TABLE context_events(id,room,direction,author,position,source,message_key,body);
            INSERT INTO context_events VALUES(1,7,'other',8,1,'snapshot','local-ax:7:1','ping'),
             (2,7,'self',6,2,'snapshot','local-ax:7:2','echo'),(3,7,'other',8,3,'snapshot','local-ax:7:3','next');
            CREATE TABLE snapshots(id,room,status);
            INSERT INTO snapshots VALUES(1,7,'saved');
            CREATE TABLE capture_links(snapshot_id,event_id,row_index);
            INSERT INTO capture_links VALUES(1,1,0),(1,2,1);
            CREATE TABLE real_send_receipts(id,task_id,room_id,person_id,platform,account_id,room_kind,
                is_simulated,reply_kind,platform_message_key,anomaly,needs_manual_check,final_status,
                pre_max_event_id,pre_max_position,self_event_id,context_version,trigger_event_ids_json,
                submitted_at_ts,body_hash);
        ''')
        self.db.execute("INSERT INTO real_send_receipts VALUES(1,'task',7,9,'dingtalk','11111111-1111-4111-8111-111111111111','direct',0,'scoped_ack','',0,0,'CONFIRMED_LOCAL',1,1,2,'grant','[1]',20,?)",(guard.adapters.message_text_hash('echo'),))

    def test_native_proof(self):
        from unittest.mock import patch
        with patch.object(guard.reply_policy,'get_global_execution_policy',return_value={'rate_limits':{'global_hour_max':50,'global_day_max':100}}):
            self.assertEqual(guard.check(self.db,7,9,[3],25),'')
            self.assertEqual(guard.check(self.db,7,9,[1],25),'turn_duplicate')
            for change in ("UPDATE real_send_receipts SET platform_message_key='wrong'", "UPDATE real_send_receipts SET body_hash='wrong'", "UPDATE real_send_receipts SET anomaly=1", "UPDATE real_send_receipts SET needs_manual_check=1", "UPDATE real_send_receipts SET final_status='OUTCOME_UNKNOWN'", "UPDATE ack_claims SET grant_id='different'", "UPDATE snapshots SET status='pending'", "UPDATE capture_links SET row_index=0", "UPDATE context_events SET author=99 WHERE id=3", "UPDATE context_events SET message_key='wrong' WHERE id=2", "UPDATE real_send_receipts SET pre_max_position=0"):
                self.db.execute('SAVEPOINT changed')
                self.db.execute(change)
                self.assertEqual(guard.check(self.db,7,9,[3],25),'turn_unconfirmed',change)
                self.db.execute('ROLLBACK TO changed')
                self.db.execute('RELEASE changed')

import sqlite3,unittest
import message_ledger as ml

class ReceiptTerminal(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:');self.addCleanup(self.db.close)
        self.db.executescript('''
        CREATE TABLE inbox_draft_jobs(tail,room,event_ids,status);
        INSERT INTO inbox_draft_jobs VALUES(9,4,'[9]','draft_ready');
        CREATE TABLE real_send_receipts(receipt_id,room_id,task_id,final_status,anomaly_reason,is_simulated,reply_kind,submitted_at_ts,self_event_id,needs_manual_check,trigger_event_ids_json);
        INSERT INTO real_send_receipts VALUES('rid',4,'task','CANCELLED','account',0,'scoped_ack',NULL,NULL,0,'[9]');
        CREATE TABLE ack_claims(tail,task,outcome);
        INSERT INTO ack_claims VALUES(9,'task','CANCELLED');
        CREATE TABLE inbox_review(tail,room,reason,handled);
        CREATE TABLE review_handoffs(tail);
        CREATE TABLE message_processing_ledger(room_id,tail_event_id,terminal_state,terminal_reason,receipt_id,updated_at);
        INSERT INTO message_processing_ledger VALUES(4,9,'待人工审核','draft_ready',NULL,0);
        ''')
    def close_job(self):return ml.record_stopped_send(self.db,9,'rid',repair_review=True)
    def test_once(self):
        self.assertEqual(self.close_job(),1);self.assertEqual(self.close_job(),0)
        self.assertEqual(self.db.execute('select status from inbox_draft_jobs').fetchone(),('send_cancelled',))
        self.assertEqual(self.db.execute('select terminal_state,terminal_reason from message_processing_ledger').fetchone(),('已取消','account'))
    def test_blocked(self):
        self.db.executescript("UPDATE ack_claims SET outcome='BLOCKED';UPDATE real_send_receipts SET final_status='BLOCKED';")
        self.assertEqual(self.close_job(),1);self.assertEqual(self.db.execute('select status from inbox_draft_jobs').fetchone(),('send_blocked',))
    def test_protected(self):
        for change in ("submitted_at_ts=1","self_event_id=10","needs_manual_check=1","is_simulated=1","room_id=1","trigger_event_ids_json='[8]'","final_status='OUTCOME_UNKNOWN'"):
            self.db.execute('SAVEPOINT s');self.db.execute('UPDATE real_send_receipts SET '+change);self.assertEqual(self.close_job(),0);self.db.execute('ROLLBACK TO s');self.db.execute('RELEASE s')
    def test_no_user_review_override(self):
        self.db.executescript("UPDATE inbox_draft_jobs SET status='manual_review';INSERT INTO inbox_review VALUES(9,4,'risk',NULL);")
        self.assertEqual(self.close_job(),0);self.db.execute("UPDATE inbox_review SET reason='review_draft'");self.db.execute('INSERT INTO review_handoffs VALUES(9)');self.assertEqual(self.close_job(),0)
    def test_atomic_rollback(self):
        self.db.execute("CREATE TRIGGER stale BEFORE UPDATE ON inbox_draft_jobs BEGIN SELECT RAISE(ABORT,'changed'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.close_job()
        self.assertEqual(self.db.execute('select terminal_reason from message_processing_ledger').fetchone(),('draft_ready',))

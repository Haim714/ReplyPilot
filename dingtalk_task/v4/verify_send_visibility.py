"""Offline checks: no real AX actions, chat data, or outgoing messages."""
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent


class SendVisibility(unittest.TestCase):
    def check_native(self, source, checks):
        with tempfile.TemporaryDirectory() as td:
            exe = Path(td) / 'check'
            code = f'''#define main unused_ax_entry
            #include "{source}"
            #undef main
            #include <assert.h>
            int main(void) {{ @autoreleasepool {{ {checks} }} return 0; }}'''
            subprocess.run(['clang','-x','objective-c','-','-I',str(ROOT),'-fobjc-arc',
                '-framework','AppKit','-framework','ApplicationServices','-lsqlite3','-o',str(exe)],
                input=code,text=True,check=True)
            subprocess.run([str(exe)],check=True)

    def test_edges(self):
        self.check_native('dingtalk_send_bridge.m','''
            CGRect w=CGRectMake(0,0,1200,1000), side=CGRectMake(-994,0,1000,1000);
            BridgeInspect s={0};s.foundComposer=s.foundSendButton=1;
            s.composerBox=CGRectMake(400,820,760,90);
            s.sendBtnBox=CGRectMake(1120,930,75,50);
            assert(!blocksSend(w,side,NO,&s));
            assert(blocksSend(w,side,YES,&s));
            assert(blocksSend(w,CGRectMake(1190,920,50,70),NO,&s));
            assert(blocksSend(w,CGRectMake(550,350,3,3),NO,&s));
            assert(blocksSend(w,w,NO,&s));
            s.composerBox=CGRectMake(0,820,1150,90);
            assert(blocksSend(w,side,NO,&s));
            s.composerBox=CGRectZero;
            assert(blocksSend(w,side,NO,&s));
        ''')

    def test_background_left_overlaps(self):
        self.check_native('dingtalk_send_bridge.m','''
            CGRect w=CGRectMake(1208,33,1344,1335), left=CGRectMake(800,196,970,668);
            BridgeInspect s={0};s.foundComposer=s.foundSendButton=s.sendButtonCount=1;
            s.hasChatArea=s.verified=s.enabled=s.editable=1;
            s.composerBox=CGRectMake(1744,984,804,332);
            s.sendBtnBox=CGRectMake(2463,1319,50,34);
            assert(leftOverlapSafe(w,CGRectMake(1208,33,36,1335),&s));
            assert(leftOverlapSafe(w,CGRectMake(1208,146,266,788),&s));
            assert(leftOverlapSafe(w,CGRectMake(1208,287,444,976),&s));
            assert(leftOverlapSafe(w,left,&s));
            assert(!leftOverlapSafe(w,CGRectMake(800,196,970,900),&s));
            assert(!leftOverlapSafe(w,CGRectMake(1208,976,540,2),&s));
            assert(!leftOverlapSafe(w,CGRectMake(1210,400,100,200),&s));
            assert(!leftOverlapSafe(w,CGRectMake(1208,33,650,130),&s));
            assert(!leftOverlapSafe(w,w,&s));
            s.imeComposing=1; assert(!leftOverlapSafe(w,left,&s)); s.imeComposing=0;
            s.sendButtonCount=2; assert(!leftOverlapSafe(w,left,&s)); s.sendButtonCount=1;
            s.sendBtnBox=CGRectMake(1600,700,70,40);assert(!leftOverlapSafe(w,left,&s));
            s.sendBtnBox=CGRectZero;assert(!leftOverlapSafe(w,left,&s));
        ''')

    def test_covered_ax_binding(self):
        self.check_native('dingtalk_send_bridge.m','''
            CGRect w=CGRectMake(0,0,1000,800);
            BridgeInspect s={0};s.foundComposer=s.foundSendButton=s.sendButtonCount=s.composerCount=1;
            s.hasChatArea=s.verified=s.editable=s.enabled=1;
            s.composerBox=CGRectMake(400,600,550,130);s.sendBtnBox=CGRectMake(900,740,60,40);
            assert(backgroundAXReady(w,&s,YES,50,50,YES,NO));
            assert(!backgroundAXReady(w,&s,YES,50,50,YES,YES));
            s.sendButtonEnabled=1;assert(backgroundAXReady(w,&s,YES,50,50,YES,YES));
            assert(!backgroundAXReady(w,&s,NO,50,50,YES,YES));
            assert(!backgroundAXReady(w,&s,YES,50,51,YES,YES));
            assert(!backgroundAXReady(w,&s,YES,50,50,NO,YES));
            s.composerCount=2;assert(!backgroundAXReady(w,&s,YES,50,50,YES,YES));s.composerCount=1;
            s.imeComposing=1;assert(!backgroundAXReady(w,&s,YES,50,50,YES,YES));
        ''')

    def test_only_exact_prepared(self):
        self.check_native('window_probe.m','''
            sqlite3 *db=NULL;assert(sqlite3_open(":memory:",&db)==0);
            assert(!preparedAck(db,99,55,@"收到。"));
            const char *schema=
            "CREATE TABLE real_send_receipts AS SELECT 1 confirmation_id,2 task_id,3 room_id,4 person_id,"
            "'scoped_ack' reply_kind,0 is_simulated,'PREPARED' final_status,99 bound_dingtalk_pid,55 bound_window_number,"
            "'test' body_hash,current_timestamp updated_at,'direct' room_kind,5 context_version,'[6]' trigger_event_ids_json,"
            "0 anomaly,0 needs_manual_check,NULL self_event_id,NULL submitted_at_ts,6 pre_max_event_id;"
            "CREATE TABLE real_send_authorizations AS SELECT 1 confirmation_id,7 draft_id,'test' body_hash,"
            "'scoped_ack' mode,'pending' status,unixepoch()+20 expires_at_ts,'scoped_reply' confirmed_by,"
            "3 room_id,4 person_id,99 bound_dingtalk_pid,55 bound_window_number,5 context_version,"
            "1 max_uses,0 use_count,NULL consumed_task_id,'[6]' trigger_event_ids_json;"
            "CREATE TABLE ack_claims AS SELECT 2 task,'claimed' outcome,5 grant_id,6 tail;"
            "CREATE TABLE ack_grants AS SELECT 5 grant_id,3 room,4 person,unixepoch()+30 expires,9 epoch;"
            "CREATE TABLE inbox_draft_jobs AS SELECT 6 tail,3 room,'draft_ready' status,7 draft_id,"
            "'current' source,9 consent_epoch,'[6]' event_ids;"
            "CREATE TABLE ai_reply_drafts AS SELECT 7 id,3 room_id,4 person_id,0 is_mock,0 user_edited,'valid' validity_state,"
            "'收到。' original_text,'收到。' edited_text;";
            assert(sqlite3_exec(db,schema,NULL,NULL,NULL)==SQLITE_OK);
            assert(preparedAck(db,99,55,@"收到。"));
            assert(!preparedAck(db,99,55,@"收到"));
            assert(!preparedAck(db,99,56,@"收到。"));
            assert(!preparedAck(db,98,55,@"收到。"));
            for (NSString *change in @[@"UPDATE real_send_receipts SET final_status='BLOCKED'",
                 @"UPDATE real_send_receipts SET updated_at=datetime('now','-10 seconds')",
                 @"UPDATE real_send_authorizations SET status='consumed'",
                 @"UPDATE ack_grants SET expires=0",@"UPDATE ai_reply_drafts SET user_edited=1"]) {
                assert(sqlite3_exec(db,"BEGIN",NULL,NULL,NULL)==0);
                assert(sqlite3_exec(db,change.UTF8String,NULL,NULL,NULL)==0);
                assert(!preparedAck(db,99,55,@"收到。"));
                assert(sqlite3_exec(db,"ROLLBACK",NULL,NULL,NULL)==0);
            }
            assert(sqlite3_exec(db,"UPDATE real_send_receipts SET final_status='SUBMITTING',submitted_at_ts=unixepoch()",NULL,NULL,NULL)==0);
            assert(!preparedAck(db,99,55,@"收到。"));
            assert(sqlite3_exec(db,"UPDATE real_send_authorizations SET status='consumed',use_count=1,consumed_task_id=2",NULL,NULL,NULL)==0);
            assert(preparedAck(db,99,55,@"收到。"));
            assert(!preparedAck(db,99,55,@"收到"));
            assert(!preparedAck(db,99,56,@"收到。"));
            for (NSString *change in @[@"UPDATE real_send_authorizations SET consumed_task_id=9",
                 @"UPDATE real_send_authorizations SET use_count=2", @"UPDATE real_send_authorizations SET expires_at_ts=0",
                 @"UPDATE real_send_receipts SET final_status='CANCELLED'", @"UPDATE real_send_receipts SET self_event_id=99",
                 @"UPDATE real_send_receipts SET submitted_at_ts=unixepoch()-8", @"UPDATE real_send_receipts SET anomaly=1",
                 @"UPDATE real_send_receipts SET pre_max_event_id=7", @"UPDATE ack_claims SET outcome='CANCELLED'",
                 @"UPDATE ack_grants SET expires=0", @"UPDATE inbox_draft_jobs SET consent_epoch=10",
                 @"UPDATE ai_reply_drafts SET user_edited=1", @"UPDATE ai_reply_drafts SET is_mock=1"]) {
                assert(sqlite3_exec(db,"BEGIN",NULL,NULL,NULL)==0);
                assert(sqlite3_exec(db,change.UTF8String,NULL,NULL,NULL)==0);
                assert(!preparedAck(db,99,55,@"收到。"));
                assert(sqlite3_exec(db,"ROLLBACK",NULL,NULL,NULL)==0);
            }
            assert(sqlite3_exec(db,"UPDATE ai_reply_drafts SET original_text='请说。',edited_text='请说。';"
              "ALTER TABLE ai_reply_drafts ADD COLUMN style_code TEXT DEFAULT 'concise';"
              "ALTER TABLE ai_reply_drafts ADD COLUMN risk_level TEXT DEFAULT 'low';"
              "ALTER TABLE ai_reply_drafts ADD COLUMN risk_codes_json TEXT DEFAULT '[]';"
              "CREATE TABLE dm_preferences AS SELECT 'test-nl-1' grant_id,3 room,4 person,'natural' mode,1 revision,'concise' style;"
              "CREATE TABLE dm_job_rules AS SELECT 6 tail,1 revision;",NULL,NULL,NULL)==0);
            assert(!preparedAck(db,99,55,@"请说。"));
            assert(sqlite3_exec(db,"UPDATE ack_grants SET grant_id='test-nl-1';UPDATE ack_claims SET grant_id='test-nl-1';"
              "UPDATE real_send_receipts SET context_version='test-nl-1';UPDATE real_send_authorizations SET context_version='test-nl-1';",NULL,NULL,NULL)==0);
            assert(preparedAck(db,99,55,@"请说。"));
            assert(!preparedAck(db,99,55,@"请说"));
            assert(sqlite3_exec(db,"UPDATE dm_preferences SET revision=2",NULL,NULL,NULL)==0);
            assert(!preparedAck(db,99,55,@"请说。"));
            sqlite3_close(db);
        ''')

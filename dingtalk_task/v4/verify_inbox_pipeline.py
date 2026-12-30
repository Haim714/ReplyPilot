"""Offline pipeline checks. Synthetic windows, isolated production schema, no network or GUI writes."""
import datetime
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import ai_assistant
import auto_sync
import background_ops as ops


# 逻辑增量 4062/4063: deterministic AX bottom probe stub scoped strictly to test lifecycle (NEVER mutates on import!).
def _test_independent_bottom_probe(expected_room_title=None):
    return {'ok': True, 'independent_bottom_evidence': True, 'reason': 'test_ax_content_bottom_geometry',
            'jump_hint': False, 'has_content_geometry': True, 'at_bottom_geometry': True,
            'room': expected_room_title or ''}

import background_sync as sync
import config
import discover_sessions as discovery
import inbox_pipeline as pipeline
import notification_watcher as notifications
from unified import Store
from verify_phase5_r3 import _make_db
from verify_phase5_r4 import _decode_title

_PROBE_PATCHER = None


def setUpModule():
    global _PROBE_PATCHER
    _PROBE_PATCHER = patch.object(sync, 'independent_bottom_probe', _test_independent_bottom_probe)
    _PROBE_PATCHER.start()


def tearDownModule():
    global _PROBE_PATCHER
    if _PROBE_PATCHER is not None:
        _PROBE_PATCHER.stop()
        _PROBE_PATCHER = None


class Inbox(unittest.TestCase):
    origin='测试私聊甲'
    target='测试私聊乙'
    text='明天能帮忙发一下进度吗？'

    def setUp(self):
        import test_account_fixture as taf
        p_probe = patch.object(sync, 'independent_bottom_probe', _test_independent_bottom_probe)
        p_probe.start()
        self.addCleanup(p_probe.stop)
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env=patch.dict(os.environ, XINJIAN_NO_KEYCHAIN='1', XINJIAN_API_KEY='',
            XINJIAN_DEFAULTS_PLIST=temp.name+'/defaults', XINJIAN_AI_CONFIG_PATH=temp.name+'/config')
        env.start();self.addCleanup(env.stop)
        self._acct_env = taf.IsolatedAccountEnv(temp.name + '/acct_root')
        self.addCleanup(self._acct_env.cleanup)
        self._test_account_uuid = self._acct_env.account_uuid
        db,_=_make_db(
            str(self._acct_env.db_path.parent),
            self._acct_env.db_path.name,
            account_uuid=self._acct_env.account_uuid,
            storage_uuid=self._acct_env.storage_uuid,
        )
        discovery.ensure_tables(db)
        db.close()
        self.store=Store(None, '个人', account_uuid=self._acct_env.account_uuid, base_root=self._acct_env.root)
        self.addCleanup(self.store.close)
        self.db=self.store.db
        # Navigation cases exercise the opted-in idle path; zero-interference never navigates.
        ops.update_background_policy(self.db,{'background_mode':'user_idle','allow_change_unread':True})
        self.h={'window_number':111,'window_mode_7':'background_occluded','active_room_id':1,
                'account_id':self._test_account_uuid,
                'dingtalk_pid':54190,'bottom_evidence_trusted':True}
        self.state=dict(self.h,ok=True,number=111,active=0,window_bound=1,has_chat_area=1,
                        user_typing=0,ime_composing=0,input_state='empty_verified')
        self.sequence=[self.origin]
        self.old=['mk_r2_10','other','李华','另一个会话的来信',None]
        self.rows=[self.old,['k11','other','李华',self.text,datetime.datetime.now().isoformat(timespec='seconds')]]
        self.store.put(self.target,[self.old])
        self.fail=''
        self.patches=[patch.object(sync,'read',self.read),patch.object(sync,'window_state',lambda:self.state),
                      patch.object(ops,'run_bg_ops_bridge',self.ax),patch.object(pipeline,'start_worker'),
                      patch.object(ai_assistant,'_call_cloud_wandapi',side_effect=AssertionError('network forbidden'))]
        for p in self.patches:
            p.start();self.addCleanup(p.stop)

    def ax(self,args):
        if '--select-session-ax' in args:
            self.assertIn('--expected-pid',args)
            self.assertIn('--from-title-b64',args)
            title=_decode_title(args)
            if self.fail=='highlight':
                return {'ok':False,'reason':'switch_did_not_change_chat_room',
                        'highlight_restored':True,'method':'ax_selected_rows'}
            if title==self.origin and self.fail=='restore':
                return {'ok':False,'reason':'restore_test'}
            self.sequence.append(title)
        return dict(self.state,dingtalk_active=False,frontmost_bundle='Browser',user_idle_sec=240,
                    has_chat_title=True,web_area_readable=True,method='ax_selected')

    def read(self,meta):
        meta['scroll_cursor']=1
        if self.sequence[-1]==self.origin:
            return self.origin,[['mk_r1_5','other','未归属发言人','未知联系人发言',None]]
        if self.fail=='read':
            self.fail=''
            raise ValueError('transient')
        if self.fail=='wrong':return '其他会话',self.rows
        if self.fail=='user':self.state['active']=1
        if self.fail=='history':meta['scroll_cursor']=0.2
        return self.target,self.rows

    def discover(self,n=1):
        payload={'ok':True,'rows':[{'x':10,'y':10,'texts':[self.target]},
            {'x':10,'y':31,'texts':[self.text]},{'x':272,'y':31,'texts':[str(n)]}]}
        discovery.discover(self.db,payload,current_room=self.origin)

    def notify(self,body=None):
        notifications.ingest_notifications(self.db,[dict(app_name='钉钉',title=self.target,
            body=body or self.text,instance_id='banner-1')])

    def tick(self,store=True):
        result=sync.run_background_ops_hook(self.db,self.h,store=self.store if store else None,
            origin_room_title=self.origin if store else '',force=True)
        self.assertNotIn('error',result)
        self.assertNotIn(self.text,json.dumps(result,ensure_ascii=False))
        self.assertNotIn(self.target,json.dumps(result,ensure_ascii=False))
        return result

    def jobs(self):
        pipeline.install(self.db)
        return self.db.execute('SELECT tail,room,event_ids,created,consent_epoch FROM inbox_draft_jobs').fetchall()

    def test_restore_and_mock_draft(self):
        pipeline.set_consent(self.db,True)
        self.discover()
        self.assertEqual(self.tick()['saved_incoming'],1)
        self.assertEqual(self.sequence,[self.origin,self.target,self.origin])
        self.assertEqual(self.db.execute('SELECT task_state FROM session_sync_tasks').fetchone()[0],'completed_full_body')
        self.assertEqual(self.db.execute('SELECT integrity_status FROM session_sync_batches').fetchone()[0],'complete_verified')
        job,=self.jobs()
        with patch('time.time',return_value=time.time()+40):
            self.assertEqual(pipeline.advance(self.db,job,mock=True),'mock_draft')
            self.assertEqual(pipeline.advance(self.db,job,mock=True),'not_claimed')
        record,=ops.list_unacknowledged_assistant_reads(self.db)
        self.assertTrue(record['draft_id'] and record['decision_id'])
        self.assertEqual([step['step'] for step in record['pipeline_steps']],list(range(1,12)))
        self.assertEqual(self.db.execute('SELECT count(*) FROM real_send_receipts').fetchone()[0],0)
        self.assertEqual(self.db.execute('PRAGMA foreign_key_check').fetchall(),[])

    def test_keychain_block_no_retry(self):
        pipeline.set_consent(self.db,True)
        self.discover()
        self.tick()
        job,=self.jobs()
        with patch('time.time',return_value=time.time()+40), patch.object(ai_assistant,'analyze_and_draft',
                return_value=dict(ok=False,error_code='keychain_confirmation_required',api_called=False)) as call:
            self.assertEqual(pipeline.advance(self.db,job),'keychain_confirmation_required')
            self.assertEqual(pipeline.advance(self.db,job),'not_claimed')
            call.assert_called_once()

    def test_no_consent_no_cloud(self):
        self.notify();self.tick()
        job,=self.jobs()
        pipeline.set_consent(self.db,True)
        with patch('time.time',return_value=time.time()+40):
            self.assertEqual(pipeline.advance(self.db,job),'awaiting_cloud_consent')

    def test_consent_revoked(self):
        pipeline.set_consent(self.db,True);self.discover();self.tick()
        pipeline.set_consent(self.db,False)
        with patch('time.time',return_value=time.time()+40):
            self.assertEqual(pipeline.advance(self.db,self.jobs()[0]),'awaiting_cloud_consent')

    def test_notification_truncation_and_dedup(self):
        self.notify(self.text[:6]+'...');self.notify(self.text[:6]+'...')
        self.tick();self.tick()
        self.assertEqual(len(self.sequence),3)
        self.assertEqual(self.db.execute('SELECT body FROM events WHERE id=11').fetchone()[0],self.text)
        self.assertEqual(self.db.execute('SELECT matched_event_id FROM multichannel_candidates').fetchall(),[(11,)])

    def test_changed_banner_is_not_lost(self):
        self.notify('另一条消息');self.notify();self.notify()
        self.assertEqual(self.db.execute('SELECT count(*) FROM notification_events').fetchone()[0],2)
        self.assertFalse(notifications.parse_raw_notification({'title':'群','body':'@其他人 好的'})['has_at_self'])

    def test_store_missing_then_restored(self):
        self.discover();self.notify();self.tick(False)
        self.assertEqual(self.sequence,[self.origin])
        self.assertEqual(self.tick()['saved_incoming'],1)
        self.tick();self.assertEqual(len(self.sequence),3)
        self.assertEqual(len(self.jobs()),1)

    def test_wrong_room_never_ingested(self):
        self.discover();self.fail='wrong'
        self.assertFalse(self.tick()['ok'])
        self.assertFalse(self.jobs())
        self.assertEqual(self.db.execute('SELECT max(id) FROM events').fetchone()[0],10)

    def test_failure_still_restores(self):
        self.discover();self.fail='read'
        rep=self.tick();self.assertFalse(rep['ok']);self.assertTrue(rep['origin_restored'])
        self.assertEqual(self.sequence,[self.origin,self.target,self.origin]);self.assertFalse(self.jobs())
        self.assertEqual(ops.list_unacknowledged_assistant_reads(self.db)[0]['gpt_status'],'read_incomplete')

    def test_store_rollback(self):
        with self.assertRaisesRegex(ValueError,'target_changed_during_ingest'):
            self.store.put(self.target,self.rows,expected_room_id=1)
        self.assertEqual(self.db.execute('SELECT max(id) FROM events').fetchone()[0],10)

    def test_user_takeover(self):
        self.discover();self.fail='user';self.tick()
        self.assertEqual(self.sequence,[self.origin,self.target]);self.assertFalse(self.jobs())

    def test_restore_failure_blocks_draft(self):
        self.discover();self.fail='restore';rep=self.tick()
        self.assertFalse(rep['origin_restored']);self.assertFalse(self.jobs())
        self.assertEqual(ops.list_unacknowledged_assistant_reads(self.db)[0]['gpt_status'],'restore_failed')

    def test_no_repeated_switch_after_incomplete_capture(self):
        self.discover(3);self.tick();self.tick()
        self.assertFalse(self.jobs());self.assertEqual(len(self.sequence),3)
        self.assertEqual(self.db.execute('SELECT state FROM background_task_queue').fetchall(),[('FAILED',)])

    def test_no_draft_history(self):
        self.discover();self.fail='history';self.tick();self.assertFalse(self.jobs())

    def test_stale_preview(self):
        self.discover()
        with self.db:self.db.execute("UPDATE session_sync_tasks SET last_changed_at=datetime('now','-1 hour')")
        self.tick();self.assertEqual(len(self.sequence),1)

    def test_highlight_only_awaits_natural_open(self):
        self.discover();self.fail='highlight'
        rep=self.tick();self.assertFalse(rep['ok']);self.assertTrue(rep['origin_restored'])
        self.tick();self.assertEqual(self.sequence,[self.origin]);self.assertFalse(self.jobs())
        rec,=ops.list_unacknowledged_assistant_reads(self.db)
        self.assertEqual((rec['unread_before'],rec['new_events_fetched'],rec['gpt_status']),(1,0,'read_incomplete'))
        self.store.put(self.target,self.rows,expected_room_id=2)
        with self.db:discovery.reconcile_discovery(self.db,new_event_ids=[11],current_room=self.target)
        self.discover(0)
        self.assertEqual(self.db.execute('SELECT preview_version,task_state FROM session_sync_tasks').fetchone(),(1,'completed_full_body'))
        self.assertFalse(pipeline.reconcile_natural_open(self.db,2,[11],[self.old]))
        self.assertFalse(pipeline.reconcile_natural_open(self.db,2,[10],self.rows))
        self.assertTrue(pipeline.reconcile_natural_open(self.db,2,[11],self.rows))
        self.assertFalse(pipeline.reconcile_natural_open(self.db,2,[11],self.rows))
        rec,=ops.list_unacknowledged_assistant_reads(self.db)
        self.assertEqual((rec['new_events_fetched'],rec['last_new_event_id']),(1,11))
        self.assertEqual(self.db.execute('SELECT source,consent_epoch FROM inbox_draft_jobs').fetchall(),[('natural_open',0)])

    def test_queued_unread_must_still_match(self):
        self.discover();self.tick(False)
        with self.db:self.db.execute("UPDATE session_sync_tasks SET last_changed_at=datetime('now','-7 minutes')")
        with patch.object(pipeline.LiveInbox,'sidebar',return_value={self.target:{'unread':1,'preview':self.text+'!'}}):
            self.tick()
        self.assertEqual(self.sequence,[self.origin]);self.assertFalse(self.jobs())

    def test_queued_unread_live_recheck(self):
        self.discover();self.tick(False)
        with self.db:self.db.execute("UPDATE session_sync_tasks SET last_changed_at=datetime('now','-7 minutes')")
        with patch.object(pipeline.LiveInbox,'sidebar',return_value={self.target:{'unread':1,'preview':self.text}}):
            self.assertEqual(self.tick()['saved_incoming'],1)

    def test_navigation_evidence_is_not_send_evidence(self):
        rows=[list(r) for r in self.db.execute("SELECT message_key,direction,'',body,NULL FROM context_events WHERE room=1 ORDER BY position")]
        with self.db:self.db.execute("INSERT INTO events(room,author,direction,body,position,source) SELECT room,author,direction,'旧导入',5,'snapshot' FROM events WHERE id=5")
        page=(self.origin,rows)
        live=pipeline.LiveInbox(self.store,self.h,self.origin,lambda m:page,lambda:self.state,
            sync.verify_visible_chat_bottom,lambda:False,sync.resolve_real_account_evidence,sync.evaluate_gaps)
        with patch.object(live,'sidebar',return_value={self.origin:{'unread':0,'preview':rows[-1][3]}}):
            self.assertFalse(live.restorable_origin(page,{'scroll_cursor':0.1}))
            self.assertTrue(live.restorable_origin(page,{}))
            self.assertFalse(live.restorable_origin((self.origin,rows[1:]),{}))
        self.assertFalse(sync.verify_visible_chat_bottom(self.db,1,rows)['bottom_evidence_trusted'])

    def test_user_draft_and_pause(self):
        self.discover();self.state['input_state']='has_unsent_text';self.tick()
        self.state['input_state']='empty_verified';auto_sync.set_global_pause(self.db,True);self.tick()
        self.assertEqual(len(self.sequence),1)
        auto_sync.set_global_pause(self.db,False);self.tick();self.assertEqual(len(self.sequence),3)

    def test_self_reply_cancels(self):
        pipeline.set_consent(self.db,True);self.discover();self.tick()
        with self.db:self.db.execute("INSERT INTO events(room,author,direction,body,position,source) VALUES(2,20,'self','已处理',3,'passive')")
        self.assertEqual(pipeline.advance(self.db,self.jobs()[0]),'stale_or_incomplete')

    def test_interrupted_navigation_is_not_replayed(self):
        self.discover();self.tick(False)
        with self.db:
            self.db.execute("UPDATE background_task_queue SET state='RUNNING',reason='navigation_armed'")
        self.h.pop('_bgq_restart_recovered',None);self.tick()
        self.assertEqual(self.sequence,[self.origin])
        self.assertEqual(ops.list_unacknowledged_assistant_reads(self.db)[0]['gpt_status'],'switch_uncertain')

    def test_burst(self):
        self.rows.insert(1,['k-extra','other','李华','进度表有更新吗？',None])
        self.discover(2)
        self.assertEqual(self.tick()['saved_incoming'],2)
        self.assertEqual(json.loads(self.jobs()[0][2]),[11,12])

    def test_worker_uses_separate_connection(self):
        self.discover();self.tick()
        self.patches[-2].stop()
        with patch('time.time',return_value=time.time()+40):
            pipeline.start_worker(self.db)
            pipeline._worker.join(5)
        self.assertEqual(self.db.execute('SELECT status FROM inbox_draft_jobs').fetchone()[0],'awaiting_cloud_consent')

    def test_origin_ambiguous(self):
        self.discover()
        with self.db:
            self.db.execute("INSERT INTO conversations(title,source_key,kind,account_id) VALUES(?,'other-identity','direct',?)",(self.origin,self._test_account_uuid))
        self.tick()
        self.assertEqual(self.sequence,[self.origin])

    def test_transient_banners_between_chat_polls(self):
        stream=notifications.BannerStream()
        item={'app_name':'钉钉','title':self.target,'body':self.text,'instance_id':'nc:42'}
        for n,items in enumerate([[item],[item],[dict(item,body='进度有变化了')],[]]):
            stream.capture({'ok':True,'notifications':items},100+n*.4)
        with patch.object(notifications,'_stream',stream),patch.object(notifications,'probe_notifications',side_effect=AssertionError):
            h={}
            rep=sync.run_notification_background_hook(self.db,h,force=True,now_ts=103)
            self.assertEqual((rep['inserted'],rep['stream_frames'],rep['stream_dropped']),(2,4,0))
            self.assertEqual(sync.run_notification_background_hook(self.db,h,force=True,now_ts=105)['inserted'],0)
            self.assertNotIn(self.target,json.dumps(h,ensure_ascii=False))
        self.assertEqual(self.db.execute('SELECT detected_at FROM notification_events ORDER BY id').fetchall(),[(100,),(100.8,)])
        self.assertEqual(self.db.execute('SELECT max(id) FROM events').fetchone()[0],10)
        self.assertFalse(self.jobs())

    def test_hidden_and_other_apps_never_switch(self):
        raw={'app_name':'钉钉','title':self.target,'body':'新消息'}
        result=notifications.ingest_notifications(self.db,[raw,dict(raw,app_name='其他应用'),dict(raw,bundle_id='other.app')])
        self.assertEqual((result['inserted'],result['filtered']),(1,2))
        self.tick();self.assertEqual(self.sequence,[self.origin]);self.assertFalse(self.jobs())

    def test_banner_stats_survive_empty_frames_and_hide_content(self):
        stream=notifications.BannerStream()
        msg={'app_name':'钉钉','title':self.target,'body':'新消息','instance_id':'banner-2'}
        frame=dict(ok=True,nc_observing=1,dt_observing=1,nc_created=1,dt_created=2)
        stream.capture(dict(frame,nc_windows_scanned=1,notifications=[msg,msg]),101)
        stream.capture(dict(frame,nc_small_skipped=1,notifications=[]),102)
        with patch.object(notifications,'_stream',stream):
            rep=sync.run_notification_background_hook(self.db,{},force=True,now_ts=103)
            self.assertEqual(rep['inserted'],1)
            self.assertTrue(rep['stream_nc_observing'] and rep['stream_dt_observing'])
            counts=rep['stream_counts']
            self.assertEqual((counts['nc_created'],counts['dt_created'],counts['ding_frames']), (1,2,1))
            self.assertEqual((counts['buffered'],counts['hidden'],counts['last_detected_at']), (1,1,101))
            self.assertEqual(rep['unmatched_total'],1)
            self.assertNotIn(self.target,json.dumps(rep,ensure_ascii=False))
            self.assertNotIn('banner-2',json.dumps(rep))
            self.assertFalse(self.jobs())

    def test_banner_only_natural_open_after_failed_switch(self):
        self.notify();self.fail='highlight';self.tick()
        self.store.put(self.target,self.rows,expected_room_id=2)
        auto_sync.ensure_tables(self.db)
        self.assertTrue(pipeline.reconcile_natural_open(self.db,2,[11],self.rows))
        self.assertEqual(self.db.execute('SELECT source,consent_epoch FROM inbox_draft_jobs').fetchall(),[('natural_open_banner',0)])
        self.assertEqual(self.db.execute('SELECT state FROM background_task_queue').fetchall(),[('DONE',)])

    def test_highlight_only_suspends_further_switches(self):
        self.notify();self.fail='highlight';self.tick()
        self.fail='';self.notify('另一条消息');rep=self.tick()
        self.assertEqual(rep['navigation'],'waiting_full_body_on_open')
        self.assertEqual(self.sequence,[self.origin]);self.assertFalse(self.jobs())

    def test_single_window_wait_and_verified_open_after_delay(self):
        self.h.update(chat_window_count=1,_highlight_only_window=(54190,111))
        self.discover();status=self.tick()
        self.assertEqual(status['navigation'],'waiting_full_body_on_open')
        self.assertTrue(status['single_window_passive'])
        self.assertEqual(status['waiting_full_body_rooms'],1)
        query='SELECT task_id,state,reason,updated_at,payload_json FROM background_task_queue'
        row,=self.db.execute(query).fetchall()
        self.assertEqual(row[1:3],('QUEUED','waiting_full_body_on_open'))
        with self.db:
            self.db.execute("UPDATE session_sync_tasks SET last_changed_at=datetime('now','-6 hours')")
        self.tick()
        self.assertEqual(self.db.execute(query).fetchall(),[row])
        self.assertFalse(self.jobs());self.assertEqual(self.sequence,[self.origin])
        self.assertFalse(ops.list_unacknowledged_assistant_reads(self.db))
        self.store.put(self.target,self.rows,expected_room_id=2)
        with self.db:discovery.reconcile_discovery(self.db,new_event_ids=[11],current_room=self.target)
        self.discover(0)
        self.assertFalse(pipeline.reconcile_natural_open(self.db,2,[11],[self.old]))
        self.assertTrue(pipeline.reconcile_natural_open(self.db,2,[11],self.rows))
        self.assertFalse(pipeline.reconcile_natural_open(self.db,2,[11],self.rows))
        self.assertEqual(self.tick()['waiting_full_body_rooms'],0)
        self.assertEqual(self.tick()['navigation'],'passive_listening')
        self.assertEqual(self.db.execute(query).fetchone()[1:3],('DONE','saved_on_natural_open'))
        self.assertEqual(len(self.jobs()),1);self.assertEqual(self.jobs()[0][-1],0)

    def test_wait_never_changes_other_window_or_lease(self):
        self.discover();self.tick(False)
        query='SELECT state,reason,updated_at,payload_json FROM background_task_queue'
        before=self.db.execute(query).fetchall();self.assertTrue(before)
        ops.mark_passive_wait(self.db,'dingtalk','default',222)
        ops.mark_passive_wait(self.db,'dingtalk','different',111)
        self.assertEqual(self.db.execute(query).fetchall(),before)
        with self.db:self.db.execute("UPDATE background_task_queue SET lease_owner='other'")
        ops.mark_passive_wait(self.db,'dingtalk','default',111)
        self.assertEqual(self.db.execute(query).fetchall(),before)

    def test_same_window_guard_survives_listener_restart(self):
        start=dict(self.h)
        self.discover();self.fail='highlight';self.tick()
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'state'
            for bad in ['{','null','{"_highlight_only_window":[0,111]}']:
                path.write_text(bad)
                self.assertIsNone(sync.prior_highlight_guard(path))
            path.write_text(json.dumps(sync.sanitize_health_payload(self.h)))
            self.h=dict(start,_highlight_only_window=sync.prior_highlight_guard(path))
        self.fail='';self.notify('新的消息')
        self.assertTrue(self.tick()['selection_highlight_only'])
        self.assertEqual(self.sequence,[self.origin])
        self.h['window_number']+=1
        self.assertFalse(self.tick(False)['selection_highlight_only'])

    def test_target_with_previous_chat_bubbles(self):
        self.discover();self.rows.insert(0,['mk_r1_5','other','','未知联系人发言',None]);self.tick()
        self.assertEqual(self.db.execute('SELECT max(id) FROM events').fetchone()[0],10)
        self.assertFalse(self.jobs())

    def extra_cycle(self):
        auto_sync.save_sync_config(self.db,{'mode':'silent'})
        self.h.update(account_id=self._test_account_uuid,account_verified=True)
        pages=list(sync.verified_extra_pages(self.db,self.origin,[(self.target,self.rows,None,{'source_window':'extra_window_silent'})]))
        rep=auto_sync.execute_pending_sync_cycle(self.store,self.origin,origin_room_id=1,
            silent_extra_windows_fn=lambda:pages,reconcile_fn=discovery.reconcile_discovery)
        self.assertNotIn('error',rep.get('skipped_reason') or '')
        sync.route_extra_pages(self.db,self.h,pages,rep)

    def test_secondary_window_verified_no_main_switch(self):
        self.discover();self.extra_cycle();self.extra_cycle();self.tick()
        self.assertEqual(self.sequence,[self.origin]);self.assertEqual(self.h['independent_batches_verified'],1)
        self.assertEqual(self.db.execute('SELECT tail,source,consent_epoch FROM inbox_draft_jobs').fetchall(),[(11,'independent_chat_window',0)])
        self.assertEqual(self.db.execute('SELECT count(*) FROM assistant_read_records').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM real_send_receipts').fetchone()[0],0)

    def test_delayed_queued_secondary_requires_batch_anchor(self):
        self.discover();self.tick(False)
        with self.db:
            self.db.execute("UPDATE session_sync_tasks SET last_changed_at=datetime('now','-2 hours')")
        self.extra_cycle();self.extra_cycle()
        self.assertEqual(self.db.execute('SELECT state,reason FROM background_task_queue').fetchall(),
                         [('DONE','saved_independent_chat_window')])
        self.assertEqual(len(self.jobs()),1)
        self.assertEqual(self.jobs()[0][-1],0)

    def test_empty_toast_then_text_no_false_body(self):
        stream=notifications.BannerStream()
        stream.capture(dict(ok=True,dt_toasts_scanned=1,dt_no_children=1,dt_empty=1),100)
        stream.capture(dict(ok=True,dt_toasts_scanned=1,dt_unsafe=1),101)
        with patch.object(notifications,'_stream',stream):
            rep=sync.run_notification_background_hook(self.db,{},force=True,now_ts=102)
            self.assertEqual(rep['inserted'],0)
            msg=dict(platform='dingtalk',source_type='dingtalk_toast_ax',notification_title=self.target,
                     preview_text=self.text,instance_id='dtwin:5')
            for ts in (103,104):
                stream.capture(dict(ok=True,dt_toasts_scanned=1,dt_recovered=1,notifications=[msg]),ts)
            stream.capture({'ok':True},105)
            rep=sync.run_notification_background_hook(self.db,{},force=True,now_ts=106)
            self.assertEqual(rep['inserted'],1)
            counts=rep['stream_counts']
            self.assertEqual([counts[k] for k in ('dt_empty','dt_no_children','dt_unsafe','dt_recovered','dt_last_seen')],[1,1,1,2,104])
            self.assertNotIn(self.text,json.dumps(rep,ensure_ascii=False))
            self.assertEqual(self.db.execute('SELECT max(id) FROM events').fetchone()[0],10)
            self.assertFalse(self.jobs())

    def test_banner_stream_busy_db(self):
        stream=notifications.BannerStream()
        stream.capture({'ok':True,'notifications':[{'app_name':'钉钉','title':self.target,'body':self.text}]},100)
        with patch.object(notifications,'_stream',stream):
            import sqlite3
            with patch.object(notifications,'install_multichannel_tables',side_effect=sqlite3.OperationalError('busy')):
                self.assertFalse(notifications.run_notification_poll_tick(self.db,now_ts=101)['ok'])
            self.assertEqual(notifications.run_notification_poll_tick(self.db,now_ts=102)['inserted'],1)
            self.assertEqual(notifications.run_notification_poll_tick(self.db,now_ts=103)['inserted'],0)

    def test_secondary_window_matches_banner(self):
        self.notify();self.extra_cycle();self.tick()
        self.assertEqual(self.sequence,[self.origin]);self.assertEqual(len(self.jobs()),1)
        self.assertEqual(self.db.execute('SELECT matched_event_id FROM notification_events').fetchall(),[(11,)])

    def test_secondary_history_without_incoming_evidence(self):
        self.extra_cycle();self.assertFalse(self.jobs())
        self.assertEqual(self.db.execute('SELECT max(id) FROM events').fetchone()[0],11)

    def test_secondary_conflict_or_duplicate_window(self):
        extra=(self.target,self.rows,None,None)
        self.assertFalse(list(sync.verified_extra_pages(self.db,self.origin,[extra,extra])))
        self.assertFalse(list(sync.verified_extra_pages(self.db,self.target,[extra])))
        self.rows[0][0]='mk_r1_5'
        self.assertFalse(list(sync.verified_extra_pages(self.db,self.origin,[extra])))


if __name__=='__main__':
    unittest.main()

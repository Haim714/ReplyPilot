"""Exercise real hooks on isolated SQLite; never navigate, send, or use a cloud API."""
import json
import sqlite3
import time
import unittest
from contextlib import closing
from unittest.mock import patch

import ai_assistant
import background_ops as ops


# 逻辑增量 4062/4063: deterministic AX bottom probe stub scoped strictly to module lifecycle (NEVER mutates on import!).
def _test_independent_bottom_probe(expected_room_title=None):
    return {'ok': True, 'independent_bottom_evidence': True, 'reason': 'test_ax_content_bottom_geometry',
            'jump_hint': False, 'has_content_geometry': True, 'at_bottom_geometry': True,
            'room': expected_room_title or ''}

import background_sync as sync
import discover_sessions as discovery
import foreground_capture as foreground
import inbox_pipeline as inbox
import notification_watcher as nw
import passive_overlap as overlap
import verify_inbox_pipeline as fixtures
from check_passive_burst import coverage, unopened_wave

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


class PassiveInbox(unittest.TestCase):
    def setUp(self):
        t = self.t = fixtures.Inbox()
        self.addCleanup(t.doCleanups)
        t.setUp()
        self.db = t.db
        ops.update_background_policy(self.db, dict(background_mode='zero_interference',
            allow_change_unread=True, allow_move_mouse=True, allow_activate_dingtalk=True))
        self.h = t.h
        self.h.update(account_id=t._test_account_uuid,account_verified=True,chat_window_count=1)

    def tearDown(self):
        self.assertEqual(self.t.sequence, [self.t.origin])
        self.assertEqual(self.db.execute('SELECT count(*) FROM real_send_receipts').fetchone()[0], 0)
        self.assertEqual(self.db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def banner(self, number, text=None):
        return dict(app_name='钉钉',title=self.t.target,body=text or self.t.text,instance_id=f'nc:{number}')

    def publish(self, rows=None):
        rows = rows or self.t.rows
        self.t.store.put(self.t.target,rows,expected_room_id=2)
        ids = [r[0] for r in self.db.execute('SELECT id FROM events WHERE room=2 AND id>10 ORDER BY id')]
        with self.db:
            discovery.reconcile_discovery(self.db,new_event_ids=ids,current_room=self.t.target)
        return inbox.reconcile_natural_open(self.db,2,ids,rows)

    def task(self):
        entries = self.db.execute("SELECT task_id,created_at,state,payload_json FROM background_task_queue WHERE task_type='select_session'").fetchall()
        self.assertEqual(len(entries),1)
        tid,created,state,raw = entries[0]
        return (tid,created),state,json.loads(raw)

    def test_live_hook_actually_polls_and_deduplicates(self):
        stream = nw.BannerStream()
        now = time.time()
        a,b = self.banner(1),self.banner(2,'第二条')
        stream.capture({'ok':True,'notifications':[a]},now)
        with patch.object(nw,'_stream',stream), patch.object(nw,'_last_probe_fallback_at',now-11), \
                patch.object(nw,'probe_notifications',return_value=dict(ok=True,notifications=[a,b])) as probe:
            first = sync.run_notification_background_hook(self.db,self.h,force=True)
            self.assertEqual((first['inserted'],first['updated']),(2,1))
            self.assertEqual(first['fallback']['successes'],1)
            self.assertTrue(first['fallback_ran'])
            self.assertFalse(sync.run_notification_background_hook(self.db,self.h,force=True)['fallback_ran'])
            sync.run_notification_background_hook(self.db,self.h,force=True,now_ts=now+90)
            probe.assert_called_once_with(summary_only=False)
            self.assertNotIn(self.t.text,json.dumps(first,ensure_ascii=False))
            self.assertNotIn(self.t.target,json.dumps(first,ensure_ascii=False))
        self.assertFalse(self.t.jobs())

    def test_fallback_error_keeps_stream_and_recovers(self):
        stream = nw.BannerStream()
        stream.capture({'ok':True,'notifications':[self.banner(1)]},time.time())
        with patch.object(nw,'_stream',stream), patch.object(nw,'_last_probe_fallback_at',0), \
                patch.object(nw,'probe_notifications',side_effect=[OSError(self.t.text),dict(ok=True,notifications=[])]):
            status = sync.run_notification_background_hook(self.db,self.h,force=True)
            self.assertEqual((status['ok'],status['inserted'],status['fallback']['failures']),(True,1,1))
            self.assertEqual(status['fallback']['last_error'],'OSError')
            nw._last_probe_fallback_at -= 11
            stats = sync.run_notification_background_hook(self.db,self.h,force=True)['fallback']
            self.assertEqual((stats['attempts'],stats['successes'],stats['last_ok']),(2,1,True))

    def test_blank_dingtalk_popup_wakes_once_without_inventing_messages(self):
        stream=nw.BannerStream()
        h=dict(self.h,session_verified=True,storage_ok=True,live_account_verified=True,
               background_ops_status={'passive_only':True})
        empty=dict(ok=True,dt_toasts_scanned=1,dt_empty=1,dt_no_children=1,notifications=[])
        with patch.object(nw,'_stream',stream):
            for frame in (dict(ok=True,nc_windows_scanned=1),dict(ok=True,dt_toasts_scanned=1,dt_unsafe=1)):
                stream.capture(frame,time.time())
                self.assertFalse(sync.wait_sidebar_or_timeout(h,0))
            stream.capture(empty,time.time())
            for change in (dict(auto_sync_paused=True),dict(account_id='other'),dict(storage_ok=False),
                           dict(live_account_verified=False),dict(session_verified=False),dict(background_ops_status={})):
                self.assertFalse(sync.wait_sidebar_or_timeout(dict(h,**change),0))
            self.assertTrue(sync.wait_sidebar_or_timeout(h,0))
            self.assertLess(sync.sidebar_interval(h),1)
            for i in range(13):
                stream.capture(empty,time.time())
                self.assertFalse(sync.wait_sidebar_or_timeout(h,0))
            self.assertEqual(sync.sidebar_interval(h,time.time()+10),2)
            rep=sync.run_notification_background_hook(self.db,h,force=True,now_ts=time.time())
            self.assertEqual((h['sidebar_wakes'],rep['stream_counts']['dt_empty'],rep['inserted']),(1,14,0))
            self.assertFalse(nw.get_multichannel_summary(self.db)['by_channel'])
            self.assertFalse(self.t.jobs())

    def test_repeated_popup_and_banner_coalesce_and_stale_signal_expires(self):
        stream=nw.BannerStream()
        frame=dict(ok=True,dt_toasts_scanned=1,dt_empty=1,notifications=[self.banner(1)])
        stream.capture(frame,time.time())
        self.assertTrue(stream.wait_sidebar_signal(0))
        stream.capture(frame,time.time())
        self.assertFalse(stream.wait_sidebar_signal(0))
        stream.capture(dict(ok=True),time.time())
        stream.capture(frame,time.time())
        self.assertTrue(stream.wait_sidebar_signal(0))
        stream.capture(dict(ok=True,notifications=[self.banner(2)]),time.time())
        with patch('time.monotonic',return_value=time.monotonic()+3):
            self.assertFalse(stream.wait_sidebar_signal(0))
        self.assertEqual(len(stream.drain()[1]),3)

    def test_missing_body_not_counted_as_a_recovered_preview(self):
        stream=nw.BannerStream()
        frame=dict(ok=True,nc_empty=1,nc_single_line=1,dt_recovered=1,notifications=[
            self.banner(1,'您有 1 条新消息'),dict(self.banner(2),source_type='dingtalk_toast_ax'),
            self.banner(3),dict(self.banner(4),app_name='other')])
        for _ in range(2):
            stream.capture(frame,time.time())
        self.assertEqual([stream.counts[k] for k in ('nc_empty','nc_single_line','dt_recovered',
            'nc_previews','dt_previews','hidden','buffered')],[2,2,2,1,1,1,3])
        self.assertNotIn(self.t.text,json.dumps(stream.counts,ensure_ascii=False))

    def test_zero_interference_blocks_legacy_foreground_permission(self):
        self.assertEqual(foreground.policy_gate(self.db)['reason'],'passive_only')
        self.t.notify()
        self.t.discover()
        with patch.object(foreground,'run_foreground_capture_tick',side_effect=AssertionError('foreground')) as fg, \
                patch.object(ops,'select_session_zero_interference',side_effect=AssertionError('select')) as select:
            self.assertEqual(sync.run_foreground_capture_hook(self.db,self.h,store=self.t.store,force=True)['reason'],'passive_only')
            self.assertTrue(self.t.tick()['passive_only'])
            fg.assert_not_called()
            select.assert_not_called()
            self.assertFalse(self.t.jobs())

    def test_manual_arguments_cannot_override_passive_or_paused_mode(self):
        self.t.discover()
        self.t.tick()
        initial=self.task()[0]
        for mode in ('zero_interference','listen_suggest_only','foreground_assisted','user_idle'):
            ops.update_background_policy(self.db,dict(background_mode=mode))
            sync.auto_sync.set_global_pause(self.db,mode=='user_idle')
            with patch.object(ops,'run_bg_ops_bridge') as bridge,patch.object(self.t,'read') as read:
                self.assertFalse(ops.select_session_zero_interference(self.db,room_id=2,room_title=self.t.target)['ok'])
                self.assertFalse(ops.scroll_history_zero_interference(self.db,room_id=2)['ok'])
                self.assertFalse(ops.run_multi_contact_batch_view(self.db,origin_room_title=self.t.origin,
                    window_number=111,read_and_ingest_fn=read)['ok'])
                result=ops.run_background_ops_tick(self.db,self.h,window_number=111,origin_room_title=self.t.origin,
                    read_body_fn=read,passive_only=False,allow_live_window_ops=True)
                if mode=='zero_interference': self.assertTrue(result['passive_only'])
                bridge.assert_not_called()
                read.assert_not_called()
                self.assertEqual(self.task()[:2],(initial,'QUEUED'))

    def test_pause_before_ax_restore_does_not_switch_again(self):
        ops.update_background_policy(self.db,dict(background_mode='user_idle'))
        def read(**kw):
            sync.auto_sync.set_global_pause(self.db,True)
            return {'ok':True}
        with patch.object(ops,'run_bg_ops_bridge',return_value={'ok':True}) as bridge:
            result=ops.select_session_zero_interference(self.db,room_id=2,room_title=self.t.target,
                    origin_room_title=self.t.origin,read_body_fn=read)
            self.assertFalse(result['origin_restored'])
            self.assertEqual(bridge.call_count,1)

    def test_legacy_foreground_mode_is_separate_and_fails_closed(self):
        a=sync.auto_sync
        a.save_sync_config(self.db,dict(mode='idle_auto_sync',read_state_warning_acked=True,paused=False))
        for mode in ('zero_interference','user_idle','listen_suggest_only'):
            ops.update_background_policy(self.db,dict(background_mode=mode))
            self.assertFalse(a._legacy_action_allowed(self.db))
            with patch.object(a,'default_inspect_env') as inspect,patch.object(a,'default_select_title') as select:
                rep=a.execute_pending_sync_cycle(self.t.store,self.t.origin)
                self.assertEqual(rep['skipped_reason'],'legacy_navigation_disabled_by_background_policy')
                inspect.assert_not_called()
                select.assert_not_called()
        ops.update_background_policy(self.db,dict(background_mode='foreground_assisted'))
        self.assertTrue(a._legacy_action_allowed(self.db))
        a.set_global_pause(self.db,True)
        self.assertFalse(a._legacy_action_allowed(self.db))
        with closing(sqlite3.connect(':memory:')) as missing:
            self.assertFalse(a._legacy_foreground_enabled(missing))

    def test_independent_window_without_selection(self):
        self.t.notify()
        self.t.discover()
        self.t.tick()
        self.t.extra_cycle()
        self.t.extra_cycle()
        self.assertEqual(self.h['independent_batches_verified'],1)
        rows=self.db.execute('SELECT channel,matched_event_id FROM multichannel_candidates ORDER BY channel').fetchall()
        self.assertEqual(rows,[('independent_chat_window',11),('notification_banner',11),('session_list',11)])
        self.assertEqual(len(self.t.jobs()),1)

    def test_independent_reader_requires_live_account_before_probe(self):
        self.h.update(session_verified=True,live_account_verified=True)
        page=(self.t.target,self.t.rows,None,None)
        with patch.object(sync.auto_sync,'default_read_extra_windows',return_value=[page]) as probe:
            for guard in ({'live_account_verified':False},{'session_verified':False},
                          {'account_verified':False},{'account_id':'other'}):
                self.assertEqual(sync.read_verified_extra_pages(self.db,dict(self.h,**guard),self.t.origin),[])
            with patch.object(sync.auto_sync,'get_sync_config',return_value={'paused':True}):
                self.assertEqual(sync.read_verified_extra_pages(self.db,self.h,self.t.origin),[])
            probe.assert_not_called()
            self.assertEqual(sync.read_verified_extra_pages(self.db,self.h,self.t.origin),[page])
            probe.assert_called_once_with()

    def test_no_banner_list_alone_no_body_or_draft(self):
        self.sidebar(self.t.old[3])
        inbox.set_consent(self.db,True)
        for i in range(1,4):
            self.t.text=f'第{i}条预览'
            self.t.discover(i)
            self.t.tick()
        self.assertEqual(self.task()[2]['unread_before'],3)
        self.assertEqual(self.db.execute("SELECT unread_hint,matched_event_id FROM multichannel_candidates WHERE channel='session_list' ORDER BY id").fetchall(),[(1,None),(2,None),(3,None)])
        self.assertEqual(self.db.execute('SELECT max(id) FROM events').fetchone()[0],10)
        self.assertFalse(self.t.jobs())

    def sidebar_payload(self, text, unread):
        items=[dict(r='text',x=10,y=10,w=120,h=20,v=self.t.target),
               dict(r='text',x=10,y=31,w=245,h=20,v=text),
               dict(r='btn',x=270,y=31,w=20,h=20,v=str(unread))]
        return dict(ok=True,active=0,visible_windows=1,containers=[dict(role='AXTable',x=0,y=0,w=300,h=60,items=items)])

    def observe_sidebar(self, text, unread):
        discovery.discover(self.db,self.sidebar_payload(text,unread),current_room=self.t.origin)
        self.t.tick()

    def growth_health(self):
        now=time.time()
        return dict(self.h,session_verified=True,live_account_verified=True,storage_ok=True,
                    _last_list_hint_at=now,last_ok_read=now,_live_account_read_at=now,
                    background_ops_status={'passive_only':True})

    def test_unopened_measurement_counts_previews_not_badge(self):
        self.sidebar(self.t.old[3])
        h=dict(self.growth_health(),discovered_rows=1)
        self.assertEqual(unopened_wave(self.db,h,10,0)['state'],'no_wave_yet')
        for n in (1,2,4,5,7,8,9,10):
            self.observe_sidebar(f'测试{n:02d}',n)
        report=unopened_wave(self.db,h,10,0)
        self.assertEqual(report['state'],'unopened_snapshot')
        self.assertEqual(report['unseen'],[3,6])
        self.assertEqual((report['peak'],report['exact_numbered'],report['prior_versions']),(10,8,7))
        self.assertTrue(report['single_queued_at_peak'])
        self.assertNotIn('测试',json.dumps(report,ensure_ascii=False))
        self.assertEqual(unopened_wave(self.db,h,10,1)['distinct_ordinals'],7)
        for args in (dict(active_room_id=2),dict(window_mode_7='other_space'),dict(last_ok_read=0)):
            self.assertEqual(unopened_wave(self.db,dict(h,**args),10,0)['state'],'inconclusive')
        self.t.store.put(self.t.target,self.t.rows,expected_room_id=2)
        self.assertEqual(unopened_wave(self.db,h,10,0)['state'],'not_unopened')

    def test_missing_ordinals_and_sticky_badge_only_accelerate(self):
        from sidebar_evidence import staged_counts
        self.sidebar(self.t.old[3])
        for n in (1,3):
            self.observe_sidebar('[有人@我] 李华:相同预览',n)
        counts=staged_counts(self.db)
        self.assertEqual((counts['missing'],counts['observed'],counts['mention_alerts']),(1,2,1))
        h=self.growth_health()
        h['_last_list_hint_at']-=12
        self.assertFalse(sync.burst_sidebar_ready(h))
        h['background_ops_status']['staged']=counts
        self.assertTrue(sync.burst_sidebar_ready(h))
        self.assertFalse(sync.burst_sidebar_ready(dict(h,user_typing=True)))
        self.assertFalse(self.t.jobs())

    def test_growth_during_nap_updates_only_existing_wave(self):
        self.sidebar(self.t.old[3])
        self.observe_sidebar('重复消息',1)
        h=self.growth_health()
        initial,_,payload=self.task()
        before=self.db.execute("SELECT value FROM sync_state WHERE key='discovery_last'").fetchone()
        probe=self.sidebar_payload('重复消息',2)
        container=probe['containers'][0]
        container['h']=150
        container['items']+=[dict(r='text',x=10,y=83,w=120,h=20,v='额外会话'),
            dict(r='text',x=10,y=104,w=245,h=20,v='不同会话预览'),dict(r='btn',x=270,y=104,w=20,h=20,v='4')]
        with patch.object(sync,'scrolling',return_value=False),patch.object(sync,'session_probe',return_value=probe) as p:
            self.assertEqual(sync.sample_unread_growth(self.db,h),1)
            self.assertEqual(sync.sample_unread_growth(self.db,h),0)
            self.assertEqual(p.call_count,1)
            h['_last_growth_check']=0
            self.assertEqual(sync.sample_unread_growth(self.db,h),0)
            self.assertEqual((h['sidebar_growth_checks'],h['sidebar_growth_hints']),(2,1))
        ident,state,after=self.task()
        self.assertEqual((ident,state,after['batch_id'],after['unread_before']),(initial,'QUEUED',payload['batch_id'],2))
        self.assertEqual(after['prior_sources'],[dict(key=payload['source_key'],unread=1)])
        self.assertEqual(self.db.execute("SELECT value FROM sync_state WHERE key='discovery_last'").fetchone(),before)
        self.assertEqual(self.db.execute('SELECT room_id,unread FROM session_sync_tasks').fetchall(),[(2,2)])
        self.assertEqual(self.db.execute('SELECT unread_hint FROM multichannel_candidates ORDER BY id').fetchall(),[(1,),(2,)])
        self.assertFalse(self.t.jobs())

    def test_thirteen_unread_other_chat_behind_only_allows_list_growth(self):
        self.sidebar(self.t.old[3])
        self.observe_sidebar('测试02',2)
        first=self.task()[0]
        h=dict(self.growth_health(),discovered_rows=14,in_history_browse_mode=True,
               bottom_evidence_trusted=False,bottom_evidence_reason='visible_tail_behind_db_latest',
               visible_tail_event_id=3,latest_db_event_id=5,scroll_cursor=None)
        with patch.object(sync,'scrolling',return_value=False),patch.object(sync,'session_probe') as probe:
            for n in (4,6,7,8,9,10,11,12,13):
                h['_last_growth_check']=0
                probe.return_value=self.sidebar_payload(f'测试{n:02d}',n)
                self.assertEqual(sync.sample_unread_growth(self.db,h),1)
        report=unopened_wave(self.db,h,10,0,13)
        self.assertEqual(report['state'],'unopened_snapshot')
        self.assertTrue(report['other_chat_history_flag_now'])
        self.assertEqual((report['observations'],report['exact_numbered'],report['unseen']),(10,10,[1,3,5]))
        self.assertEqual((report['prior_versions'],h['sidebar_growth_behind_checks']),(9,9))
        self.assertEqual(self.task()[:2],(first,'QUEUED'))
        self.assertTrue(h['in_history_browse_mode'])
        self.assertFalse(h['bottom_evidence_trusted'])
        self.assertEqual(self.db.execute('SELECT max(id) FROM events').fetchone()[0],10)
        self.assertFalse(self.t.jobs())

    def test_unreadable_pause_retains_single_peak_task(self):
        self.sidebar(self.t.old[3])
        self.observe_sidebar('测试13',13)
        h=dict(self.growth_health(),window_mode_7='other_space')
        for state,retained in [('QUEUED',True),('PAUSED_UNREADABLE',True),('CANCELLED',False)]:
            self.db.execute("UPDATE background_task_queue SET state=? WHERE task_type='select_session'",(state,))
            report=unopened_wave(self.db,h,10,0,13)
            self.assertEqual(report['state'],'inconclusive')
            self.assertEqual(report['queue_state'],state)
            self.assertEqual(report['single_queued_at_peak'],state=='QUEUED')
            self.assertEqual(report['single_retained_at_peak'],retained)

    def test_behind_flag_rejects_scroll_foreground_wrong_room_and_window_changes(self):
        self.sidebar(self.t.old[3])
        self.observe_sidebar('测试01',1)
        h=dict(self.growth_health(),discovered_rows=14,in_history_browse_mode=True,
               bottom_evidence_trusted=False,bottom_evidence_reason='visible_tail_behind_db_latest',
               visible_tail_event_id=3,latest_db_event_id=5,scroll_cursor=None)
        with patch.object(sync,'scrolling',return_value=False) as scroll, \
                patch.object(sync,'session_probe',return_value=self.sidebar_payload('测试02',2)) as probe:
            for guard in (dict(bottom_evidence_reason='user_scrolling'),dict(scroll_cursor=.6),
                          dict(window_mode_7='foreground_visible'),dict(chat_window_count=2),
                          dict(visible_tail_event_id=10),dict(latest_db_event_id=3),
                          dict(visible_tail_event_id=1,latest_db_event_id=2)):
                self.assertEqual(sync.sample_unread_growth(self.db,dict(h,**guard)),0)
            scroll.return_value=True
            self.assertEqual(sync.sample_unread_growth(self.db,h.copy()),0)
            probe.assert_not_called()
            scroll.return_value=False
            for guard in (dict(active=1),dict(window_bound=0),dict(window_mode_7='foreground_visible')):
                with patch.object(sync,'window_state',return_value=dict(self.t.state,**guard)):
                    self.assertEqual(sync.sample_unread_growth(self.db,h.copy()),0)
            for guard in (dict(active=1),dict(visible_windows=2),dict(active=None),dict(visible_windows=None)):
                probe.return_value=dict(self.sidebar_payload('测试02',2),**guard)
                self.assertEqual(sync.sample_unread_growth(self.db,h.copy()),0)
            def mode_changed():
                ops.update_background_policy(self.db,dict(background_mode='foreground_assisted'))
                return self.sidebar_payload('测试02',2)
            probe.side_effect=mode_changed
            self.assertEqual(sync.sample_unread_growth(self.db,h.copy()),0)
        self.assertEqual(self.task()[2]['unread_before'],1)

    def test_growth_refuses_unsafe_or_stale_reads(self):
        self.sidebar(self.t.old[3])
        self.observe_sidebar('第一条',1)
        h=self.growth_health()
        with patch.object(sync,'scrolling',return_value=False) as scroll, \
                patch.object(sync,'session_probe',return_value=self.sidebar_payload('第二条',2)) as probe:
            for guard in (dict(_last_list_hint_at=0),dict(_live_account_read_at=0),dict(last_ok_read=0),
                          dict(live_account_verified=False),dict(session_verified=False),dict(account_id='different'),
                          dict(user_typing=True),dict(ime_composing=True),dict(in_history_browse_mode=True),
                          dict(active_room_id=2),dict(storage_ok=False),dict(background_ops_status={})):
                self.assertEqual(sync.sample_unread_growth(self.db,dict(h,**guard)),0)
            scroll.return_value=True
            self.assertEqual(sync.sample_unread_growth(self.db,h),0)
            scroll.return_value=False
            with patch.object(sync.auto_sync,'get_sync_config',return_value=dict(paused=True)):
                self.assertEqual(sync.sample_unread_growth(self.db,h),0)
            probe.assert_not_called()
            for guard in (dict(dingtalk_pid=1),dict(number=2),dict(user_typing=True),dict(window_mode_7='other_space')):
                with patch.object(sync,'window_state',return_value=dict(self.t.state,**guard)):
                    self.assertEqual(sync.sample_unread_growth(self.db,h.copy()),0)
        self.assertEqual(self.task()[2]['unread_before'],1)

    def test_clock_only_refresh_not_another_hint(self):
        self.sidebar(self.t.old[3])
        self.observe_sidebar('同文',1)
        with self.db:
            self.db.execute('UPDATE session_sync_tasks SET preview_version=preview_version+1,change_kinds=?',
                            (json.dumps(['time_changed']),))
        self.t.tick()
        self.observe_sidebar('同文',2)
        self.assertEqual(self.db.execute('SELECT unread_hint FROM multichannel_candidates ORDER BY id').fetchall(),[(1,),(2,)])
        self.assertEqual(self.task()[2]['unread_before'],2)

    def unanchored(self, texts, skipped=(), above=0):
        t=self.t
        self.sidebar(t.old[3])
        rows=[]
        for n,text in enumerate(texts,1):
            rows.append([f'k{n+10}','other',t.old[2],text,None])
            if n not in skipped:
                self.observe_sidebar(text.replace('\n',' '),n)
        self.sidebar(texts[-1].replace('\n',' '))
        t.store.put(t.target,rows[above:],expected_room_id=2)
        self.assertEqual(self.db.execute('SELECT status FROM pending_work WHERE room=2').fetchall(),[('waiting_anchor',)])
        self.h.update(active_room_id=2,storage_ok=True,session_verified=True,live_account_verified=True,
                      window_bound=True,_live_account_read_at=time.time())
        extended=[t.old]+rows
        evidence=[dict(key=r[0],direction=r[1],sender=r[2],sender_type='human',path='structured',
                       clipped=False,body_incomplete=False) for r in extended]
        return rows[above:],[t.target,extended,evidence]

    def attempt(self,rows,**opts):
        args=dict(store=self.t.store,h=self.h,page=(self.t.target,rows),metadata={'scroll_cursor':1},
                  scrolling=lambda:False,window_ok=lambda:True)
        return overlap.try_overlap(**dict(args,**opts))

    def group_wave(self,last='末行\n换行'):
        with self.db:
            self.db.execute("UPDATE conversations SET kind='group' WHERE id=2")
        self.sidebar('李华：'+self.t.old[3])
        long='长'*425
        bodies=[long,long,'第一\n行','甲\n乙','丙\n丁',long,'同文','同文','甲\n乙','甲\n丁','乙\n丙',last]
        rows=[]
        for n,text in enumerate(bodies,1):
            author='王明' if n in (2,8) else '李华'
            rows.append([f'key-{n}','other',author,text,None])
            preview=author+'：'+text.replace('\n',' ')[:100]
            self.observe_sidebar(preview,n)
        self.sidebar(preview)
        self.t.store.put(self.t.target,rows[6:],expected_room_id=2)
        self.h.update(active_room_id=2,storage_ok=True,session_verified=True,live_account_verified=True,
                      window_bound=True,_live_account_read_at=time.time())
        extended=[self.t.old]+rows
        evidence=[dict(key=r[0],direction=r[1],sender=r[2],sender_type='human',sender_source='header_name',
                       path='structured',clipped=False,body_incomplete=False) for r in extended]
        return rows[6:],[self.t.target,extended,evidence]

    def badge_wave(self,follow=True,mention='@小麦'):
        with self.db:
            self.db.execute("UPDATE conversations SET kind='group' WHERE id=2")
        self.sidebar('李华：'+self.t.old[3])
        texts=[mention+' 明天发一下进度吗？']
        if follow:
            texts.append('补充信息')
        for n,text in enumerate(texts,1):
            self.observe_sidebar('[有人@我] 李华:'+text,n)
        self.sidebar('李华:'+texts[-1])
        rows=[self.t.old]+[[f'group-{n}','other','李华',text,None] for n,text in enumerate(texts,1)]
        evidence=[dict(key=r[0],direction=r[1],sender=r[2],sender_type='human',sender_source='header_name',
                       path='structured',clipped=False,body_incomplete=False) for r in rows]
        self.t.store.put(self.t.target,rows,evidence=evidence,expected_room_id=2)
        ids=list(range(11,11+len(texts)))
        with self.db:
            discovery.reconcile_discovery(self.db,new_event_ids=ids,current_room=self.t.target)
            self.db.execute("UPDATE events SET captured_at=datetime('now','+2 seconds') WHERE id>=11")
        nw.reconcile_multichannel_with_events(self.db,2)
        self.assertTrue(sync.route_verified_open(self.db,2,rows,ids))
        self.assertFalse(sync.route_verified_open(self.db,2,rows,ids))
        self.assertEqual(len(self.t.jobs()),1)
        return ids,self.db.execute('SELECT i.person FROM identities i JOIN events e ON i.id=e.author WHERE e.id=11').fetchone()[0]

    def test_one_group_mention(self):
        ids,person=self.badge_wave(False)
        self.assertTrue(inbox._draft_speaker(self.db,2,ids,'group',person))

    def test_sticky_badge_followup(self):
        ids,person=self.badge_wave()
        self.assertEqual(self.db.execute("SELECT event_id FROM message_relations WHERE source='sidebar_badge'").fetchall(),[(11,)])
        self.assertTrue(inbox._draft_speaker(self.db,2,ids,'group',person))
        with self.db:
            self.db.execute("UPDATE events SET body='@其他成员 请确认' WHERE id=12")
        self.assertFalse(inbox._draft_speaker(self.db,2,ids,'group',person))

    def test_broadcast_not_owner(self):
        ids,person=self.badge_wave(mention='@所有人')
        self.assertFalse(inbox._draft_speaker(self.db,2,ids,'group',person))

    def test_group_loaded_suffix(self):
        rows,obs=self.group_wave()
        with patch.object(overlap,'read_overlap',return_value=obs):
            extended=self.attempt(rows)
            self.assertTrue(extended)
            self.assertFalse(self.attempt(rows))
        ids=list(range(11,23))
        with self.db:
            discovery.reconcile_discovery(self.db,new_event_ids=ids,current_room=self.t.target)
        self.assertEqual(nw.reconcile_multichannel_with_events(self.db,2)['merged'],12)
        self.assertTrue(sync.route_verified_open(self.db,2,rows,ids,extended))
        self.assertFalse(sync.route_verified_open(self.db,2,rows,ids,extended))
        saved=self.db.execute('''SELECT e.message_key,i.label,e.body,e.raw_body FROM context_events e
            JOIN identities i ON e.author=i.id WHERE e.room=2 AND e.id>10 ORDER BY e.position''').fetchall()
        self.assertEqual(saved,[(r[0],r[2],r[3],r[3]) for r in extended[1:]])
        self.assertEqual(self.db.execute("SELECT count(*) FROM multichannel_candidates WHERE is_truncated=1").fetchone()[0],3)
        job,=self.t.jobs()
        self.assertEqual((json.loads(job[2]),job[-1]),(ids,0))

    def test_inherited_sender_bound_to_own_group(self):
        rows,obs=self.group_wave()
        ev=obs[2]
        ev[3]['bubble_group']='header3'
        ev[4].update(sender_source='group_inherited',bubble_group='header4',inherited_group='header3')
        with patch.object(overlap,'read_overlap',return_value=obs):
            self.assertFalse(self.attempt(rows))
            self.assertFalse(self.t.jobs())
            ev[4]['bubble_group']='header3'
            self.assertTrue(self.attempt(rows))

    def test_group_wrong_header_blocked(self):
        rows,obs=self.group_wave()
        obs[1][2][2]=obs[2][2]['sender']='李华'
        with patch.object(overlap,'read_overlap',return_value=obs):
            self.assertFalse(self.attempt(rows))
        self.assertFalse(self.t.jobs())

    def test_group_long_tail(self):
        rows,obs=self.group_wave('尾'*425)
        with patch.object(overlap,'read_overlap',return_value=obs):
            extended=self.attempt(rows)
            self.assertTrue(extended)
        ids=list(range(11,23))
        with self.db:
            discovery.reconcile_discovery(self.db,new_event_ids=ids,current_room=self.t.target)
        self.assertEqual(nw.reconcile_multichannel_with_events(self.db,2)['merged'],12)
        self.assertTrue(sync.route_verified_open(self.db,2,rows,ids,extended))

    def test_hundred_character_boundary(self):
        from sidebar_evidence import preview_relation
        self.assertEqual(preview_relation('李华：'+'甲'*100,'甲'*100,'李华'),'exact')
        self.assertEqual(preview_relation('李华：'+'甲'*100,'甲'*101,'李华'),'capped_100')
        self.assertIsNone(preview_relation('李华：'+'甲'*99,'甲'*101,'李华'))
        self.assertIsNone(preview_relation('李华：'+'甲'*100,'甲'*101,'王明'))
        self.assertIsNone(preview_relation('李华：一二','一\n二','李华'))

    def test_passive_predecessor_completes_ten_with_two_unseen_and_three_flattened(self):
        texts=['甲\n\n乙','丙\n丁','短','短','短','短','戊\n己','庚\n辛','好','好']
        rows,observed=self.unanchored(texts,(4,8))
        with self.db:
            self.db.execute('''INSERT INTO sync_gaps(room,started_at,last_trusted_event_id,last_trusted_position,last_trusted_key)
                SELECT room,?,id,position,message_key FROM context_events WHERE id=10''',(time.time(),))
        inbox.set_consent(self.db,True)
        with patch.object(overlap,'read_overlap',return_value=observed) as reader:
            extended=self.attempt(rows)
            self.assertEqual(extended,observed[1])
            self.assertFalse(self.attempt(rows))
            reader.assert_called_once_with([r[0] for r in extended])
        ids=list(range(11,21))
        with self.db:
            discovery.reconcile_discovery(self.db,new_event_ids=ids,current_room=self.t.target)
        self.assertEqual(nw.reconcile_multichannel_with_events(self.db,2)['merged'],8)
        self.assertEqual(nw.reconcile_multichannel_with_events(self.db,2)['merged'],0)
        self.assertFalse(inbox.complete(self.db,2))
        sync.evaluate_gaps(self.db,self.t.target,extended,2,sync.pending_relevant(self.db,2),True,ids)
        self.assertTrue(inbox.complete(self.db,2))
        self.assertEqual(nw.record_window_evidence(self.db,2,rows,ids),10)
        self.assertTrue(inbox.reconcile_natural_open(self.db,2,ids,rows))
        self.assertFalse(inbox.reconcile_natural_open(self.db,2,ids,rows))
        self.assertEqual(self.task()[1],'DONE')
        job,=self.t.jobs()
        self.assertEqual((json.loads(job[2]),job[-1]),(ids,0))
        self.assertEqual(self.db.execute('SELECT body,raw_body FROM events WHERE id>10 ORDER BY position').fetchall(),[(x,x) for x in texts])
        report=coverage(self.db,0)
        self.assertEqual(report['sidebar_matched_raw_previews'],dict(exact=5,line_breaks_flattened=3))
        self.assertEqual(report['sidebar_exact_before_natural_open']['messages'],0)
        self.assertEqual((report['longest_window_run'],report['longest_run']),(10,0))

    def test_loaded_first_of_thirteen_joins_twelve_visible_without_duplicating(self):
        texts=['上\n下','同文','同文']+[f'测试{n:02d}' for n in range(4,14)]
        rows,observed=self.unanchored(texts,(1,3,5),above=1)
        initial=self.task()[0]
        with patch.object(overlap,'read_overlap',return_value=observed) as reader:
            extended=self.attempt(rows)
            self.assertEqual(extended,observed[1])
            self.assertFalse(self.attempt(rows))
            self.assertEqual(reader.call_count,2)
            reader.assert_called_with([self.t.old[0],None]+[r[0] for r in rows])
        ids=list(range(11,24))
        with self.db:
            discovery.reconcile_discovery(self.db,new_event_ids=ids,current_room=self.t.target)
        self.assertEqual(nw.reconcile_multichannel_with_events(self.db,2)['merged'],10)
        self.assertTrue(sync.verify_visible_chat_bottom(self.db,2,rows)['bottom_evidence_trusted'])
        self.assertFalse(sync.route_verified_open(self.db,2,rows[:-1],ids,extended))
        self.assertTrue(sync.route_verified_open(self.db,2,rows,ids,extended))
        self.assertFalse(sync.route_verified_open(self.db,2,rows,ids,extended))
        self.assertEqual(self.task()[:2],(initial,'DONE'))
        job,=self.t.jobs()
        self.assertEqual((json.loads(job[2]),job[-1]),(ids,0))
        self.assertEqual(self.db.execute('SELECT body,raw_body FROM events WHERE id>10 ORDER BY position').fetchall(),[(x,x) for x in texts])
        self.assertEqual(self.db.execute('''SELECT matched_event_id FROM multichannel_candidates
            WHERE channel='chat_window' AND json_extract(source_evidences_json,'$[0].loaded_above_viewport')=1''').fetchall(),[(11,)])
        report=coverage(self.db,0)
        self.assertEqual((report['longest_window_run'],report['sidebar_matched_raw_previews']['exact']),(13,10))
        self.assertEqual((report['longest_run'],report['sidebar_exact_before_natural_open']['messages']),(0,0))

    def test_loaded_prefix_requires_stable_two_reads_and_complete_incoming_keys(self):
        rows,observed=self.unanchored(['甲','乙','丙','丁'],(1,2),above=2)
        for idx,field,value in ((1,0,None),(1,0,'k13'),(2,0,self.t.old[0]),(1,1,'self'),(2,3,'  ')):
            bad=json.loads(json.dumps(observed))
            bad[1][idx][field]=value
            bad[2][idx].update(key=bad[1][idx][0],direction=bad[1][idx][1])
            with patch.object(overlap,'read_overlap',return_value=bad):
                self.assertFalse(self.attempt(rows))
        for flag in ('body_incomplete','clipped'):
            bad=json.loads(json.dumps(observed))
            bad[2][1][flag]=True
            with patch.object(overlap,'read_overlap',return_value=bad):
                self.assertFalse(self.attempt(rows))
        changed=json.loads(json.dumps(observed))
        changed[1][1][3]='不同'
        for second in (None,changed):
            with patch.object(overlap,'read_overlap',side_effect=[observed,second]):
                self.assertFalse(self.attempt(rows))
        with patch.object(overlap,'read_overlap',return_value=observed) as reader:
            with patch.object(sync,'window_state',side_effect=[dict(self.t.state,chat_window_count=n) for n in (1,1,2)]):
                self.assertFalse(self.attempt(rows,window_ok=lambda:sync.same_passive_window(self.h,single_chat=True)))
            self.assertEqual(reader.call_count,2)
            self.assertEqual(self.db.execute('SELECT max(id) FROM events').fetchone()[0],10)
            self.assertFalse(self.t.jobs())
            self.assertEqual(self.attempt(rows),observed[1])

    def test_loaded_prefix_rejects_unsafe_window_or_unproven_peak(self):
        rows,observed=self.unanchored(['甲','乙','丙'],(1,),above=1)
        with patch.object(overlap,'read_overlap',return_value=observed) as reader:
            for guard in (dict(window_bound=False),dict(chat_window_count=2),dict(independent_windows_read=1),
                          dict(_live_account_read_at=0),dict(window_mode_7='other_space')):
                self.assertFalse(self.attempt(rows,h=dict(self.h,**guard)))
            for damage in ("UPDATE multichannel_candidates SET is_truncated=1",
                           "UPDATE multichannel_candidates SET preview_text='不符'",
                           "UPDATE multichannel_candidates SET source_evidences_json='[]'",
                           "UPDATE multichannel_candidates SET baseline_max_event_id=9",
                           "UPDATE session_sync_batches SET expected_incoming_count=31,peak_unread_count=31",
                           "UPDATE session_sync_batches SET verified_incoming_count=1"):
                self.db.execute('SAVEPOINT change')
                self.db.execute(damage)
                self.assertFalse(self.attempt(rows))
                self.db.execute('ROLLBACK TO change')
                self.db.execute('RELEASE change')
            reader.assert_not_called()
        self.assertEqual(self.db.execute('SELECT max(id) FROM events').fetchone()[0],10)
        self.assertFalse(self.t.jobs())

    def test_overlap_rejects_incomplete_changed_or_ambiguous_evidence(self):
        rows,observed=self.unanchored(['首条','中间','末条'])
        with patch.object(overlap,'read_overlap') as reader:
            for guard in (dict(session_verified=False),dict(account_id='other'),dict(live_account_verified=False),
                          dict(storage_ok=False),dict(auto_sync_paused=True),dict(active_room_id=1),dict(user_typing=True)):
                self.assertFalse(self.attempt(rows,h=dict(self.h,**guard)))
            self.assertFalse(self.attempt(rows,metadata=dict(scroll_cursor=.4)))
            self.assertFalse(self.attempt(rows,scrolling=lambda:True))
            self.assertFalse(self.attempt(rows[:2]))
            self.assertFalse(self.attempt([['',*rows[0][1:]]]+rows[1:]))
            with patch.object(sync.auto_sync,'get_sync_config',return_value=dict(paused=True)):
                self.assertFalse(self.attempt(rows))
            reader.assert_not_called()
            for idx,field,val in ((0,0,'other-key'),(0,3,'改过'),(1,1,'self'),(2,3,'变化'),(3,0,'k12')):
                bad=json.loads(json.dumps(observed))
                bad[1][idx][field]=val
                reader.return_value=bad
                self.assertFalse(self.attempt(rows))
            for flag in ('clipped','body_incomplete'):
                bad=json.loads(json.dumps(observed))
                bad[2][1][flag]=True
                reader.return_value=bad
                self.assertFalse(self.attempt(rows))
            reader.return_value=observed
            self.assertFalse(self.attempt(rows,window_ok=lambda:False))
            with self.db:
                self.db.execute('INSERT INTO sync_gaps(room,started_at,last_trusted_event_id) VALUES(2,?,9)',(time.time(),))
            self.assertFalse(self.attempt(rows))
        self.assertEqual(self.db.execute('SELECT max(id) FROM events').fetchone()[0],10)
        self.assertFalse(self.t.jobs())

    def test_cleared_badge_requires_same_wave_exact_unleased_tail(self):
        rows,observed=self.unanchored(['第一\n行','第二条','末条'])
        with patch.object(overlap,'read_overlap',return_value=observed):
            self.assertTrue(self.attempt(rows))
        ids=[11,12,13]
        with self.db:
            discovery.reconcile_discovery(self.db,new_event_ids=ids,current_room=self.t.target)
            self.db.execute('UPDATE session_sync_batches SET has_gap=1')
        self.assertEqual(nw.reconcile_multichannel_with_events(self.db,2)['merged'],2)
        with self.db:
            self.db.execute('UPDATE session_sync_batches SET has_gap=0')
        self.assertEqual(nw.reconcile_multichannel_with_events(self.db,2)['merged'],1)
        for damage in ("UPDATE background_task_queue SET lease_owner='busy'",
                       "UPDATE background_task_queue SET payload_json=json_set(payload_json,'$.source','wrong')",
                       "UPDATE background_task_queue SET payload_json=json_set(payload_json,'$.batch_id',777)",
                       "UPDATE multichannel_candidates SET matched_event_id=12 WHERE unread_hint=3",
                       "UPDATE multichannel_candidates SET preview_text='不符' WHERE unread_hint=3",
                       "UPDATE multichannel_candidates SET source_evidences_json='[]' WHERE unread_hint=3"):
            with self.subTest(damage=damage),closing(sqlite3.connect(':memory:')) as damaged:
                self.db.backup(damaged)
                damaged.execute(damage)
                self.assertFalse(inbox.reconcile_natural_open(damaged,2,ids,rows))
        self.assertTrue(inbox.reconcile_natural_open(self.db,2,ids,rows))

    def delayed_open(self, texts, legacy=False):
        self.sidebar(self.t.old[3])
        rows=[self.t.old]
        for n,body in enumerate(texts,1):
            self.observe_sidebar(body,n)
            rows.append([f'burst-{n}','other','李华',body,None])
        self.assertFalse(self.t.jobs())
        self.assertEqual(self.db.execute('SELECT max(id) FROM events').fetchone()[0],10)
        self.assertEqual(self.db.execute('SELECT preview_text,unread_hint FROM multichannel_candidates ORDER BY id').fetchall(),
                         [(b,n) for n,b in enumerate(texts,1)])
        if legacy:
            with self.db:
                self.db.execute('''UPDATE multichannel_candidates SET preview_text=replace(preview_text,' ',''),
                    source_evidences_json=json_remove(source_evidences_json,'$[0].preview_format')''')
        self.assertTrue(self.publish(rows))
        ids=list(range(11,11+len(texts)))
        self.assertEqual([json.loads(job[2]) for job in self.t.jobs()],[ids])
        with self.db:
            self.db.execute("UPDATE events SET captured_at=datetime('now','+2 minutes') WHERE id>10")
        self.assertEqual(nw.record_window_evidence(self.db,2,rows,ids),len(ids))

    def test_long_text_and_multiline_kept_before_open(self):
        texts=['虚'*200+'  '+'拟'*223,'甲\n乙 丙','第三条了？']
        self.delayed_open(texts)
        self.assertEqual(nw.reconcile_multichannel_with_events(self.db,2)['merged'],3)
        self.assertEqual(nw.reconcile_multichannel_with_events(self.db,2)['merged'],0)
        self.db.execute('PRAGMA query_only=ON')
        report=coverage(self.db,time.time()-30)
        self.assertEqual(report['sidebar_exact_before_natural_open'],
                         dict(batches=1,messages=3,characters=435,linked=3,longest_run=3))
        self.assertEqual(report['longest_run'],0)
        self.assertNotIn(texts[0],json.dumps(report,ensure_ascii=False))
        self.assertEqual(coverage(self.db,time.time()+1)['sidebar_exact_before_natural_open']['messages'],0)

    def test_same_fingerprint_different_spacing_separate_revisions(self):
        self.delayed_open(['大小 A B','大小 A  B','大小 AB'])
        self.assertEqual(self.db.execute("SELECT count(*) FROM discovery_messages WHERE room_id=2 AND preview_norm='大小AB'").fetchone()[0],1)
        self.assertEqual(nw.reconcile_multichannel_with_events(self.db,2)['merged'],3)
        self.assertEqual(self.db.execute("SELECT matched_event_id FROM multichannel_candidates WHERE channel='session_list' ORDER BY id").fetchall(),[(11,),(12,),(13,)])
        self.assertEqual(coverage(self.db,0)['sidebar_exact_before_natural_open']['messages'],3)

    def test_skipped_same_text_preview_does_not_claim_middle(self):
        self.sidebar(self.t.old[3])
        for n in (1,3):
            self.observe_sidebar(self.t.text,n)
        rows=[self.t.old]+[[f'same-{i}','other','李华',self.t.text,None] for i in range(3)]
        self.assertTrue(self.publish(rows))
        nw.record_window_evidence(self.db,2,rows,[11,12,13])
        nw.reconcile_multichannel_with_events(self.db,2)
        self.assertEqual(self.db.execute("SELECT matched_event_id FROM multichannel_candidates WHERE channel='session_list' ORDER BY id").fetchall(),[(11,),(13,)])
        self.assertEqual(coverage(self.db,0)['sidebar_exact_before_natural_open']['messages'],0)

    def test_raw_mismatch_pregrant_veto_is_not_a_match(self):
        self.observe_sidebar('明天  方便吗？',1)
        inbox.set_consent(self.db,True)
        self.t.rows[-1][3]='明天 方便吗？'
        self.assertTrue(self.publish())
        self.assertEqual(self.db.execute('SELECT matched_event_id FROM multichannel_candidates').fetchall(),[(None,)])
        self.assertEqual(self.t.jobs()[0][-1],0)
        inbox.set_consent(self.db,False)
        self.assertEqual(inbox.set_consent(self.db,True)['rebound'],0)

    def test_spaced_long_first_before_grant_blocks_whole_wave(self):
        texts=['左'*211+'  '+'右'*212,'授权以后']
        self.sidebar(self.t.old[3])
        self.observe_sidebar(texts[0],1)
        inbox.set_consent(self.db,True)
        self.observe_sidebar(texts[1],2)
        self.assertTrue(self.publish([self.t.old]+[[f'b-{n}','other','李华',b,None] for n,b in enumerate(texts)]))
        self.assertEqual(self.db.execute('SELECT matched_event_id FROM multichannel_candidates ORDER BY id').fetchall(),[(11,),(12,)])
        self.assertEqual(self.t.jobs()[0][-1],0)

    def test_legacy_link_requires_exact_ordered_complete_wave(self):
        self.delayed_open(['首条 有 空格','下一条','最后一条'],legacy=True)
        for damage in ("UPDATE discovery_messages SET preview_hint='首 条有 空格' WHERE unread=1",
                       "UPDATE discovery_messages SET first_seen=datetime(first_seen,'-30 seconds') WHERE unread=1",
                       "UPDATE session_sync_batches SET has_gap=1",
                       "UPDATE background_task_queue SET payload_json=json_set(payload_json,'$.prior_sources[0].key','session:1:999')",
                       "DELETE FROM multichannel_candidates WHERE channel='chat_window' AND matched_event_id=12",
                       "UPDATE multichannel_candidates SET baseline_max_event_id=1 WHERE unread_hint=2",
                       "UPDATE multichannel_candidates SET matched_event_id=11,status='MERGED' WHERE unread_hint=2"):
            with self.subTest(damage=damage):
                self.db.execute('SAVEPOINT bad')
                self.db.execute(damage)
                self.assertEqual(list(nw.verified_list_waves(self.db,rid=2)),[])
                self.db.execute('ROLLBACK TO bad')
                self.db.execute('RELEASE bad')
        self.assertEqual(nw.reconcile_multichannel_with_events(self.db,2)['merged'],3)
        self.assertEqual(nw.reconcile_multichannel_with_events(self.db,2)['merged'],0)
        self.assertEqual(coverage(self.db,0)['sidebar_exact_before_natural_open']['linked'],3)

    def test_window_first_spacing_mismatch_not_list_credit(self):
        self.sidebar(self.t.old[3])
        self.t.rows[-1][3]='甲  乙？'
        self.t.store.put(self.t.target,self.t.rows,expected_room_id=2)
        self.assertEqual(self.sidebar('甲 乙？',[11]).get('linked_list_hints'),0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM multichannel_candidates').fetchone()[0],0)

    def test_three_independent_reads_and_no_banner_one_mock_draft(self):
        t=self.t
        self.sidebar(t.old[3])
        inbox.set_consent(self.db,True)
        t.rows=[t.old]
        start=time.time()
        texts=['测试首条'+('模拟内容'*104)+'结束了吗？','测试次条','明天吗？']
        for i,body in enumerate(texts):
            with patch('time.time',return_value=start+3*i):
                t.text=body[:24]+'…' if not i else body
                t.rows.append([f'extra-{i}','other','李华',body,None])
                t.discover(0)
                t.tick()
                t.extra_cycle()
                t.extra_cycle()
        self.assertEqual(self.db.execute('SELECT length(body) FROM events WHERE id>10 ORDER BY id').fetchall(),[(425,),(4,),(4,)])
        self.assertEqual(self.db.execute('SELECT channel,count(*) FROM multichannel_candidates WHERE status=\'MERGED\' GROUP BY channel').fetchall(),[('independent_chat_window',3),('session_list',3)])
        jobs=t.jobs()
        self.assertEqual([json.loads(x[2]) for x in jobs],[[11],[11,12],[11,12,13]])
        self.assertEqual(self.db.execute('SELECT gpt_status FROM assistant_read_records ORDER BY id').fetchall(),[('merged_into_next',),('merged_into_next',),('pending_analysis',)])
        with patch('time.time',return_value=start+45):
            self.assertEqual([inbox.advance(self.db,j,mock=True) for j in jobs],['not_claimed','not_claimed','mock_draft'])
        self.assertEqual(self.db.execute('SELECT included_event_ids_json FROM ai_reply_drafts').fetchall(),[('[11, 12, 13]',)])

    def test_independent_does_not_absorb_main_window_job(self):
        self.current_arrival(11)
        self.t.text='另一条新消息'
        self.t.rows.append(['extra-12','other','李华',self.t.text,None])
        self.t.notify()
        self.t.extra_cycle()
        self.assertEqual([json.loads(j[2]) for j in self.t.jobs()],[[11],[12]])

    def test_window_evidence_is_stable_and_does_not_copy_body(self):
        self.t.store.put(self.t.target,self.t.rows,expected_room_id=2)
        self.assertEqual(nw.record_window_evidence(self.db,2,[['wrong','other','',self.t.text]], [11]),0)
        self.assertEqual(nw.record_window_evidence(self.db,2,self.t.rows,[11]),1)
        self.assertEqual(nw.record_window_evidence(self.db,2,self.t.rows,[11]),0)
        self.assertEqual(self.db.execute('SELECT channel,matched_event_id,preview_text FROM multichannel_candidates').fetchall(), [('chat_window',11,'')])
        self.assertFalse(self.t.jobs())

    def test_three_same_body_two_channels_one_verified_burst(self):
        t=self.t
        stream=nw.BannerStream()
        with patch.object(nw,'_stream',stream):
            now=time.time()
            for n in range(1,4):
                frame={'ok':True,'notifications':[self.banner(n)]}
                stream.capture(frame,now+n*.1)
                stream.capture(frame,now+n*.1+.01)
                sync.run_notification_background_hook(self.db,self.h,force=True,now_ts=now+n)
                t.discover(n)
                t.tick()
                t.tick()
                ident,state,payload=self.task()
                if n==1:
                    initial=ident
                self.assertEqual((ident,state,payload['unread_before']),(initial,'QUEUED',n))
                self.assertEqual(len(payload.get('prior_sources',[])),n-1)
        self.assertEqual(self.db.execute('SELECT max(id) FROM events').fetchone()[0],10)
        self.assertFalse(t.jobs())
        self.assertEqual(nw.get_multichannel_summary(self.db)['by_channel'],{'notification_banner':3,'session_list':3})
        rows=[t.old]+[[f'key-{n}','other','李华',t.text,None] for n in range(3)]
        self.assertTrue(self.publish(rows))
        nw.reconcile_multichannel_with_events(self.db,2)
        self.assertEqual(self.task()[1],'DONE')
        self.assertEqual([json.loads(j[2]) for j in t.jobs()],[[11,12,13]])
        for ch in ('notification_banner','session_list'):
            self.assertEqual(self.db.execute('SELECT matched_event_id FROM multichannel_candidates WHERE channel=? ORDER BY id',(ch,)).fetchall(),[(11,),(12,),(13,)])

    def test_queued_burst_before_live_preflight(self):
        self.t.discover(1)
        self.t.tick(False)
        identity=self.task()[0]
        self.t.discover(3)
        self.t.tick(False)
        ident,state,payload=self.task()
        self.assertEqual((ident,state,payload['unread_before']),(identity,'QUEUED',3))
        self.assertEqual(payload['prior_sources'][0]['unread'],1)

    def test_zero_before_count_cannot_cancel_new_demand(self):
        self.t.discover(1)
        self.t.tick(False)
        with self.db:
            self.db.execute("UPDATE background_task_queue SET payload_json=json_set(payload_json,'$.unread_before',0)")
        self.t.discover(2)
        ops.reconcile_stale_background_tasks(self.db)
        self.assertEqual(self.task()[1],'QUEUED')
        self.t.tick(False)
        self.assertEqual(self.task()[2]['unread_before'],2)

    def test_never_rebind_lease_or_other_batch(self):
        self.t.discover()
        self.t.tick(False)
        self.t.discover(2)
        for change in ("lease_owner='worker'", "lease_owner='',payload_json=json_set(payload_json,'$.batch_id',456)"):
            with self.db:
                self.db.execute('UPDATE background_task_queue SET '+change)
            self.assertEqual(ops.refresh_session_bursts(self.db,'dingtalk',self.t._test_account_uuid,111),0)
            self.assertEqual(self.task()[2]['unread_before'],1)

    def test_banner_before_grant_cannot_authorize_delayed_open(self):
        self.t.notify()
        self.t.tick()
        inbox.set_consent(self.db,True)
        self.assertTrue(self.publish())
        self.assertEqual(self.t.jobs()[0][-1],0)

    def test_hidden_pregrant_banner_is_a_veto_not_a_match(self):
        self.t.notify('您有 1 条新消息')
        inbox.set_consent(self.db,True)
        self.assertEqual(self.current_arrival(11)[4],0)
        self.assertIsNone(self.db.execute("SELECT matched_event_id FROM multichannel_candidates WHERE channel='notification_banner'").fetchone()[0])
        self.assertNotEqual(self.current_arrival(12)[4],0)

    def test_list_before_grant_cannot_authorize_delayed_open(self):
        self.t.discover()
        self.t.tick()
        inbox.set_consent(self.db,True)
        self.assertTrue(self.publish())
        self.assertEqual(self.t.jobs()[0][-1],0)

    def test_current_tail_before_grant_not_retroactive(self):
        inbox.set_consent(self.db,True)
        self.assertTrue(inbox.enqueue_draft(self.db,2,[10],source='current')['ok'])
        self.assertEqual(self.t.jobs()[0][-1],0)

    def test_only_new_message_after_reauthorization_generates_once(self):
        grant = inbox.set_consent(self.db,True)
        self.t.discover()
        self.t.tick()
        self.assertTrue(self.publish())
        old,=self.t.jobs()
        self.assertEqual(old[4],grant['epoch'])
        inbox.set_consent(self.db,False)
        self.assertEqual(inbox.advance(self.db,old),'awaiting_cloud_consent')
        again=inbox.set_consent(self.db,True)
        self.assertEqual(again['rebound'],0)
        self.assertNotEqual(again['epoch'],old[4])
        self.assertEqual(inbox.advance(self.db,old),'awaiting_cloud_consent')
        self.assertEqual(inbox.finish_job(self.db,old[0],'analysis_error',expected_epoch=old[4]),'not_claimed')
        inbox.set_consent(self.db,False)
        renewed=inbox.set_consent(self.db,True)
        self.assertEqual(renewed['rebound'],0)
        self.assertEqual(self.t.jobs(),[old])
        fresh=self.current_arrival(12,'明天方便给个进度吗？')
        self.assertEqual((json.loads(fresh[2]),fresh[4]),([12],renewed['epoch']))
        with patch('time.time',return_value=time.time()+45),patch.object(ai_assistant,'analyze_and_draft',wraps=ai_assistant.analyze_and_draft) as generate:
            self.assertEqual(inbox.advance(self.db,old,mock=True),'awaiting_cloud_consent')
            self.assertEqual(inbox.advance(self.db,fresh,mock=True),'mock_draft')
            self.assertEqual(inbox.advance(self.db,fresh,mock=True),'not_claimed')
            self.assertEqual(generate.call_count,1)
            self.assertEqual(generate.call_args.kwargs['selected_event_ids'],[12])
        self.assertEqual(self.db.execute('SELECT included_event_ids_json FROM ai_reply_drafts').fetchall(),[('[12]',)])

    def test_legacy_rebound_cannot_be_claimed_even_in_same_clock_tick(self):
        with patch('time.time',return_value=time.time()):
            inbox.set_consent(self.db,True)
            old=self.current_arrival(11)
            inbox.set_consent(self.db,False)
            epoch=inbox.set_consent(self.db,True)['epoch']
        with self.db:
            self.db.execute("UPDATE inbox_draft_jobs SET consent_epoch=?,status='pending_analysis'",(epoch,))
        with patch.object(ai_assistant,'analyze_and_draft') as generate:
            self.assertEqual(inbox.advance(self.db,old,mock=True),'not_claimed')
            self.assertEqual(inbox.advance(self.db,self.t.jobs()[0],mock=True),'awaiting_cloud_consent')
            generate.assert_not_called()

    def test_pre_revoke_preview_not_authorized_by_delayed_open(self):
        inbox.set_consent(self.db,True)
        self.t.discover()
        self.t.tick()
        inbox.set_consent(self.db,False)
        inbox.set_consent(self.db,True)
        self.assertTrue(self.publish())
        self.assertEqual(self.t.jobs()[0][4],0)

    def test_changed_endpoint_and_expired_jobs_are_not_resumed(self):
        inbox.set_consent(self.db,True)
        self.t.discover()
        self.t.tick()
        self.assertTrue(self.publish())
        inbox.set_consent(self.db,False)
        with patch('ai_config.load_unified_config',return_value=dict(model='second',base_url='https://example.invalid',base_url_valid=True)):
            self.assertEqual(inbox.set_consent(self.db,True)['rebound'],0)
        with patch('time.time',return_value=time.time()+310):
            self.assertEqual(inbox.set_consent(self.db,True)['rebound'],0)

    def sidebar(self,text,ids=()):
        payload={'ok':True,'rows':[{'x':10,'y':10,'texts':[self.t.target]},
                                  {'x':10,'y':31,'texts':[text]}]}
        return discovery.discover(self.db,payload,current_room=self.t.target,new_event_ids=ids)

    def current_arrival(self, n, text=None):
        if n>11:
            self.t.rows.append([f'k{n}','other','李华',text or self.t.text,None])
        self.t.store.put(self.t.target,self.t.rows,expected_room_id=2)
        self.assertTrue(inbox.enqueue_draft(self.db,2,[n],source='current')['ok'])
        return self.t.jobs()[-1]

    def test_window_before_sidebar_and_repeat(self):
        self.sidebar(self.t.old[3])
        self.t.store.put(self.t.target,self.t.rows,expected_room_id=2)
        self.assertEqual(self.sidebar(self.t.text,[11]).get('linked_list_hints'),1)
        self.sidebar(self.t.text,[11])
        self.sidebar(self.t.text)
        self.assertEqual(self.db.execute('SELECT channel,matched_event_id,preview_text,message_key FROM multichannel_candidates').fetchall(),
                         [('session_list',11,'','')])

    def test_delayed_list_needs_a_recent_window(self):
        self.sidebar(self.t.old[3])
        self.t.store.put(self.t.target,self.t.rows,expected_room_id=2)
        nw.record_window_evidence(self.db,2,self.t.rows,[11])
        with patch('time.time',return_value=time.time()+4):
            self.assertEqual(self.sidebar(self.t.text).get('linked_list_hints'),1)

    def test_no_list_credit_for_historical_match(self):
        self.sidebar(self.t.old[3])
        self.t.store.put(self.t.target,self.t.rows,expected_room_id=2)
        nw.record_window_evidence(self.db,2,self.t.rows,[11])
        with patch('time.time',return_value=time.time()+60):
            self.sidebar(self.t.text)
        self.assertEqual(self.db.execute("SELECT count(*) FROM multichannel_candidates WHERE channel='session_list'").fetchone()[0],0)

    def test_sidebar_sampling_returns_to_idle(self):
        h={'background_ops_status':{'passive_only':True}}
        self.assertEqual(sync.sidebar_interval(h,100),2)
        for field in ('last_event_insert','_last_list_hint_at'):
            h[field]=100
            self.assertLessEqual(sync.sidebar_interval(h,101),1)
            self.assertEqual(sync.sidebar_interval(h,131),2)
            del h[field]

    def test_three_separate_current_reads_one_exact_mock_draft(self):
        inbox.set_consent(self.db,True)
        now=time.time()
        for i,text in enumerate((self.t.text,'请带上时间安排','明天能帮我确认吗？')):
            with patch('time.time',return_value=now+i*3):
                job=self.current_arrival(11+i,text)
                self.assertEqual(json.loads(job[2]),list(range(11,12+i)))
                sync.run_decision_background_hook(self.db,self.h,force=True)
        self.assertEqual(self.db.execute('SELECT status FROM inbox_draft_jobs ORDER BY tail').fetchall(),
                         [('merged_into_next',),('merged_into_next',),('pending_analysis',)])
        with patch('time.time',return_value=now+45), \
                patch.object(ai_assistant.ME,'select_relevant_memories_for_context',side_effect=AssertionError('old memory')), \
                patch.object(ai_assistant,'analyze_and_draft',wraps=ai_assistant.analyze_and_draft) as generate:
            for old in self.t.jobs()[:-1]:
                self.assertEqual(inbox.advance(self.db,old,mock=True),'not_claimed')
            self.assertEqual(inbox.advance(self.db,job,mock=True),'mock_draft')
            self.assertEqual(inbox.advance(self.db,job,mock=True),'not_claimed')
            self.assertEqual(generate.call_count,1)
            self.assertEqual(generate.call_args.kwargs['selected_event_ids'],[11,12,13])
        draft,=self.db.execute('SELECT trigger_event_ids_json,included_event_ids_json FROM ai_reply_drafts').fetchall()
        self.assertEqual([json.loads(x) for x in draft],[[11,12,13]]*2)

    def test_current_no_consent_cannot_rebind_prefix(self):
        self.current_arrival(11)
        job=self.current_arrival(12,'补充材料')
        self.assertEqual((json.loads(job[2]),job[4]),([11,12],0))
        self.assertEqual(inbox.set_consent(self.db,True)['rebound'],0)
        self.assertEqual(json.loads(self.current_arrival(13)[2]),[13])

    def test_revoked_current_job_is_not_a_new_grant_prefix(self):
        inbox.set_consent(self.db,True)
        self.current_arrival(11)
        inbox.set_consent(self.db,False)
        self.assertEqual(inbox.set_consent(self.db,True)['rebound'],0)
        self.assertEqual(json.loads(self.current_arrival(12)[2]),[12])

    def test_current_stops_at_self_and_claimed_boundaries(self):
        inbox.set_consent(self.db,True)
        self.current_arrival(11)
        self.t.rows.append(['k12','self','我','已处理',None])
        self.assertEqual(json.loads(self.current_arrival(13)[2]),[13])
        with self.db:
            self.db.execute("UPDATE inbox_draft_jobs SET status='generating' WHERE tail=13")
        self.assertEqual(json.loads(self.current_arrival(14)[2]),[14])
        with self.db:
            self.db.execute("UPDATE inbox_draft_jobs SET status='draft_ready',draft_id='existing' WHERE tail=14")
        self.assertEqual(json.loads(self.current_arrival(15)[2]),[15])

    def test_current_not_same_verified_author(self):
        self.current_arrival(11)
        with self.db:
            self.db.execute("INSERT INTO identities(id,room,label,person,sender_type) VALUES(31,2,'另一人',1,'human')")
            self.db.execute("INSERT INTO events(room,author,direction,body,position,source,message_key) VALUES(2,31,'other','收到',3,'snapshot','k12')")
        self.assertTrue(inbox.enqueue_draft(self.db,2,[12],source='current')['ok'])
        self.assertEqual(json.loads(self.t.jobs()[-1][2]),[12])

    def test_current_quiet_period_and_partial_exclusion(self):
        inbox.set_consent(self.db,True)
        self.current_arrival(11)
        with patch('time.time',return_value=time.time()+45):
            self.assertEqual(json.loads(self.current_arrival(12)[2]),[12])
        result=ai_assistant.build_unified_context(self.db,2,selected_event_ids=[11,12],
            exclude_event_ids=[11],context_mode='latest_batch',strict_inbox=True,cross_room=False,desensitize=True)
        self.assertEqual(result.get('error_code'),'incomplete_inbox_context')


if __name__ == '__main__':
    unittest.main(verbosity=2)

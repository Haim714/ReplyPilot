import json
import tempfile
import unittest

import verify_phase3_r7 as fixture


class Carry(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.timeline, _ = fixture._new_tl(td.name, 'carry.sqlite')
        self.db = self.timeline.db
        self.addCleanup(self.db.close)
        fixture._seed_dm_room(self.db)
        fixture._add_snap(self.db, 1, 1, 'baseline', [100])
        self.observe(0, 0)
        self.observe(1, 1)

    def observe(self, index, badge):
        body = f'测试消息{index}' if index else '基线消息'
        if index:
            fixture._add_ev(self.db, 100+index, 1, 1, 'other', body, 7+index, source='snapshot', eligible=0)
            self.db.execute('UPDATE events SET captured_at=current_timestamp WHERE id=?',(100+index,))
            fixture._add_snap(self.db, index+1, 1, str(index), list(range(100,101+index)))
        payload = fixture._mk_sidebar_payload([('验收私聊甲',body,f'12:0{index}',badge)])
        fixture.DS.discover(self.db,payload,current_room='验收私聊甲',new_event_ids=[100+index] if index else [])

    def test_passive_badge_growth(self):
        self.observe(2,2)
        self.observe(3,3)
        self.assertEqual(self.db.execute('''SELECT batch_state,expected_incoming_count,verified_incoming_count,
            json_extract(integrity_evidence_json,'$.badge_carry.carried') FROM session_sync_batches ORDER BY id''').fetchall(),
            [('completed',1,1,None),('completed',2,1,1),('completed',3,1,2)])

    def test_missing_body(self):
        self.observe(2,3)
        self.assertTrue(fixture.AS.has_incomplete_batch(self.db,1)[0])

    def test_reopen_before_badge_clears(self):
        import background_sync as bg
        db=self.db
        self.observe(2,2)
        self.observe(3,3)
        with db:
            # Older baseline forces the incremental proof, not the short two-page path.
            db.execute("UPDATE snapshots SET captured_at=datetime('now','-3 minutes') WHERE id=3")
            db.execute('''UPDATE multichannel_candidates SET baseline_max_event_id=103,
                       preview_text=(SELECT body FROM events WHERE id=103) WHERE unread_hint=3''')
            db.execute("UPDATE session_sync_batches SET batch_state='partial_gap',integrity_status='count_mismatch',has_gap=1 WHERE id=3")
            db.execute("UPDATE session_sync_tasks SET task_state='waiting_recheck',last_confirmed_event_id=102")
            db.execute("INSERT INTO sync_gaps(room,started_at,last_trusted_event_id,updated_at) VALUES(1,0,103,0)")
            db.execute('UPDATE capture_links SET row_index=4 WHERE snapshot_id=4 AND event_id=103')
            rows=[list(r) for r in db.execute("SELECT message_key,direction,'',body,sent_at FROM events ORDER BY position")]
            rows.insert(3,[None,'time','','12:03',None])
            db.execute('UPDATE snapshots SET batch=? WHERE id=4',(json.dumps(rows),))
        h=dict(active_room_id=1,live_account_verified=True,account_id='default',session_verified=True,
               window_bound=True,chat_window_count=1,window_mode_7='foreground_visible')
        page=('验收私聊甲',rows)
        for patch in [dict(active_room_id=2),dict(window_mode_7='other_space'),dict(live_account_verified=False)]:
            self.assertFalse(bg.recheck_before_sidebar(db,{**h,**patch},1,page,None,False))
        self.assertFalse(bg.recheck_before_sidebar(db,h,1,page,None,True))
        self.assertEqual(db.execute('SELECT state FROM sync_gaps').fetchone(),('open',))
        with db:
            db.execute('UPDATE snapshots SET batch=? WHERE id=4',(json.dumps(rows[:3]+[[None,'other','','12:03',None]]+rows[4:]),))
        self.assertFalse(bg.recheck_before_sidebar(db,h,1,page,None,False))
        with db:
            db.execute('UPDATE snapshots SET batch=? WHERE id=4',(json.dumps(rows),))
        from unittest.mock import patch as _mock_patch
        _stub_probe = lambda expected_room_title=None: {
            'ok': True, 'independent_bottom_evidence': True, 'reason': 'ax_content_bottom_geometry',
            'jump_hint': False, 'has_content_geometry': True, 'at_bottom_geometry': True,
            'room': expected_room_title or '',
        }
        with _mock_patch.object(bg, 'independent_bottom_probe', side_effect=_stub_probe):
            self.assertTrue(bg.recheck_before_sidebar(db,h,1,page,None,False))
            self.assertFalse(bg.recheck_before_sidebar(db,h,1,page,None,False))
        fixture.DS.discover(db,fixture._mk_sidebar_payload([(page[0],rows[-1][3],'12:03',0)]),current_room=page[0])
        self.assertFalse(fixture.AS.has_incomplete_batch(db,1)[0])
        self.assertEqual(db.execute('SELECT task_state,unread,last_confirmed_event_id FROM session_sync_tasks').fetchone(),
                         ('completed_full_body',0,103))

    def test_physical_time_divider_not_an_incoming_bubble(self):
        db=self.db
        self.observe(2,2)
        self.observe(3,3)
        fixture._add_ev(db,104,1,1,'other','测试消息4',11,source='snapshot',eligible=0)
        db.execute('UPDATE events SET captured_at=current_timestamp WHERE id=104')
        fixture._add_snap(db,5,1,'with-time',[100,101,102,103,104])
        db.execute('UPDATE capture_links SET row_index=5 WHERE snapshot_id=5 AND event_id=104')
        rows=[list(r) for r in db.execute("SELECT message_key,direction,'',body,sent_at FROM events ORDER BY position")]
        rows.insert(4,[None,'time','','刚刚',None])
        db.execute('UPDATE snapshots SET batch=? WHERE id=5',(json.dumps(rows),))
        payload=fixture._mk_sidebar_payload([('验收私聊甲','测试消息4','12:04',4)])
        fixture.DS.discover(db,payload,current_room='验收私聊甲',new_event_ids=[104])
        self.assertEqual(db.execute('''SELECT integrity_status,verified_incoming_count,
            json_extract(integrity_evidence_json,'$.badge_carry.carried') FROM session_sync_batches WHERE id=4''').fetchone(),
            ('complete_verified',1,3))
        for middle in [[None,'other','','刚刚',None],['k','time','','刚刚',None],
                       [None,'time','成员','刚刚',None],[None,'time','','非时间',None],None]:
            rows[4]=middle
            db.execute('UPDATE snapshots SET batch=? WHERE id=5',(json.dumps(rows),))
            self.assertIsNone(fixture.AS._verified_badge_carry(db,4,1,103,104,1,3))

    def test_identical_bubble_before_sidebar(self):
        db=self.db
        fixture._add_ev(db,102,1,1,'other','测试消息1',9,source='snapshot',eligible=0)
        db.execute('UPDATE events SET captured_at=current_timestamp WHERE id=102')
        db.execute("UPDATE discovery_messages SET first_seen=datetime('now','-30 seconds') WHERE linked_event_id=101")
        fixture._add_snap(db,3,1,'twin',[100,101,102])
        for stamp,badge,tail in [('12:01',1,101),('12:02',2,102),('12:02',2,102)]:
            payload=fixture._mk_sidebar_payload([('验收私聊甲','测试消息1',stamp,badge)])
            fixture.DS.discover(db,payload,current_room='验收私聊甲',new_event_ids=[102])
            self.assertEqual(db.execute('SELECT task_state,last_confirmed_event_id FROM session_sync_tasks').fetchone(),
                             ('completed_full_body',tail))
        self.assertEqual(db.execute('SELECT linked_event_id FROM discovery_messages ORDER BY id').fetchall(),
                         [(100,),(101,),(102,)])
        self.assertEqual(db.execute('SELECT baseline_event_id,verified_incoming_count FROM session_sync_batches ORDER BY id').fetchall(),
                         [(100,1),(101,1)])

    def test_missing_prior_snapshot(self):
        self.db.execute("UPDATE snapshots SET status='pending' WHERE id=2")
        self.observe(2,2)
        self.assertTrue(fixture.AS.has_incomplete_batch(self.db,1)[0])

    def detach(self):
        self.observe(2,2)
        self.db.execute("UPDATE discovery_messages SET linked_event_id=NULL,status='waiting_sync',matched_at=NULL WHERE linked_event_id=102")
        self.db.execute("UPDATE discovered_sessions SET status='waiting_sync'")
        self.db.execute("UPDATE session_sync_tasks SET task_state='waiting_recheck',awaiting_new_event=1,last_result='waiting_for_full_body'")

    def test_reconcile_first_then_twin(self):
        self.detach()
        db=self.db
        self.assertIn('reopened_waiting_task_despite_complete_batch',
                      [i['code'] for i in fixture.AS.audit_sync_consistency(db)['issues']])
        fixture._add_ev(db,103,1,1,'other','测试消息2',10,source='snapshot',eligible=0)
        db.execute('UPDATE events SET captured_at=current_timestamp WHERE id=103')
        db.execute("UPDATE discovery_messages SET first_seen=datetime('now','-30 seconds') WHERE unread=2")
        fixture._add_snap(db,4,1,'twin',[100,101,102,103])
        fixture.DS.reconcile_discovery(db,new_event_ids=[103],current_room='验收私聊甲')
        for badge in [2,2,3,3,3]:
            payload=fixture._mk_sidebar_payload([('验收私聊甲','测试消息2',f'12:0{badge}',badge)])
            fixture.DS.discover(db,payload,current_room='验收私聊甲',new_event_ids=[103])
            self.assertEqual(db.execute('SELECT task_state,last_confirmed_event_id FROM session_sync_tasks').fetchone(),
                             ('completed_full_body',100+badge))
            self.assertTrue(fixture.AS.audit_sync_consistency(db)['ok'])
        self.assertEqual(db.execute('SELECT baseline_event_id,verified_incoming_count FROM session_sync_batches ORDER BY id').fetchall(),
                         [(100,1),(101,1),(102,1)])

    def test_static_recovery(self):
        self.detach()
        payload=fixture._mk_sidebar_payload([('验收私聊甲','测试消息2','12:02',2)])
        fixture.DS.discover(self.db,payload)
        self.assertEqual(self.db.execute('SELECT task_state,last_confirmed_event_id FROM session_sync_tasks').fetchone(),
                         ('completed_full_body',102))

    def test_no_recovery_without_proof(self):
        self.detach()
        for change in ["UPDATE snapshots SET status='pending' WHERE id=3",
                       "UPDATE session_sync_tasks SET preview_version=preview_version+1",
                       "UPDATE session_sync_tasks SET last_confirmed_message_key='wrong'",
                       "UPDATE session_sync_batches SET integrity_evidence_json='broken'",
                       "UPDATE session_sync_batches SET has_gap=1"]:
            self.db.execute('SAVEPOINT altered')
            self.db.execute(change)
            self.assertIsNone(fixture.DS._recover_badge_link(self.db,1))
            self.db.execute('ROLLBACK TO altered')
            self.db.execute('RELEASE altered')

    def test_cleared_badge(self):
        self.db.execute('UPDATE discovery_messages SET unread=0')
        self.observe(2,2)
        self.assertTrue(fixture.AS.has_incomplete_batch(self.db,1)[0])

    def test_stale_preview(self):
        self.db.execute("UPDATE discovery_messages SET last_seen=datetime('now','-1 minute')")
        self.observe(2,2)
        self.assertTrue(fixture.AS.has_incomplete_batch(self.db,1)[0])

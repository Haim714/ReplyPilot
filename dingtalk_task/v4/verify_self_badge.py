"""Read-only source; only exercise copies. No network, UI or message submission."""
import json,sqlite3,config,auto_sync as sync,self_badge,scoped_reply as sr,listener_service as ls,draft_session

def reconcile(db):
    task=db.execute('''SELECT room_hash,title,unread,preview_hash,preview_text,linked_event_id FROM session_sync_tasks WHERE id=43 AND room_id=11 AND task_state='waiting_recheck' AND unread=0 AND linked_event_id=267''').fetchone()
    assert task and self_badge.proof(db,52,11,264,7,2)
    res=sync.finalize_task_and_batch_state(db,task_id=43,room_id=11,room_hash=task[0],title=task[1],unread=task[2],preview_hash=task[3],preview_text=task[4],linked_event_id=task[5],preview_matched=True,sync_mode_used='natural_open',update_batch_first=False,expected_state_version=4,update_task=True)
    print('result',res.get('ok'),res.get('batch_id'),res.get('can_complete'),sr.inbox.complete(db,11))
    assert res.get('can_complete') and res.get('batch_id')==52 and sr.inbox.complete(db,11)
    assert db.execute("select json_extract(integrity_evidence_json,'$.self_badge_carry.previous_batch') from session_sync_batches where id=52").fetchone()==(51,)
    assert db.execute('select task_state,last_confirmed_event_id from session_sync_tasks where id=43').fetchone()==('completed_full_body',267)

def verify(src):
    db=sqlite3.connect(':memory:');src.backup(db)
    for change in ("update snapshots set status='pending' where id=681",'delete from capture_links where event_id=264 and snapshot_id=660', 'update real_send_receipts set is_simulated=1 where id=4','update multichannel_candidates set unread_hint=8 where id=109','update session_sync_batches set latest_unread_count=1 where id=52', 'update discovery_messages set linked_event_id=NULL where id=210', 'update events set author=62 where id=266',"update session_sync_batches set integrity_status='partial_gap' where id=51"):
        db.execute(change);assert self_badge.proof(db,52,11,264,7,2) is None,change;db.rollback()
    print('evidence rejection checks 8/8');reconcile(db);db.commit()
    print('integrity',db.execute('pragma integrity_check').fetchone(),db.execute('pragma foreign_key_check').fetchall());print('candidate',bool(sr.candidate(db,11,__import__('time').time())))
    db.close()
if __name__=='__main__':
    src=sqlite3.connect(config.db_path().as_uri()+'?mode=ro',uri=True);src.execute('pragma query_only=on');verify(src)

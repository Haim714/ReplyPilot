"""Offline verification for the R3 release. No real model or sender; temporary databases only."""
import argparse
import os
from pathlib import Path
import resource
import sqlite3
import subprocess
import tempfile
import time

import ai_context as ai
import room_identity as ri
import verify_phase4 as fixtures
from sync import Timeline


def rooms(root):
    path = root / 'rooms.db'
    t = Timeline(path)
    def capture(k, org, cid=None, name='同名', count=8, kind='group'):
        row, ev = fixtures._mk(k, 'other', '成员'+k, '收到', None, uid='uid'+k)
        t.ingest(name, [row], 'history', evidence=[ev], room_meta={
            'room_kind_hint': kind, 'organization': org, 'member_count': count,
            'header_direct_signal': kind == 'direct', 'platform_conversation_id': cid})
        return t.last_resolution
    first = capture('a','甲')
    second = capture('b','乙')
    assert second['status']=='isolated' and first['room_id']
    assert t.db.execute('select count(*) from snapshots').fetchone()==(1,)
    assert not ai.assemble_ai_context(t.db, room_id=first['room_id'])['ok']
    op = ri.resolve_conflict_create_room(t.db,second['conflict_id'],timeline=t)
    t.db.close()
    t = Timeline(path)
    assert capture('b','乙')['room_id']==op['room_id']
    ri.undo_conversation_identity_op(t.db,op['op_id'])
    assert ri.list_conversation_conflicts(t.db)
    a = capture('x','丙','cid-x','项目组')['room_id']
    b = capture('y','丙','cid-y','项目组')['room_id']
    assert a!=b and capture('x','丙','cid-x','改名',12)['room_id']==a
    assert capture('p','甲',None,'私聊',2,'direct')['room_id']
    assert capture('q','甲',None,'私聊',2,'direct')['status']=='isolated'
    t.db.close()
    print('PASS ingestion/conflict/rename/same-name DM and group/bind/restart/undo')


def check_context(root, wb):
    t,db,path,_,pid,_=fixtures._seed_phase4_db(root)
    def event(key):
        return db.execute('select id,room from events where message_key=?',(key,)).fetchone()
    target,dm=event('dm_5'); group_target,group=event('g_3')
    def bundle(r=dm,**kw):
        return ai.assemble_ai_context(db,room_id=r,**kw)
    for n in [0,3,5,10,20,50,100]:
        x=bundle(depth=n,cross_room=True)
        assert x['ok'] and 0<len(x['included'])<=n+1
    for eid in (999999,event('dm_2')[0],event('dm_3')[0],group_target):
        assert not bundle(target_event_id=eid)['ok']
    assert not bundle(source_room_ids=[])['ok']
    assert not bundle(exclude_event_ids=[target])['ok']
    assert not bundle(group,filter_person_id=999999)['ok']
    g=bundle(group,filter_person_id=pid,depth=10,cross_room=True)
    assert [e['event_id'] for e in g['included']]==[group_target]
    assert not g['options']['cross_room_effective']
    for k in ['unknown','suspected_direct','group']:
        db.execute('update conversations set kind=? where id=?',(k,dm))
        assert not bundle(depth=10,cross_room=True)['options']['cross_room_effective']
    db.rollback()
    old=bundle(target_event_id=event('dm_1')[0],depth=10)
    assert len(old['included'])==1 and old['signals']['self_already_answered']
    assert ai._classify_event_time('20:48','unknown','unknown')[0] is None
    db.execute('update conversations set title=? where id=?',('test@example.com',dm))
    assert 'test@example.com' not in bundle()['payload']['user_prompt']
    db.rollback()
    ctx=bundle(depth=10,cross_room=True)
    assert ctx['ok'] and len({x['room_id'] for x in ctx['included']})>=2
    task=ai.create_reply_task(db,ctx,'draft1')['task_id']
    v=ai.verify_reply_task(db,task,current_room_id=dm,current_draft_version='draft1')
    assert v['valid'] and v['task']['bundle']['payload']==ctx['payload']
    for text in ('报价3.8万元','[私密] 请查收'):
        risk=ai.validate_ai_output(text,db=db,task_id=task)
        assert not risk['allow_auto_send'] and not risk['allow_overwrite_draft']
        assert risk['validated_included_event_ids']==v['task']['included_event_ids']
    other=next(i for i in ctx['included'] if i['room_id']!=dm)
    db.execute('update events set body=? where id=?',('模拟修订',other['event_id']))
    assert not ai.verify_reply_task(db,task)['valid']
    for change in ({'current_room_id':group},{'current_draft_version':'changed'},{'current_account_id':'other'}):
        task=ai.create_reply_task(db,bundle(),'draft1')['task_id']
        assert not ai.verify_reply_task(db,task,**change)['valid']
    task=ai.create_reply_task(db,bundle())['task_id']
    db.execute("insert into events(room,author,position,direction,body,source) select room,author,position+1,'other','模拟新消息','live' from events where id=?",(target,))
    assert not ai.verify_reply_task(db,task)['valid']
    db.close()
    missing=root/'missing.sqlite3'
    try:
        ai.open_db(missing,False)
    except (OSError,sqlite3.Error):
        assert not missing.exists()
    else:
        raise AssertionError('created missing database')
    print('PASS scope/privacy/depth/target/versions/guardrails/missing disk')
    env=dict(os.environ,XINJIAN_DB_ROOT=str(root),XINJIAN_CONTACTS_DB=str(path),XINJIAN_V4_DIR=str(fixtures.V4))
    res=subprocess.run([str(wb),'--phase3-r3-e2e-test'],env=env,timeout=30,capture_output=True,text=True)
    assert res.returncode==0 and 'mockSend=0 mockHTTP=0' in res.stdout,res.stdout[:400]
    print('PASS Cocoa task/guardrails/preview/preferences (offline)')


def benchmark(root):
    t,db,path,_,pid,_=fixtures._seed_phase4_db(root,'bench.sqlite3')
    room,author=db.execute("select room,author from events where message_key='dm_5'").fetchone()
    ai.install_ai_tables(db)
    start=5
    for n in (1000,10000,50000):
        db.executemany("insert into events(room,author,direction,position,body,source) values(?,?,'other',?,?,'history')",
                       ((room,author,i,'进度核对'+str(i)) for i in range(start,n)))
        db.commit();start=n
        tic=time.perf_counter()
        b=ai.assemble_ai_context(db,room_id=room,depth=10,cross_room=True)
        assert b['ok'] and len(b['included'])==11
        print(f'{n} rows: {(time.perf_counter()-tic)*1000:.1f} ms, process peak {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1048576:.1f} MiB')
    db.close()


if __name__=='__main__':
    if not __debug__:raise RuntimeError('Assertions must be enabled')
    parser=argparse.ArgumentParser()
    parser.add_argument('--workbench',type=Path,default=fixtures.INSTALLED_WB)
    args=parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='r3-test-') as td:
        rooms(Path(td));check_context(Path(td),args.workbench);benchmark(Path(td))

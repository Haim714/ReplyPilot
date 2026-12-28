"""Round 5 verification: P0-01 sender attribution, P0-02 overlap/scroll/pending, P0-03 incremental sync queue."""
import json
import sqlite3
from sync import Timeline
from evidence import audit, revert_attribution
from discover_sessions import discover, reconcile_discovery, stats as discovery_stats
from verify_round3 import payload_table, block_items


def test_p0_01_attribution():
    t = Timeline(':memory:')
    db = t.db

    # 1) 3 distinct members in group chat + 5 consecutive messages from 1 member + 2 members same text + self
    rows = [
        ['message-1', 'other', '张三', '大家好', None],
        ['message-2', 'other', '李四', '收到', None],
        ['message-3', 'other', '王五', '收到', None],
        ['message-4', 'self', '', '我也收到', None],
        ['message-5', 'other', '张三', '连发1', None],
        ['message-6', 'other', '张三', '连发2', None],
        ['message-7', 'other', '张三', '连发3', None],
        ['message-8', 'other', '张三', '连发4', None],
        ['message-9', 'other', '张三', '连发5', None],
    ]
    evs = [
        {'key': 'message-1', 'direction': 'other', 'sender': '张三', 'sender_type': 'human', 'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': 'https://cdn.example/av_zhang.png', 'bubble_group': 'g0', 'path': 'structured'},
        {'key': 'message-2', 'direction': 'other', 'sender': '李四', 'sender_type': 'human', 'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': 'https://cdn.example/av_li.png', 'bubble_group': 'g1', 'path': 'structured'},
        {'key': 'message-3', 'direction': 'other', 'sender': '王五', 'sender_type': 'human', 'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': 'https://cdn.example/av_wang.png', 'bubble_group': 'g2', 'path': 'structured'},
        {'key': 'message-4', 'direction': 'self', 'sender': '我', 'sender_type': 'self', 'sender_source': 'self', 'has_avatar': True, 'avatar_url': 'https://cdn.example/av_me.png', 'bubble_group': 'g3', 'path': 'structured'},
        {'key': 'message-5', 'direction': 'other', 'sender': '张三', 'sender_type': 'human', 'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': 'https://cdn.example/av_zhang.png', 'bubble_group': 'g4', 'path': 'structured'},
        {'key': 'message-6', 'direction': 'other', 'sender': '张三', 'sender_type': 'human', 'sender_source': 'group_inherited', 'has_avatar': False, 'avatar_url': 'https://cdn.example/av_zhang.png', 'bubble_group': 'g4', 'inherited_group': 'g4', 'path': 'structured'},
        {'key': 'message-7', 'direction': 'other', 'sender': '张三', 'sender_type': 'human', 'sender_source': 'group_inherited', 'has_avatar': False, 'avatar_url': 'https://cdn.example/av_zhang.png', 'bubble_group': 'g4', 'inherited_group': 'g4', 'path': 'structured'},
        {'key': 'message-8', 'direction': 'other', 'sender': '张三', 'sender_type': 'human', 'sender_source': 'group_inherited', 'has_avatar': False, 'avatar_url': 'https://cdn.example/av_zhang.png', 'bubble_group': 'g4', 'inherited_group': 'g4', 'path': 'structured'},
        {'key': 'message-9', 'direction': 'other', 'sender': '张三', 'sender_type': 'human', 'sender_source': 'group_inherited', 'has_avatar': False, 'avatar_url': 'https://cdn.example/av_zhang.png', 'bubble_group': 'g4', 'inherited_group': 'g4', 'path': 'structured'},
    ]
    room_meta = {'room_kind_hint': 'group', 'member_count': 4, 'group_signals': ['header_member_count:4'], 'direct_signals': []}
    t.ingest('项目群', rows, 'bottom', evidence=evs, room_meta=room_meta)

    assert db.execute("select kind from conversations where source_key='项目群'").fetchone() == ('group',)
    assert db.execute("select count(*) from events where room=1").fetchone() == (9,)
    # 3 distinct human people (plus self)
    humans = db.execute("select name,count(*) from people where kind='human' group by name").fetchall()
    assert len(humans) == 3, humans
    # Same member (张三) sent 6 total messages -> 1 identity, 1 person
    zhang_ids = db.execute("select distinct author from events where room=1 and body like '连发%'").fetchall()
    assert len(zhang_ids) == 1
    # Two different members sent "收到" -> 2 separate events with different authors
    shoudao = db.execute("select author from events where room=1 and body='收到' order by id").fetchall()
    assert len(shoudao) == 2 and shoudao[0][0] != shoudao[1][0]
    # Self message belongs to self person
    self_p = db.execute("select p.stable_id from events e join identities i on e.author=i.id join people p on i.person=p.id where e.body='我也收到'").fetchone()
    assert self_p == ('self',)

    # 2) Same person (张三) in direct chat with same avatar -> linked to same person, separate room boundary
    dm_rows = [['dm-1', 'other', '身份未确认', '私聊你好', None]]
    dm_evs = [{'key': 'dm-1', 'direction': 'other', 'sender': '身份未确认', 'sender_type': 'unknown', 'sender_source': 'no_header', 'has_avatar': True, 'avatar_url': 'https://cdn.example/av_zhang.png', 'path': 'structured'}]
    dm_meta = {'room_kind_hint': 'direct', 'member_count': 0, 'group_signals': [], 'direct_signals': ['header_organization']}
    t.ingest('张三', dm_rows, 'bottom', evidence=dm_evs, room_meta=dm_meta)
    assert db.execute("select kind from conversations where source_key='张三'").fetchone() == ('direct',)
    p_group = db.execute("select person from identities where room=1 and label='张三'").fetchone()[0]
    p_dm = db.execute("select person from identities where room=2 and label='张三'").fetchone()[0]
    assert p_group == p_dm, (p_group, p_dm)
    # contact_memory preserves room boundary
    rooms_for_zhang = {r[0] for r in db.execute("select distinct room from contact_memory where person=?", (p_group,))}
    assert rooms_for_zhang == {1, 2}

    # 3) Different person with SAME name (张三) and DIFFERENT avatar -> MUST NOT merge
    other_rows = [['m-other-1', 'other', '张三', '我是同名其他人', None]]
    other_evs = [{'key': 'm-other-1', 'direction': 'other', 'sender': '张三', 'sender_type': 'human', 'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': 'https://cdn.example/av_zhang_other.png', 'path': 'structured'}]
    t.ingest('外部群', other_rows, 'bottom', evidence=other_evs, room_meta={'room_kind_hint': 'group', 'member_count': 5, 'group_signals': ['header_member_count:5']})
    p_other = db.execute("select person from identities where room=3 and label='张三'").fetchone()[0]
    assert p_other != p_group

    # 4) Unknown room with 1 speaker and NO direct header signal -> MUST NOT infer direct
    t.ingest('单人发言群', [[None, 'other', '身份未确认', '只有我说话', None]], 'history')
    assert db.execute("select kind from conversations where source_key='单人发言群'").fetchone() == ('unknown',)

    # 5) Safe reversible attribution rollback
    t.ingest('待回填私聊', [[None, 'other', '身份未确认', '第一句', None]], 'history')
    rid = db.execute("select id from conversations where source_key='待回填私聊'").fetchone()[0]
    eid = db.execute("select id from events where room=?", (rid,)).fetchone()[0]
    orig_author = db.execute("select author from events where id=?", (eid,)).fetchone()[0]
    with db:
        db.execute("update conversations set kind='direct' where id=?", (rid,))
        t.backfill_direct(rid)
    bound_author = db.execute("select author from events where id=?", (eid,)).fetchone()[0]
    assert bound_author is not None and bound_author != orig_author
    assert t.revert_attribution(event_id=eid, reason='test_rollback') == 1
    assert db.execute("select author from events where id=?", (eid,)).fetchone()[0] == orig_author
    assert db.execute("select count(*) from attribution_reversals where event_id=?", (eid,)).fetchone() == (1,)
    print('PASS P0-01: 3-member group, 5-msg consecutive, same-text diff-sender, cross-room name+avatar, no name-only merge, rollback')


def test_p0_02_overlap_and_pending():
    t = Timeline(':memory:')
    db = t.db

    # 1) 3 full up/down scroll rounds: zero duplicates, strict order preserved
    full = [[f'k-{i}', 'other' if i % 2 else 'self', '甲' if i % 2 else '', f'msg-{i}', None] for i in range(12)]
    t.ingest('滚动会话', full[8:], 'bottom')
    for _ in range(3):
        t.ingest('滚动会话', full[4:10], 'history_up')
        t.ingest('滚动会话', full[0:6], 'history_up')
        t.ingest('滚动会话', full[4:10], 'history_down')
        t.ingest('滚动会话', full[8:], 'history_down')
    saved = [r[0] for r in db.execute('select body from events where room=1 order by position')]
    assert saved == [f'msg-{i}' for i in range(12)], saved
    assert db.execute('select count(*) from pending where room=1').fetchone() == (0,)

    # 2) history_up MUST NOT append beyond tail
    t.ingest('滚动会话', full[10:] + [['k-bad', 'other', '甲', '不应该在history_up追加', None]], 'history_up')
    assert db.execute('select count(*) from events where room=1').fetchone() == (12,)

    # 3) Genuine new repeated short messages at bottom with fresh keys are preserved
    t.ingest('滚动会话', full[8:], 'bottom')
    rep = full[9:] + [
        ['k-12', 'self', '', '好的', None],
        ['k-13', 'self', '', '好的', None],
        ['k-14', 'self', '', '好的', None],
    ]
    t.ingest('滚动会话', rep, 'bottom')
    tail_bodies = [r[0] for r in db.execute('select body from events where room=1 order by position desc limit 3')]
    assert tail_bodies == ['好的', '好的', '好的'], tail_bodies

    # 4) Gapped alignment: interior missing row + 2-to-1 paragraph merge without duplicates
    t.ingest('拆合会话', [
        [None, 'self', '', '开场第一句很长', None],
        [None, 'other', '乙', '第一段内容', None],
        [None, 'other', '乙', '第二段内容', None],
        [None, 'self', '', '结尾确认一句', None],
    ], 'history')
    # Structured reader reads middle 2 paragraphs as 1 combined bubble + new tail message
    t.ingest('拆合会话', [
        [None, 'self', '', '开场第一句很长', None],
        ['m-comb', 'other', '乙', '第一段内容\n第二段内容', None],
        [None, 'self', '', '结尾确认一句', None],
        ['m-new', 'other', '乙', '后续新消息', None],
    ], 'bottom')
    bodies2 = [r[0] for r in db.execute('select body from events where room=2 order by position')]
    assert bodies2 == ['开场第一句很长', '第一段内容', '第二段内容', '结尾确认一句', '后续新消息'], bodies2

    # 5) Chronological date-anchor-corroborated unique tail extension
    t.ingest('演示会话', [
        [None, 'other', '丙', '请核对演示环境的版本信息', None],
        [None, 'self', '', '演示环境当前维护中，预计下周恢复；期间请使用备用环境进行测试。', None],
    ], 'history')
    t.ingest('演示会话', [
        [None, 'time', '', '8月20日 08:29', None],
        [None, 'self', '', '演示环境当前维护中，预计下周恢复；期间请使用备用环境进行测试。', None],
        [None, 'time', '', '8月28日 16:06', None],
        [None, 'other', '丙', '测试环境已经恢复运行了', None],
        [None, 'time', '', '8月28日 16:31', None],
        [None, 'self', '', '好，我稍后再测试一下', None],
        [None, 'other', '丙', '好的', None],
    ], 'history')
    bodies3 = [r for r in db.execute('select body,sent_at from events where room=3 order by position')]
    assert len(bodies3) == 5, bodies3
    assert bodies3[1][1] and bodies3[1][1].endswith('-08-20T08:29:00'), bodies3[1]
    assert bodies3[2][1] and bodies3[2][1].endswith('-08-28T16:06:00'), bodies3[2]
    assert db.execute('select count(*) from pending where room=3').fetchone() == (0,)
    print('PASS P0-02: 3-round scroll, history_up guard, repeated short sends, gapped merge, chrono tail anchor')


def test_p0_03_incremental_sync():
    t = Timeline(':memory:')
    db = t.db

    # 1) Initial discovery creates persistent tasks; unchanged probe does not duplicate or bump version
    p1 = payload_table(
        block_items('客户甲', '[未读] 报价单发我一下', 100, time_text='10:15', unread='2')
        + block_items('钉钉安全助手', 'Account Security Alert', 170, time_text='昨天')
    )
    discover(db, p1, 'session_list')
    row1 = db.execute("select preview_version,task_state,outcome_category,priority,unread from session_sync_tasks where title='客户甲'").fetchone()
    assert row1 == (1, 'awaiting_open', 'platform_limited', 0, 2), row1
    row_sys = db.execute("select task_state,outcome_category from session_sync_tasks where title='钉钉安全助手'").fetchone()
    assert row_sys == ('no_sync_needed', 'no_sync_needed'), row_sys

    # Same probe again -> no duplicate task, preview_version stays 1
    discover(db, p1, 'session_list')
    assert db.execute("select count(*),max(preview_version) from session_sync_tasks where title='客户甲'").fetchone() == (1, 1)

    # 2) Preview changes -> preview_version increments to 2, change_kinds recorded
    p2 = payload_table(
        block_items('客户甲', '[未读] 最新报价确认一下', 100, time_text='10:20', unread='3')
        + block_items('钉钉安全助手', 'Account Security Alert', 170, time_text='昨天')
    )
    discover(db, p2, 'session_list')
    v2, changes, unr = db.execute("select preview_version,change_kinds,unread from session_sync_tasks where title='客户甲'").fetchone()
    assert v2 == 2 and unr == 3 and 'preview_changed' in json.loads(changes) and 'time_changed' in json.loads(changes), (v2, changes, unr)

    # 3) Another session with IDENTICAL text must NOT cross-link to 客户甲
    t.ingest('客户乙', [['m-yi-1', 'other', '客户乙', '最新报价确认一下', None]], 'bottom')
    reconcile_discovery(db, current_room='客户乙')
    assert db.execute("select linked_event_id,task_state from session_sync_tasks where title='客户甲'").fetchone() == (None, 'awaiting_open')

    # 4) User naturally opens 客户甲 -> ingest all 3 unread messages + reconcile completes task cleanly
    t.ingest('客户甲', [
        ['m-jia-0', 'other', '客户甲', '您好，咨询一下报价', None],
        ['m-jia-1', 'other', '客户甲', '报价单发我一下', None],
        ['m-jia-2', 'other', '客户甲', '最新报价确认一下', None],
    ], 'bottom')
    updated = reconcile_discovery(db, current_room='客户甲')
    assert updated == 1
    st, cat, linked = db.execute("select task_state,outcome_category,linked_event_id from session_sync_tasks where title='客户甲'").fetchone()
    assert st == 'completed_full_body' and cat == 'full_body_synced' and linked is not None, (st, cat, linked)

    # 5) 4-category summary present in stats()
    st_summary = discovery_stats(db)
    assert 'sync_task_outcomes' in st_summary
    assert st_summary['sync_task_outcomes'].get('full_body_synced') == 1
    assert st_summary['sync_task_outcomes'].get('no_sync_needed') == 1
    print('PASS P0-03: incremental queue, change detection, cross-room isolation, natural-open completion, 4-category outcomes')


def test_phase2_closing_fixes():
    import tempfile
    from pathlib import Path
    import background_sync as bs
    from unified import Store

    # 1) Disk-disconnect offline spool + reconnect idempotent replay
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / 'disk'
        root.mkdir()
        qpath = Path(td) / '.offline-queue.jsonl'
        orig_q = bs.OFFLINE_QUEUE
        bs.OFFLINE_QUEUE = qpath
        try:
            rows = [
                ['off-1', 'other', '客户甲', '断盘期间第一条', None],
                ['off-2', 'self', '', '断盘期间回复', None],
            ]
            assert bs.spool_offline('断盘测试', rows, {'sender_evidence': []}) is True
            # Duplicate spool of same page must deduplicate
            assert bs.spool_offline('断盘测试', rows, {'sender_evidence': []}) is False
            assert bs.offline_queue_count() == 1
            store = Store(root, '个人')
            try:
                assert bs.drain_offline_queue(store) == 1
                assert bs.offline_queue_count() == 0
                assert store.db.execute('select count(*) from events').fetchone() == (2,)
                # Idempotent replay of same page produces zero duplicates
                bs.spool_offline('断盘测试', rows, {'sender_evidence': []})
                assert bs.drain_offline_queue(store) == 1
                assert store.db.execute('select count(*) from events').fetchone() == (2,)
            finally:
                store.close()
        finally:
            bs.OFFLINE_QUEUE = orig_q

    # 2) Legacy unkeyed time-divider & call-notice control_review quarantine (without deleting events)
    t = Timeline(':memory:')
    db = t.db
    t.ingest('旧噪声会话', [
        [None, 'self', '', '示例数据校验完成了吗', None],
        [None, 'self', '', '对方无应答', None],
        [None, 'self', '', '7月14日 14:25', None],
    ], 'history')
    # Simulate legacy unkeyed time row inserted directly into events (pre-v4)
    with db:
        db.execute("insert into events(room,direction,body,position,source,eligible) values(1,'self','7月14日 14:25',5,'snapshot',0)")
        audit(db)
    assert db.execute("select count(*) from events where room=1").fetchone()[0] == 3  # original preserved, never deleted
    assert db.execute("select count(*) from event_review where kind='control_review'").fetchone()[0] == 2
    assert db.execute("select body from canonical_events where room=1 order by position").fetchall() == [('示例数据校验完成了吗',)]
    print('PASS Phase 2 closing fixes: offline spool/replay, legacy noise quarantine')


if __name__ == '__main__':
    test_p0_01_attribution()
    test_p0_02_overlap_and_pending()
    test_p0_03_incremental_sync()
    test_phase2_closing_fixes()
    print('ALL ROUND 5 VERIFICATIONS PASS')

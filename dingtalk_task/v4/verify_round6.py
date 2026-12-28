"""Phase 2 final targeted regression tests (P0-01 time-body, P0-02 same-body preview, P0-03 direct->group reversal)."""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import background_sync as bs
import discover_sessions as ds
import evidence as evmod
from sync import Timeline
from verify_round3 import block_items, payload_table


def _session_payload(rows):
    """Build a session_list payload matching verify_round3/5 geometry."""
    items = []
    y = 100
    for title, preview, ptime, unread in rows:
        unr_s = str(unread) if (unread and int(unread) > 0) else None
        items += block_items(title, preview, y, time_text=ptime, unread=unr_s)
        y += 72
    return payload_table(items)


def test_p0_01_time_and_control_bodies():
    # 1) GPT exact 4-message reproducer WITH stable keys
    t = Timeline(':memory:')
    r_keyed = [
        ['mk-1', 'other', '甲', '时间确认', None],
        ['mk-2', 'other', '甲', '20:48', None],
        ['mk-3', 'other', '甲', '收到', None],
        ['mk-4', 'other', '甲', '收到', None],
    ]
    t.ingest('群A', r_keyed, 'history')
    bodies = [r[0] for r in t.db.execute("select body from context_events order by position").fetchall()]
    assert bodies == ['时间确认', '20:48', '收到', '收到'], f'keyed reproducer failed: {bodies}'
    assert t.db.execute("select count(*) from time_anchors").fetchone()[0] == 0

    # 2) GPT exact 4-message reproducer WITHOUT message_key (named & unnamed other + self)
    t2 = Timeline(':memory:')
    r_unkeyed = [
        [None, 'other', '', '时间确认', None],
        [None, 'other', '', '20:48', None],
        [None, 'other', '', '收到', None],
        [None, 'other', '', '收到', None],
    ]
    t2.ingest('群B', r_unkeyed, 'history')
    bodies2 = [r[0] for r in t2.db.execute("select body from context_events order by position").fetchall()]
    assert bodies2 == ['时间确认', '20:48', '收到', '收到'], f'unkeyed reproducer failed: {bodies2}'

    # 3) Self sends 20:48, other sends 今天/昨天/12月20日/已读/回复/1条回复 inside real structured bubbles
    t3 = Timeline(':memory:')
    struct_rows = [
        ['mk-s1', 'self', '', '20:48', None],
        ['mk-o1', 'other', '乙', '20:48', None],
        ['mk-o2', 'other', '乙', '今天', None],
        ['mk-o3', 'other', '乙', '昨天', None],
        ['mk-o4', 'other', '乙', '12月20日', None],
        ['mk-o5', 'other', '乙', '已读', None],
        ['mk-o6', 'other', '乙', '回复', None],
        ['mk-o7', 'other', '乙', '1条回复', None],
    ]
    struct_evs = [
        {'key': r[0], 'direction': r[1], 'sender': r[2], 'sender_type': 'self' if r[1] == 'self' else 'human',
         'sender_source': 'self' if r[1] == 'self' else 'header_name', 'path': 'structured'}
        for r in struct_rows
    ]
    t3.ingest('群C', struct_rows, 'history', evidence=struct_evs)
    bodies3 = [r[0] for r in t3.db.execute("select body from context_events order by position").fetchall()]
    assert bodies3 == ['20:48', '20:48', '今天', '昨天', '12月20日', '已读', '回复', '1条回复'], bodies3

    # 4) System time divider '20:48' produces 0 events (only time_anchor)
    t4 = Timeline(':memory:')
    t4.ingest('纯时间', [[None, 'time', '', '20:48', None]], 'history',
              evidence=[{'direction': 'time', 'sender_type': 'time', 'sender_source': 'time_divider', 'path': 'structured'}])
    assert t4.db.execute("select count(*) from events").fetchone()[0] == 0
    assert t4.db.execute("select count(*) from time_anchors where raw_label='20:48'").fetchone()[0] == 1

    # 5) Time divider '20:48' + real message '20:48' in the same page coexist without overwriting
    t5 = Timeline(':memory:')
    coexist_rows = [
        [None, 'time', '', '20:48', None],
        ['mk-t1', 'other', '丙', '20:48', None],
        ['mk-t2', 'self', '', '20:48', None],
    ]
    coexist_evs = [
        {'direction': 'time', 'sender_type': 'time', 'sender_source': 'time_divider', 'path': 'structured'},
        {'key': 'mk-t1', 'direction': 'other', 'sender': '丙', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'},
        {'key': 'mk-t2', 'direction': 'self', 'sender': '', 'sender_type': 'self', 'sender_source': 'self', 'path': 'structured'},
    ]
    t5.ingest('共存测试', coexist_rows, 'history', evidence=coexist_evs)
    assert t5.db.execute("select count(*) from time_anchors where raw_label='20:48'").fetchone()[0] == 1
    got5 = t5.db.execute("select direction, body, message_key from context_events order by position").fetchall()
    assert got5 == [('other', '20:48', 'mk-t1'), ('self', '20:48', 'mk-t2')], got5

    # 6) Repeated reads 10 times produce 0 duplicate events
    for _ in range(10):
        t5.ingest('共存测试', coexist_rows, 'history', evidence=coexist_evs)
    assert t5.db.execute("select count(*) from events").fetchone()[0] == 2

    # 7) Legacy unkeyed compound/relative time dividers stay conservatively isolated
    t6 = Timeline(':memory:')
    t6.ingest('旧兼容', [
        [None, 'other', '', '2分钟前', None],
        [None, 'other', '甲', '昨天 20:48', None],
        [None, 'self', '', '7月14日 14:25', None],
        [None, 'other', '甲', '正常消息', None],
    ], 'history')
    assert [r[0] for r in t6.db.execute("select body from context_events order by position").fetchall()] == ['正常消息']
    assert t6.db.execute("select count(*) from time_anchors").fetchone()[0] == 3
    print('PASS P0-01: time-body messages, structured controls, time-divider coexistence, legacy compat, 10x dedupe')


def test_p0_02_same_body_preview_no_stale_relink():
    t = Timeline(':memory:')
    db = t.db
    # Seed Room with Event #1 and Event #2 ('收到')
    t.ingest('客户甲', [
        ['m-1', 'other', '客户甲', '你好', None],
        ['m-2', 'other', '客户甲', '收到', None],
    ], 'history')
    ev2 = db.execute("select id from events where message_key='m-2'").fetchone()[0]
    assert ev2 == 2

    # Step 1: 10:01 收到 unread=0 -> links Event #2, completed_full_body
    ds.discover(db, _session_payload([('客户甲', '收到', '10:01', 0)]), 'session_list')
    task = db.execute("select task_state, linked_event_id, last_confirmed_event_id, awaiting_new_event, preview_version from session_sync_tasks where title='客户甲'").fetchone()
    assert task == ('completed_full_body', 2, 2, 0, 1), f'step1 unexpected: {task}'

    # Step 2 (GPT reproducer): 10:02 收到 unread=1 -> MUST NOT relink Event #2
    ds.discover(db, _session_payload([('客户甲', '收到', '10:02', 1)]), 'session_list')
    task2 = db.execute("select task_state, outcome_category, linked_event_id, last_confirmed_event_id, awaiting_new_event, change_kinds from session_sync_tasks where title='客户甲'").fetchone()
    assert task2[0] == 'waiting_recheck' and task2[1] == 'preview_only' and task2[2] is None and task2[3] == 2 and task2[4] == 1, f'step2 failed: {task2}'
    ck2 = json.loads(task2[5])
    assert 'time_changed' in ck2 and 'unread_increased' in ck2, ck2

    # Step 3 (GPT reproducer): 10:03 收到 unread=2 -> MUST STILL NOT relink Event #2
    ds.discover(db, _session_payload([('客户甲', '收到', '10:03', 2)]), 'session_list')
    task3 = db.execute("select task_state, linked_event_id, last_confirmed_event_id, awaiting_new_event, preview_version from session_sync_tasks where title='客户甲'").fetchone()
    assert task3[:4] == ('waiting_recheck', None, 2, 1), f'step3 failed: {task3}'
    pver3 = task3[4]

    # Static poll 10 times while waiting -> no duplicate tasks, preview_version unchanged, still NOT linked to Event #2
    for _ in range(10):
        ds.discover(db, _session_payload([('客户甲', '收到', '10:03', 2)]), 'session_list')
    assert db.execute("select count(*) from session_sync_tasks where title='客户甲'").fetchone()[0] == 1
    task_s = db.execute("select task_state, linked_event_id, preview_version from session_sync_tasks where title='客户甲'").fetchone()
    assert task_s == ('waiting_recheck', None, pver3), task_s

    # Even explicit reconcile_discovery BEFORE new event arrives MUST NOT relink Event #2
    assert ds.reconcile_discovery(db, current_room='客户甲') == 0
    assert db.execute("select linked_event_id from session_sync_tasks where title='客户甲'").fetchone()[0] is None

    # Step 4: User opens room -> two consecutive identical '收到' arrive (Event #3 & #4)
    t.ingest('客户甲', [
        ['m-2', 'other', '客户甲', '收到', None],
        ['m-3', 'other', '客户甲', '收到', None],
        ['m-4', 'other', '客户甲', '收到', None],
    ], 'history')
    new_ids = [r[0] for r in db.execute("select id from events where id>? order by id", (ev2,)).fetchall()]
    assert new_ids == [3, 4], new_ids
    upd = ds.reconcile_discovery(db, new_event_ids=new_ids, current_room='客户甲')
    assert upd == 1
    task4 = db.execute("select task_state, outcome_category, linked_event_id, last_confirmed_event_id, last_confirmed_message_key, awaiting_new_event from session_sync_tasks where title='客户甲'").fetchone()
    assert task4 == ('completed_full_body', 'full_body_synced', 4, 4, 'm-4', 0), f'step4 failed: {task4}'

    # Step 5: Cross-day / relative time format refresh (10:03 -> 昨天, unread=0) keeps completed_full_body
    ds.discover(db, _session_payload([('客户甲', '收到', '10:03', 0)]), 'session_list')
    ds.discover(db, _session_payload([('客户甲', '收到', '昨天', 0)]), 'session_list')
    task5 = db.execute("select task_state, linked_event_id, awaiting_new_event from session_sync_tasks where title='客户甲'").fetchone()
    assert task5 == ('completed_full_body', 4, 0), f'time refresh falsely invalidated: {task5}'

    # Step 6: 10 static polls after completion -> 0 duplicate tasks / events
    for _ in range(10):
        ds.discover(db, _session_payload([('客户甲', '收到', '昨天', 0)]), 'session_list')
    assert db.execute("select count(*) from session_sync_tasks where title='客户甲'").fetchone()[0] == 1
    assert db.execute("select count(*) from events").fetchone()[0] == 4

    # Step 7: Two group members send identical '收到' -> both saved, sender-aware preview links the right tail
    t.ingest('项目群', [
        ['g-1', 'other', '张三', '收到', None],
        ['g-2', 'other', '李四', '收到', None],
    ], 'history', evidence=[
        {'key': 'g-1', 'direction': 'other', 'sender': '张三', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'},
        {'key': 'g-2', 'direction': 'other', 'sender': '李四', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'},
    ], room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
    g_rows = db.execute("select e.id, i.label from context_events e join identities i on i.id=e.author join conversations c on c.id=e.room where c.title='项目群' order by e.position").fetchall()
    assert len(g_rows) == 2 and g_rows[0][1] == '张三' and g_rows[1][1] == '李四', g_rows
    ds.discover(db, _session_payload([('项目群', '李四: 收到', '11:00', 0)]), 'session_list')
    g_link = db.execute("select linked_event_id from session_sync_tasks where title='项目群'").fetchone()[0]
    assert g_link == g_rows[1][0], (g_link, g_rows)

    # Step 8: Bot card placeholder & prefix truncation must also refuse stale old event on new preview
    t.ingest('机器人群', [
        ['b-1', 'other', 'AI小钉', '这是一条非常长的测试消息前缀用于验证截断匹配和防重复关联机制', None],
    ], 'history', evidence=[
        {'key': 'b-1', 'direction': 'other', 'sender': 'AI小钉', 'sender_type': 'bot', 'sender_source': 'header_bot', 'path': 'structured'},
    ], room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 3})
    b1 = db.execute("select id from events where message_key='b-1'").fetchone()[0]
    ds.discover(db, _session_payload([('机器人群', 'AI小钉: 这是一条非常长的测试消息前缀...', '11:10', 0)]), 'session_list')
    assert db.execute("select linked_event_id from session_sync_tasks where title='机器人群'").fetchone()[0] == b1
    # New preview at 11:15 unread=1 with same truncated prefix -> must NOT relink b1
    ds.discover(db, _session_payload([('机器人群', 'AI小钉: 这是一条非常长的测试消息前缀...', '11:15', 1)]), 'session_list')
    assert db.execute("select task_state, linked_event_id from session_sync_tasks where title='机器人群'").fetchone() == ('waiting_recheck', None)

    t.ingest('卡片群', [
        ['c-1', 'other', 'AI小钉', '卡片内容A', None],
    ], 'history', evidence=[
        {'key': 'c-1', 'direction': 'other', 'sender': 'AI小钉', 'sender_type': 'bot', 'sender_source': 'header_bot', 'path': 'structured'},
    ], room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 3})
    c1 = db.execute("select id from events where message_key='c-1'").fetchone()[0]
    ds.discover(db, _session_payload([('卡片群', 'AI小钉:[交互卡片消息]', '11:20', 0)]), 'session_list')
    assert db.execute("select linked_event_id from session_sync_tasks where title='卡片群'").fetchone()[0] == c1
    ds.discover(db, _session_payload([('卡片群', 'AI小钉:[交互卡片消息]', '11:25', 1)]), 'session_list')
    assert db.execute("select task_state, linked_event_id from session_sync_tasks where title='卡片群'").fetchone() == ('waiting_recheck', None)
    print('PASS P0-02: same-body preview no stale relink, consecutive sends, group same-body, time refresh, card/prefix guard, 10x poll')


def test_p0_03_direct_confidence_and_group_reversal():
    # 1) Single speaker temporarily speaking in a group chat (1 avatar, no_header, no direct header signal)
    t = Timeline(':memory:')
    db = t.db
    rows1 = [
        ['d-1', 'other', '身份未确认', '第一条', None],
        ['d-2', 'other', '身份未确认', '第二条', None],
        ['d-3', 'other', '身份未确认', '第三条', None],
    ]
    evs1 = [
        {'key': r[0], 'direction': 'other', 'sender': '身份未确认', 'sender_type': 'unknown',
         'sender_source': 'no_header', 'has_avatar': True, 'avatar_hash': 'aaaa1111aaaa1111', 'path': 'structured'}
        for r in rows1
    ]
    t.ingest('王五', rows1, 'history', evidence=evs1, room_meta={'room_kind_hint': 'unknown', 'group_signals': [], 'direct_signals': []})
    kind, conf = db.execute("select kind, kind_confidence from conversations where title='王五'").fetchone()
    assert kind == 'suspected_direct' and conf == 'suspected', f'must not confirm direct without header signal: {(kind, conf)}'
    # No automatic backfill into 王五 person!
    linked_people = db.execute("select count(*) from contact_memory where room=1").fetchone()[0]
    assert linked_people == 0, f'suspected_direct must not auto-backfill: {linked_people}'

    # 2) Transition suspected_direct -> group
    t.ingest('王五', rows1 + [['d-4', 'other', '赵六', '我也说一句', None]], 'history',
             evidence=evs1 + [{'key': 'd-4', 'direction': 'other', 'sender': '赵六', 'sender_type': 'human',
                               'sender_source': 'header_name', 'has_avatar': True, 'avatar_hash': 'bbbb2222bbbb2222', 'path': 'structured'}],
             room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
    assert db.execute("select kind, kind_confidence from conversations where title='王五'").fetchone() == ('group', 'confirmed')
    assert db.execute("select count(*) from conversation_kind_evidence where room=1").fetchone()[0] >= 2

    # 3) GPT exact reproducer: room previously treated as direct with 3 direct-assumed messages + 1 independently verified message -> corrected to group!
    t2 = Timeline(':memory:')
    db2 = t2.db
    # Seed as direct with explicit header signal first (simulating earlier direct assumption), then 3 unheadered messages get confirmed_direct_peer backfill
    r_prev = [
        ['p-1', 'other', '身份未确认', '消息1', None],
        ['p-2', 'other', '身份未确认', '消息2', None],
        ['p-3', 'other', '身份未确认', '消息3', None],
    ]
    e_prev = [
        {'key': r[0], 'direction': 'other', 'sender': '身份未确认', 'sender_type': 'unknown',
         'sender_source': 'no_header', 'has_avatar': True, 'avatar_hash': 'cccc3333cccc3333', 'path': 'structured'}
        for r in r_prev
    ]
    t2.ingest('临时会话', r_prev, 'history', evidence=e_prev,
              room_meta={'room_kind_hint': 'direct', 'direct_signals': ['header_organization'], 'group_signals': []})
    assert db2.execute("select kind, kind_confidence from conversations where title='临时会话'").fetchone() == ('direct', 'confirmed')
    # Also add 1 message with independent header_name evidence ('真名陈七')
    r_ind = r_prev + [['p-4', 'other', '陈七', '独立核实发言', None]]
    e_ind = e_prev + [{'key': 'p-4', 'direction': 'other', 'sender': '陈七', 'sender_type': 'human',
                       'sender_source': 'header_name', 'header_text': '陈七', 'has_avatar': True, 'avatar_hash': 'dddd4444dddd4444', 'path': 'structured'}]
    # Before group transition, verify 3 messages were backfilled as direct_peer
    assert db2.execute("select count(*) from contact_memory where room=1").fetchone()[0] == 3
    hv_before = db2.execute("select value from sync_state where key='history_version'").fetchone()[0]
    # Now ingest with group evidence -> must flip to group, auto-revert the 3 direct-only mappings, and preserve 陈七!
    t2.ingest('临时会话', r_ind, 'history', evidence=e_ind,
              room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 5})
    assert db2.execute("select kind, kind_confidence from conversations where title='临时会话'").fetchone() == ('group', 'confirmed')
    # All 4 original events preserved (never deleted)
    assert db2.execute("select count(*) from events where room=1").fetchone()[0] == 4
    # The 3 direct-only events reverted, logged in attribution_reversals
    rev_cnt = db2.execute("select count(*) from attribution_reversals").fetchone()[0]
    assert rev_cnt == 3, f'expected 3 reverted attributions, got {rev_cnt}'
    # contact_memory now contains ONLY 陈七 (the 1 independently verified event)!
    cm = db2.execute("""select e.message_key, i.label from contact_memory cm
                        join events e on e.id=cm.event_id
                        join identities i on i.id=e.author where cm.room=1""").fetchall()
    assert cm == [('p-4', '陈七')], f'expected only independent identity preserved, got {cm}'
    hv_after = db2.execute("select value from sync_state where key='history_version'").fetchone()[0]
    assert hv_after != hv_before

    # 4) unknown -> direct with explicit signal + historical room_meta preservation (subsequent unknown meta must NOT wipe direct_signals)
    t3 = Timeline(':memory:')
    db3 = t3.db
    t3.ingest('林八', [['u-1', 'other', '身份未确认', '早安', None], ['u-2', 'other', '身份未确认', '在吗', None]], 'history')
    assert db3.execute("select kind from conversations where title='林八'").fetchone()[0] == 'unknown'
    assert db3.execute("select count(*) from contact_memory where room=1").fetchone()[0] == 0
    t3.ingest('林八', [['u-1', 'other', '身份未确认', '早安', None], ['u-2', 'other', '身份未确认', '在吗', None]], 'history',
              room_meta={'room_kind_hint': 'direct', 'direct_signals': ['header_organization'], 'organization': '研发部'})
    assert db3.execute("select kind, kind_confidence from conversations where title='林八'").fetchone() == ('direct', 'confirmed')
    assert db3.execute("select count(*) from contact_memory where room=1").fetchone()[0] == 2
    # Subsequent empty/unknown room_meta must preserve historical direct_signals!
    t3.ingest('林八', [['u-2', 'other', '身份未确认', '在吗', None], ['u-3', 'other', '身份未确认', '好的', None]], 'history',
              room_meta={'room_kind_hint': 'unknown', 'direct_signals': [], 'group_signals': []})
    saved_meta = json.loads(db3.execute("select value from sync_state where key='room_meta:1'").fetchone()[0])
    assert 'header_organization' in saved_meta.get('direct_signals', []), saved_meta
    assert db3.execute("select kind, kind_confidence from conversations where title='林八'").fetchone() == ('direct', 'confirmed')

    # 5) Direct title inconsistent with real name (independent avatar_desc / header_name keeps real name, not title)
    t4 = Timeline(':memory:')
    db4 = t4.db
    t4.ingest('备注别名', [['n-1', 'other', '真实姓名周九', '你好呀', None]], 'history',
              evidence=[{'key': 'n-1', 'direction': 'other', 'sender': '真实姓名周九', 'sender_type': 'human',
                         'sender_source': 'avatar_desc', 'has_avatar': True, 'avatar_hash': 'eeee5555eeee5555', 'path': 'structured'}],
              room_meta={'room_kind_hint': 'unknown', 'direct_signals': [], 'group_signals': []})
    lbl = db4.execute("select i.label from events e join identities i on i.id=e.author where e.message_key='n-1'").fetchone()[0]
    assert lbl == '真实姓名周九', lbl

    # 6) Bonus: evaluate_gaps unique message_key anchor resolves even when duplicate short body ('？') exists on screen
    t5 = Timeline(':memory:')
    db5 = t5.db
    rows_dup = [
        ['k-1', 'self', '', '你们好啊', None],
        ['k-2', 'other', '甲', '？', None],
        ['k-3', 'other', '乙', '兴会', None],
        ['k-4', 'other', '甲', '？', None],
    ]
    t5.ingest('三人测试群', rows_dup, 'history')
    rid5 = db5.execute("select id from conversations where title='三人测试群'").fetchone()[0]
    tail_id = db5.execute("select id from events where message_key='k-4'").fetchone()[0]
    with db5:
        db5.execute("insert into sync_gaps(room,room_hash,started_at,last_trusted_position,last_trusted_event_id,last_trusted_key,state,reason,updated_at) values(?,?,1.0,3,?,'k-4','open','window_not_visible',1.0)", (rid5, 'h', tail_id))
    bs.evaluate_gaps(db5, '三人测试群', rows_dup, rid5, 0, False, [])
    st, rsn, evid = db5.execute("select state, reason, evidence from sync_gaps where room=?", (rid5,)).fetchone()
    assert st == 'resolved' and 'unique_key_anchor' in (evid or ''), (st, rsn, evid)
    print('PASS P0-03: suspected_direct, group reversal preserving independent identities, room_meta history, unique_key gap anchor')


if __name__ == '__main__':
    test_p0_01_time_and_control_bodies()
    test_p0_02_same_body_preview_no_stale_relink()
    test_p0_03_direct_confidence_and_group_reversal()
    print('ALL ROUND 6 VERIFICATIONS PASS')

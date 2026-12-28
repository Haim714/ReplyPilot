"""Phase 3 Round 1 Mandatory Acceptance Tests (01-18 + P0-02/P0-03/P1-01/P1-02 + installed workbench + listener check).

Strict runner rules (P1-03):
- Every test reports explicit PASS / FAIL / SKIP.
- If ANY mandatory test is FAIL or SKIP, exit code is non-zero and ALL PASS is NEVER printed.
- Workbench UI test prioritizes the actually installed official app (the configured application bundle).
"""
import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import config as rp_config
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import contacts as ct
import evidence as evmod
from sync import Timeline

INSTALLED_WORKBENCH = rp_config.APP_EXEC
DEV_WORKBENCH = HERE / 'workbench4.new'


class SkipTest(Exception):
    pass


def test_01_100_consecutive_messages():
    t = Timeline(':memory:')
    db = t.db
    rows = [[f'm-{i}', 'other', '张三', f'消息内容-{i}', None] for i in range(1, 101)]
    evs = [
        {'key': f'm-{i}', 'direction': 'other', 'sender': '张三', 'sender_type': 'human',
         'sender_source': 'header_name', 'has_avatar': True,
         'avatar_url': 'https://static.dingtalk.com/media/zhang123.jpg?x-oss-process=resize,w_80',
         'path': 'structured'}
        for i in range(1, 101)
    ]
    t.ingest('工作群', rows, 'history', evidence=evs, room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 6})
    humans = db.execute("select id from people where kind='human' and identity_status!='merged'").fetchall()
    assert len(humans) == 1, humans
    assert db.execute("select count(*) from identities where person=?", (humans[0][0],)).fetchone()[0] == 1
    assert db.execute("select count(*) from context_events e join identities i on i.id=e.author where i.person=?", (humans[0][0],)).fetchone()[0] == 100


def test_02_17_cross_room_dm_and_two_groups():
    t = Timeline(':memory:')
    db = t.db
    av_v1 = 'https://static.dingtalk.com/media/lADPDgQ9q_zhang.jpg_60x60q90.jpg?t=111'
    av_v2 = 'https://static.dingtalk.com/media/lADPDgQ9q_zhang.jpg_120x120q80.webp?t=222'
    av_v3 = 'https://static.dingtalk.com/media/lADPDgQ9q_zhang.jpg?token=xyz'
    t.ingest('张三', [['dm-1', 'other', '身份未确认', '私聊汇报', None]], 'history',
             evidence=[{'key': 'dm-1', 'direction': 'other', 'sender': '身份未确认', 'sender_type': 'unknown',
                        'sender_source': 'no_header', 'has_avatar': True, 'avatar_url': av_v1, 'path': 'structured'}],
             room_meta={'room_kind_hint': 'direct', 'direct_signals': ['header_organization'], 'organization': '星辰科技有限公司-产品部'})
    t.ingest('项目交流群', [['g1-1', 'other', '张三', '项目进展OK', None]], 'history',
             evidence=[{'key': 'g1-1', 'direction': 'other', 'sender': '张三', 'sender_type': 'human',
                        'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': av_v2, 'path': 'structured'}],
             room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 5})
    t.ingest('采购协调群', [['g2-1', 'other', '张三', '采购单已发', None]], 'history',
             evidence=[{'key': 'g2-1', 'direction': 'other', 'sender': '张三', 'sender_type': 'human',
                        'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': av_v3, 'path': 'structured'}],
             room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 8})
    humans = db.execute("select id from people where kind='human' and identity_status!='merged'").fetchall()
    assert len(humans) == 1, f'expected 1 unified person, got {humans}'
    pid = humans[0][0]
    detail = ct.get_contact_detail(db, pid)
    assert len(detail['identities']) == 3 and len(detail['rooms']) == 3 and len(detail['shared_groups']) == 2
    assert detail['total_messages'] == 3
    assert {m['room_title'] for m in detail['messages']} == {'张三', '项目交流群', '采购协调群'}
    assert db.execute("select count(*) from events").fetchone()[0] == 3
    ct.set_my_organization(db, '星辰科技有限公司')
    assert ct.get_contact_detail(db, pid)['relation_type'] == '同事'
    ct.set_my_organization(db, '星辰')
    assert ct.get_contact_detail(db, pid)['relation_type'] != '同事'


def test_03_04_same_name_diff_or_default_avatar():
    t = Timeline(':memory:')
    db = t.db
    t.ingest('群1', [['a-1', 'other', '王明', '你好A', None]], 'history',
             evidence=[{'key': 'a-1', 'direction': 'other', 'sender': '王明', 'sender_type': 'human',
                        'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': 'https://cdn.example/wang_a.jpg', 'path': 'structured'}],
             room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
    t.ingest('群2', [['b-1', 'other', '王明', '你好B', None]], 'history',
             evidence=[{'key': 'b-1', 'direction': 'other', 'sender': '王明', 'sender_type': 'human',
                        'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': 'https://cdn.example/wang_b.jpg', 'path': 'structured'}],
             room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
    wangs = db.execute("select id from people where name='王明' and identity_status!='merged'").fetchall()
    assert len(wangs) == 2, wangs
    cands = ct.list_candidates(db)
    assert any({c['person_a']['person_id'], c['person_b']['person_id']} == {wangs[0][0], wangs[1][0]} for c in cands)

    t.ingest('群3', [['c-1', 'other', '赵雷', '默认头像1', None]], 'history',
             evidence=[{'key': 'c-1', 'direction': 'other', 'sender': '赵雷', 'sender_type': 'human',
                        'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': 'https://static.dingtalk.com/default_avatar.png', 'path': 'structured'}],
             room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
    t.ingest('群4', [['d-1', 'other', '赵雷', '默认头像2', None]], 'history',
             evidence=[{'key': 'd-1', 'direction': 'other', 'sender': '赵雷', 'sender_type': 'human',
                        'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': 'https://static.dingtalk.com/default_avatar.png', 'path': 'structured'}],
             room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
    zhaos = db.execute("select id from people where name='赵雷' and identity_status!='merged'").fetchall()
    assert len(zhaos) == 2, zhaos
    assert db.execute("select count(*) from identities where label='赵雷' and avatar_is_default=1 and avatar_hash is null").fetchone()[0] == 2


def test_05_06_nickname_and_avatar_change_with_stable_uid():
    t = Timeline(':memory:')
    db = t.db
    t.ingest('研发群', [['u-1', 'other', '陈旧名', '旧名消息', None]], 'history',
             evidence=[{'key': 'u-1', 'direction': 'other', 'sender': '陈旧名', 'sender_type': 'human',
                        'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': 'https://cdn.example/av_old.jpg',
                        'stable_user_id': 'dd_uid_9001', 'path': 'structured'}],
             room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 5})
    pid1 = db.execute("select id from people where stable_user_id='dd_uid_9001'").fetchone()[0]
    t.ingest('研发群', [
        ['u-1', 'other', '陈旧名', '旧名消息', None],
        ['u-2', 'other', '陈新名', '改名后消息', None],
    ], 'history', evidence=[
        {'key': 'u-1', 'direction': 'other', 'sender': '陈旧名', 'sender_type': 'human', 'sender_source': 'header_name', 'avatar_url': 'https://cdn.example/av_old.jpg', 'stable_user_id': 'dd_uid_9001', 'path': 'structured'},
        {'key': 'u-2', 'direction': 'other', 'sender': '陈新名', 'sender_type': 'human', 'sender_source': 'header_name', 'avatar_url': 'https://cdn.example/av_old.jpg', 'stable_user_id': 'dd_uid_9001', 'path': 'structured'},
    ])
    t.ingest('测试群', [['u-3', 'other', '陈新名', '换头像后消息', None]], 'history',
             evidence=[{'key': 'u-3', 'direction': 'other', 'sender': '陈新名', 'sender_type': 'human',
                        'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': 'https://cdn.example/av_brand_new.jpg',
                        'stable_user_id': 'dd_uid_9001', 'path': 'structured'}],
             room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
    humans = db.execute("select id from people where kind='human' and identity_status!='merged'").fetchall()
    assert len(humans) == 1 and humans[0][0] == pid1, humans
    det = ct.get_contact_detail(db, pid1)
    assert '陈旧名' in det['former_names'] and det['display_name'] == '陈新名' and det['total_messages'] == 3
    assert {'display_name', 'avatar_hash'}.issubset({c['field'] for c in det['change_log']})


def test_07_08_same_body_and_human_vs_bot():
    t = Timeline(':memory:')
    db = t.db
    t.ingest('同步群', [
        ['s-1', 'other', '甲', '收到', None],
        ['s-2', 'other', '乙', '收到', None],
    ], 'history', evidence=[
        {'key': 's-1', 'direction': 'other', 'sender': '甲', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'},
        {'key': 's-2', 'direction': 'other', 'sender': '乙', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'},
    ], room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
    got = db.execute("select e.message_key, i.label from context_events e join identities i on i.id=e.author order by e.position").fetchall()
    assert got == [('s-1', '甲'), ('s-2', '乙')], got

    t.ingest('服务群', [
        ['b-1', 'other', '小秘', '真人发言', None],
        ['b-2', 'other', '小秘', '机器人播报', None],
    ], 'history', evidence=[
        {'key': 'b-1', 'direction': 'other', 'sender': '小秘', 'sender_type': 'human', 'sender_source': 'header_name', 'avatar_url': 'https://cdn.example/same_icon.jpg', 'path': 'structured'},
        {'key': 'b-2', 'direction': 'other', 'sender': '小秘', 'sender_type': 'bot', 'sender_source': 'header_bot', 'avatar_url': 'https://cdn.example/same_icon.jpg', 'path': 'structured'},
    ], room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
    p_h = db.execute("select id from people where name='小秘' and kind='human'").fetchone()
    p_b = db.execute("select id from people where name='小秘' and kind='bot'").fetchone()
    assert p_h and p_b and p_h[0] != p_b[0]
    try:
        ct.merge_people(db, p_h[0], p_b[0])
        raise AssertionError('human+bot manual merge must be blocked')
    except ValueError:
        pass


def test_09_10_11_12_merge_split_undo_reject():
    with tempfile.TemporaryDirectory() as td:
        dbp = Path(td) / 'ops.sqlite3'
        t = Timeline(dbp)
        db = t.db
        t.ingest('群A', [
            ['a1', 'other', '李四', '群A消息1', None],
            ['a2', 'other', '王五', '群A王五消息', None],
        ], 'history', evidence=[
            {'key': 'a1', 'direction': 'other', 'sender': '李四', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'},
            {'key': 'a2', 'direction': 'other', 'sender': '王五', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'},
        ], room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 5})
        t.ingest('群B', [
            ['b1', 'other', '李四', '群B消息1', None],
        ], 'history', evidence=[
            {'key': 'b1', 'direction': 'other', 'sender': '李四', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'},
        ], room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 5})
        li_ids = [r[0] for r in db.execute("select id from people where name='李四' order by id").fetchall()]
        wang_pid = db.execute("select id from people where name='王五'").fetchone()[0]
        total_events_before = db.execute("select count(*) from events").fetchone()[0]

        mres = ct.merge_people(db, li_ids[1], li_ids[0], evidence='manual_verify')
        assert db.execute("select count(*) from events").fetchone()[0] == total_events_before
        assert ct.get_contact_detail(db, li_ids[0])['total_messages'] == 2

        t.ingest('群B', [
            ['b1', 'other', '李四', '群B消息1', None],
            ['b2', 'other', '李四', '合并期间新增消息', None],
        ], 'history', evidence=[
            {'key': 'b1', 'direction': 'other', 'sender': '李四', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'},
            {'key': 'b2', 'direction': 'other', 'sender': '李四', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'},
        ])
        ct.undo_operation(db, mres['op_id'])
        assert db.execute("select count(*) from events").fetchone()[0] == total_events_before + 1
        d0, d1 = ct.get_contact_detail(db, li_ids[0]), ct.get_contact_detail(db, li_ids[1])
        assert d0['total_messages'] == 1 and d1['total_messages'] == 2
        assert any(m['body'] == '合并期间新增消息' for m in d1['messages'])

        mres2 = ct.merge_people(db, li_ids[1], li_ids[0], evidence='remerge')
        id_in_gA = db.execute("select id from identities where room=1 and label='李四'").fetchone()[0]
        sres = ct.split_identity(db, id_in_gA, mode='new_person', new_name='李四-拆分独立')
        id_in_gB = db.execute("select id from identities where room=2 and label='李四'").fetchone()[0]
        sres_dep = ct.split_identity(db, id_in_gB, mode='unassign')
        try:
            ct.undo_operation(db, mres2['op_id'])
            raise AssertionError('undo of superseded merge must fail dependency check')
        except ValueError as e:
            assert '依赖' in str(e), e
        ct.undo_operation(db, sres_dep['op_id'])
        assert ct.get_contact_detail(db, wang_pid)['total_messages'] == 1
        assert ct.get_contact_detail(db, sres['new_person_id'])['total_messages'] == 1

        t.ingest('群C', [['c1', 'other', '孙六', 'C1', None]], 'history',
                 evidence=[{'key': 'c1', 'direction': 'other', 'sender': '孙六', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'}],
                 room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
        t.ingest('群D', [['d1', 'other', '孙六', 'D1', None]], 'history',
                 evidence=[{'key': 'd1', 'direction': 'other', 'sender': '孙六', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'}],
                 room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
        suns = [r[0] for r in db.execute("select id from people where name='孙六' order by id").fetchall()]
        ct.reject_candidate(db, suns[0], suns[1], reason='different_people_verified')
        db.close()

        t2 = Timeline(dbp)
        db2 = t2.db
        assert not any({c['person_a']['person_id'], c['person_b']['person_id']} == set(suns) for c in ct.list_candidates(db2))
        t2.ingest('群D', [['d1', 'other', '孙六', 'D1', None], ['d2', 'other', '孙六', 'D2', None]], 'history',
                  evidence=[
                      {'key': 'd1', 'direction': 'other', 'sender': '孙六', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'},
                      {'key': 'd2', 'direction': 'other', 'sender': '孙六', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'},
                  ])
        assert len(db2.execute("select id from people where name='孙六' and identity_status!='merged'").fetchall()) == 2
        db2.close()


def test_13_manual_profile_never_overwritten_and_persists():
    with tempfile.TemporaryDirectory() as td:
        dbp = Path(td) / 'prof.sqlite3'
        t = Timeline(dbp)
        db = t.db
        t.ingest('周七', [['z1', 'other', '身份未确认', '合作事宜', None]], 'history',
                 evidence=[{'key': 'z1', 'direction': 'other', 'sender': '身份未确认', 'sender_type': 'unknown',
                            'sender_source': 'no_header', 'has_avatar': True, 'avatar_url': 'https://cdn.example/zhou7.jpg', 'path': 'structured'}],
                 room_meta={'room_kind_hint': 'direct', 'direct_signals': ['header_organization'], 'organization': '甲公司-采购部'})
        pid = db.execute("select id from people where kind='human'").fetchone()[0]
        ct.update_contact_profile(
            db, pid,
            remark_name='周总-重点客户', organization='甲集团（手动修正）', department='战略采购中心',
            job_title='总监', relation_type='客户', tags='VIP, 核心报价', notes='优先当天回复报价', is_starred=True,
        )
        t.ingest('周七', [
            ['z1', 'other', '身份未确认', '合作事宜', None],
            ['z2', 'other', '身份未确认', '最新需求', None],
        ], 'history', evidence=[
            {'key': 'z1', 'direction': 'other', 'sender': '身份未确认', 'sender_type': 'unknown', 'sender_source': 'no_header', 'has_avatar': True, 'avatar_url': 'https://cdn.example/zhou7.jpg', 'path': 'structured'},
            {'key': 'z2', 'direction': 'other', 'sender': '身份未确认', 'sender_type': 'unknown', 'sender_source': 'no_header', 'has_avatar': True, 'avatar_url': 'https://cdn.example/zhou7.jpg', 'path': 'structured'},
        ], room_meta={'room_kind_hint': 'direct', 'direct_signals': ['header_organization'], 'organization': '甲公司-采购部'})
        ct.set_my_organization(db, '甲公司')
        db.close()

        t2 = Timeline(dbp)
        det = ct.get_contact_detail(t2.db, pid)
        assert det['remark_name'] == '周总-重点客户'
        assert det['organization'] == '甲集团（手动修正）' and det['organization_source'] == 'manual'
        assert det['department'] == '战略采购中心' and det['job_title'] == '总监'
        assert det['relation_type'] == '客户' and det['relation_source'] == 'manual'
        assert det['tags'] == ['VIP', '核心报价'] and det['notes'] == '优先当天回复报价' and det['is_starred'] is True
        t2.db.close()


def test_14_15_direct_reversal_and_group_self_relations():
    t = Timeline(':memory:')
    db = t.db
    r_prev = [['p-1', 'other', '身份未确认', '消息1', None], ['p-s1', 'self', '', '我的回复', None]]
    e_prev = [
        {'key': 'p-1', 'direction': 'other', 'sender': '身份未确认', 'sender_type': 'unknown', 'sender_source': 'no_header', 'has_avatar': True, 'avatar_hash': 'cccc3333cccc3333', 'path': 'structured'},
        {'key': 'p-s1', 'direction': 'self', 'sender': '', 'sender_type': 'self', 'sender_source': 'self', 'path': 'structured'},
    ]
    t.ingest('测试同事', r_prev, 'history', evidence=e_prev,
             room_meta={'room_kind_hint': 'direct', 'direct_signals': ['header_organization']})
    assert db.execute("select count(*) from message_relations where relation_type='direct_peer_reply'").fetchone()[0] == 1
    t.ingest('测试同事', r_prev + [['p-2', 'other', '林九', '群成员发言', None]], 'history',
             evidence=e_prev + [{'key': 'p-2', 'direction': 'other', 'sender': '林九', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'}],
             room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
    assert db.execute("select kind from conversations where title='测试同事'").fetchone()[0] == 'group'
    assert db.execute("select count(*) from message_relations where room=1 and relation_type='direct_peer_reply'").fetchone()[0] == 0
    assert db.execute("select count(*) from attribution_reversals").fetchone()[0] == 1

    t.ingest('协作群', [
        ['g-1', 'other', '张三', '方案什么时候发？', None],
        ['g-2', 'self', '', '大家下午三点开会', None],
        ['g-3', 'self', '', '@张三 麻烦看下文档', None],
        ['g-4', 'self', '', '「张三：方案什么时候发？」已发邮箱', None],
    ], 'history', evidence=[
        {'key': 'g-1', 'direction': 'other', 'sender': '张三', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'},
        {'key': 'g-2', 'direction': 'self', 'sender': '', 'sender_type': 'self', 'sender_source': 'self', 'path': 'structured'},
        {'key': 'g-3', 'direction': 'self', 'sender': '', 'sender_type': 'self', 'sender_source': 'self', 'path': 'structured'},
        {'key': 'g-4', 'direction': 'self', 'sender': '', 'sender_type': 'self', 'sender_source': 'self', 'path': 'structured'},
    ], room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 5})
    e_ord = db.execute("select id from events where message_key='g-2'").fetchone()[0]
    e_men = db.execute("select id from events where message_key='g-3'").fetchone()[0]
    e_quo = db.execute("select id from events where message_key='g-4'").fetchone()[0]
    assert db.execute("select count(*) from message_relations where event_id=?", (e_ord,)).fetchone()[0] == 0
    assert db.execute("select relation_type, target_name from message_relations where event_id=?", (e_men,)).fetchall() == [('mention', '张三')]
    assert db.execute("select relation_type, target_name from message_relations where event_id=?", (e_quo,)).fetchall() == [('quote', '张三')]


def test_16_cross_account_and_platform_isolation():
    with tempfile.TemporaryDirectory() as td:
        dbp = Path(td) / 'multi_acct.sqlite3'
        t_a = Timeline(dbp, platform='dingtalk', account_id='acct_work')
        t_a.ingest('项目群A', [['k-a1', 'other', '陈明', '账号A消息', None]], 'history',
                   evidence=[{'key': 'k-a1', 'direction': 'other', 'sender': '陈明', 'sender_type': 'human',
                              'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': 'https://cdn.example/chen_same.jpg', 'path': 'structured'}],
                   room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
        t_a.db.close()

        t_b = Timeline(dbp, platform='dingtalk', account_id='acct_personal')
        t_b.ingest('项目群B', [['k-b1', 'other', '陈明', '账号B消息', None]], 'history',
                   evidence=[{'key': 'k-b1', 'direction': 'other', 'sender': '陈明', 'sender_type': 'human',
                              'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': 'https://cdn.example/chen_same.jpg', 'path': 'structured'}],
                   room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
        chens = t_b.db.execute("select id, account_id from people where name='陈明' order by id").fetchall()
        assert len(chens) == 2 and {r[1] for r in chens} == {'acct_work', 'acct_personal'}, chens
        assert ct.list_candidates(t_b.db) == []
        t_b.db.close()


def test_p0_02_move_and_merge_stable_uid_and_org_conflict():
    """GPT P0-02 reproducer: move_to_person & merge_people must BOTH reject conflicting stable_user_id and full org, leaving DB unchanged."""
    t = Timeline(':memory:')
    db = t.db
    t.ingest('群X', [
        ['x-1', 'other', '张一', '消息A', None],
        ['x-2', 'other', '张二', '消息B', None],
    ], 'history', evidence=[
        {'key': 'x-1', 'direction': 'other', 'sender': '张一', 'sender_type': 'human', 'sender_source': 'header_name', 'stable_user_id': 'uid_alpha_001', 'path': 'structured'},
        {'key': 'x-2', 'direction': 'other', 'sender': '张二', 'sender_type': 'human', 'sender_source': 'header_name', 'stable_user_id': 'uid_beta_002', 'path': 'structured'},
    ], room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
    p1 = db.execute("select id from people where stable_user_id='uid_alpha_001'").fetchone()[0]
    p2 = db.execute("select id from people where stable_user_id='uid_beta_002'").fetchone()[0]
    i1 = db.execute("select id from identities where stable_user_id='uid_alpha_001'").fetchone()[0]
    snap_before = db.execute("select id, person, stable_user_id from identities order by id").fetchall()
    hist_before = db.execute("select count(*) from identity_merge_history").fetchone()[0]
    excl_before = db.execute("select count(*) from identity_exclusions").fetchone()[0]

    # 1) merge_people blocked
    try:
        ct.merge_people(db, p1, p2)
        raise AssertionError('merge_people must reject conflicting stable_user_id')
    except ValueError as e:
        assert '稳定用户ID冲突' in str(e), e

    # 2) split_identity(mode='move_to_person') MUST ALSO be blocked!
    try:
        ct.split_identity(db, i1, mode='move_to_person', target_person_id=p2)
        raise AssertionError('move_to_person must reject conflicting stable_user_id')
    except ValueError as e:
        assert '稳定用户ID冲突' in str(e), e

    # 3) DB completely unchanged after rejections
    assert db.execute("select id, person, stable_user_id from identities order by id").fetchall() == snap_before
    assert db.execute("select count(*) from identity_merge_history").fetchone()[0] == hist_before
    assert db.execute("select count(*) from identity_exclusions").fetchone()[0] == excl_before

    # 4) Explicit full-organization conflict also blocked on both merge and move_to_person
    t.ingest('群Y', [
        ['y-1', 'other', '刘甲', '消息1', None],
        ['y-2', 'other', '刘乙', '消息2', None],
    ], 'history', evidence=[
        {'key': 'y-1', 'direction': 'other', 'sender': '刘甲', 'sender_type': 'human', 'sender_source': 'header_name', 'organization': '东升科技有限公司', 'path': 'structured'},
        {'key': 'y-2', 'direction': 'other', 'sender': '刘乙', 'sender_type': 'human', 'sender_source': 'header_name', 'organization': '西海实业有限公司', 'path': 'structured'},
    ], room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
    po1 = db.execute("select id from people where name='刘甲'").fetchone()[0]
    po2 = db.execute("select id from people where name='刘乙'").fetchone()[0]
    io1 = db.execute("select id from identities where label='刘甲'").fetchone()[0]
    for fn in (lambda: ct.merge_people(db, po1, po2), lambda: ct.split_identity(db, io1, mode='move_to_person', target_person_id=po2)):
        try:
            fn()
            raise AssertionError('org conflict must be blocked')
        except ValueError as e:
            assert '组织' in str(e), e

    # 5) Dedicated audited stable_user_id correction flow works cleanly
    fix = ct.correct_identity_stable_uid(db, i1, 'uid_beta_002', reason='verified_capture_typo')
    assert fix['old_stable_user_id'] == 'uid_alpha_001' and fix['new_stable_user_id'] == 'uid_beta_002'
    assert db.execute("select count(*) from identity_change_log where identity_id=? and field='stable_user_id' and status='corrected'", (i1,)).fetchone()[0] == 1


def test_p0_03_unassign_persists_across_ingest_replay_and_restart():
    """GPT P0-03 reproducer: unassign must persist across new messages, replay, and DB restart without creating new people."""
    with tempfile.TemporaryDirectory() as td:
        dbp = Path(td) / 'unassign.sqlite3'
        t = Timeline(dbp)
        db = t.db
        t.ingest('研发群', [['r-1', 'other', '郑十', '第一条', None]], 'history',
                 evidence=[{'key': 'r-1', 'direction': 'other', 'sender': '郑十', 'sender_type': 'human',
                            'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': 'https://cdn.example/zheng10.jpg', 'path': 'structured'}],
                 room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
        iid = db.execute("select id from identities where label='郑十'").fetchone()[0]
        orig_pid = db.execute("select person from identities where id=?", (iid,)).fetchone()[0]
        people_cnt_before = db.execute("select count(*) from people").fetchone()[0]

        ures = ct.split_identity(db, iid, mode='unassign', reason='manual_hold_review')
        assert db.execute("select person, manual_state, auto_link_blocked from identities where id=?", (iid,)).fetchone() == (None, 'manual_unassigned', 1)

        # New message from same source identity arrives -> MUST save event, MUST stay person=NULL, MUST NOT create new person!
        t.ingest('研发群', [
            ['r-1', 'other', '郑十', '第一条', None],
            ['r-2', 'other', '郑十', '退回待确认后的新消息', None],
        ], 'history', evidence=[
            {'key': 'r-1', 'direction': 'other', 'sender': '郑十', 'sender_type': 'human', 'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': 'https://cdn.example/zheng10.jpg', 'path': 'structured'},
            {'key': 'r-2', 'direction': 'other', 'sender': '郑十', 'sender_type': 'human', 'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': 'https://cdn.example/zheng10.jpg', 'path': 'structured'},
        ])
        assert db.execute("select count(*) from events where author=?", (iid,)).fetchone()[0] == 2
        assert db.execute("select person, manual_state, auto_link_blocked from identities where id=?", (iid,)).fetchone() == (None, 'manual_unassigned', 1)
        assert db.execute("select count(*) from people").fetchone()[0] == people_cnt_before
        db.close()

        # Restart (reopen Timeline -> runs _migrate()!) + replay + 3rd new message -> STILL unassigned!
        t2 = Timeline(dbp)
        db2 = t2.db
        assert db2.execute("select person, manual_state, auto_link_blocked from identities where id=?", (iid,)).fetchone() == (None, 'manual_unassigned', 1)
        t2.ingest('研发群', [
            ['r-2', 'other', '郑十', '退回待确认后的新消息', None],
            ['r-3', 'other', '郑十', '重启后的新消息', None],
        ], 'history', evidence=[
            {'key': 'r-2', 'direction': 'other', 'sender': '郑十', 'sender_type': 'human', 'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': 'https://cdn.example/zheng10.jpg', 'path': 'structured'},
            {'key': 'r-3', 'direction': 'other', 'sender': '郑十', 'sender_type': 'human', 'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': 'https://cdn.example/zheng10.jpg', 'path': 'structured'},
        ])
        assert db2.execute("select count(*) from events where author=?", (iid,)).fetchone()[0] == 3
        assert db2.execute("select person from identities where id=?", (iid,)).fetchone()[0] is None
        assert db2.execute("select count(*) from people").fetchone()[0] == people_cnt_before

        # Undo unassign cleanly restores original person and clears manual_unassigned
        ct.undo_operation(db2, ures['op_id'])
        assert db2.execute("select person, manual_state, auto_link_blocked from identities where id=?", (iid,)).fetchone() == (orig_pid, 'normal', 0)

        # Test explicit restore_auto_link recovery path as well
        ct.split_identity(db2, iid, mode='unassign', reason='unassign_again')
        assert db2.execute("select person from identities where id=?", (iid,)).fetchone()[0] is None
        rres = ct.restore_auto_link(db2, iid, reason='user_reenabled_auto')
        assert rres['person_id'] is not None
        assert db2.execute("select manual_state, auto_link_blocked from identities where id=?", (iid,)).fetchone() == ('normal', 0)
        db2.close()


def test_p1_01_undo_leaves_zero_extra_exclusions_and_preserves_prior():
    """GPT P1-01 reproducer: move_to_person + undo & unassign + undo must leave 0 extra exclusions while preserving pre-existing ones."""
    t = Timeline(':memory:')
    db = t.db
    t.ingest('群1', [['a-1', 'other', '甲', 'A', None]], 'history',
             evidence=[{'key': 'a-1', 'direction': 'other', 'sender': '甲', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'}],
             room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
    t.ingest('群2', [['b-1', 'other', '乙', 'B', None]], 'history',
             evidence=[{'key': 'b-1', 'direction': 'other', 'sender': '乙', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'}],
             room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
    t.ingest('群3', [['c-1', 'other', '丙', 'C', None]], 'history',
             evidence=[{'key': 'c-1', 'direction': 'other', 'sender': '丙', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'}],
             room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
    p_a = db.execute("select id from people where name='甲'").fetchone()[0]
    p_b = db.execute("select id from people where name='乙'").fetchone()[0]
    p_c = db.execute("select id from people where name='丙'").fetchone()[0]
    i_a = db.execute("select id from identities where label='甲'").fetchone()[0]

    # Pre-existing user exclusion between p_a and p_b (MUST survive undo of later move_to_person!)
    with db:
        ct.add_exclusion(db, 'person', p_a, 'person', p_b, 'preexisting_user_rule')
    excl_baseline = db.execute("select entity_a_type,entity_a_id,entity_b_type,entity_b_id from identity_exclusions order by id").fetchall()
    assert len(excl_baseline) == 1

    # 1) move_to_person (i_a: p_a -> p_b) then undo -> exact baseline (0 extra, pre-existing preserved!)
    op_move = ct.split_identity(db, i_a, mode='move_to_person', target_person_id=p_b)
    assert db.execute("select count(*) from identity_exclusions").fetchone()[0] == 2  # only identity-person added; person-person already existed
    ct.undo_operation(db, op_move['op_id'])
    assert db.execute("select entity_a_type,entity_a_id,entity_b_type,entity_b_id from identity_exclusions order by id").fetchall() == excl_baseline

    # 2) move_to_person (i_a: p_a -> p_c, NO prior exclusion) then undo -> exact baseline (0 extra!)
    op_move2 = ct.split_identity(db, i_a, mode='move_to_person', target_person_id=p_c)
    assert db.execute("select count(*) from identity_exclusions").fetchone()[0] == 3
    ct.undo_operation(db, op_move2['op_id'])
    assert db.execute("select entity_a_type,entity_a_id,entity_b_type,entity_b_id from identity_exclusions order by id").fetchall() == excl_baseline

    # 3) unassign (i_a) then undo -> exact baseline (0 extra!)
    op_un = ct.split_identity(db, i_a, mode='unassign')
    assert db.execute("select count(*) from identity_exclusions").fetchone()[0] == 2
    ct.undo_operation(db, op_un['op_id'])
    assert db.execute("select entity_a_type,entity_a_id,entity_b_type,entity_b_id from identity_exclusions order by id").fetchall() == excl_baseline

    # 4) reject_candidate (p_a, p_c) then undo -> exact baseline (0 extra!)
    op_rej = ct.reject_candidate(db, p_a, p_c)
    assert db.execute("select count(*) from identity_exclusions").fetchone()[0] > 1
    ct.undo_operation(db, op_rej['op_id'])
    assert db.execute("select entity_a_type,entity_a_id,entity_b_type,entity_b_id from identity_exclusions order by id").fetchall() == excl_baseline


def test_p1_02_suspected_direct_consistency_and_review_label():
    """P1-02: suspected_direct blocks further bulk backfill while preserving historical links and marking them for review in contact detail."""
    t = Timeline(':memory:')
    db = t.db
    t.ingest('待核实私聊', [['d1', 'other', '身份未确认', '早期消息1', None]], 'history',
             evidence=[{'key': 'd1', 'direction': 'other', 'sender': '身份未确认', 'sender_type': 'unknown',
                        'sender_source': 'no_header', 'has_avatar': True, 'avatar_hash': '1111222233334444', 'path': 'structured'}],
             room_meta={'room_kind_hint': 'direct', 'direct_signals': ['header_organization']})
    pid = db.execute("select id from people where kind='human'").fetchone()[0]
    # Downgrade room to suspected_direct (matching Room 4 / Room 7 audit state)
    with db:
        db.execute("update conversations set kind='suspected_direct', kind_confidence='suspected', kind_evidence='single_avatar_no_header:await_header_direct_signal' where id=1")
        ct.refresh_contact_aggregates(db)
    # New unknown message in suspected_direct room MUST NOT be bulk-backfilled!
    t.ingest('待核实私聊', [
        ['d1', 'other', '身份未确认', '早期消息1', None],
        ['d2', 'other', '身份未确认', '后续无证据消息', None],
    ], 'history')
    assert db.execute("select count(*) from events where room=1").fetchone()[0] == 2
    d2_person = db.execute("select i.person from events e left join identities i on i.id=e.author where e.message_key='d2'").fetchone()[0]
    assert d2_person is None, f'suspected_direct must not backfill new unknown message: {d2_person}'
    # Contact detail preserves historical link AND explicitly marks it as historical_inferred_review / suspected
    det = ct.get_contact_detail(db, pid)
    assert det['identity_status'] == 'suspected', det['identity_status']
    assert det['identities'][0]['review_status'] == 'historical_inferred_review'
    assert '待复核' in det['identities'][0]['review_note']


def test_fix01_merge_undo_target_metadata_rollback():
    """GPT Fix 01 reproducer: undo of merge MUST roll back target person's stable_user_id/status/confidence/avatar/org/former_names without overwriting post-merge manual edits or losing new messages."""
    t = Timeline(':memory:')
    db = t.db
    # 1) Person A (with stable_user_id + avatar + org, confirmed) merged into Person B (no UID, no avatar, no org, unverified) -> undo
    t.ingest('群A', [['a1', 'other', '甲原名', '甲消息1', None]], 'history',
             evidence=[{'key': 'a1', 'direction': 'other', 'sender': '甲原名', 'sender_type': 'human',
                        'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': 'https://cdn.example/jia_av.jpg',
                        'stable_user_id': 'uid_A_001', 'organization': '星辰科技有限公司', 'path': 'structured'}],
             room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
    t.ingest('群B', [['b1', 'other', '乙原名', '乙消息1', None]], 'history',
             evidence=[{'key': 'b1', 'direction': 'other', 'sender': '乙原名', 'sender_type': 'human',
                        'sender_source': 'header_name', 'path': 'structured'}],
             room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
    p_a = db.execute("select id from people where stable_user_id='uid_A_001'").fetchone()[0]
    p_b = db.execute("select id from people where name='乙原名'").fetchone()[0]
    b_before = db.execute("select stable_user_id, identity_status, confidence, avatar_hash, organization from people where id=?", (p_b,)).fetchone()
    assert b_before[0] is None and b_before[1] == 'unverified' and b_before[3] is None and b_before[4] is None, b_before

    mres = ct.merge_people(db, p_a, p_b, evidence='test_merge_a_into_b')
    # During merge, B inherited A's stable_user_id, avatar_hash, organization, status=confirmed, former_names=['甲原名']
    b_during = db.execute("select stable_user_id, identity_status, avatar_hash, organization from people where id=?", (p_b,)).fetchone()
    assert b_during[0] == 'uid_A_001' and b_during[1] == 'confirmed' and b_during[2] is not None and b_during[3] == '星辰科技有限公司', b_during

    # New message arrives on A's identity during merge!
    t.ingest('群A', [
        ['a1', 'other', '甲原名', '甲消息1', None],
        ['a2', 'other', '甲原名', '合并期间甲新增消息', None],
    ], 'history', evidence=[
        {'key': 'a1', 'direction': 'other', 'sender': '甲原名', 'sender_type': 'human', 'sender_source': 'header_name', 'avatar_url': 'https://cdn.example/jia_av.jpg', 'stable_user_id': 'uid_A_001', 'path': 'structured'},
        {'key': 'a2', 'direction': 'other', 'sender': '甲原名', 'sender_type': 'human', 'sender_source': 'header_name', 'avatar_url': 'https://cdn.example/jia_av.jpg', 'stable_user_id': 'uid_A_001', 'path': 'structured'},
    ])

    # Undo merge -> B's metadata cleanly rolled back; NO duplicate stable_user_id; new message preserved on A!
    ct.undo_operation(db, mres['op_id'])
    a_after = db.execute("select stable_user_id, identity_status, avatar_hash, organization from people where id=?", (p_a,)).fetchone()
    b_after = db.execute("select stable_user_id, identity_status, confidence, avatar_hash, organization from people where id=?", (p_b,)).fetchone()
    assert a_after[0] == 'uid_A_001' and a_after[1] == 'confirmed', a_after
    assert b_after[0] is None and b_after[1] == 'unverified' and abs(b_after[2] - b_before[2]) < 1e-6 and b_after[3] is None and b_after[4] is None, (b_before, b_after)
    assert db.execute("select avatar_hash from contact_profiles where person_id=?", (p_b,)).fetchone()[0] is None
    assert ct.get_contact_detail(db, p_b)['former_names'] == []
    # Invariant: no two active people share the same stable_user_id
    dup_uids = db.execute("select stable_user_id, count(*) from people where identity_status!='merged' and stable_user_id is not null group by platform, account_id, stable_user_id having count(*)>1").fetchall()
    assert dup_uids == [], dup_uids
    # New message arrived during merge is preserved on A
    assert ct.get_contact_detail(db, p_a)['total_messages'] == 2
    assert ct.get_contact_detail(db, p_b)['total_messages'] == 1
    assert db.execute("select count(*) from identity_exclusions").fetchone()[0] == 0

    # 2) Merge then user manually edits B's remark/org/tags, then undo -> manual edits preserved, copied UID/avatar still reverted!
    mres2 = ct.merge_people(db, p_a, p_b, evidence='test_merge_with_manual_edit')
    ct.update_contact_profile(db, p_b, remark_name='乙手动备注', organization='用户手填公司全称', tags='重点跟进')
    ures2 = ct.undo_operation(db, mres2['op_id'])
    assert 'organization' in ures2['preserved_manual_fields'], ures2
    det_b = ct.get_contact_detail(db, p_b)
    assert det_b['stable_user_id'] == '' and det_b['avatar_hash'] == ''
    assert det_b['remark_name'] == '乙手动备注' and det_b['organization'] == '用户手填公司全称' and det_b['tags'] == ['重点跟进']


def test_fix02_unassigned_identities_query_and_real_ui_recovery(use_dev_binary=False):
    """GPT Fix 02 reproducer: unassigned identity must be queryable separately, respect conflict guards, and be recoverable via real Cocoa UI after restart."""
    wb = DEV_WORKBENCH if use_dev_binary else INSTALLED_WORKBENCH
    if not wb.is_file():
        raise AssertionError(f'必测工作台程序不存在: {wb}')
    with tempfile.TemporaryDirectory() as td:
        dbp = Path(td) / 'unassigned_ui.sqlite3'
        t = Timeline(dbp)
        db = t.db
        t.ingest('核心群', [
            ['u1', 'other', '待恢复成员', '消息1', None],
            ['u2', 'other', '冲突成员', '消息2', None],
        ], 'history', evidence=[
            {'key': 'u1', 'direction': 'other', 'sender': '待恢复成员', 'sender_type': 'human', 'sender_source': 'header_name',
             'has_avatar': True, 'avatar_url': 'https://cdn.example/u1_av.jpg', 'stable_user_id': 'uid_u1', 'path': 'structured'},
            {'key': 'u2', 'direction': 'other', 'sender': '冲突成员', 'sender_type': 'human', 'sender_source': 'header_name',
             'stable_user_id': 'uid_u2', 'path': 'structured'},
        ], room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
        iid1 = db.execute("select id from identities where label='待恢复成员'").fetchone()[0]
        pid1 = db.execute("select person from identities where id=?", (iid1,)).fetchone()[0]
        pid2 = db.execute("select id from people where stable_user_id='uid_u2'").fetchone()[0]

        # 1) Unassign iid1 -> appears in list_unassigned_identities(), NOT in any person's identities, conflict guard still holds
        ct.split_identity(db, iid1, mode='unassign', reason='manual_review_check')
        un = ct.list_unassigned_identities(db)
        assert len(un) == 1 and un[0]['identity_id'] == iid1 and un[0]['is_manual_unassigned'] is True
        assert un[0]['room_title'] == '核心群' and un[0]['message_count'] == 1 and un[0]['unassign_reason'] == 'manual_review_check'
        assert un[0]['last_unassign_op_id'] is not None
        assert ct.get_contact_detail(db, pid1)['identities'] == []
        # Assigning unassigned identity to a conflicting stable_user_id person MUST STILL BE BLOCKED
        try:
            ct.split_identity(db, iid1, mode='move_to_person', target_person_id=pid2)
            raise AssertionError('unassigned -> conflicting UID person must be blocked')
        except ValueError as e:
            assert '稳定用户ID冲突' in str(e), e
        db.close()

        # 2) REAL Cocoa workbench UI recovery after restart: Action = restore-auto via 「待确认身份」 tab!
        env = dict(os.environ)
        env['XINJIAN_CONTACTS_DB'] = str(dbp)
        env['XINJIAN_V4_DIR'] = str(HERE)
        env['XINJIAN_UNASSIGNED_TEST_ACTION'] = 'restore'
        p = subprocess.run([str(wb), '--contacts-unassigned-ui-test'], env=env, capture_output=True, text=True, timeout=15)
        assert p.returncode == 0 and 'before=1 after=0' in p.stdout and 'ok=1' in p.stdout, f'UI restore failed: rc={p.returncode} out={p.stdout} err={p.stderr}'

        # Verify in reopened DB that iid1 is recovered to pid1 cleanly
        t2 = Timeline(dbp)
        assert t2.db.execute("select person, manual_state, auto_link_blocked from identities where id=?", (iid1,)).fetchone() == (pid1, 'normal', 0)
        assert ct.list_unassigned_identities(t2.db) == []

        # 3) Unassign again, restart workbench, and recover via REAL UI 「撤销上次解除」 button!
        ct.split_identity(t2.db, iid1, mode='unassign', reason='second_unassign')
        t2.db.close()
        env['XINJIAN_UNASSIGNED_TEST_ACTION'] = 'undo'
        p2 = subprocess.run([str(wb), '--contacts-unassigned-ui-test'], env=env, capture_output=True, text=True, timeout=15)
        assert p2.returncode == 0 and 'before=1 after=0' in p2.stdout and 'ok=1' in p2.stdout, f'UI undo failed: rc={p2.returncode} out={p2.stdout} err={p2.stderr}'

        t3 = Timeline(dbp)
        assert t3.db.execute("select person, manual_state, auto_link_blocked from identities where id=?", (iid1,)).fetchone() == (pid1, 'normal', 0)
        assert ct.list_unassigned_identities(t3.db) == []
        t3.db.close()


def test_18_installed_workbench_contacts_ui_and_restart(use_dev_binary=False):
    wb = DEV_WORKBENCH if use_dev_binary else INSTALLED_WORKBENCH
    if not wb.is_file():
        raise AssertionError(f'必测工作台程序不存在: {wb}')
    with tempfile.TemporaryDirectory() as td:
        dbp = Path(td) / 'ui_test.sqlite3'
        t = Timeline(dbp)
        t.ingest('验收群', [
            ['ui-1', 'other', '测试联系人', '来自工作台验收的消息', None],
            ['ui-2', 'self', '', '收到', None],
        ], 'history', evidence=[
            {'key': 'ui-1', 'direction': 'other', 'sender': '测试联系人', 'sender_type': 'human',
             'sender_source': 'header_name', 'has_avatar': True, 'avatar_url': 'https://cdn.example/ui_test.jpg', 'path': 'structured'},
            {'key': 'ui-2', 'direction': 'self', 'sender': '', 'sender_type': 'self', 'sender_source': 'self', 'path': 'structured'},
        ], room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 3})
        pid = t.db.execute("select id from people where name='测试联系人'").fetchone()[0]
        ct.update_contact_profile(t.db, pid, remark_name='UI验收备注', relation_type='合作伙伴', tags='验收')
        t.db.close()

        env = dict(os.environ)
        env['XINJIAN_CONTACTS_DB'] = str(dbp)
        env['XINJIAN_V4_DIR'] = str(HERE)
        for run_no in (1, 2):
            p = subprocess.run([str(wb), '--contacts-ui-test'], env=env, capture_output=True, text=True, timeout=15)
            assert p.returncode == 0 and 'ok=1' in p.stdout, f'run {run_no} failed ({wb}): rc={p.returncode} out={p.stdout} err={p.stderr}'
        out = subprocess.check_output([sys.executable, '-B', str(HERE / 'contacts.py'), '--db', str(dbp), 'detail', '--person', str(pid)], text=True)
        parsed = json.loads(out)
        assert parsed['ok'] and parsed['detail']['remark_name'] == 'UI验收备注' and parsed['detail']['relation_type'] == '合作伙伴'


def check_live_listener_status():
    """Report official LaunchAgent listener status cleanly (registered / lock / independent_read)."""
    p = subprocess.run([sys.executable, '-B', str(HERE / 'listener_service.py'), 'check'], capture_output=True, text=True, timeout=15)
    txt = (p.stdout or '') + (p.stderr or '')
    reg = '注册 True' in txt
    lock = '独立服务持锁 True' in txt
    ind_read = '独立读取 True' in txt
    print(f'LISTENER_STATUS: registered={reg} lock_held={lock} independent_read={ind_read}')
    for line in txt.strip().splitlines()[:5]:
        print('  ', line)
    return reg, lock, ind_read


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dev-binary', action='store_true', help='Use v4/workbench4.new instead of installed 信笺助手.app')
    ap.add_argument('--check-listener', action='store_true', help='Also require official LaunchAgent independent_read=True')
    args = ap.parse_args()

    cases = [
        ('[01] 100 consecutive messages -> 1 contact', test_01_100_consecutive_messages),
        ('[02 & 17] DM + 2 groups unified & room boundaries', test_02_17_cross_room_dm_and_two_groups),
        ('[03 & 04] same name + diff/default avatar never merged', test_03_04_same_name_diff_or_default_avatar),
        ('[05 & 06] nickname & avatar change with stable_user_id', test_05_06_nickname_and_avatar_change_with_stable_uid),
        ('[07 & 08] same-body kept separate; human vs bot isolated', test_07_08_same_body_and_human_vs_bot),
        ('[09-12] merge, split, post-merge-msg undo, persistent reject', test_09_10_11_12_merge_split_undo_reject),
        ('[13] manual profile never overwritten & persists', test_13_manual_profile_never_overwritten_and_persists),
        ('[14 & 15] direct->group reversal & group self relations', test_14_15_direct_reversal_and_group_self_relations),
        ('[16] cross-account & cross-platform strict isolation', test_16_cross_account_and_platform_isolation),
        ('[P0-02] move_to_person & merge stable_uid/org conflict guard', test_p0_02_move_and_merge_stable_uid_and_org_conflict),
        ('[P0-03] manual unassign persists across ingest/replay/restart', test_p0_03_unassign_persists_across_ingest_replay_and_restart),
        ('[P1-01] undo removes ONLY op exclusions (0 extra, prior kept)', test_p1_01_undo_leaves_zero_extra_exclusions_and_preserves_prior),
        ('[P1-02] suspected_direct consistency & review annotations', test_p1_02_suspected_direct_consistency_and_review_label),
        ('[Fix01] merge undo rolls back target metadata without clobbering manual edits', test_fix01_merge_undo_target_metadata_rollback),
        ('[Fix02] unassigned identities query + real installed workbench UI recovery after restart', lambda: test_fix02_unassigned_identities_query_and_real_ui_recovery(args.dev_binary)),
        ('[18] installed official workbench Contacts UI + restart', lambda: test_18_installed_workbench_contacts_ui_and_restart(args.dev_binary)),
    ]

    counts = {'PASS': 0, 'FAIL': 0, 'SKIP': 0}
    for name, fn in cases:
        try:
            fn()
            counts['PASS'] += 1
            print(f'PASS {name}')
        except SkipTest as sk:
            counts['SKIP'] += 1
            print(f'SKIP {name}: {sk}')
        except Exception as exc:
            counts['FAIL'] += 1
            print(f'FAIL {name}: {type(exc).__name__}: {exc}')

    if args.check_listener:
        reg, lock, ind_read = check_live_listener_status()
        if reg and lock and ind_read:
            counts['PASS'] += 1
            print('PASS [19] official LaunchAgent independent background reading')
        else:
            counts['FAIL'] += 1
            print(f'FAIL [19] official LaunchAgent independent background reading (registered={reg}, lock_held={lock}, independent_read={ind_read})')

    print(f"SUMMARY: PASS={counts['PASS']} FAIL={counts['FAIL']} SKIP={counts['SKIP']}")
    if counts['FAIL'] > 0 or counts['SKIP'] > 0:
        print('ACCEPTANCE NOT COMPLETE: failures or skipped mandatory checks exist.')
        sys.exit(1)
    print('ALL MANDATORY PHASE 3 ROUND 1 CHECKS PASS')


if __name__ == '__main__':
    main()

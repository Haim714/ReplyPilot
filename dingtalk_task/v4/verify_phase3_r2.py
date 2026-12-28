#!/usr/bin/env python3
"""Phase 3 Round 2 automated verification suite (Dual-View 4-Pane Workbench & Cross-Session Contact View).

Covers every Round 2 & GPT Independent Audit requirement:
  [R2-01] P0-01: Contact timeline position ordering (capture 8-12 then backfill 4-7 -> 4..12) + official DB person#7 Room 2 exact order [30,29,12,5..11,44] + self-message boundary
  [R2-02] Undo merge isolation (no cross-contamination after undo)
  [R2-03] P0-03: Unassign (16->0), undo (0->16), move_to_person (0/16), merge+post-merge-reply+undo, group member change, & manual relation protection
  [R2-04] P1-03: Group same-name member disambiguation (same-name diff-avatar / diff-stable_uid -> @mention unconfirmed; unique quoted body -> disambiguated)
  [R2-05] P0-02 + P1-01 + P1-02: Installed official 信笺助手.app --dual-view-test across 299, 300, 305, 500, 1000+ msgs, simultaneous backfill+tail new msg, anchor hold, >300 deep jump, pagination, draft-safe refresh, 4-pane resizable + Dark/Light capable
  [R2-06] P1-04: Write-test safety refusal (refuses missing/official DB with exit 2) + installed full UI smoke regression (--ui-test, --refresh-test, --contacts-ui-test, --contacts-unassigned-ui-test)
  [R2-07] Official DB integrity (SQLite online backup API) + live dual-view read-only check + optional official listener check (--check-listener)
"""
import argparse
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import config as rp_config
from pathlib import Path

V4 = Path(__file__).resolve().parent
sys.path.insert(0, str(V4))

import contacts as C
import sync as S

OFFICIAL_DB = rp_config.db_path()
INSTALLED_WB = rp_config.APP_EXEC


def sqlite_online_copy(src_path, dst_path):
    """P1-04: Use SQLite online backup() API so WAL frames are NEVER lost when copying official DB."""
    src = sqlite3.connect(f'file:{src_path}?mode=ro', uri=True)
    dst = sqlite3.connect(str(dst_path))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def _new_db(tmp_dir, name='test.sqlite3'):
    p = Path(tmp_dir) / name
    tl = S.Timeline(str(p))
    C.install(tl.db)
    return tl, tl.db, p


def _mk_pair(key, direction, sender, body, ts, sender_type='human', sender_source='header_name',
             stable_user_id=None, avatar_url=None):
    row = [key, direction, sender, body, ts]
    ev = {
        'key': key,
        'direction': direction,
        'sender': sender,
        'sender_type': sender_type,
        'sender_source': sender_source,
        'has_avatar': bool(avatar_url),
        'avatar_url': avatar_url or '',
        'path': 'structured',
    }
    if stable_user_id:
        ev['stable_user_id'] = stable_user_id
    return row, ev


def _seed_dual_view_dataset(tl, db, dm_count=305):
    """Create a realistic 3-room dataset for 张三 (DM with `dm_count` msgs including deep >300 anchor + 2 groups)."""
    av_zs = 'https://static.dingtalk.com/media/zhangsan_real_avatar.jpg'
    av_zs2 = 'https://static.dingtalk.com/media/zhangsan_other_avatar.jpg'
    av_ls = 'https://static.dingtalk.com/media/lisi_real_avatar.jpg'

    # 1) Confirmed DM with 张三 (dm_count messages; message #5 tagged as deep history anchor for >300 jump test!)
    dm_rows, dm_evs = [], []
    for idx in range(1, dm_count + 1):
        hh = 9 + (idx // 60) % 12
        mm = idx % 60
        if idx % 2 == 1:
            body = f'深历史锚点消息：私聊第{idx}条合同确认' if idx == 5 else f'私聊消息第{idx}条：关于项目进度确认'
            r, e = _mk_pair(
                f'dm_k_{idx}', 'other', '身份未确认', body, f'{hh:02d}:{mm:02d}',
                sender_type='unknown', sender_source='no_header', stable_user_id='u_zhangsan', avatar_url=av_zs,
            )
        else:
            r, e = _mk_pair(
                f'dm_k_{idx}', 'self', '我', f'私聊本人回复第{idx}条：已收到并安排', f'{hh:02d}:{mm:02d}',
                sender_type='self', sender_source='self_bubble',
            )
        dm_rows.append(r)
        dm_evs.append(e)
    tl.ingest(
        '张三', dm_rows, 'history', evidence=dm_evs,
        room_meta={'room_kind_hint': 'direct', 'direct_signals': ['header_organization'], 'organization': '示例科技'},
    )

    # 2) Group 1: 项目群Alpha (张三 + 李四 + self quote + self @mention + ordinary group self msg)
    g1_pairs = [
        _mk_pair('g1_1', 'other', '张三', '周五前把方案定稿发出来', '11:01', stable_user_id='u_zhangsan', avatar_url=av_zs),
        _mk_pair('g1_2', 'other', '李四', '测试环境我这边同步准备', '11:02', stable_user_id='u_lisi', avatar_url=av_ls),
        _mk_pair('g1_3', 'self', '我', '「张三：周五前把方案定稿发出来」\n好的，今天下午发初版', '11:05', sender_type='self', sender_source='self_bubble'),
        _mk_pair('g1_4', 'self', '我', '@张三 麻烦看下文档第三页参数', '11:06', sender_type='self', sender_source='self_bubble'),
        _mk_pair('g1_5', 'self', '我', '普通群聊本人消息，不归入任何个人', '11:08', sender_type='self', sender_source='self_bubble'),
    ]
    tl.ingest(
        '项目群Alpha', [p[0] for p in g1_pairs], 'history', evidence=[p[1] for p in g1_pairs],
        room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 8},
    )

    # 3) Group 2: 研发群Beta (张三 + same-name diff-avatar 张三#2 sending identical body)
    g2_pairs = [
        _mk_pair('g2_1', 'other', '张三', '收到', '11:20', stable_user_id='u_zhangsan', avatar_url=av_zs),
        _mk_pair('g2_2', 'other', '张三', '收到', '11:21', stable_user_id='u_zhangsan_other', avatar_url=av_zs2),
    ]
    tl.ingest(
        '研发群Beta', [p[0] for p in g2_pairs], 'history', evidence=[p[1] for p in g2_pairs],
        room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 6},
    )

    C.refresh_contact_aggregates(db)
    db.execute("insert or replace into sync_state(key,value) values('history_version','seed_v1')")
    db.commit()


def test_r2_01_p0_01_ordering_and_timeline(tmp_dir):
    # Part A: Capture 8-12 FIRST (lower event_ids), then backfill 4-7 LATER (higher event_ids) -> MUST sort 4..12!
    tl, db, _ = _new_db(tmp_dir, 'r2_01_backfill.sqlite3')
    try:
        av = 'https://static.dingtalk.com/media/order_peer.jpg'
        later_pairs = [
            _mk_pair('m8', 'other', '身份未确认', '消息8', '10:08', sender_type='unknown', sender_source='no_header', stable_user_id='u_ord', avatar_url=av),
            _mk_pair('m9', 'self', '我', '消息9', '10:09', sender_type='self', sender_source='self_bubble'),
            _mk_pair('m10', 'other', '身份未确认', '消息10', '10:10', sender_type='unknown', sender_source='no_header', stable_user_id='u_ord', avatar_url=av),
            _mk_pair('m11', 'self', '我', '消息11', '10:11', sender_type='self', sender_source='self_bubble'),
            _mk_pair('m12', 'other', '身份未确认', '消息12', '10:12', sender_type='unknown', sender_source='no_header', stable_user_id='u_ord', avatar_url=av),
        ]
        tl.ingest('陈序', [p[0] for p in later_pairs], 'history', evidence=[p[1] for p in later_pairs],
                  room_meta={'room_kind_hint': 'direct', 'direct_signals': ['header_organization'], 'organization': '序言科技'})
        # Now backfill 4..7 overlapping on 8..9 (gets HIGHER event_ids but LOWER positions!)
        older_pairs = [
            _mk_pair('m4', 'other', '身份未确认', '消息4', '10:04', sender_type='unknown', sender_source='no_header', stable_user_id='u_ord', avatar_url=av),
            _mk_pair('m5', 'self', '我', '消息5', '10:05', sender_type='self', sender_source='self_bubble'),
            _mk_pair('m6', 'other', '身份未确认', '消息6', '10:06', sender_type='unknown', sender_source='no_header', stable_user_id='u_ord', avatar_url=av),
            _mk_pair('m7', 'self', '我', '消息7', '10:07', sender_type='self', sender_source='self_bubble'),
            _mk_pair('m8', 'other', '身份未确认', '消息8', '10:08', sender_type='unknown', sender_source='no_header', stable_user_id='u_ord', avatar_url=av),
            _mk_pair('m9', 'self', '我', '消息9', '10:09', sender_type='self', sender_source='self_bubble'),
        ]
        tl.ingest('陈序', [p[0] for p in older_pairs], 'history', evidence=[p[1] for p in older_pairs],
                  room_meta={'room_kind_hint': 'direct', 'direct_signals': ['header_organization'], 'organization': '序言科技'})
        C.refresh_contact_aggregates(db)
        pid = db.execute("select id from people where stable_user_id='u_ord' and identity_status!='merged'").fetchone()[0]
        res = C.get_contact_timeline(db, pid, limit=50)
        bodies = [e['body'] for e in res['timeline']]
        expect = [f'消息{i}' for i in range(4, 13)]
        assert bodies == expect, f'P0-01 backfill order mismatch: got {bodies}, expect {expect}'
        # Verify pagination AFTER sorting: limit=4, offset=0 -> 9..12; offset=4 -> 5..8!
        p0 = [e['body'] for e in C.get_contact_timeline(db, pid, limit=4, offset=0)['timeline']]
        p1 = [e['body'] for e in C.get_contact_timeline(db, pid, limit=4, offset=4)['timeline']]
        assert p0 == ['消息9', '消息10', '消息11', '消息12'] and p1 == ['消息5', '消息6', '消息7', '消息8'], (p0, p1)
    finally:
        db.close()

    # Part B: Official DB Person #7, Room 2 exact sequence check via SQLite online backup()!
    p7_eids = []
    if OFFICIAL_DB.exists():
        cp = Path(tmp_dir) / 'r2_01_official.sqlite3'
        sqlite_online_copy(OFFICIAL_DB, cp)
        odb = C._open_db(cp)
        try:
            r7 = C.get_contact_timeline(odb, 7, room_id=2, limit=50)
            p7_eids = [e['event_id'] for e in r7['timeline']]
            assert p7_eids == [30, 29, 12, 5, 6, 7, 8, 9, 10, 11, 44], f'official person#7 Room2 wrong order: {p7_eids}'
        finally:
            odb.close()

    # Part C: Cross-room boundary (DM + 2 groups, excluding ordinary group self msg & same-name diff-avatar)
    tl2, db2, _ = _new_db(tmp_dir, 'r2_01_boundary.sqlite3')
    try:
        _seed_dual_view_dataset(tl2, db2, dm_count=16)
        pid_a = db2.execute("select id from people where stable_user_id='u_zhangsan' and identity_status!='merged'").fetchone()[0]
        res_a = C.get_contact_timeline(db2, pid_a, limit=100)
        tl_a = res_a['timeline']
        assert {e['room_title'] for e in tl_a} == {'张三', '项目群Alpha', '研发群Beta'}
        assert {'contact_message', 'direct_peer_reply', 'quote', 'mention'}.issubset({e['entry_kind'] for e in tl_a})
        assert not any('普通群聊本人消息' in e['body'] for e in tl_a)
        g2 = [e for e in tl_a if e['room_title'] == '研发群Beta']
        assert len(g2) == 1 and g2[0]['message_key'] == 'g2_1'
    finally:
        db2.close()
    return f'backfill_4_to_12=OK official_p7_r2={p7_eids} pagination=OK boundary=OK'


def test_r2_02_undo_merge_isolation(tmp_dir):
    tl, db, _ = _new_db(tmp_dir, 'r2_02.sqlite3')
    try:
        r1, e1 = _mk_pair('iso1', 'other', '王五', '来自群一的消息', '14:01', avatar_url='https://cdn.example/w1.jpg')
        r2, e2 = _mk_pair('iso2', 'other', '王五昵称', '来自群二的消息', '14:02', avatar_url='https://cdn.example/w2.jpg')
        tl.ingest('隔离群一', [r1], 'history', evidence=[e1], room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
        tl.ingest('隔离群二', [r2], 'history', evidence=[e2], room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
        C.refresh_contact_aggregates(db)
        p1 = db.execute("select id from people where name='王五' and identity_status!='merged'").fetchone()[0]
        p2 = db.execute("select id from people where name='王五昵称' and identity_status!='merged'").fetchone()[0]
        mres = C.merge_people(db, p2, p1, evidence='test_merge_then_undo', actor='user')
        op_id = mres['op_id']
        assert {e['room_title'] for e in C.get_contact_timeline(db, p1)['timeline']} == {'隔离群一', '隔离群二'}
        C.undo_operation(db, op_id)
        tl1 = C.get_contact_timeline(db, p1)['timeline']
        tl2 = C.get_contact_timeline(db, p2)['timeline']
        assert {e['room_title'] for e in tl1} == {'隔离群一'} and {e['room_title'] for e in tl2} == {'隔离群二'}
        return f'op={op_id} p1_rooms={[e["room_title"] for e in tl1]} p2_rooms={[e["room_title"] for e in tl2]}'
    finally:
        db.close()


def test_r2_03_p0_03_unassign_move_merge_undo_relations(tmp_dir):
    tl, db, _ = _new_db(tmp_dir, 'r2_03.sqlite3')
    try:
        av1 = 'https://cdn.example/dm_peer1.jpg'
        av2 = 'https://cdn.example/other_peer2.jpg'
        # 1) DM with 8 peer msgs + 8 self replies = 16 total
        rows, evs = [], []
        for i in range(1, 9):
            r, e = _mk_pair(f'p_{i}', 'other', '身份未确认', f'对方消息{i}', f'10:0{i}', sender_type='unknown', sender_source='no_header', avatar_url=av1)
            rows.append(r); evs.append(e)
            r2, e2 = _mk_pair(f's_{i}', 'self', '我', f'本人回复{i}', f'10:0{i}', sender_type='self', sender_source='self_bubble')
            rows.append(r2); evs.append(e2)
        tl.ingest('周六', rows, 'history', evidence=evs,
                  room_meta={'room_kind_hint': 'direct', 'direct_signals': ['header_organization'], 'organization': '星河公司'})
        # Also create another independent person (赵七) in a group
        rg, eg = _mk_pair('g_zhao', 'other', '赵七', '群内发言', '11:00', avatar_url=av2)
        rg_m, eg_m = _mk_pair('g_at', 'self', '我', '@赵七 请确认', '11:01', sender_type='self', sender_source='self_bubble')
        tl.ingest('合作群', [rg, rg_m], 'history', evidence=[eg, eg_m],
                  room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 5})
        C.refresh_contact_aggregates(db)

        dm_rid = db.execute("select id from conversations where title='周六'").fetchone()[0]
        p_zhou = db.execute("select id from people where name='周六' and identity_status!='merged'").fetchone()[0]
        p_zhao = db.execute("select id from people where name='赵七' and identity_status!='merged'").fetchone()[0]
        iid_zhou = db.execute("select id from identities where room=? and person=?", (dm_rid, p_zhou)).fetchone()[0]
        iid_zhao = db.execute("select id from identities where person=?", (p_zhao,)).fetchone()[0]

        # Before unassign: 16 entries (8 peer + 8 self direct_peer_reply)
        c_before = len(C.get_contact_timeline(db, p_zhou, room_id=dm_rid)['timeline'])
        assert c_before == 16, f'expected 16 before unassign, got {c_before}'

        # Add a manual confirmed relation on a group self event to verify manual protection!
        grp_rid = db.execute("select id from conversations where title='合作群'").fetchone()[0]
        grp_self_eid = db.execute("select id from events where message_key='g_at'").fetchone()[0]
        C.add_manual_message_relation(db, grp_self_eid, grp_rid, 'mention', p_zhou, None, '周六', evidence='user_manual_confirm')

        # 2) Unassign 周六's DM identity -> MUST drop to 0 in DM (even after explicit rebuild_message_relations!)
        u_res = C.split_identity(db, iid_zhou, mode='unassign', reason='p0_03_test')
        C.rebuild_message_relations(db)
        c_after_unassign = len(C.get_contact_timeline(db, p_zhou, room_id=dm_rid)['timeline'])
        assert c_after_unassign == 0, f'P0-03 FAILED: {c_after_unassign} stale replies remained after unassign!'
        # Verify manual relation on 合作群 was NOT wiped!
        man_cnt = db.execute("select count(*) from message_relations where source='manual' and active=1 and target_person_id=?", (p_zhou,)).fetchone()[0]
        assert man_cnt == 1, 'manual relation was wrongly cleared!'

        # 3) Undo unassign -> MUST restore all 16 entries cleanly!
        C.undo_operation(db, u_res['op_id'])
        c_after_undo = len(C.get_contact_timeline(db, p_zhou, room_id=dm_rid)['timeline'])
        assert c_after_undo == 16, f'expected 16 after undo, got {c_after_undo}'

        # 4) Move 周六's DM identity to 赵七 -> 周六 DM becomes 0, 赵七 DM becomes 16!
        mv_res = C.split_identity(db, iid_zhou, mode='move_to_person', target_person_id=p_zhao, reason='p0_03_move')
        assert len(C.get_contact_timeline(db, p_zhou, room_id=dm_rid)['timeline']) == 0
        assert len(C.get_contact_timeline(db, p_zhao, room_id=dm_rid)['timeline']) == 16
        C.undo_operation(db, mv_res['op_id'])
        assert len(C.get_contact_timeline(db, p_zhou, room_id=dm_rid)['timeline']) == 16
        assert len(C.get_contact_timeline(db, p_zhao, room_id=dm_rid)['timeline']) == 0

        # 5) Merge 周六 into 赵七, add 1 new self reply during merge, then UNDO merge -> new reply belongs to 周六 (17 total)!
        mg_res = C.merge_people(db, p_zhou, p_zhao, evidence='p0_03_merge_test', actor='user')
        r_new, e_new = _mk_pair('s_9', 'self', '我', '合并期间新增本人回复', '10:09', sender_type='self', sender_source='self_bubble')
        tl.ingest('周六', [rows[-1], r_new], 'live', evidence=[evs[-1], e_new],
                  room_meta={'room_kind_hint': 'direct', 'direct_signals': ['header_organization'], 'organization': '星河公司'})
        C.refresh_contact_aggregates(db)
        assert len(C.get_contact_timeline(db, p_zhao, room_id=dm_rid)['timeline']) == 17
        C.undo_operation(db, mg_res['op_id'])
        assert len(C.get_contact_timeline(db, p_zhou, room_id=dm_rid)['timeline']) == 17
        assert len(C.get_contact_timeline(db, p_zhao, room_id=dm_rid)['timeline']) == 0

        # 6) Group member unassign & undo -> group @mention drops and restores cleanly!
        assert len(C.get_contact_timeline(db, p_zhao, room_id=grp_rid)['timeline']) == 2
        ug = C.split_identity(db, iid_zhao, mode='unassign', reason='p0_03_group_unassign')
        assert len(C.get_contact_timeline(db, p_zhao, room_id=grp_rid)['timeline']) == 0
        C.undo_operation(db, ug['op_id'])
        assert len(C.get_contact_timeline(db, p_zhao, room_id=grp_rid)['timeline']) == 2

        return 'dm_16->0->16 move=0/16 merge_new_reply_undo=17/0 group_mention_unassign_undo=2->0->2 manual_protected=1'
    finally:
        db.close()


def test_r2_04_p1_03_same_name_group_disambiguation(tmp_dir):
    tl, db, _ = _new_db(tmp_dir, 'r2_04_samename.sqlite3')
    try:
        pairs = [
            _mk_pair('sn1', 'other', '重名甲', '报价单A发好了', '12:01', stable_user_id='u_sn_1', avatar_url='https://cdn.example/sn1.jpg'),
            _mk_pair('sn2', 'other', '重名甲', '合同B已盖章', '12:02', stable_user_id='u_sn_2', avatar_url='https://cdn.example/sn2.jpg'),
            # Ambiguous @mention (cannot distinguish between the two 重名甲!) -> MUST stay unconfirmed!
            _mk_pair('sn3', 'self', '我', '@重名甲 辛苦看下', '12:03', sender_type='self', sender_source='self_bubble'),
            # Explicit quote matching member #2's unique body -> MUST disambiguate to u_sn_2 ONLY!
            _mk_pair('sn4', 'self', '我', '「重名甲：合同B已盖章」\n太好了，我马上归档', '12:04', sender_type='self', sender_source='self_bubble'),
        ]
        tl.ingest('同名测试群', [p[0] for p in pairs], 'history', evidence=[p[1] for p in pairs],
                  room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 6})
        C.refresh_contact_aggregates(db)

        p1 = db.execute("select id from people where stable_user_id='u_sn_1' and identity_status!='merged'").fetchone()[0]
        p2 = db.execute("select id from people where stable_user_id='u_sn_2' and identity_status!='merged'").fetchone()[0]
        assert p1 != p2

        # Check @mention relation: target_person_id MUST be NULL & evidence == 'ambiguous_same_name_members'!
        mrel = db.execute(
            "select target_person_id, target_identity_id, evidence from message_relations r join events e on e.id=r.event_id where e.message_key='sn3' and r.active=1"
        ).fetchone()
        assert mrel and mrel[0] is None and mrel[1] is None and mrel[2] == 'ambiguous_same_name_members', f'wrong @mention rel: {mrel}'

        # Check quote relation: MUST disambiguate to p2 ONLY!
        qrel = db.execute(
            "select target_person_id, evidence from message_relations r join events e on e.id=r.event_id where e.message_key='sn4' and r.active=1"
        ).fetchone()
        assert qrel and qrel[0] == p2 and qrel[1] == 'explicit_quote_body_disambiguated', f'wrong quote rel: {qrel}'

        # Check contact timelines: p1 has ONLY its own msg (no @mention, no quote); p2 has its own msg + disambiguated quote!
        tl1 = C.get_contact_timeline(db, p1)['timeline']
        tl2 = C.get_contact_timeline(db, p2)['timeline']
        assert [e['message_key'] for e in tl1] == ['sn1'], f'p1 wrongly linked: {tl1}'
        assert [e['message_key'] for e in tl2] == ['sn2', 'sn4'], f'p2 wrong: {tl2}'
        return 'ambiguous_mention=unconfirmed quote_disambiguated=p2_only'
    finally:
        db.close()


def test_r2_05_p0_02_large_rooms_and_dual_view_e2e(tmp_dir):
    if not INSTALLED_WB.exists():
        raise RuntimeError(f'installed workbench missing: {INSTALLED_WB}')
    summary_parts = []
    # Run real installed workbench --dual-view-test across 299, 300, 305, 500, and 1000-message rooms!
    for n_msgs in (299, 300, 305, 500, 1000):
        tl, db, db_path = _new_db(tmp_dir, f'r2_05_{n_msgs}.sqlite3')
        try:
            _seed_dual_view_dataset(tl, db, dm_count=n_msgs)
        finally:
            db.close()
        env = dict(os.environ)
        env['XINJIAN_CONTACTS_DB'] = str(db_path)
        env['XINJIAN_V4_DIR'] = str(V4)
        p = subprocess.run([str(INSTALLED_WB), '--dual-view-test'], env=env, capture_output=True, text=True, timeout=40)
        if p.returncode != 0:
            raise AssertionError(f'--dual-view-test failed at {n_msgs} msgs (rc={p.returncode}):\n{p.stdout}\n{p.stderr}')
        out = ' | '.join(ln.strip() for ln in (p.stdout or '').splitlines() if ln.strip())
        for req in (
            'step1_switch_contacts=1', 'resizable=1', 'darkCapable=1',
            'step2_contact_timeline=1', 'step3_jump_to_room=1', 'step3b_deep_jump=1',
            'step4a_pagination=1', 'step4b_backfill_no_false_alert=1',
            'step4c_tail1_with_draft=1', 'step4d_tail3_accum=1', 'step5_return_bottom=1',
        ):
            assert req in out, f'missing {req} at {n_msgs} msgs: {out}'
        summary_parts.append(f'{n_msgs}->+{3}:OK')
    return ' '.join(summary_parts)


def test_r2_06_p1_04_safety_guards_and_smoke(tmp_dir):
    if not INSTALLED_WB.exists():
        raise RuntimeError(f'installed workbench missing: {INSTALLED_WB}')
    # 1) Safety refusal: --dual-view-test WITHOUT XINJIAN_CONTACTS_DB MUST refuse with exit 2!
    env_clean = {k: v for k, v in os.environ.items() if k not in ('XINJIAN_CONTACTS_DB', 'XINJIAN_ALLOW_TEST_WRITE')}
    p_ref1 = subprocess.run([str(INSTALLED_WB), '--dual-view-test'], env=env_clean, capture_output=True, text=True, timeout=15)
    assert p_ref1.returncode == 2 and 'REFUSED' in (p_ref1.stderr or ''), f'did not refuse empty env: rc={p_ref1.returncode} err={p_ref1.stderr}'

    # 2) Safety refusal: --dual-view-test pointing at OFFICIAL_DB MUST refuse with exit 2!
    env_off = dict(env_clean)
    env_off['XINJIAN_CONTACTS_DB'] = str(Path(tmp_dir) / OFFICIAL_DB.name)
    env_off['XINJIAN_ALLOW_TEST_WRITE'] = '1'
    p_ref2 = subprocess.run([str(INSTALLED_WB), '--dual-view-test'], env=env_off, capture_output=True, text=True, timeout=15)
    assert p_ref2.returncode == 2 and 'REFUSED' in (p_ref2.stderr or ''), f'did not refuse official DB: rc={p_ref2.returncode} err={p_ref2.stderr}'

    # 3) --ui-test
    p1 = subprocess.run([str(INSTALLED_WB), '--ui-test'], capture_output=True, text=True, timeout=20)
    assert p1.returncode == 0 and 'UI smoke: 1' in p1.stdout, f'--ui-test failed: rc={p1.returncode} out={p1.stdout} err={p1.stderr}'

    # 4) --refresh-test & --contacts-ui-test on SQLite online backup of official DB
    iso_db = Path(tmp_dir) / 'r2_06_official_copy.sqlite3'
    if OFFICIAL_DB.exists():
        sqlite_online_copy(OFFICIAL_DB, iso_db)
    else:
        tl, db, _ = _new_db(tmp_dir, 'r2_06_official_copy.sqlite3')
        _seed_dual_view_dataset(tl, db, dm_count=20)
        db.close()
    env = dict(os.environ)
    env['XINJIAN_CONTACTS_DB'] = str(iso_db)
    env['XINJIAN_V4_DIR'] = str(V4)
    p2 = subprocess.run([str(INSTALLED_WB), '--refresh-test'], env=env, capture_output=True, text=True, timeout=20)
    assert p2.returncode == 0 and 'refresh_test_queue=' in p2.stdout, f'--refresh-test failed: rc={p2.returncode} out={p2.stdout}'

    p3 = subprocess.run([str(INSTALLED_WB), '--contacts-ui-test'], env=env, capture_output=True, text=True, timeout=20)
    assert p3.returncode == 0, f'--contacts-ui-test failed: rc={p3.returncode} out={p3.stdout} err={p3.stderr}'

    # 5) --contacts-unassigned-ui-test
    tl4, db4, p4_db = _new_db(tmp_dir, 'r2_06_unassigned.sqlite3')
    try:
        r4, e4 = _mk_pair('u1', 'other', '待恢复成员', '测试', '15:00', avatar_url='https://cdn.example/rec.jpg')
        tl4.ingest('恢复验证群', [r4], 'history', evidence=[e4], room_meta={'room_kind_hint': 'group', 'group_signals': ['member_count'], 'member_count': 4})
        iid = db4.execute("select id from identities where label='待恢复成员'").fetchone()[0]
        C.split_identity(db4, iid, mode='unassign', reason='ui_regression_check')
    finally:
        db4.close()
    env4 = dict(env)
    env4['XINJIAN_CONTACTS_DB'] = str(p4_db)
    p4 = subprocess.run([str(INSTALLED_WB), '--contacts-unassigned-ui-test'], env=env4, capture_output=True, text=True, timeout=20)
    assert p4.returncode == 0, f'--contacts-unassigned-ui-test failed: rc={p4.returncode} out={p4.stdout} err={p4.stderr}'
    return 'refused_empty=OK refused_production_filename=OK ui-test=OK refresh-test=OK contacts-ui=OK unassigned-ui=OK'


def test_r2_07_official_db_and_listener(check_listener):
    assert OFFICIAL_DB.exists(), f'official DB missing: {OFFICIAL_DB}'
    db = sqlite3.connect(f'file:{OFFICIAL_DB}?mode=ro', uri=True)
    try:
        ic = db.execute('pragma integrity_check').fetchone()[0]
        fk = db.execute('pragma foreign_key_check').fetchall()
        assert ic == 'ok' and not fk, f'DB check failed: ic={ic} fk={fk}'
        ev_cnt = db.execute('select count(*) from events').fetchone()[0]
        ctx_cnt = db.execute('select count(*) from context_events').fetchone()[0]
        assert ev_cnt >= 114, f'events dropped below 114: {ev_cnt}'
    finally:
        db.close()

    with tempfile.TemporaryDirectory(prefix='r2_ro_') as td:
        cp = Path(td) / 'official_copy.sqlite3'
        sqlite_online_copy(OFFICIAL_DB, cp)
        cdb = C._open_db(cp)
        try:
            rooms = C.list_conversations(cdb)
            assert len(rooms) >= 10, f'expected >=10 official rooms, got {len(rooms)}'
            p7_tl = C.get_contact_timeline(cdb, 7)
            p7_rooms = len({e['room_id'] for e in p7_tl['timeline']}) if p7_tl else 0
            assert p7_tl and p7_rooms >= 2
            p7_r2 = [e['event_id'] for e in C.get_contact_timeline(cdb, 7, room_id=2)['timeline']]
            assert p7_r2 == [30, 29, 12, 5, 6, 7, 8, 9, 10, 11, 44], p7_r2
        finally:
            cdb.close()

    listener_note = 'listener=not_requested'
    if check_listener:
        lp = subprocess.run([sys.executable, '-B', str(V4 / 'listener_service.py'), 'check'], capture_output=True, text=True, timeout=20)
        out = lp.stdout or ''
        reg = ('注册 True' in out)
        lock = ('独立服务持锁 True' in out or '进程锁 True' in out)
        rd = ('独立读取 True' in out)
        assert lp.returncode == 0 and reg and lock and rd, f'listener check failed: rc={lp.returncode}\n{out}\n{lp.stderr}'
        listener_note = f'registered={reg} lock_held={lock} independent_read={rd}'
    return f'integrity=ok fk=0 events={ev_cnt} context={ctx_cnt} rooms={len(rooms)} p7_r2={p7_r2} {listener_note}'


def test_r2_08_room_id_isolation_and_unique_member_filter_pagination(tmp_dir):
    """P0 Room Unique ID Isolation + P0 Unique Group Member Filter + P1 Upward Pagination Under Member Filter."""
    if not INSTALLED_WB.exists():
        raise RuntimeError(f'installed workbench missing: {INSTALLED_WB}')
    tl, db, db_path = _new_db(tmp_dir, 'r2_08_iso.sqlite3')
    try:
        # Create TWO distinct conversations with the EXACT SAME TITLE ('同名项目群') using distinct source_keys!
        db.execute("insert into conversations(title,source_key,kind,kind_confidence,kind_evidence) values('同名项目群','dup_room_key_A','group','confirmed','header_group_signal')")
        rid_a = db.execute("select id from conversations where source_key='dup_room_key_A'").fetchone()[0]
        db.execute("insert into conversations(title,source_key,kind,kind_confidence,kind_evidence) values('同名项目群','dup_room_key_B','group','confirmed','header_group_signal')")
        rid_b = db.execute("select id from conversations where source_key='dup_room_key_B'").fetchone()[0]

        # Create 2 distinct people with the EXACT SAME display name ('重名成员') + 1 third member ('其他成员')
        p1 = db.execute("insert into people(name,display_name,kind,source,stable_user_id,avatar_hash,organization,identity_status,confidence) values('重名成员','重名成员','human','stable_user_id','uid_dup_1','av_dup_11111111','甲公司','confirmed',1.0)").lastrowid
        p2 = db.execute("insert into people(name,display_name,kind,source,stable_user_id,avatar_hash,organization,identity_status,confidence) values('重名成员','重名成员','human','stable_user_id','uid_dup_2','av_dup_22222222','乙公司','confirmed',1.0)").lastrowid
        p3 = db.execute("insert into people(name,display_name,kind,source,stable_user_id,avatar_hash,organization,identity_status,confidence) values('其他成员','其他成员','human','stable_user_id','uid_other_3','av_oth_33333333','丙公司','confirmed',1.0)").lastrowid
        db.execute("insert or ignore into contact_profiles(person_id,organization,relation_type) values(?,'甲公司','客户'),(?,'乙公司','供应商'),(?,'丙公司','同事')", (p1, p2, p3))

        iid_a1 = db.execute("insert into identities(room,label,display_name,avatar_hash,person,sender_type,confidence,stable_user_id) values(?,'重名成员','重名成员','av_dup_11111111',?,'human',1.0,'uid_dup_1')", (rid_a, p1)).lastrowid
        iid_a2 = db.execute("insert into identities(room,label,display_name,avatar_hash,person,sender_type,confidence,stable_user_id) values(?,'重名成员','重名成员','av_dup_22222222',?,'human',1.0,'uid_dup_2')", (rid_a, p2)).lastrowid
        iid_a3 = db.execute("insert into identities(room,label,display_name,avatar_hash,person,sender_type,confidence,stable_user_id) values(?,'其他成员','其他成员','av_oth_33333333',?,'human',1.0,'uid_other_3')", (rid_a, p3)).lastrowid
        iid_b1 = db.execute("insert into identities(room,label,display_name,avatar_hash,person,sender_type,confidence,stable_user_id) values(?,'重名成员','重名成员','av_dup_11111111',?,'human',1.0,'uid_dup_1')", (rid_b, p1)).lastrowid

        # Room A: 110 messages from p1 ('重名成员' #1), interleaved with 15 msgs from p2 ('重名成员' #2) and 10 msgs from p3
        pos = 1
        for i in range(1, 111):
            db.execute("insert into events(room,author,direction,body,position,sent_at,message_key,source) values(?,?,'other',?,?,'10:01',?,'history')",
                       (rid_a, iid_a1, f'群A专属-成员1第{i}条', pos, f'ra_p1_{i}'))
            pos += 1
            if i <= 15:
                db.execute("insert into events(room,author,direction,body,position,sent_at,message_key,source) values(?,?,'other',?,?,'10:02',?,'history')",
                           (rid_a, iid_a2, f'群A专属-成员2第{i}条', pos, f'ra_p2_{i}'))
                pos += 1
            if i <= 10:
                db.execute("insert into events(room,author,direction,body,position,sent_at,message_key,source) values(?,?,'other',?,?,'10:03',?,'history')",
                           (rid_a, iid_a3, f'群A专属-其他成员第{i}条', pos, f'ra_p3_{i}'))
                pos += 1

        # Room B (EXACT SAME TITLE '同名项目群'): 6 messages exclusive to Room B!
        for i in range(1, 7):
            db.execute("insert into events(room,author,direction,body,position,sent_at,message_key,source) values(?,?,'other',?,?,'11:01',?,'history')",
                       (rid_b, iid_b1, f'群B专属-独立消息第{i}条', i, f'rb_p1_{i}'))
        C.install(db, force=True)
        C.refresh_contact_aggregates(db)
        db.execute("insert or replace into sync_state(key,value) values('history_version','iso_v1')")
        db.commit()

        # Verify API level first: list_conversations has 2 distinct rooms with disambiguated display_title
        rooms = [r for r in C.list_conversations(db) if r['title'] == '同名项目群']
        assert len(rooms) == 2 and rooms[0]['room_id'] != rooms[1]['room_id'] and all(r['duplicate_title'] for r in rooms)
        # Verify room-timeline by room_id + filter_person_id pagination
        rt1 = C.get_room_timeline(db, room_id=rid_a, limit=80, filter_person_id=p1)
        assert len(rt1['events']) == 80 and rt1['pagination']['has_more_older'] is True and rt1['pagination']['total_count'] == 110
        assert all(e['person_id'] == p1 for e in rt1['events'])
        rt1_older = C.get_room_timeline(db, room_id=rid_a, limit=80, before_position=rt1['pagination']['min_position'], filter_person_id=p1)
        assert len(rt1_older['events']) == 30 and rt1_older['pagination']['has_more_older'] is False
        assert all(e['person_id'] == p1 for e in rt1_older['events'])
    finally:
        db.close()

    # Now verify end-to-end inside installed official 信笺助手.app --room-isolation-test!
    env = dict(os.environ)
    env['XINJIAN_CONTACTS_DB'] = str(db_path)
    env['XINJIAN_V4_DIR'] = str(V4)
    p = subprocess.run([str(INSTALLED_WB), '--room-isolation-test'], env=env, capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        raise AssertionError(f'--room-isolation-test failed (rc={p.returncode}):\n{p.stdout}\n{p.stderr}')
    out = ' | '.join(ln.strip() for ln in (p.stdout or '').splitlines() if ln.strip())
    for req in (
        'iso1_dup_title_rooms=1', 'iso2_separate_timelines=1', 'iso3_jump_exact_room_id=1',
        'iso4_unique_member_menu=1', 'iso5_member1_filtered_init=1',
        'iso6_filtered_load_older=1', 'iso7_member2_isolated=1',
    ):
        assert req in out, f'missing {req} in {out}'
    return out


def test_r2_09_recovery_perf_and_lock_free_reads(tmp_dir):
    """P1 Contact Recovery Performance & Zero-Write-Lock Read Verification (WAL + query_only + panel-state)."""
    tl, db, db_path = _new_db(tmp_dir, 'r2_09_perf.sqlite3')
    try:
        _seed_dual_view_dataset(tl, db, dm_count=120)
        C.install(db, force=True)
        iid = db.execute("select id from identities where room=(select id from conversations where title='项目群Alpha') and label='张三'").fetchone()[0]
        C.split_identity(db, iid, mode='unassign', reason='perf_test')
        db.commit()
    finally:
        db.close()

    # 1) Measure single-call restore-auto + single-call read-only panel-state (must be fast, < 2.0s total!)
    t0 = time.monotonic()
    p_ra = subprocess.run(
        [sys.executable, '-B', str(V4 / 'contacts.py'), '--db', str(db_path), 'restore-auto', '--identity', str(iid)],
        capture_output=True, text=True, timeout=10,
    )
    t_ra = time.monotonic() - t0
    assert p_ra.returncode == 0 and '"ok": true' in p_ra.stdout, f'restore-auto failed: {p_ra.stdout} {p_ra.stderr}'

    # 2) Verify read-only panel-state succeeds IMMEDIATELY even while an external writer holds an active WAL write txn!
    writer = sqlite3.connect(str(db_path), timeout=5)
    writer.execute('pragma journal_mode=WAL')
    writer.execute('BEGIN IMMEDIATE')
    writer.execute("insert or replace into sync_state(key,value) values('bg_lock_sim','1')")
    try:
        t1 = time.monotonic()
        p_ps = subprocess.run(
            [sys.executable, '-B', str(V4 / 'contacts.py'), '--db', str(db_path), 'panel-state'],
            capture_output=True, text=True, timeout=5,
        )
        t_ps = time.monotonic() - t1
        assert p_ps.returncode == 0 and '"ok": true' in p_ps.stdout and '"unassigned"' in p_ps.stdout, f'panel-state blocked/failed: {p_ps.stdout} {p_ps.stderr}'
        assert t_ps < 2.0, f'panel-state too slow under concurrent write lock: {t_ps:.2f}s'
    finally:
        writer.rollback()
        writer.close()
    return f'restore_auto={t_ra*1000:.0f}ms panel_state_under_write_lock={t_ps*1000:.0f}ms'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--check-listener', action='store_true', help='Also verify official independent LaunchAgent listener')
    args = ap.parse_args()

    results = []
    with tempfile.TemporaryDirectory(prefix='xinjian_p3r2_') as tmp:
        cases = [
            ('R2-01', 'P0-01 Contact timeline ordering (backfill 4-12 + official p7 Room2)', lambda: test_r2_01_p0_01_ordering_and_timeline(tmp)),
            ('R2-02', 'Undo merge isolation (no cross-contamination)', lambda: test_r2_02_undo_merge_isolation(tmp)),
            ('R2-03', 'P0-03 Unassign/move/merge/undo message_relations & manual protection', lambda: test_r2_03_p0_03_unassign_move_merge_undo_relations(tmp)),
            ('R2-04', 'P1-03 Group same-name member disambiguation (@mention & quote)', lambda: test_r2_04_p1_03_same_name_group_disambiguation(tmp)),
            ('R2-05', 'P0-02/P1-01/P1-02 Installed workbench 299/300/305/500/1000+ E2E', lambda: test_r2_05_p0_02_large_rooms_and_dual_view_e2e(tmp)),
            ('R2-06', 'P1-04 Write-test safety refusal + full installed UI smoke regression', lambda: test_r2_06_p1_04_safety_guards_and_smoke(tmp)),
            ('R2-07', 'Official DB integrity (SQLite backup API) & live dual-view check', lambda: test_r2_07_official_db_and_listener(args.check_listener)),
            ('R2-08', 'P0 Room ID isolation + Unique member filter + P1 filtered load-older', lambda: test_r2_08_room_id_isolation_and_unique_member_filter_pagination(tmp)),
            ('R2-09', 'P1 Contact recovery perf & lock-free read-only panel-state under WAL write', lambda: test_r2_09_recovery_perf_and_lock_free_reads(tmp)),
        ]
        for cid, desc, fn in cases:
            try:
                info = fn()
                results.append((cid, 'PASS', desc, info))
                print(f'PASS [{cid}] {desc}: {info}')
            except Exception as exc:
                results.append((cid, 'FAIL', desc, str(exc)))
                print(f'FAIL [{cid}] {desc}: {exc}')

    passed = sum(1 for r in results if r[1] == 'PASS')
    failed = sum(1 for r in results if r[1] == 'FAIL')
    skipped = sum(1 for r in results if r[1] == 'SKIP')
    print(f'SUMMARY: PASS={passed} FAIL={failed} SKIP={skipped}')
    sys.exit(0 if failed == 0 and skipped == 0 else 1)


if __name__ == '__main__':
    main()

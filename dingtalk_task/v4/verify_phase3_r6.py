#!/usr/bin/env python3
"""Phase 3 Round 6 (Build 4012) Comprehensive 30-Test Acceptance Suite (R601-R630).

Strictly tags every test with its honest verification category:
  - [隔离测试]
  - [模拟端到端测试]
  - [正式库副本测试]
  - [真实钉钉窗口测试]
  - [尚未具备测试条件]

ZERO writes to official DB! ZERO real messages sent! ZERO paid AI calls!
"""
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import config as rp_config
from pathlib import Path

V4 = Path(__file__).resolve().parent
sys.path.insert(0, str(V4))

import ai_context as AI
import auto_sync as AS
import chat_walk as CW
import contacts as C
import discover_sessions as DS
import room_identity as RI
from sync import Timeline
from unified import Store

OFFICIAL_DB = rp_config.db_path()
RESULTS = []


def rec(tid, cat, status, detail):
    RESULTS.append((tid, cat, status, detail))
    print(f"[{status}] {tid} {cat}: {detail}")


def _new_tl(td, name):
    p = Path(td) / name
    t = Timeline(p)
    C.install(t.db)
    RI.install(t.db)
    DS.ensure_tables(t.db)
    AS.ensure_tables(t.db)
    AI.install_ai_tables(t.db)
    return t, p


def _new_store(td, name):
    root = Path(td) / name
    root.mkdir(parents=True, exist_ok=True)
    st = Store(root, '测试')
    C.install(st.db)
    RI.install(st.db)
    DS.ensure_tables(st.db)
    AS.ensure_tables(st.db)
    AI.install_ai_tables(st.db)
    return st


def _enable_m2(db):
    import background_ops
    background_ops.update_background_policy(db, dict(background_mode='foreground_assisted',
        allow_change_unread=True,allow_move_mouse=True,allow_activate_dingtalk=True))
    AS.save_sync_config(db, {
        'mode': 'idle_auto_sync',
        'read_state_warning_acked': True,
        'idle_threshold_sec': 10.0,
        'paused': False,
        'auto_restore_origin': True,
    })


def _probe_payload(entries):
    items = []
    y = 10
    for title, preview, unread, ptime in entries:
        items.append({'r': 'text', 'x': 10, 'y': y, 'w': 140, 'h': 20, 'v': str(title)})
        if ptime:
            items.append({'r': 'text', 'x': 235, 'y': y, 'w': 50, 'h': 20, 'v': str(ptime)})
        items.append({'r': 'text', 'x': 10, 'y': y + 24, 'w': 180, 'h': 20, 'v': str(preview)})
        if int(unread or 0) > 0:
            items.append({'r': 'btn', 'x': 255, 'y': y + 24, 'w': 24, 'h': 20, 'v': str(int(unread))})
        y += 72
    return {'ok': True, 'containers': [{'role': 'AXTable', 'x': 0, 'y': 0, 'w': 300, 'h': max(400, y + 20), 'items': items}]}


def _seed_dm_base(db, title='未读测试室'):
    with db:
        db.execute("INSERT INTO conversations(id,title,source_key,kind,kind_confidence,platform,account_id,identity_status) VALUES (1,?,?,'direct','confirmed','dingtalk','default','confirmed')", (title, title))
        db.execute("INSERT INTO identities(id,room,label,sender_type,stable_user_id) VALUES (1,1,'对端','human','uid_peer')")
        db.execute("INSERT INTO identities(id,room,label,sender_type) VALUES (2,1,'__self__','self')")
        db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES (100,1,1,'other','基线',7,'live','m-base-7',1)")
    return 1, DS.h(title)


def _add_ev(db, eid, room, auth, d, body, pos, key=None):
    with db:
        db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES (?,?,?,?,?,?,'live',?,?)",
                   (eid, room, auth, d, body, pos, key or f'm-{eid}', 1 if d == 'other' else 0))


def _add_snap(db, sid, room, digest, eids):
    with db:
        db.execute("INSERT INTO snapshots(id,room,digest,batch,source,status) VALUES (?,?,?,'[]','history','saved')", (sid, room, digest))
        for idx, eid in enumerate(eids):
            db.execute("INSERT INTO capture_links(snapshot_id,row_index,event_id,method) VALUES (?,?,?,'exact')", (sid, idx, eid))


def _copy_official(td, name='off.sqlite3'):
    dst_p = Path(td) / name
    src = sqlite3.connect(f'file:{OFFICIAL_DB}?mode=ro', uri=True)
    dst = sqlite3.connect(str(dst_p))
    src.backup(dst)
    src.close()
    return dst, dst_p


def run_all():
    with tempfile.TemporaryDirectory(prefix='r6-verify-') as td:
        # ── R601: 未读 1 -> 3 -> 0，仅获取 1 条 -> 不得完成 ──
        t, _ = _new_tl(td, 'r601.sqlite3')
        try:
            rid, rh = _seed_dm_base(t.db, '会话601')
            with t.db:
                b1 = AS.record_incoming_batch(t.db, 1, rid, rh, '会话601', 1, DS.h('消息1'), '消息1', now_ts=100)
                b2 = AS.record_incoming_batch(t.db, 1, rid, rh, '会话601', 3, DS.h('消息3'), '消息3', now_ts=110)
                b3 = AS.record_incoming_batch(t.db, 1, rid, rh, '会话601', 0, DS.h('消息3'), '消息3', now_ts=120)
            assert b1 == b2 == b3
            _add_ev(t.db, 101, rid, 1, 'other', '消息3', 8)
            with t.db:
                res = AS.evaluate_batch_integrity(t.db, b1, room_id=rid, tail_preview_matched=True)
            assert res['ok'] is False and res['integrity_status'] == 'count_mismatch'
            assert res['peak_unread_count'] == 3 and res['expected_incoming_count'] == 3
            assert res['unread_drop_reason'] is not None
            rec('R601', '[隔离测试]', 'PASS', f"1→3→0仅得1条严格拦截(peak=3, expected=3, status={res['integrity_status']}, drop={res['unread_drop_reason']})")
        finally:
            t.db.close()

        # ── R602: 未读 2 -> 8 -> 0，仅获取 2 条 -> 保留缺口 ──
        t, _ = _new_tl(td, 'r602.sqlite3')
        try:
            rid, rh = _seed_dm_base(t.db, '会话602')
            with t.db:
                bid = AS.record_incoming_batch(t.db, 1, rid, rh, '会话602', 2, DS.h('m2'), 'm2', now_ts=100)
                AS.record_incoming_batch(t.db, 1, rid, rh, '会话602', 8, DS.h('m8'), 'm8', now_ts=110)
                AS.record_incoming_batch(t.db, 1, rid, rh, '会话602', 0, DS.h('m8'), 'm8', now_ts=120)
            _add_ev(t.db, 101, rid, 1, 'other', 'm7', 8)
            _add_ev(t.db, 102, rid, 1, 'other', 'm8', 9)
            with t.db:
                res = AS.evaluate_batch_integrity(t.db, bid, room_id=rid, tail_preview_matched=True)
            assert res['ok'] is False and res['has_gap'] is True and res['expected_incoming_count'] == 8
            rec('R602', '[隔离测试]', 'PASS', f"2→8→0仅得2条保留缺口(expected=8, fetched=2, status={res['integrity_status']})")
        finally:
            t.db.close()

        # ── R603: 未读 3 -> 0 -> 2 多阶段来信 -> 不丢失前一阶段需求(总需5条) ──
        t, _ = _new_tl(td, 'r603.sqlite3')
        try:
            rid, rh = _seed_dm_base(t.db, '会话603')
            with t.db:
                bid = AS.record_incoming_batch(t.db, 1, rid, rh, '会话603', 3, DS.h('p1_3'), 'p1_3', now_ts=100)
                AS.record_incoming_batch(t.db, 1, rid, rh, '会话603', 0, DS.h('p1_3'), 'p1_3', now_ts=110)
                AS.record_incoming_batch(t.db, 1, rid, rh, '会话603', 2, DS.h('p2_2'), 'p2_2', now_ts=120)
            for i in range(1, 4):
                _add_ev(t.db, 100 + i, rid, 1, 'other', f'msg_{i}', 7 + i)
            with t.db:
                r_partial = AS.evaluate_batch_integrity(t.db, bid, room_id=rid, tail_preview_matched=True)
            assert r_partial['ok'] is False and r_partial['expected_incoming_count'] == 5
            _add_ev(t.db, 104, rid, 1, 'other', 'p2_1', 11)
            _add_ev(t.db, 105, rid, 1, 'other', 'p2_2', 12)
            with t.db:
                r_full = AS.evaluate_batch_integrity(t.db, bid, room_id=rid, tail_preview_matched=True)
            assert r_full['ok'] is True and r_full['integrity_status'] == 'complete_verified'
            rec('R603', '[隔离测试]', 'PASS', "3→0→2多阶段需求累计为5条：得3条时拦截(count_mismatch)，补齐5条后complete_verified")
        finally:
            t.db.close()

        # ── R604: 未读数量异常下降 -> 有明确原因或等待核实 ──
        t, _ = _new_tl(td, 'r604.sqlite3')
        try:
            rid, rh = _seed_dm_base(t.db, '会话604')
            with t.db:
                bid = AS.record_incoming_batch(t.db, 1, rid, rh, '会话604', 4, DS.h('m4'), 'm4', now_ts=100)
                AS.record_incoming_batch(t.db, 1, rid, rh, '会话604', 1, DS.h('m4'), 'm4', now_ts=110)
            _add_ev(t.db, 101, rid, 1, 'other', 'm4', 8)
            with t.db:
                r_unexp = AS.evaluate_batch_integrity(t.db, bid, room_id=rid, tail_preview_matched=True)
            assert r_unexp['ok'] is False and 'unread_dropped_4_to_1' in (r_unexp['unread_drop_reason'] or '')
            # With explicit corroborated explained_unread_delta=3 (e.g. 3 retracted/read elsewhere), can verify
            with t.db:
                r_exp = AS.evaluate_batch_integrity(t.db, bid, room_id=rid, tail_preview_matched=True, explained_unread_delta=3)
            assert r_exp['ok'] is True
            rec('R604', '[隔离测试]', 'PASS', f"未读4→1无解释保持待确认(drop={r_unexp['unread_drop_reason']})；具备可信解释delta=3后方可通过")
        finally:
            t.db.close()

        # ── R605: 新会话首次读取混合历史 -> 不将全部历史算成实时来信 ──
        t, _ = _new_tl(td, 'r605.sqlite3')
        try:
            with t.db:
                t.db.execute("INSERT INTO conversations(id,title,source_key,kind,platform,account_id) VALUES (1,'新混合群','新混合群','group','dingtalk','default')")
                t.db.execute("INSERT INTO identities(id,room,label,sender_type) VALUES (1,1,'成员甲','human')")
                rh = DS.h('新混合群')
                bid = AS.record_incoming_batch(t.db, 1, None, rh, '新混合群', 3, DS.h('消息10'), '消息10', now_ts=100)
            for i in range(1, 11):
                _add_ev(t.db, i, 1, 1, 'other', f'消息{i}', i)
            with t.db:
                AS.record_initial_sync_bounds(t.db, bid, 1)
                res = AS.evaluate_batch_integrity(t.db, bid, room_id=1, tail_preview_matched=True)
            assert res['ok'] is False and res['integrity_status'] == 'initial_boundary_unverified'
            assert res['verified_incoming_count'] == 0
            rec('R605', '[隔离测试]', 'PASS', f"新会话首次读取10条混合历史(未读3)不误判完成(status={res['integrity_status']}, verified=0)")
        finally:
            t.db.close()

        # ── R606: 首次采集后向上补充旧消息 -> 正确区分历史范围，不计入本次未读 ──
        t, _ = _new_tl(td, 'r606.sqlite3')
        try:
            with t.db:
                t.db.execute("INSERT INTO conversations(id,title,source_key,kind,platform,account_id) VALUES (1,'新上翻室','新上翻室','direct','dingtalk','default')")
                t.db.execute("INSERT INTO identities(id,room,label,sender_type) VALUES (1,1,'对方','human')")
                t.db.execute("INSERT INTO identities(id,room,label,sender_type) VALUES (2,1,'__self__','self')")
                rh = DS.h('新上翻室')
                bid = AS.record_incoming_batch(t.db, 1, None, rh, '新上翻室', 5, DS.h('新4'), '新4', now_ts=100)
            # First page: self(pos=0) + 4 other(pos=1..4) -> only 4 incoming (< 5 unread)
            _add_ev(t.db, 10, 1, 2, 'self', '我先发一句', 0)
            for i in range(1, 5):
                _add_ev(t.db, 10 + i, 1, 1, 'other', f'新{i}', i)
            with t.db:
                AS.record_initial_sync_bounds(t.db, bid, 1)
            # Now scroll up and insert 2 OLD historical messages above pos=0 (pos=-1, -2)!
            _add_ev(t.db, 15, 1, 1, 'other', '旧历史A', -1)
            _add_ev(t.db, 16, 1, 1, 'other', '旧历史B', -2)
            with t.db:
                res = AS.evaluate_batch_integrity(t.db, bid, room_id=1, tail_preview_matched=True)
            assert res['ok'] is False and res['fetched_other_count'] == 4 and res['history_backfill_count'] == 2
            rec('R606', '[隔离测试]', 'PASS', f"首次采集上翻补入2条旧消息严格记为history_backfill=2，不抵消缺失未读(fetched_other=4<5, status={res['integrity_status']})")
        finally:
            t.db.close()

        # ── R607: 正式库副本会话11、批次8、事件135及DOM single-chat身份修复复核 ──
        if OFFICIAL_DB.is_file():
            odb, _ = _copy_official(td, 'r607.sqlite3')
            try:
                AS.ensure_tables(odb)
                # Verify Snapshot 169 = [123..133] and Snapshot 175 introduced ev#135 above self#134 & self#123
                s169 = [r[0] for r in odb.execute("SELECT event_id FROM capture_links WHERE snapshot_id=169 ORDER BY row_index").fetchall()]
                assert s169[0] == 123 and s169[-1] == 133 and len(s169) == 11
                with odb:
                    odb.execute("UPDATE session_sync_batches SET is_initial_sync=1, initial_page_snapshot_id=169, initial_upper_event_id=123, initial_lower_event_id=133, initial_upper_position=0 WHERE id=8")
                    r8 = AS.evaluate_batch_integrity(odb, 8, room_id=11, tail_preview_matched=True)
                assert r8['ok'] is False and r8['fetched_other_count'] == 10 and r8['history_backfill_count'] == 2
                assert r8['integrity_status'] == 'initial_boundary_unverified'
                # Also verify feeding real DOM `single-chat` signal onto Room 11 fixes 11 unlinked -> 0 unlinked in Room 11!
                t_off = Timeline(Path(td) / 'r607.sqlite3')
                try:
                    r11_title = t_off.db.execute("SELECT title FROM conversations WHERE id=11").fetchone()[0]
                    with t_off.db:
                        t_off.db.execute("UPDATE sync_state SET value=? WHERE key='room_meta:11'", (json.dumps({'room_kind_hint': 'direct', 'direct_signals': ['dom_class:single-chat']}, ensure_ascii=False),))
                        t_off._apply_kind_evidence(11, [], [], room_meta={'room_kind_hint': 'direct', 'direct_signals': ['dom_class:single-chat']})
                        t_off.backfill_direct(11)
                    k11 = t_off.db.execute("SELECT kind, kind_confidence FROM conversations WHERE id=11").fetchone()
                    unlinked_11 = t_off.db.execute("SELECT count(*) FROM context_events e LEFT JOIN identities i ON i.id=e.author WHERE e.room=11 AND e.direction='other' AND i.person IS NULL").fetchone()[0]
                    auth_cnt_11 = t_off.db.execute("SELECT count(DISTINCT author) FROM context_events WHERE room=11 AND direction='other'").fetchone()[0]
                    assert k11 == ('direct', 'confirmed') and unlinked_11 == 0 and auth_cnt_11 == 1
                finally:
                    t_off.db.close()
                rec('R607', '[正式库副本测试]', 'PASS', f"会话11批次8重审: ev#135属历史回滚(fetched_other=10<11, history=2, status={r8['integrity_status']})；注入DOM single-chat后11条对方消息全归1个确认私聊身份(未关联11→0)")
            finally:
                odb.close()

        # ── R608: 单人私聊没有重复显示姓名(dom_class:single-chat) -> 可靠复用同一对方身份 ──
        t, _ = _new_tl(td, 'r608.sqlite3')
        try:
            rows = [[f'm608-{i}', 'other', '身份未确认', f'你好{i}', None] for i in range(1, 7)]
            evs = [{'key': f'm608-{i}', 'direction': 'other', 'sender': '身份未确认', 'sender_type': 'unknown',
                    'sender_source': 'no_header', 'has_avatar': True, 'avatar_is_default': True, 'path': 'structured'} for i in range(1, 7)]
            rm = {'room_kind_hint': 'direct', 'direct_signals': ['dom_class:single-chat'], 'dom_single_chat_count': 6}
            t.ingest('林晓', rows, 'history', evidence=evs, room_meta=rm)
            id_cnt = t.db.execute("SELECT count(*) FROM identities WHERE sender_type='human'").fetchone()[0]
            linked_cnt = t.db.execute("SELECT count(*) FROM context_events e JOIN identities i ON i.id=e.author WHERE i.person IS NOT NULL").fetchone()[0]
            assert id_cnt == 1 and linked_cnt == 6
            rec('R608', '[隔离测试]', 'PASS', "DOM single-chat无重复姓名私聊6条消息稳定复用1个identity+1个person")
        finally:
            t.db.close()

        # ── R609: 群聊不同成员同文消息 -> 不混淆身份 ──
        t, _ = _new_tl(td, 'r609.sqlite3')
        try:
            rows = [
                ['m609-1', 'other', '陈甲', '收到', None],
                ['m609-2', 'other', '陈乙', '收到', None],
            ]
            evs = [
                {'key': 'm609-1', 'direction': 'other', 'sender': '陈甲', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'},
                {'key': 'm609-2', 'direction': 'other', 'sender': '陈乙', 'sender_type': 'human', 'sender_source': 'header_name', 'path': 'structured'},
            ]
            t.ingest('项目群609', rows, 'history', evidence=evs, room_meta={'room_kind_hint': 'group', 'group_signals': ['dom_class:group-chat']})
            res_rows = t.db.execute("SELECT e.body, i.person FROM context_events e JOIN identities i ON i.id=e.author ORDER BY e.position").fetchall()
            assert len(res_rows) == 2 and res_rows[0][1] != res_rows[1][1]
            rec('R609', '[隔离测试]', 'PASS', "群聊不同成员发送相同「收到」严格区分2条事件与2位独立人员")
        finally:
            t.db.close()

        # ── R610: 完全未知发言人 -> 不错误归集、不允许自动回复 ──
        t, _ = _new_tl(td, 'r610.sqlite3')
        try:
            t.ingest('未知页610', [['m610-1', 'other', '身份未确认', '请确认一下', None]], 'history',
                     evidence=[{'key': 'm610-1', 'direction': 'other', 'sender': '身份未确认', 'sender_type': 'unknown', 'sender_source': 'no_header', 'path': 'structured'}],
                     room_meta={'room_kind_hint': 'unknown'})
            rid = t.db.execute("SELECT id FROM conversations").fetchone()[0]
            auth = t.db.execute("SELECT author FROM context_events WHERE room=?", (rid,)).fetchone()[0]
            assert auth is None
            b = AI.assemble_ai_context(t.db, room_id=rid, mode='reply_draft', depth=0)
            v = AI.validate_ai_output('好的', context_bundle=b, db=t.db)
            codes = {i['code'] for i in v['issues']}
            assert 'unverified_speakers_in_context' in codes and 'room_identity_unconfirmed' in codes and v['allow_auto_send'] is False
            rec('R610', '[隔离测试]', 'PASS', f"完全未知发言人保持author=NULL不乱归集，AI独立拦截({sorted(codes & {'unverified_speakers_in_context','room_identity_unconfirmed'})})")
        finally:
            t.db.close()

        # ── R611: 未确认会话(正式库副本Room 11现态+未关联还原态) AI独立安全校验 ──
        if OFFICIAL_DB.is_file():
            odb, _ = _copy_official(td, 'r611.sqlite3')
            try:
                b11 = AI.assemble_ai_context(odb, room_id=11, mode='reply_draft', depth=5)
                v11 = AI.validate_ai_output('好的收到', context_bundle=b11, db=odb)
                codes11 = {i['code'] for i in v11['issues']}
                assert 'room_identity_unconfirmed' in codes11 and 'historical_message_not_live_trigger' in codes11
                assert v11['allow_auto_send'] is False
                # Also simulate unlinked pre-fix Room 11 speakers to prove unverified_speakers_in_context fires independently
                with odb:
                    odb.execute("UPDATE events SET author=NULL WHERE room=11 AND direction='other'")
                b11_pre = AI.assemble_ai_context(odb, room_id=11, mode='reply_draft', depth=5)
                v11_pre = AI.validate_ai_output('好的收到', context_bundle=b11_pre, db=odb)
                codes_pre = {i['code'] for i in v11_pre['issues']}
                assert 'room_identity_unconfirmed' in codes_pre and 'unverified_speakers_in_context' in codes_pre
                assert v11_pre['allow_auto_send'] is False
                rec('R611', '[正式库副本测试]', 'PASS', f"正式库副本Room 11现态({sorted(codes11)})与未关联还原态({sorted(codes_pre)})均独立检出多维风险，非仅依赖manual_only")
            finally:
                odb.close()

        # ── R612: 初始化函数在事务中调用 -> 不提前提交外层事务(P0-04核心复现) ──
        con = sqlite3.connect(':memory:')
        try:
            con.execute("CREATE TABLE t_tx_probe(id INTEGER PRIMARY KEY, v TEXT)")
            # Warmup once on startup, then test inside explicit transaction
            AS.ensure_tables(con)
            AI.install_ai_tables(con)
            con.execute("BEGIN")
            con.execute("INSERT INTO t_tx_probe(v) VALUES ('must_rollback')")
            AS.ensure_tables(con)
            AI.install_ai_tables(con)
            DS.ensure_tables(con)
            assert con.in_transaction is True, "ensure_tables prematurely ended caller transaction!"
            con.rollback()
            cnt_after = con.execute("SELECT count(*) FROM t_tx_probe").fetchone()[0]
            assert cnt_after == 0, f"P0-04 FAILED: rolled-back row leaked ({cnt_after})!"
            # Also test brand-new empty DB calling ensure_tables() INSIDE an active transaction (no warmup!)
            con2 = sqlite3.connect(':memory:')
            con2.execute("CREATE TABLE t_cold(id INTEGER PRIMARY KEY, v TEXT)")
            con2.execute("BEGIN")
            con2.execute("INSERT INTO t_cold(v) VALUES ('cold_rollback')")
            AS.ensure_tables(con2)
            assert con2.in_transaction is True
            con2.rollback()
            assert con2.execute("SELECT count(*) FROM t_cold").fetchone()[0] == 0
            con2.close()
            rec('R612', '[隔离测试]', 'PASS', "热态与冷态事务内调用ensure_tables()/install_ai_tables()均零提前提交，ROLLBACK后0条残留")
        finally:
            con.close()

        # ── R613: 消息保存中途异常 -> 正确回滚无部分写入，重读不重复 ──
        t, _ = _new_tl(td, 'r613.sqlite3')
        try:
            orig_place = t._place
            def _boom_place(*a, **kw):
                t.db.execute("INSERT INTO events(room,author,direction,body,position,source,message_key,eligible) VALUES (1,NULL,'other','半截写入',0,'live','m-half',1)")
                raise RuntimeError('injected_mid_ingest_crash')
            t._place = _boom_place
            try:
                t.ingest('异常回滚室', [['m613-1', 'other', '甲', '完整消息', None]], 'history')
            except RuntimeError:
                pass
            assert t.db.execute("SELECT count(*) FROM events").fetchone()[0] == 0
            t._place = orig_place
            t.ingest('异常回滚室', [['m613-1', 'other', '甲', '完整消息', None]], 'history')
            t.ingest('异常回滚室', [['m613-1', 'other', '甲', '完整消息', None]], 'history')
            assert t.db.execute("SELECT count(*) FROM context_events").fetchone()[0] == 1
            rec('R613', '[隔离测试]', 'PASS', "消息写入中途注入异常完整回滚(events=0)，恢复重读2次精准入库1条无重复")
        finally:
            t.db.close()

        # ── R614: 任务状态/完整性检查中途异常 -> 捕获并保留未完成任务可重试 ──
        st = _new_store(td, 'r614')
        try:
            _enable_m2(st.db)
            st.put('原聊614', [['m614-0', 'other', '甲', '原', None]], mode='history')
            r0 = st.last_room_id
            st.put('目标614', [['m614-t0', 'other', '乙', '基线', None]], mode='history')
            DS.discover(st.db, _probe_payload([('目标614', '新1', 1, '10:05')]), 'session_list', current_room='原聊614')
            def _boom_rec(*a, **kw):
                raise RuntimeError('injected_reconcile_crash')
            ins = lambda: {'ok': True, 'idle_seconds': 40.0, 'keyboard_idle_seconds': 40.0, 'scroll_idle_seconds': 40.0, 'mouse_click_idle_seconds': 40.0, 'mouse_x': 100.0, 'mouse_y': 100.0, 'frontmost_bundle_id': 'com.alibaba.DingTalkMac', 'app_active': True}
            cur = {'t': '原聊614'}
            sel = lambda title, synthetic_context=None: (cur.update(t=title) or {'ok': True, 'method': 'mouse_click', 'saved_mouse_x': 100.0, 'saved_mouse_y': 100.0})
            rd = lambda: ('目标614', [['m614-t0', 'other', '乙', '基线', None], ['m614-t1', 'other', '乙', '新1', None]], None, {}) if cur['t'] == '目标614' else ('原聊614', [['m614-0', 'other', '甲', '原', None]], None, {})
            rep = AS.execute_pending_sync_cycle(st, '原聊614', origin_room_id=r0, inspect_fn=ins, select_fn=sel, read_page_fn=rd, reconcile_fn=_boom_rec, lock_path=Path(td)/'r614.lock')
            assert rep['processed'][0]['ok'] is False and 'task_exception' in rep['processed'][0]['reason']
            # Task still waiting_recheck and retryable!
            ts = st.db.execute("SELECT task_state FROM session_sync_tasks WHERE title='目标614'").fetchone()[0]
            assert ts == 'waiting_recheck'
            rec('R614', '[隔离测试]', 'PASS', "任务状态更新前注入异常安全捕获、释放锁并保留waiting_recheck可重试")
        finally:
            st.close()

        # ── R615 & R616 & R617: 用户滚轮(0.05s) / 触控板 / 原位置点击鼠标 -> 立即识别接管 ──
        cfg = {'paused': False, 'idle_threshold_sec': 25.0}
        now0 = 1700000010.0
        syn_no_scroll = {'saved_mouse': (500.0, 500.0), 'min_kbd_idle': 25.0, 'expected_frontmost': 'com.alibaba.DingTalkMac',
                         'last_synthetic_click_at': now0 - 2.0, 'last_synthetic_scroll_at': None}
        # R615: GPT exact repro — user scrolled mouse wheel 0.05s ago without moving cursor or pressing keys!
        ok15, why15 = AS.check_operation_guards(
            {'ok': True, 'idle_seconds': 0.05, 'keyboard_idle_seconds': 40.0, 'scroll_idle_seconds': 0.05,
             'mouse_x': 500.0, 'mouse_y': 500.0, 'frontmost_bundle_id': 'com.alibaba.DingTalkMac', 'app_active': True},
            cfg, synthetic_context=syn_no_scroll, now_ts=now0,
        )
        assert not ok15 and 'scroll_or_trackpad' in why15, (ok15, why15)
        rec('R615', '[隔离测试]', 'PASS', f"复现GPT滚轮0.05s场景(鼠标未移/键盘未按/钉钉在前台)立即拦截({why15})")

        # R616: Trackpad scroll right after synthetic scroll (our scroll was 1.5s ago, trackpad scroll is 0.04s ago!)
        syn_after_scroll = dict(syn_no_scroll, last_synthetic_scroll_at=now0 - 1.5)
        ok16, why16 = AS.check_operation_guards(
            {'ok': True, 'idle_seconds': 0.04, 'keyboard_idle_seconds': 40.0, 'scroll_idle_seconds': 0.04,
             'mouse_x': 500.0, 'mouse_y': 500.0, 'frontmost_bundle_id': 'com.alibaba.DingTalkMac', 'app_active': True},
            cfg, synthetic_context=syn_after_scroll, now_ts=now0,
        )
        assert not ok16 and 'scroll_after_synthetic' in why16, (ok16, why16)
        rec('R616', '[隔离测试]', 'PASS', f"自动滚动后用户触控板滚动(0.04s < 程序滚动1.5s前)立即停止后续操作({why16})")

        # R617: User clicks mouse IN PLACE (0px displacement! both left-click and right-click!)
        ok17_l, why17_l = AS.check_operation_guards(
            {'ok': True, 'idle_seconds': 0.08, 'keyboard_idle_seconds': 40.0, 'scroll_idle_seconds': 40.0,
             'mouse_click_idle_seconds': 0.08, 'right_click_idle_seconds': 40.0,
             'mouse_x': 500.0, 'mouse_y': 500.0, 'frontmost_bundle_id': 'com.alibaba.DingTalkMac', 'app_active': True},
            cfg, synthetic_context=syn_no_scroll, now_ts=now0,
        )
        ok17_r, why17_r = AS.check_operation_guards(
            {'ok': True, 'idle_seconds': 0.08, 'keyboard_idle_seconds': 40.0, 'scroll_idle_seconds': 40.0,
             'mouse_click_idle_seconds': 0.08, 'right_click_idle_seconds': 0.08,
             'mouse_x': 500.0, 'mouse_y': 500.0, 'frontmost_bundle_id': 'com.alibaba.DingTalkMac', 'app_active': True},
            cfg, synthetic_context=syn_no_scroll, now_ts=now0,
        )
        assert (not ok17_l and 'in_place_click' in why17_l) and (not ok17_r and 'right_click' in why17_r)
        rec('R617', '[隔离测试]', 'PASS', f"鼠标0px原位点击拦截: 左键({why17_l}) / 右键({why17_r})")

        # ── R618: 自动恢复阶段用户接管 -> 停止恢复且 user_takeover=1 与 last_user_takeover=1 一致落库 ──
        st = _new_store(td, 'r618')
        try:
            _enable_m2(st.db)
            st.put('原聊618', [['m618-0', 'other', '甲', '原', None]], mode='history')
            r0 = st.last_room_id
            st.put('目标618', [['m618-t0', 'other', '乙', '基线', None]], mode='history')
            DS.discover(st.db, _probe_payload([('目标618', '新1', 1, '10:05')]), 'session_list', current_room='原聊618')
            ins = lambda: {'ok': True, 'idle_seconds': 40.0, 'keyboard_idle_seconds': 40.0, 'scroll_idle_seconds': 40.0, 'mouse_x': 100.0, 'mouse_y': 100.0, 'frontmost_bundle_id': 'com.alibaba.DingTalkMac', 'app_active': True}
            def _sel_takeover_on_restore(title, synthetic_context=None):
                if title == '原聊618':
                    return {'ok': False, 'reason': 'user_mouse_activity_before_click'}
                return {'ok': True, 'method': 'mouse_click', 'saved_mouse_x': 100.0, 'saved_mouse_y': 100.0}
            rd = lambda: ('目标618', [['m618-t0', 'other', '乙', '基线', None], ['m618-t1', 'other', '乙', '新1', None]], None, {})
            rep = AS.execute_pending_sync_cycle(st, '原聊618', origin_room_id=r0, inspect_fn=ins, select_fn=_sel_takeover_on_restore, read_page_fn=rd, reconcile_fn=DS.reconcile_discovery, lock_path=Path(td)/'r618.lock')
            assert rep['restored_origin'] is False and rep['aborted_by_user'] is True
            b_tk = st.db.execute("SELECT last_user_takeover, last_restore_verified FROM session_sync_batches ORDER BY id DESC LIMIT 1").fetchone()
            a_tk = st.db.execute("SELECT user_takeover, restore_verified FROM session_sync_attempts ORDER BY id DESC LIMIT 1").fetchone()
            assert b_tk == (1, 0) and a_tk == (1, 0), f"takeover audit mismatch: batch={b_tk}, att={a_tk}"
            rec('R618', '[模拟端到端测试]', 'PASS', "恢复阶段捕获user_mouse_activity_before_click立即停止，batch.last_user_takeover=1与attempt.user_takeover=1完全一致")
        finally:
            st.close()

        # ── R619, R620, R621: 跨屏快照无重叠(2张) / 三张中间断层 / 补齐桥接页可靠关闭 ──
        t, _ = _new_tl(td, 'r619_621.sqlite3')
        try:
            rid, rh = _seed_dm_base(t.db, '快照连续室')
            with t.db:
                bid = AS.record_incoming_batch(t.db, 1, rid, rh, '快照连续室', 3, DS.h('m3'), 'm3', now_ts=100)
            _add_ev(t.db, 101, rid, 1, 'other', 'm1', 8)
            _add_ev(t.db, 102, rid, 1, 'other', 'm2', 9)
            _add_ev(t.db, 103, rid, 1, 'other', 'm3', 10)
            # R619: Snap A=[100,101], Snap B=[102,103] -> ZERO overlap!
            _add_snap(t.db, 1, rid, 'snapA', [100, 101])
            _add_snap(t.db, 2, rid, 'snapB', [102, 103])
            with t.db:
                r19 = AS.evaluate_batch_integrity(t.db, bid, room_id=rid, tail_preview_matched=True)
            assert r19['ok'] is False and r19['integrity_status'] == 'snapshot_gap' and r19['need_scroll_up'] is True
            rec('R619', '[隔离测试]', 'PASS', f"两张无重叠快照(A=[100,101],B=[102,103])即使position连续也精准识别断层(status={r19['integrity_status']})")

            # R620: Add 3rd snapshot C=[103,104] (overlap with B, still disjoint from A!)
            _add_ev(t.db, 104, rid, 1, 'other', 'm4', 11)
            _add_snap(t.db, 3, rid, 'snapC', [103, 104])
            with t.db:
                r20 = AS.evaluate_batch_integrity(t.db, bid, room_id=rid, tail_preview_matched=True)
            assert r20['ok'] is False and r20['integrity_status'] == 'snapshot_gap'
            rec('R620', '[隔离测试]', 'PASS', f"三张快照中间断层(A与B-C无重叠)准确维持snapshot_gap等待桥接页")

            # R621: Add bridging snapshot D=[101,102] -> BFS links A -> D -> B -> C -> complete_verified!
            _add_snap(t.db, 4, rid, 'snapBridge', [101, 102])
            with t.db:
                r21 = AS.evaluate_batch_integrity(t.db, bid, room_id=rid, tail_preview_matched=True)
            assert r21['ok'] is True and r21['integrity_status'] == 'complete_verified' and r21['snapshot_bridge_verified'] is True
            rec('R621', '[隔离测试]', 'PASS', "补充桥接快照D=[101,102]后BFS连通全链(A-D-B-C)，缺口可靠关闭为complete_verified")
        finally:
            t.db.close()

        # ── R622: 正式库副本第10批(Room 10, 12条真实消息)保持完整无回归 ──
        if OFFICIAL_DB.is_file():
            odb, _ = _copy_official(td, 'r622.sqlite3')
            try:
                AS.ensure_tables(odb)
                with odb:
                    r10 = AS.evaluate_batch_integrity(odb, 10, room_id=10, tail_preview_matched=True)
                assert r10['ok'] is True and r10['integrity_status'] == 'complete_verified' and r10['fetched_other_count'] == 12
                rec('R622', '[正式库副本测试]', 'PASS', f"正式库第10批12条真实消息在新BFS快照链与多阶段未读逻辑下保持complete_verified(snap={r10['snapshot_bridge_verified']})")
            finally:
                odb.close()

        # ── R623: 连续22条跨屏消息 -> 完整、正确顺序、无重复 ──
        st = _new_store(td, 'r623')
        try:
            _enable_m2(st.db)
            st.put('原聊623', [['m623-o', 'other', '甲', '原', None]], mode='history')
            r0 = st.last_room_id
            base23 = [['m623-0', 'other', '乙', '基线0', None]]
            st.put('超长群623', base23, mode='history')
            r_t = st.last_room_id
            DS.discover(st.db, _probe_payload([('超长群623', '第22条', 22, '10:22')]), 'session_list', current_room='原聊623')
            msgs22 = [[f'm623-{i}', 'other', '乙', f'第{i}条', None] for i in range(1, 23)]
            p_bot = msgs22[14:]          # 15..22
            p_mid = msgs22[6:16]         # 7..16 (overlaps 15..16)
            p_top = base23 + msgs22[:8]  # 0..8 (overlaps 7..8 and base 0!)
            cur = {'t': '原聊623', 'u': 0}
            ins = lambda: {'ok': True, 'idle_seconds': 40.0, 'keyboard_idle_seconds': 40.0, 'scroll_idle_seconds': 40.0, 'mouse_x': 100.0, 'mouse_y': 100.0, 'frontmost_bundle_id': 'com.alibaba.DingTalkMac', 'app_active': True}
            sel = lambda title, synthetic_context=None: (cur.update(t=title) or {'ok': True, 'method': 'mouse_click', 'saved_mouse_x': 100.0, 'saved_mouse_y': 100.0})
            rd = lambda: ('超长群623', p_bot, None, {}) if cur['t'] == '超长群623' else ('原聊623', [['m623-o', 'other', '甲', '原', None]], None, {})
            def _up(t):
                cur['u'] += 1
                return (t, p_mid if cur['u'] == 1 else p_top, None, {})
            rep = AS.execute_pending_sync_cycle(st, '原聊623', origin_room_id=r0, inspect_fn=ins, select_fn=sel, read_page_fn=rd, scroll_up_fn=_up, scroll_down_fn=lambda t: (t, p_bot, None, {}), reconcile_fn=DS.reconcile_discovery, lock_path=Path(td)/'r623.lock')
            assert rep['processed'][0]['ok'] is True and rep['processed'][0]['fetched_other'] == 22 and rep['processed'][0]['steps_up'] == 2
            bodies = [r[0] for r in st.db.execute("SELECT body FROM context_events WHERE room=? ORDER BY position", (r_t,)).fetchall()]
            assert bodies == ['基线0'] + [f'第{i}条' for i in range(1, 23)]
            rec('R623', '[模拟端到端测试]', 'PASS', "22条跨3屏连续来信自动上翻2步无缝桥接(BFS快照链通过)，23条顺序100%准确无重复")
        finally:
            st.close()

        # ── R624: 同一联系人私聊及群聊 -> 可靠归集、隐私范围正确 ──
        st = _new_store(td, 'r624')
        try:
            ev_d = [{'key': 'm624-d', 'direction': 'other', 'sender': '周工', 'sender_type': 'human', 'sender_source': 'header_name', 'stable_user_id': 'uid_zhou_624', 'path': 'structured'}]
            st.put('周工', [['m624-d', 'other', '周工', '[私密]个人内部底价3万', None]], evidence=ev_d, mode='history', room_meta={'room_kind_hint': 'direct', 'direct_signals': ['dom_class:single-chat']})
            ev_g = [{'key': 'm624-g', 'direction': 'other', 'sender': '周工', 'sender_type': 'human', 'sender_source': 'header_name', 'stable_user_id': 'uid_zhou_624', 'path': 'structured'}]
            st.put('客户群624', [['m624-g', 'other', '周工', '群里看下方案', None]], evidence=ev_g, mode='history', room_meta={'room_kind_hint': 'group', 'group_signals': ['dom_class:group-chat']})
            rg = st.last_room_id
            pids = [r[0] for r in st.db.execute("SELECT DISTINCT person FROM identities WHERE label='周工' AND person IS NOT NULL").fetchall()]
            assert len(pids) == 1
            bg = AI.assemble_ai_context(st.db, room_id=rg, mode='reply_draft', depth=10, cross_room=True)
            assert bg['ok'] is True and bg['options']['cross_room_effective'] is False and '底价3万' not in bg['payload']['user_prompt']
            rec('R624', '[隔离测试]', 'PASS', f"私聊+群聊同一人可靠归集person={pids[0]}，群对外回复严格隔离私聊底价")
        finally:
            st.close()

        # ── R625: 历史时间范围向上滚动补充 -> 不伪造精确sent_at ──
        t, _ = _new_tl(td, 'r625.sqlite3')
        try:
            # First page has 3 messages WITHOUT any visible time divider above them
            t.ingest('时间群625', [
                ['m625-2', 'other', '甲', '消息2', None],
                ['m625-3', 'other', '甲', '消息3', None],
                ['m625-4', 'other', '甲', '消息4', None],
            ], 'history')
            assert t.db.execute("SELECT count(*) FROM events WHERE time_anchor IS NOT NULL").fetchone()[0] == 0
            # Upward scroll reveals earlier date divider '2026年12月18日 10:00' + message 1 overlapping message 2!
            t.ingest('时间群625', [
                [None, 'time', '', '2026年12月18日 10:00', None],
                ['m625-1', 'other', '甲', '消息1', None],
                ['m625-2', 'other', '甲', '消息2', None],
            ], 'history_up')
            ev_t = t.db.execute("SELECT body, sent_at, time_precision, time_anchor FROM context_events ORDER BY position").fetchall()
            # All 4 messages now carry range time_anchor, AND NONE got fabricated sent_at!
            assert all(r[1] is None and r[2] == 'range' and r[3] is not None for r in ev_t), ev_t
            rec('R625', '[隔离测试]', 'PASS', "向上滚动补充历史时间分隔线后自动向后传播范围锚点至4/4条消息，sent_at全为NULL绝不伪造精确时间")
        finally:
            t.db.close()

        # ── R626: 数据库自然增长后重复迁移 -> 不依赖固定数量，幂等无损 ──
        if OFFICIAL_DB.is_file():
            odb, _ = _copy_official(td, 'r626.sqlite3')
            try:
                pre_e = odb.execute("SELECT count(*) FROM events").fetchone()[0]
                pre_b = odb.execute("SELECT count(*) FROM session_sync_batches").fetchone()[0]
                m1 = AS.migrate_historical_batches(odb)
                m2 = AS.migrate_historical_batches(odb)
                assert odb.execute('pragma integrity_check').fetchone()[0] == 'ok'
                assert len(odb.execute('pragma foreign_key_check').fetchall()) == 0
                assert odb.execute("SELECT count(*) FROM events").fetchone()[0] == pre_e
                assert odb.execute("SELECT count(*) FROM session_sync_batches").fetchone()[0] == pre_b
                assert m2 == {'superseded_linked': 0, 'cleared_stale_errors': 0, 'attempts_backfilled': 0}
                rec('R626', '[正式库副本测试]', 'PASS', f"自然增长正式库副本(events={pre_e}, batches={pre_b})重复迁移完全幂等无损")
            finally:
                odb.close()

        # ── R627: 静默读取额外窗口（模拟端到端通过；真机当前仅1主聊窗，真实额外窗标待具备条件） ──
        st = _new_store(td, 'r627')
        try:
            st.put('副窗群627', [['m627-0', 'other', '丙', '旧0', None]], mode='history')
            DS.discover(st.db, _probe_payload([('副窗群627', '副窗新2', 2, '10:30')]), 'session_list', current_room='主窗')
            sw = {'n': 0}
            rep = AS.execute_pending_sync_cycle(
                st, '主窗',
                select_fn=lambda t, synthetic_context=None: (sw.update(n=sw['n']+1) or {'ok': True}),
                reconcile_fn=DS.reconcile_discovery,
                silent_extra_windows_fn=lambda: [('副窗群627', [['m627-0', 'other', '丙', '旧0', None], ['m627-1', 'other', '丙', '副窗新1', None], ['m627-2', 'other', '丙', '副窗新2', None]], None, {'source_window': 'extra_window_silent'})],
                lock_path=Path(td)/'r627.lock',
            )
            assert sw['n'] == 0 and rep['processed'][0]['ok'] is True and rep['processed'][0]['integrity_status'] == 'complete_verified'
            rec('R627', '[模拟端到端测试 / 真实额外窗口尚未具备测试条件]', 'PASS', "模拟静默多窗零切换完整入库2条并complete_verified；真实钉钉当前无第2个独立聊天窗口，真机双窗待开副窗复验")
        finally:
            st.close()

        # ── R628: 自动补录期间收到新消息 -> 不覆盖旧批次、不遗漏新增 ──
        st = _new_store(td, 'r628')
        try:
            st.put('连发628', [['m628-0', 'other', '甲', '基线', None]], mode='history')
            r28 = st.last_room_id
            rh = DS.h('连发628')
            with st.db:
                b1 = AS.record_incoming_batch(st.db, 1, r28, rh, '连发628', 2, DS.h('新2'), '新2', now_ts=100)
                b2 = AS.record_incoming_batch(st.db, 1, r28, rh, '连发628', 4, DS.h('新4'), '新4', now_ts=105)
            assert b1 == b2
            st.put('连发628', [['m628-0', 'other', '甲', '基线', None], ['m628-1', 'other', '甲', '新1', None], ['m628-2', 'other', '甲', '新2', None]], mode='history')
            with st.db:
                r_mid = AS.evaluate_batch_integrity(st.db, b1, room_id=r28, tail_preview_matched=True)
            assert r_mid['ok'] is False and r_mid['expected_incoming_count'] == 4
            st.put('连发628', [['m628-0', 'other', '甲', '基线', None], ['m628-1', 'other', '甲', '新1', None], ['m628-2', 'other', '甲', '新2', None], ['m628-3', 'other', '甲', '新3', None], ['m628-4', 'other', '甲', '新4', None]], mode='history')
            with st.db:
                r_done = AS.evaluate_batch_integrity(st.db, b1, room_id=r28, tail_preview_matched=True)
            assert r_done['ok'] is True and r_done['fetched_other_count'] == 4
            rec('R628', '[隔离测试]', 'PASS', "补录中途新来信(2→4)复用原批次抬高expected=4，2条时不误关，4条齐备后complete_verified")
        finally:
            st.close()

        # ── R629: 多个会话同时来信 -> 分别建任务且不串聊 ──
        st = _new_store(td, 'r629')
        try:
            _enable_m2(st.db)
            st.put('主聊629', [['m629-0', 'other', '甲', '主', None]], mode='history'); r0 = st.last_room_id
            st.put('群A629', [['m629-a0', 'other', 'A', 'A0', None]], mode='history'); rA = st.last_room_id
            st.put('群B629', [['m629-b0', 'other', 'B', 'B0', None]], mode='history'); rB = st.last_room_id
            DS.discover(st.db, _probe_payload([('群A629', 'A1', 1, '10:01'), ('群B629', 'B1', 1, '10:02')]), 'session_list', current_room='主聊629')
            pages = {
                '主聊629': [['m629-0', 'other', '甲', '主', None]],
                '群A629': [['m629-a0', 'other', 'A', 'A0', None], ['m629-a1', 'other', 'A', 'A1', None]],
                '群B629': [['m629-b0', 'other', 'B', 'B0', None], ['m629-b1', 'other', 'B', 'B1', None]],
            }
            cur = {'t': '主聊629'}
            ins = lambda: {'ok': True, 'idle_seconds': 40.0, 'keyboard_idle_seconds': 40.0, 'scroll_idle_seconds': 40.0, 'mouse_x': 100.0, 'mouse_y': 100.0, 'frontmost_bundle_id': 'com.alibaba.DingTalkMac', 'app_active': True}
            sel = lambda title, synthetic_context=None: (cur.update(t=title) or {'ok': True, 'method': 'mouse_click', 'saved_mouse_x': 100.0, 'saved_mouse_y': 100.0})
            rep = AS.execute_pending_sync_cycle(st, '主聊629', origin_room_id=r0, inspect_fn=ins, select_fn=sel, read_page_fn=lambda: (cur['t'], pages[cur['t']], None, {}), reconcile_fn=DS.reconcile_discovery, lock_path=Path(td)/'r629.lock', max_tasks_per_cycle=2)
            assert len(rep['processed']) == 2 and all(p['ok'] for p in rep['processed'])
            assert {r[0] for r in st.db.execute("SELECT body FROM context_events WHERE room=?", (rA,))} == {'A0', 'A1'}
            assert {r[0] for r in st.db.execute("SELECT body FROM context_events WHERE room=?", (rB,))} == {'B0', 'B1'}
            rec('R629', '[模拟端到端测试]', 'PASS', "多会话并发来信分别建任务独立补录(群A/群B零串聊)")
        finally:
            st.close()

        # ── R630: 监听子进程重启(加载Build 4012) + chat_walk可捕获异常不杀进程 ──
        assert issubclass(CW.WindowGuardError, Exception) and not issubclass(CW.WindowGuardError, SystemExit)
        rt_dir = Path(td) / 'r630_app'
        rt_dir.mkdir(parents=True, exist_ok=True)
        for fn in ('background_sync.py', 'auto_sync.py', 'sync.py', 'room_identity.py', 'contacts.py', 'evidence.py',
                   'schema.sql', 'unified.py', 'config.py', 'discover_sessions.py', 'compatibility.py'):
            shutil.copy(V4 / fn, rt_dir / fn)
        fr = rt_dir / 'passive_reader'
        fr.write_text('#!/usr/bin/env python3\nimport json\nprint(json.dumps(["重启室630",[["m630-1","other","甲","消息1",None]],[10],None,{}],ensure_ascii=False))\n')
        fr.chmod(0o755)
        db30 = rt_dir / ('统一历史-' + hashlib.sha256('个人'.encode()).hexdigest()[:20] + '.sqlite3')
        t30 = Timeline(db30); AS.ensure_tables(t30.db); DS.ensure_tables(t30.db)
        with t30.db:
            t30.db.execute("INSERT INTO session_sync_batches(room_hash,title,first_unread_count,latest_unread_count,peak_unread_count,expected_incoming_count,batch_state,integrity_status) VALUES ('rh630','未完室',1,0,3,3,'partial_gap','count_mismatch')")
        t30.db.close()
        env30 = dict(os.environ, XINJIAN_DB_ROOT=str(rt_dir))
        p1 = subprocess.Popen([sys.executable, '-B', str(rt_dir / 'background_sync.py')], cwd=rt_dir, env=env30)
        try:
            for _ in range(30):
                hp = rt_dir / '.sync-health'
                if hp.is_file() and json.loads(hp.read_text()).get('code_build_version') == AS.CODE_BUILD_VERSION:
                    break
                time.sleep(0.25)
            p1.terminate(); p1.wait(5)
            p2 = subprocess.Popen([sys.executable, '-B', str(rt_dir / 'background_sync.py')], cwd=rt_dir, env=env30)
            try:
                h2 = {}
                for _ in range(30):
                    hp = rt_dir / '.sync-health'
                    if hp.is_file():
                        h2 = json.loads(hp.read_text())
                        if h2.get('pid') == p2.pid and h2.get('state') in ('ok', 'waiting_for_new_page'):
                            break
                    time.sleep(0.25)
                assert h2.get('code_build_version') == AS.CODE_BUILD_VERSION and h2.get('pid') == p2.pid
                c30 = sqlite3.connect(str(db30))
                row30 = c30.execute("SELECT peak_unread_count, expected_incoming_count, integrity_status FROM session_sync_batches WHERE room_hash='rh630'").fetchone()
                c30.close()
                assert row30 == (3, 3, 'count_mismatch')
                rec('R630', '[隔离测试]', 'PASS', f"监听子进程重启加载Build {h2['code_build_version']}、未完成批次(peak=3,expected=3)零丢失且WindowGuardError可捕获不退进程")
            finally:
                p2.terminate(); p2.wait(5)
        finally:
            if p1.poll() is None:
                p1.terminate(); p1.wait(5)

    failed = [r for r in RESULTS if r[2] != 'PASS']
    print(f"\n=== Phase 3 Round 6 Verification Summary: {len(RESULTS)-len(failed)}/{len(RESULTS)} PASS, {len(failed)} FAIL ===")
    if failed:
        for f in failed:
            print("FAILED:", f)
        sys.exit(1)


if __name__ == '__main__':
    run_all()

#!/usr/bin/env python3
"""Phase 3 Round 5 (Build 4011) Comprehensive 24-Test Acceptance Suite (T01-T24).

Strictly labels every test with its real execution category:
  - [隔离测试]       Isolated in-memory / temp SQLite database test
  - [模拟端到端]     Full production orchestrator with simulated DingTalk UI drivers on temp DB
  - [正式安装工作台] Installed the configured application bundle on isolated temp DB

ZERO writes to official production database! ZERO real messages sent! ZERO paid AI calls!
"""
import datetime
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
import contacts as C
import discover_sessions as DS
import room_identity as RI
from sync import Timeline, parse_time_label
from unified import Store

OFFICIAL_DB = rp_config.db_path()
INSTALLED_APP = rp_config.APP_EXEC

RESULTS = []


def rec(tid, category, status, detail):
    RESULTS.append((tid, category, status, detail))
    print(f"[{status}] {tid} {category}: {detail}")


def _mk_mem_timeline(tmp_dir, name='test.sqlite3'):
    p = Path(tmp_dir) / name
    t = Timeline(p)
    C.install(t.db)
    RI.install(t.db)
    DS.ensure_tables(t.db)
    AS.ensure_tables(t.db)
    AI.install_ai_tables(t.db)
    return t, p


def _seed_base_room_pos7(db, room_title='验收会话'):
    """Create exact GPT A01-A06 baseline: room=1, baseline_event_id=100 at position=7."""
    with db:
        db.execute("INSERT INTO conversations(id, title, source_key, kind, platform, account_id, identity_status) VALUES (1,?,?,'direct','dingtalk','default','confirmed')", (room_title, room_title))
        db.execute("INSERT INTO identities(id, room, label, sender_type, stable_user_id) VALUES (1,1,'测试联系人','human','u_test_1')")
        db.execute("INSERT INTO identities(id, room, label, sender_type) VALUES (2,1,'__self__','self')")
        # Baseline events pos 3..7 with event 100 at pos=7
        for idx, pos in enumerate(range(3, 8)):
            eid = 96 + idx
            db.execute(
                "INSERT INTO events(id, room, author, direction, body, position, source, message_key, eligible) VALUES (?,1,1,'other',?,?,'live',?,1)",
                (eid, f'历史消息_{pos}', pos, f'message-base-{pos}'),
            )
    return 1, 100, 7, 'message-base-7'


def _insert_ev(db, eid, room_id, author_id, direction, body, pos, key=None):
    with db:
        db.execute(
            "INSERT INTO events(id, room, author, direction, body, position, source, message_key, eligible) VALUES (?,?,?,?,?,?,'live',?,?)",
            (eid, room_id, author_id, direction, body, pos, key or f'message-{eid}', 1 if direction == 'other' else 0),
        )


def _create_batch(db, room_id, title, unread, base_id=100, base_pos=7, base_key='message-base-7', preview_text='末条消息'):
    rhash = DS.h(title)
    phash = DS.h(preview_text)
    with db:
        bid = db.execute(
            """INSERT INTO session_sync_batches(
                task_id, room_id, room_hash, title, first_unread_count, latest_unread_count,
                baseline_event_id, baseline_message_key, baseline_position,
                latest_preview_hash, latest_preview_text, batch_state, integrity_status
            ) VALUES (1,?,?,?,?,?,?,?,?,?,?,'open','waiting_evidence')""",
            (room_id, rhash, title, unread, unread, base_id, base_key, base_pos, phash, preview_text),
        ).lastrowid
    return bid


def _make_store(tmp_dir, name='store'):
    root = Path(tmp_dir) / name
    root.mkdir(parents=True, exist_ok=True)
    st = Store(root, '测试')
    C.install(st.db)
    RI.install(st.db)
    DS.ensure_tables(st.db)
    AS.ensure_tables(st.db)
    AI.install_ai_tables(st.db)
    return st


def _enable_mode2(db):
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
    """Build realistic AXTable session_probe payload from list of (title, preview, unread, ptime)."""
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


def _seed_room_with_msgs(st, title, msgs, room_meta=None, evs=None):
    st.put(title, msgs, evidence=evs, mode='history', room_meta=room_meta)
    return st.last_room_id


def run_all():
    with tempfile.TemporaryDirectory(prefix='r5-verify-') as td:
        # ── T01: A02 — 未读3条只获取最后1条，末条预览匹配 -> 不得完成，且 discover_sessions 不可绕过 ──
        t, _ = _mk_mem_timeline(td, 't01.sqlite3')
        try:
            rid, bid0, bpos, bkey = _seed_base_room_pos7(t.db, '会话A02')
            bid = _create_batch(t.db, rid, '会话A02', unread=3, base_id=bid0, base_pos=bpos, base_key=bkey, preview_text='第三条')
            _insert_ev(t.db, 101, rid, 1, 'other', '第三条', 8)
            with t.db:
                res = AS.evaluate_batch_integrity(t.db, bid, room_id=rid, tail_preview_matched=True)
            assert res['ok'] is False, f"A02 MUST NOT complete: {res}"
            assert res['integrity_status'] == 'count_mismatch', f"expected count_mismatch got {res}"
            assert res['batch_state'] == 'partial_gap'
            # Also ensure discover_sessions._upsert_sync_task CANNOT bypass to completed_full_body!
            rhash = DS.h('会话A02')
            with t.db:
                DS._upsert_sync_task(t.db, 'session_list', rhash, rid, '会话A02', '第三条', DS.h('第三条'), '10:02', 3, 'matched', 101, 'unique_tail_body_match')
            tst = t.db.execute("SELECT task_state FROM session_sync_tasks WHERE room_hash=?", (rhash,)).fetchone()[0]
            assert tst != 'completed_full_body', f"_upsert_sync_task bypassed batch integrity: {tst}"
            rec('T01', '[隔离测试]', 'PASS', f"A02 未读3只得1条拦截成功(integrity={res['integrity_status']}, task_state={tst})")
        finally:
            t.db.close()

        # ── T02: A03 — 原位置7，新增位置8、10（缺9）-> 正确识别缺口 ──
        t, _ = _mk_mem_timeline(td, 't02.sqlite3')
        try:
            rid, bid0, bpos, bkey = _seed_base_room_pos7(t.db, '会话A03')
            bid = _create_batch(t.db, rid, '会话A03', unread=3, base_id=bid0, base_pos=bpos, base_key=bkey)
            _insert_ev(t.db, 101, rid, 1, 'other', '消息8', 8)
            _insert_ev(t.db, 102, rid, 1, 'other', '消息10', 10)
            with t.db:
                res = AS.evaluate_batch_integrity(t.db, bid, room_id=rid, tail_preview_matched=True)
            assert res['ok'] is False and res['integrity_status'] == 'partial_gap', f"A03 failed: {res}"
            assert 9 in res['missing_positions'], f"missing pos 9 not detected: {res}"
            rec('T02', '[隔离测试]', 'PASS', f"A03 位置8/10缺9识别成功(integrity={res['integrity_status']}, missing={res['missing_positions']})")
        finally:
            t.db.close()

        # ── T03: A04 — 两条历史(pos 1,2) + 一条新消息(pos 8) -> 只统计1条新来信，且支持位置重排动态重锚 ──
        t, _ = _mk_mem_timeline(td, 't03.sqlite3')
        try:
            rid, bid0, bpos, bkey = _seed_base_room_pos7(t.db, '会话A04')
            bid = _create_batch(t.db, rid, '会话A04', unread=3, base_id=bid0, base_pos=bpos, base_key=bkey)
            _insert_ev(t.db, 101, rid, 1, 'other', '旧历史1', 1)
            _insert_ev(t.db, 102, rid, 1, 'other', '旧历史2', 2)
            _insert_ev(t.db, 103, rid, 1, 'other', '唯一新消息', 8)
            with t.db:
                res = AS.evaluate_batch_integrity(t.db, bid, room_id=rid, tail_preview_matched=True)
            assert res['ok'] is False, f"A04 MUST NOT complete: {res}"
            assert res['fetched_other_count'] == 1, f"expected 1 new incoming, got {res['fetched_other_count']}"
            assert res['history_backfill_count'] == 2, f"expected 2 history_backfill, got {res['history_backfill_count']}"
            assert res['integrity_status'] == 'count_mismatch'
            # Also test dynamic re-anchor when history insert shifts ALL positions by +2 (base pos 7 -> 9, new at 10)
            with t.db:
                t.db.execute("UPDATE events SET position=position+2 WHERE room=?", (rid,))
                res2 = AS.evaluate_batch_integrity(t.db, bid, room_id=rid, tail_preview_matched=True)
            assert res2['fetched_other_count'] == 1 and res2['ok'] is False, f"dynamic re-anchor failed: {res2}"
            rec('T03', '[隔离测试]', 'PASS', f"A04 历史2+新1仅统计新1(fetched_other=1, history=2, 动态重锚后仍准确)")
        finally:
            t.db.close()

        # ── T04: A06 — 未读0、无正文、无匹配证据 -> 不得宣布全文成功 ──
        t, _ = _mk_mem_timeline(td, 't04.sqlite3')
        try:
            rid, bid0, bpos, bkey = _seed_base_room_pos7(t.db, '会话A06')
            bid = _create_batch(t.db, rid, '会话A06', unread=0, base_id=bid0, base_pos=bpos, base_key=bkey)
            with t.db:
                res = AS.evaluate_batch_integrity(t.db, bid, room_id=rid, tail_preview_matched=False)
            assert res['ok'] is False, f"A06 MUST NOT complete: {res}"
            assert res['integrity_status'] == 'waiting_evidence' and res['batch_state'] == 'open'
            rec('T04', '[隔离测试]', 'PASS', f"A06 未读0无新消息无匹配拦截成功(integrity={res['integrity_status']})")
        finally:
            t.db.close()

        # ── T05: A01 — 连续三条消息完整获取 -> 正确完成且重复读取不重复 ──
        t, _ = _mk_mem_timeline(td, 't05.sqlite3')
        try:
            rid, bid0, bpos, bkey = _seed_base_room_pos7(t.db, '会话A01')
            bid = _create_batch(t.db, rid, '会话A01', unread=3, base_id=bid0, base_pos=bpos, base_key=bkey)
            _insert_ev(t.db, 101, rid, 1, 'other', '来信1', 8)
            _insert_ev(t.db, 102, rid, 1, 'other', '来信2', 9)
            _insert_ev(t.db, 103, rid, 1, 'other', '来信3', 10)
            with t.db:
                res = AS.evaluate_batch_integrity(t.db, bid, room_id=rid, tail_preview_matched=True)
            assert res['ok'] is True and res['integrity_status'] == 'complete_verified' and res['fetched_other_count'] == 3
            cnt1 = t.db.execute("SELECT count(*) FROM context_events WHERE room=?", (rid,)).fetchone()[0]
            # Re-ingest same 3 rows 3 times via Timeline.ingest -> 0 duplicates
            page = [
                ['message-base-7', 'other', '测试联系人', '历史消息_7', None],
                ['message-101', 'other', '测试联系人', '来信1', None],
                ['message-102', 'other', '测试联系人', '来信2', None],
                ['message-103', 'other', '测试联系人', '来信3', None],
            ]
            for _ in range(3):
                t.ingest('会话A01', page, mode='history')
            cnt2 = t.db.execute("SELECT count(*) FROM context_events WHERE room=?", (rid,)).fetchone()[0]
            assert cnt1 == cnt2, f"duplicate inserted on reread: {cnt1} -> {cnt2}"
            rec('T05', '[隔离测试]', 'PASS', f"A01 连续3条完整校验通过(complete_verified)且重读3次0重复({cnt2}条)")
        finally:
            t.db.close()

        # ── T06: A05 — 连续来信后本人主动回复 -> 不得覆盖原来信批次 ──
        t, _ = _mk_mem_timeline(td, 't06.sqlite3')
        try:
            rid, bid0, bpos, bkey = _seed_base_room_pos7(t.db, '会话A05')
            bid = _create_batch(t.db, rid, '会话A05', unread=3, base_id=bid0, base_pos=bpos, base_key=bkey)
            _insert_ev(t.db, 101, rid, 2, 'self', '我先回一句', 8)
            with t.db:
                res_self = AS.evaluate_batch_integrity(t.db, bid, room_id=rid, tail_preview_matched=True)
            assert res_self['ok'] is False and res_self['integrity_status'] == 'partial_gap'
            assert res_self['fetched_other_count'] == 0 and res_self['fetched_self_count'] == 1
            # Now add the 3 real incoming messages + verify self didn't erase batch
            _insert_ev(t.db, 102, rid, 1, 'other', '来信1', 9)
            _insert_ev(t.db, 103, rid, 1, 'other', '来信2', 10)
            _insert_ev(t.db, 104, rid, 1, 'other', '来信3', 11)
            with t.db:
                res_full = AS.evaluate_batch_integrity(t.db, bid, room_id=rid, tail_preview_matched=True)
            assert res_full['ok'] is True and res_full['fetched_other_count'] == 3 and res_full['fetched_self_count'] == 1
            rec('T06', '[隔离测试]', 'PASS', "A05 仅本人回复保持partial_gap不覆盖原批次；3条来信齐备后正确区分other=3/self=1并完成")
        finally:
            t.db.close()

        # ── T07: 非当前会话3条来信 -> 自动获取完整消息并恢复原会话(重读核实) ──
        st = _make_store(td, 't07')
        try:
            _enable_mode2(st.db)
            orig_msgs = [['m-orig-1', 'other', '甲', '原会话消息1', None]]
            tgt_base = [['m-t07-0', 'other', '乙', '基线消息0', None]]
            rid_orig = _seed_room_with_msgs(st, '原会话', orig_msgs, {'room_kind_hint': 'direct', 'header_direct_signal': True})
            rid_tgt = _seed_room_with_msgs(st, '目标会话', tgt_base, {'room_kind_hint': 'direct', 'header_direct_signal': True})
            payload = _probe_payload([('目标会话', '连续3', 3, '10:05')])
            DS.discover(st.db, payload, source='session_list', current_room='原会话')
            cur_room = {'title': '原会话'}
            tgt_full = tgt_base + [
                ['m-t07-1', 'other', '乙', '连续1', None],
                ['m-t07-2', 'other', '乙', '连续2', None],
                ['m-t07-3', 'other', '乙', '连续3', None],
            ]
            def _ins():
                return {'ok': True, 'idle_seconds': 40.0, 'keyboard_idle_seconds': 40.0, 'mouse_x': 500.0, 'mouse_y': 300.0,
                        'frontmost_bundle_id': 'com.alibaba.DingTalkMac', 'app_active': True, 'input_focused': False, 'input_has_draft': False, 'modal_active': False}
            def _sel(title, synthetic_context=None):
                cur_room['title'] = title
                return {'ok': True, 'method': 'mouse_click', 'saved_mouse_x': 500.0, 'saved_mouse_y': 300.0}
            def _rd():
                if cur_room['title'] == '目标会话':
                    return ('目标会话', tgt_full, None, {'room_kind_hint': 'direct', 'header_direct_signal': True})
                return ('原会话', orig_msgs, None, {'room_kind_hint': 'direct', 'header_direct_signal': True})
            rep = AS.execute_pending_sync_cycle(
                st, '原会话', origin_room_id=rid_orig, inspect_fn=_ins, select_fn=_sel, read_page_fn=_rd,
                reconcile_fn=DS.reconcile_discovery, lock_path=Path(td)/'t07.lock',
            )
            assert rep['processed'][0]['ok'] is True and rep['processed'][0]['fetched_other'] == 3
            assert rep['restored_origin'] is True and rep['restore_verified_by_reread'] is True
            assert cur_room['title'] == '原会话'
            rec('T07', '[模拟端到端]', 'PASS', "非当前会话3条来信自动补齐(complete_verified)并重读核实恢复原会话")
        finally:
            st.close()

        # ── T08: 非当前会话12条来信 -> 跨屏滚动补录无遗漏 ──
        st = _make_store(td, 't08')
        try:
            _enable_mode2(st.db)
            orig_msgs = [['m-o8-1', 'other', '甲', '原会话', None]]
            tgt_base = [['m-t8-0', 'other', '乙', '基线0', None]]
            rid_orig = _seed_room_with_msgs(st, '原会话8', orig_msgs)
            rid_tgt = _seed_room_with_msgs(st, '长未读群8', tgt_base)
            DS.discover(st.db, _probe_payload([('长未读群8', '第12条', 12, '10:12')]), 'session_list', current_room='原会话8')
            all_12 = [[f'm-t8-{i}', 'other', '乙', f'第{i}条', None] for i in range(1, 13)]
            bottom_page = all_12[6:]          # Only 7..12 visible initially -> pending/unbridged!
            top_page = tgt_base + all_12[:8]  # Overlaps baseline 0 AND 7..8!
            cur = {'title': '原会话8', 'scrolled': 0}
            def _ins():
                return {'ok': True, 'idle_seconds': 40.0, 'keyboard_idle_seconds': 40.0, 'mouse_x': 200.0, 'mouse_y': 200.0,
                        'frontmost_bundle_id': 'com.alibaba.DingTalkMac', 'app_active': True, 'input_has_draft': False, 'modal_active': False}
            def _sel(title, synthetic_context=None):
                cur['title'] = title
                return {'ok': True, 'method': 'mouse_click', 'saved_mouse_x': 200.0, 'saved_mouse_y': 200.0}
            def _rd():
                return ('长未读群8', bottom_page, None, {}) if cur['title'] == '长未读群8' else ('原会话8', orig_msgs, None, {})
            def _up(t):
                cur['scrolled'] += 1
                return (t, top_page, None, {})
            def _dn(t):
                return (t, bottom_page, None, {})
            rep = AS.execute_pending_sync_cycle(
                st, '原会话8', origin_room_id=rid_orig, inspect_fn=_ins, select_fn=_sel, read_page_fn=_rd,
                scroll_up_fn=_up, scroll_down_fn=_dn, reconcile_fn=DS.reconcile_discovery, lock_path=Path(td)/'t08.lock',
            )
            assert rep['processed'][0]['ok'] is True and rep['processed'][0]['fetched_other'] == 12
            assert rep['processed'][0]['steps_up'] >= 1
            cnt = st.db.execute("SELECT count(*) FROM context_events WHERE room=?", (rid_tgt,)).fetchone()[0]
            assert cnt == 13, f"expected 13 events (base+12), got {cnt}"
            rec('T08', '[模拟端到端]', 'PASS', f"12条跨屏未读自动向上滚动({rep['processed'][0]['steps_up']}步)桥接基线，完整入库12/12无遗漏")
        finally:
            st.close()

        # ── T09: 两个会话同时收到消息 -> 分别处理不串聊 ──
        st = _make_store(td, 't09')
        try:
            _enable_mode2(st.db)
            r0 = _seed_room_with_msgs(st, '主聊9', [['m9-0', 'other', '甲', '主聊基线', None]])
            rA = _seed_room_with_msgs(st, '会话A9', [['m9-a0', 'other', 'A君', 'A基线', None]])
            rB = _seed_room_with_msgs(st, '会话B9', [['m9-b0', 'other', 'B君', 'B基线', None]])
            DS.discover(st.db, _probe_payload([('会话A9', 'A新2', 2, '10:01'), ('会话B9', 'B新2', 2, '10:02')]), 'session_list', current_room='主聊9')
            pages = {
                '主聊9': [['m9-0', 'other', '甲', '主聊基线', None]],
                '会话A9': [['m9-a0', 'other', 'A君', 'A基线', None], ['m9-a1', 'other', 'A君', 'A新1', None], ['m9-a2', 'other', 'A君', 'A新2', None]],
                '会话B9': [['m9-b0', 'other', 'B君', 'B基线', None], ['m9-b1', 'other', 'B君', 'B新1', None], ['m9-b2', 'other', 'B君', 'B新2', None]],
            }
            cur = {'title': '主聊9'}
            ins = lambda: {'ok': True, 'idle_seconds': 40.0, 'keyboard_idle_seconds': 40.0, 'mouse_x': 100.0, 'mouse_y': 100.0, 'frontmost_bundle_id': 'com.alibaba.DingTalkMac', 'app_active': True, 'input_has_draft': False, 'modal_active': False}
            sel = lambda t, synthetic_context=None: (cur.update(title=t) or {'ok': True, 'method': 'mouse_click', 'saved_mouse_x': 100.0, 'saved_mouse_y': 100.0})
            rd = lambda: (cur['title'], pages[cur['title']], None, {})
            rep = AS.execute_pending_sync_cycle(st, '主聊9', origin_room_id=r0, inspect_fn=ins, select_fn=sel, read_page_fn=rd, reconcile_fn=DS.reconcile_discovery, lock_path=Path(td)/'t09.lock', max_tasks_per_cycle=2)
            assert len(rep['processed']) == 2 and all(p['ok'] for p in rep['processed'])
            ba = [r[0] for r in st.db.execute("SELECT body FROM context_events WHERE room=?", (rA,)).fetchall()]
            bb = [r[0] for r in st.db.execute("SELECT body FROM context_events WHERE room=?", (rB,)).fetchall()]
            assert 'A新2' in ba and 'B新2' not in ba and 'B新2' in bb and 'A新2' not in bb
            rec('T09', '[模拟端到端]', 'PASS', "双会话并发未读分别补录(A=3条, B=3条)，严格隔离0串聊")
        finally:
            st.close()

        # ── T10: 同名联系人及同名群聊 -> 无法确认时拒绝操作 ──
        st = _make_store(td, 't10')
        try:
            _enable_mode2(st.db)
            r0 = _seed_room_with_msgs(st, '主聊10', [['m10-0', 'other', '甲', '主聊', None]])
            _seed_room_with_msgs(st, '重名群', [['m10-g1', 'other', '张三', 'A公司群消息', None]],
                                 {'room_kind_hint': 'group', 'organization': 'A公司', 'member_count': 5},
                                 [{'stable_user_id': 'u_g1_a', 'sender': '张三'}])
            # Sidebar reports ambiguous duplicate title -> must refuse and mark identity_unconfirmed!
            DS.discover(st.db, _probe_payload([('重名群', '新消息', 1, '10:03')]), 'session_list', current_room='主聊10')
            ins = lambda: {'ok': True, 'idle_seconds': 40.0, 'keyboard_idle_seconds': 40.0, 'mouse_x': 100.0, 'mouse_y': 100.0, 'frontmost_bundle_id': 'com.alibaba.DingTalkMac', 'app_active': True, 'input_has_draft': False, 'modal_active': False}
            sel_ambig = lambda t, synthetic_context=None: {'ok': False, 'reason': 'ambiguous_duplicate_sidebar_title'}
            rep = AS.execute_pending_sync_cycle(st, '主聊10', origin_room_id=r0, inspect_fn=ins, select_fn=sel_ambig, read_page_fn=lambda: ('主聊10', [], None, {}), lock_path=Path(td)/'t10.lock')
            assert rep['processed'][0]['ok'] is False and 'ambiguous' in rep['processed'][0]['reason']
            bst = st.db.execute("SELECT batch_state, integrity_status FROM session_sync_batches ORDER BY id DESC LIMIT 1").fetchone()
            assert bst == ('identity_unconfirmed', 'identity_unconfirmed')
            # Also verify room_identity isolates distinct-org same-title group without merging
            prev = RI.preview_resolve_conversation_identity(
                st.db, '重名群', [['m10-g2', 'other', '李四', 'B公司群消息', None]],
                evidence=[{'stable_user_id': 'u_g2_b', 'sender': '李四'}],
                room_meta={'room_kind_hint': 'group', 'organization': 'B公司', 'member_count': 8},
            )
            assert prev['status'] == 'isolated', f"expected isolated for same-title distinct org: {prev}"
            rec('T10', '[隔离测试+模拟端到端]', 'PASS', f"侧栏重名拒绝点击(identity_unconfirmed)且同名异组织预检隔离({prev['reason']})")
        finally:
            st.close()

        # ── T11: 自动补录完成 -> 恢复原聊天必须通过重新读取核实（假点击返回不得算恢复成功） ──
        st = _make_store(td, 't11')
        try:
            _enable_mode2(st.db)
            r0 = _seed_room_with_msgs(st, '原聊11', [['m11-0', 'other', '甲', '原聊11消息', None]])
            r1 = _seed_room_with_msgs(st, '目标11', [['m11-t0', 'other', '乙', '基线', None]])
            DS.discover(st.db, _probe_payload([('目标11', '新1', 1, '10:05')]), 'session_list', current_room='原聊11')
            # Simulate a broken restore where select() returns ok=True BUT DingTalk stayed on 目标11!
            ins = lambda: {'ok': True, 'idle_seconds': 40.0, 'keyboard_idle_seconds': 40.0, 'mouse_x': 100.0, 'mouse_y': 100.0, 'frontmost_bundle_id': 'com.alibaba.DingTalkMac', 'app_active': True, 'input_has_draft': False, 'modal_active': False}
            sel_noop_restore = lambda t, synthetic_context=None: {'ok': True, 'method': 'mouse_click', 'saved_mouse_x': 100.0, 'saved_mouse_y': 100.0}
            rd_stuck = lambda: ('目标11', [['m11-t0', 'other', '乙', '基线', None], ['m11-t1', 'other', '乙', '新1', None]], None, {})
            rep_fake = AS.execute_pending_sync_cycle(st, '原聊11', origin_room_id=r0, inspect_fn=ins, select_fn=sel_noop_restore, read_page_fn=rd_stuck, reconcile_fn=DS.reconcile_discovery, lock_path=Path(td)/'t11.lock')
            assert rep_fake['restored_origin'] is False and rep_fake['restore_verified_by_reread'] is False
            assert 'reread_title_mismatch' in rep_fake['restore_reason']
            rec('T11', '[模拟端到端]', 'PASS', f"恢复原聊拒绝轻信点击返回(停留在目标窗时正确判restore=False:{rep_fake['restore_reason']}；真实重读一致时在T07通过)")
        finally:
            st.close()

        # ── T12: 用户原本在使用其他应用 -> 无用户接管时恢复原前台应用 ──
        st = _make_store(td, 't12')
        try:
            _enable_mode2(st.db)
            r0 = _seed_room_with_msgs(st, '原聊12', [['m12-0', 'other', '甲', '原聊12', None]])
            r1 = _seed_room_with_msgs(st, '目标12', [['m12-t0', 'other', '乙', '基线', None]])
            DS.discover(st.db, _probe_payload([('目标12', '新1', 1, '10:05')]), 'session_list', current_room='原聊12')
            state = {'title': '原聊12', 'front': 'com.apple.TextEdit', 'restored_calls': []}
            def _ins():
                return {'ok': True, 'idle_seconds': 40.0 if state['title'] == '原聊12' else 0.5,
                        'keyboard_idle_seconds': 40.0, 'mouse_x': 300.0, 'mouse_y': 400.0,
                        'frontmost_bundle_id': state['front'], 'app_active': (state['front'] == 'com.alibaba.DingTalkMac'),
                        'input_has_draft': False, 'modal_active': False}
            def _sel(t, synthetic_context=None):
                state['title'] = t
                state['front'] = 'com.alibaba.DingTalkMac'
                return {'ok': True, 'method': 'mouse_click', 'saved_mouse_x': 300.0, 'saved_mouse_y': 400.0}
            def _rd():
                if state['title'] == '目标12':
                    return ('目标12', [['m12-t0', 'other', '乙', '基线', None], ['m12-t1', 'other', '乙', '新1', None]], None, {})
                return ('原聊12', [['m12-0', 'other', '甲', '原聊12', None]], None, {})
            def _rapp(bid, synthetic_context=None):
                state['restored_calls'].append(bid)
                state['front'] = bid
                return {'ok': True, 'frontmost_bundle_id': bid}
            rep = AS.execute_pending_sync_cycle(st, '原聊12', origin_room_id=r0, inspect_fn=_ins, select_fn=_sel, read_page_fn=_rd, reconcile_fn=DS.reconcile_discovery, restore_app_fn=_rapp, lock_path=Path(td)/'t12.lock')
            assert rep['restored_origin'] is True and rep['restored_frontmost_app'] is True
            assert state['restored_calls'] == ['com.apple.TextEdit'] and state['front'] == 'com.apple.TextEdit'
            rec('T12', '[模拟端到端]', 'PASS', "原前台应用(com.apple.TextEdit)在无用户接管条件下完整恢复，且点击后不依赖min_idle=0绕过")
        finally:
            st.close()

        # ── T13: 用户中途开始操作鼠标或键盘 -> 即使在程序点击后也立即停止自动操作 ──
        cfg_t13 = {'paused': False, 'idle_threshold_sec': 25.0}
        syn = {'saved_mouse': (300.0, 400.0), 'min_kbd_idle': 25.0, 'expected_frontmost': 'com.alibaba.DingTalkMac'}
        ok_m, why_m = AS.check_operation_guards(
            {'ok': True, 'idle_seconds': 0.2, 'keyboard_idle_seconds': 35.0, 'mouse_x': 345.0, 'mouse_y': 400.0, 'frontmost_bundle_id': 'com.alibaba.DingTalkMac', 'app_active': True},
            cfg_t13, synthetic_context=syn,
        )
        ok_k, why_k = AS.check_operation_guards(
            {'ok': True, 'idle_seconds': 0.2, 'keyboard_idle_seconds': 1.2, 'mouse_x': 300.0, 'mouse_y': 400.0, 'frontmost_bundle_id': 'com.alibaba.DingTalkMac', 'app_active': True},
            cfg_t13, synthetic_context=syn,
        )
        ok_a, why_a = AS.check_operation_guards(
            {'ok': True, 'idle_seconds': 0.2, 'keyboard_idle_seconds': 35.0, 'mouse_x': 300.0, 'mouse_y': 400.0, 'frontmost_bundle_id': 'com.apple.Safari', 'app_active': False},
            cfg_t13, synthetic_context=syn,
        )
        ok_clean, _ = AS.check_operation_guards(
            {'ok': True, 'idle_seconds': 0.2, 'keyboard_idle_seconds': 35.0, 'mouse_x': 301.0, 'mouse_y': 401.0, 'frontmost_bundle_id': 'com.alibaba.DingTalkMac', 'app_active': True},
            cfg_t13, synthetic_context=syn,
        )
        assert (not ok_m and 'mouse_activity' in why_m) and (not ok_k and 'keyboard_activity' in why_k) and (not ok_a) and ok_clean
        rec('T13', '[隔离测试]', 'PASS', f"合成点击后区分真实用户活动: 移鼠标拦截({why_m}) / 按键拦截({why_k}) / 切应用拦截({why_a}) / 无干扰放行")

        # ── T14: 输入框存在未发送草稿 -> 不切换、不修改、不发送 ──
        st = _make_store(td, 't14')
        try:
            _enable_mode2(st.db)
            r0 = _seed_room_with_msgs(st, '原聊14', [['m14-0', 'other', '甲', '消息', None]])
            DS.discover(st.db, _probe_payload([('目标14', '新1', 1, '10:05')]), 'session_list', current_room='原聊14')
            clicks = {'n': 0}
            ins_draft = lambda: {'ok': True, 'idle_seconds': 99.0, 'keyboard_idle_seconds': 99.0, 'input_has_draft': True, 'app_active': True}
            sel_cnt = lambda t, synthetic_context=None: (clicks.update(n=clicks['n']+1) or {'ok': True})
            rep = AS.execute_pending_sync_cycle(st, '原聊14', origin_room_id=r0, inspect_fn=ins_draft, select_fn=sel_cnt, read_page_fn=lambda: ('原聊14', [], None, {}), lock_path=Path(td)/'t14.lock')
            assert clicks['n'] == 0 and rep['skipped_reason'] == 'unsent_draft_present' and rep['aborted_by_user'] is True
            rec('T14', '[模拟端到端]', 'PASS', "存在未发送草稿即使空闲99s也严格拦截(unsent_draft_present, clicks=0)")
        finally:
            st.close()

        # ── T15 & T16: 同一业务批次连续失败有独立重试记录+退避 -> 失败阻断AI -> 再次成功后清除当前错误保留历史审计 ──
        st = _make_store(td, 't1516')
        try:
            _enable_mode2(st.db)
            r0 = _seed_room_with_msgs(st, '原聊15', [['m15-0', 'other', '甲', '原聊', None]])
            r1 = _seed_room_with_msgs(st, '目标15', [['m15-t0', 'other', '乙', '基线', None]], {'room_kind_hint': 'direct', 'header_direct_signal': True})
            DS.discover(st.db, _probe_payload([('目标15', '新1', 1, '10:05')]), 'session_list', current_room='原聊15')
            ins = lambda: {'ok': True, 'idle_seconds': 40.0, 'keyboard_idle_seconds': 40.0, 'mouse_x': 100.0, 'mouse_y': 100.0, 'frontmost_bundle_id': 'com.alibaba.DingTalkMac', 'app_active': True, 'input_has_draft': False, 'modal_active': False}
            sel_fail = lambda t, synthetic_context=None: {'ok': False, 'reason': 'target_row_not_visible_in_sidebar'}
            t0 = 1700000000.0
            AS.execute_pending_sync_cycle(st, '原聊15', origin_room_id=r0, inspect_fn=ins, select_fn=sel_fail, read_page_fn=lambda: ('原聊15', [], None, {}), lock_path=Path(td)/'t15.lock', now_ts=t0)
            # Immediate retry within 5s must be skipped by backoff!
            rep_bo = AS.execute_pending_sync_cycle(st, '原聊15', origin_room_id=r0, inspect_fn=ins, select_fn=sel_fail, read_page_fn=lambda: ('原聊15', [], None, {}), lock_path=Path(td)/'t15.lock', now_ts=t0 + 5.0)
            assert rep_bo['skipped_reason'] == 'tasks_in_retry_backoff_or_exhausted', f"backoff didn't trigger: {rep_bo}"
            # Retry after backoff window -> fails again on SAME business batch!
            AS.execute_pending_sync_cycle(st, '原聊15', origin_room_id=r0, inspect_fn=ins, select_fn=sel_fail, read_page_fn=lambda: ('原聊15', [], None, {}), lock_path=Path(td)/'t15.lock', now_ts=t0 + 40.0)
            b_cnt = st.db.execute("SELECT count(*) FROM session_sync_batches").fetchone()[0]
            a_cnt = st.db.execute("SELECT count(*) FROM session_sync_attempts").fetchone()[0]
            assert b_cnt == 1 and a_cnt == 2, f"expected 1 batch + 2 attempts, got {b_cnt} / {a_cnt}"
            # Failed batch MUST block AI auto-reply (P0-04)!
            inc_b, inc_info = AS.has_incomplete_batch(st.db, r1)
            assert inc_b is True and inc_info['batch_state'] == 'failed', f"failed batch bypassed AI check: {inc_b} {inc_info}"
            rec('T15', '[隔离测试+模拟端到端]', 'PASS', f"连续失败复用同1业务批次+2条独立attempts记录+退避生效+失败批次阻断AI安全检查")

            # T16: Next attempt after backoff succeeds -> clears last_error, preserves all 3 attempts!
            cur = {'title': '原聊15'}
            sel_ok = lambda t, synthetic_context=None: (cur.update(title=t) or {'ok': True, 'method': 'mouse_click', 'saved_mouse_x': 100.0, 'saved_mouse_y': 100.0})
            rd_ok = lambda: ('目标15', [['m15-t0', 'other', '乙', '基线', None], ['m15-t1', 'other', '乙', '新1', None]], None, {'room_kind_hint': 'direct', 'header_direct_signal': True}) if cur['title'] == '目标15' else ('原聊15', [['m15-0', 'other', '甲', '原聊', None]], None, {})
            rep_ok = AS.execute_pending_sync_cycle(st, '原聊15', origin_room_id=r0, inspect_fn=ins, select_fn=sel_ok, read_page_fn=rd_ok, reconcile_fn=DS.reconcile_discovery, lock_path=Path(td)/'t15.lock', now_ts=t0 + 200.0)
            assert rep_ok['processed'][0]['ok'] is True
            brow = st.db.execute("SELECT batch_state, integrity_status, last_error, attempt_count FROM session_sync_batches").fetchone()
            assert brow == ('completed', 'complete_verified', None, 3), f"expected cleared error & 3 attempts: {brow}"
            atts = st.db.execute("SELECT attempt_no, ok, failure_reason FROM session_sync_attempts ORDER BY attempt_no").fetchall()
            assert len(atts) == 3 and atts[0][1] == 0 and atts[1][1] == 0 and atts[2][1] == 1
            inc_after, _ = AS.has_incomplete_batch(st.db, r1)
            assert inc_after is False
            rec('T16', '[隔离测试+模拟端到端]', 'PASS', "第3次重试成功后同批次转complete_verified并清除当前last_error，前2次失败证据完整保留在session_sync_attempts")
        finally:
            st.close()

        # ── T17: 读取或滚动时发生异常 -> 安全退出、尝试恢复并释放单任务互斥锁 ──
        st = _make_store(td, 't17')
        try:
            _enable_mode2(st.db)
            r0 = _seed_room_with_msgs(st, '原聊17', [['m17-0', 'other', '甲', '原聊', None]])
            r1 = _seed_room_with_msgs(st, '目标17', [['m17-t0', 'other', '乙', '基线', None]])
            DS.discover(st.db, _probe_payload([('目标17', '新1', 1, '10:05')]), 'session_list', current_room='原聊17')
            ins = lambda: {'ok': True, 'idle_seconds': 40.0, 'keyboard_idle_seconds': 40.0, 'mouse_x': 100.0, 'mouse_y': 100.0, 'frontmost_bundle_id': 'com.alibaba.DingTalkMac', 'app_active': True, 'input_has_draft': False, 'modal_active': False}
            sel = lambda t, synthetic_context=None: {'ok': True, 'method': 'mouse_click', 'saved_mouse_x': 100.0, 'saved_mouse_y': 100.0}
            def _boom():
                raise RuntimeError('simulated_reader_crash')
            lp = Path(td) / 't17.lock'
            rep = AS.execute_pending_sync_cycle(st, '原聊17', origin_room_id=r0, inspect_fn=ins, select_fn=sel, read_page_fn=_boom, lock_path=lp)
            assert rep['processed'][0]['ok'] is False and 'read_after_switch_failed' in rep['processed'][0]['reason']
            # Verify SingleFlightGuard lock is completely released!
            with AS.SingleFlightGuard(lock_path=lp) as acq:
                assert acq is True, "SingleFlightGuard lock leaked after exception!"
            rec('T17', '[模拟端到端]', 'PASS', "读取异常安全捕获退出、记录失败审计并完全释放SingleFlightGuard互斥锁")
        finally:
            st.close()

        # ── T18: 其他独立聊天窗口静默读取 -> 无窗口切换，实际取得正文并核验入库 ──
        st = _make_store(td, 't18')
        try:
            # Keep default mode = 'silent' (NO idle auto-switch!)
            r_extra = _seed_room_with_msgs(st, '独立窗口群', [['m18-0', 'other', '丙', '旧消息', None]])
            DS.discover(st.db, _probe_payload([('独立窗口群', '新静默2', 2, '10:08')]), 'session_list', current_room='主窗口')
            clicks = {'n': 0}
            extra_fn = lambda: [(
                '独立窗口群',
                [['m18-0', 'other', '丙', '旧消息', None], ['m18-1', 'other', '丙', '新静默1', None], ['m18-2', 'other', '丙', '新静默2', None]],
                None,
                {'source_window': 'extra_window_silent'},
            )]
            rep = AS.execute_pending_sync_cycle(
                st, '主窗口',
                select_fn=lambda t, synthetic_context=None: (clicks.update(n=clicks['n']+1) or {'ok': True}),
                reconcile_fn=DS.reconcile_discovery,
                silent_extra_windows_fn=extra_fn,
                lock_path=Path(td)/'t18.lock',
            )
            assert clicks['n'] == 0, "silent mode must NEVER switch!"
            assert rep['mode'] == 'silent' and len(rep['processed']) == 1 and rep['processed'][0]['ok'] is True
            assert rep['processed'][0]['integrity_status'] == 'complete_verified'
            cnt = st.db.execute("SELECT count(*) FROM context_events WHERE room=?", (r_extra,)).fetchone()[0]
            tst = st.db.execute("SELECT task_state FROM session_sync_tasks WHERE title='独立窗口群'").fetchone()[0]
            assert cnt == 3 and tst == 'completed_full_body'
            rec('T18', '[模拟端到端]', 'PASS', "默认silent模式通过silent_extra_windows_fn零切换读取独立窗口2条新正文并完成完整性核验")
        finally:
            st.close()

        # ── T19: 同一人在私聊和群聊发言 -> 可信身份正确归集，群聊隔离私聊隐私 ──
        st = _make_store(td, 't19')
        try:
            ev_dm = [{'key': 'm19-d1', 'direction': 'other', 'sender': '张工程师', 'sender_type': 'human', 'sender_source': 'header_name',
                      'stable_user_id': 'uid_zhang_19', 'has_avatar': True, 'avatar_url': 'https://cdn.example/av_zhang.png', 'path': 'structured'}]
            r_dm = _seed_room_with_msgs(st, '张工程师', [['m19-d1', 'other', '张工程师', '私聊[私密]底价5万', None]],
                                        {'room_kind_hint': 'direct', 'header_direct_signal': True}, ev_dm)
            ev_grp = [
                {'key': 'm19-g1', 'direction': 'other', 'sender': '张工程师', 'sender_type': 'human', 'sender_source': 'header_name',
                 'stable_user_id': 'uid_zhang_19', 'has_avatar': True, 'avatar_url': 'https://cdn.example/av_zhang.png', 'path': 'structured'},
                {'key': 'm19-g2', 'direction': 'other', 'sender': '王经理', 'sender_type': 'human', 'sender_source': 'header_name',
                 'stable_user_id': 'uid_wang_19', 'has_avatar': True, 'avatar_url': 'https://cdn.example/av_wang.png', 'path': 'structured'},
            ]
            r_grp = _seed_room_with_msgs(st, '项目协作群19', [
                ['m19-g1', 'other', '张工程师', '群里同步一下进度', None],
                ['m19-g2', 'other', '王经理', '好的收到', None],
            ], {'room_kind_hint': 'group', 'group_signals': ['multi_sender']}, ev_grp)
            pids_z = [r[0] for r in st.db.execute("SELECT DISTINCT person FROM identities WHERE label='张工程师' AND person IS NOT NULL").fetchall()]
            pids_w = [r[0] for r in st.db.execute("SELECT DISTINCT person FROM identities WHERE label='王经理' AND person IS NOT NULL").fetchall()]
            assert len(pids_z) == 1 and len(pids_w) == 1 and pids_z[0] != pids_w[0]
            # Group reply_draft MUST block cross-room DM leakage!
            b_grp = AI.assemble_ai_context(st.db, room_id=r_grp, mode='reply_draft', depth=10, cross_room=True)
            assert b_grp['ok'] is True and b_grp['options']['cross_room_effective'] is False
            assert '底价5万' not in b_grp['payload']['user_prompt']
            rec('T19', '[隔离测试]', 'PASS', f"私聊+群聊同一人自动归集为统一person({pids_z[0]})，群成员独立不混淆且群聊严格阻断私聊泄露")
        finally:
            st.close()

        # ── T20: 监听子进程重启 -> 加载新版本4011，状态恢复，未完成批次不丢失 ──
        rt_dir = Path(td) / 't20_app'
        rt_dir.mkdir(parents=True, exist_ok=True)
        for fn in ('background_sync.py', 'auto_sync.py', 'sync.py', 'room_identity.py', 'contacts.py', 'evidence.py',
                   'schema.sql', 'unified.py', 'config.py', 'discover_sessions.py', 'compatibility.py'):
            shutil.copy(V4 / fn, rt_dir / fn)
        fake_reader = rt_dir / 'passive_reader'
        fake_reader.write_text('#!/usr/bin/env python3\nimport json\nprint(json.dumps(["重启会话",[["m20-1","other","甲","重启前消息",None]],[10],None,{}],ensure_ascii=False))\n')
        fake_reader.chmod(0o755)
        db20 = rt_dir / ('统一历史-' + hashlib.sha256('个人'.encode()).hexdigest()[:20] + '.sqlite3')
        t20 = Timeline(db20)
        AS.ensure_tables(t20.db)
        DS.ensure_tables(t20.db)
        with t20.db:
            t20.db.execute("INSERT INTO session_sync_batches(room_hash,title,first_unread_count,latest_unread_count,batch_state,integrity_status) VALUES ('rh20','未完成会话',2,2,'partial_gap','count_mismatch')")
        t20.db.close()
        env20 = dict(os.environ, XINJIAN_DB_ROOT=str(rt_dir))
        p1 = subprocess.Popen([sys.executable, '-B', str(rt_dir / 'background_sync.py')], cwd=rt_dir, env=env20)
        try:
            ok1 = False
            for _ in range(30):
                hp = rt_dir / '.sync-health'
                if hp.is_file():
                    h1 = json.loads(hp.read_text())
                    if h1.get('state') in ('ok', 'waiting_for_new_page') and h1.get('code_build_version') == AS.CODE_BUILD_VERSION:
                        ok1 = True; break
                time.sleep(0.3)
            assert ok1, "worker 1 failed to reach ok with build 4011"
            p1.terminate(); p1.wait(5)
            # Restart child process
            p2 = subprocess.Popen([sys.executable, '-B', str(rt_dir / 'background_sync.py')], cwd=rt_dir, env=env20)
            try:
                ok2 = False
                for _ in range(30):
                    h2 = json.loads((rt_dir / '.sync-health').read_text())
                    if h2.get('pid') == p2.pid and h2.get('state') in ('ok', 'waiting_for_new_page') and h2.get('code_build_version') == AS.CODE_BUILD_VERSION:
                        ok2 = True; break
                    time.sleep(0.3)
                assert ok2, "restarted worker failed to recover"
                con20 = sqlite3.connect(str(db20))
                b20 = con20.execute("SELECT batch_state, integrity_status FROM session_sync_batches WHERE room_hash='rh20'").fetchone()
                con20.close()
                assert b20 == ('partial_gap', 'count_mismatch')
                rec('T20', '[隔离测试]', 'PASS', f"后台子进程终止重启恢复(build={h2['code_build_version']}, silent_wired={h2.get('silent_extra_windows_wired')})且未完成批次零丢失")
            finally:
                p2.terminate(); p2.wait(5)
        finally:
            if p1.poll() is None:
                p1.terminate(); p1.wait(5)

        # ── T21: 连续相同正文真实重复发送 -> 保留真实重复发送，静态重读不重复 ──
        t, _ = _mk_mem_timeline(td, 't21.sqlite3')
        try:
            rows_dup = [
                ['m21-1', 'other', '甲', '收到', None],
                ['m21-2', 'other', '甲', '收到', None],
            ]
            t.ingest('同文会话21', rows_dup, mode='live')
            for _ in range(3):
                t.ingest('同文会话21', rows_dup, mode='live')
            bodies = [r[0] for r in t.db.execute("SELECT body FROM context_events ORDER BY position").fetchall()]
            assert bodies == ['收到', '收到'], f"expected 2 preserved identical msgs, got {bodies}"
            rec('T21', '[隔离测试]', 'PASS', "连续两条相同正文「收到」完整保留2条，重复读取3次保持2条不误去重也不重复入库")
        finally:
            t.db.close()

        # ── T22: 自动补录途中再次收到来信 -> 不覆盖原批次，不遗漏新增 ──
        st = _make_store(td, 't22')
        try:
            r22 = _seed_room_with_msgs(st, '连发会话22', [['m22-0', 'other', '甲', '基线', None]])
            rhash = DS.h('连发会话22')
            with st.db:
                bid = AS.record_incoming_batch(st.db, 1, r22, rhash, '连发会话22', 2, DS.h('新2'), '新2')
                # Mid-sync a 3rd message arrives!
                bid2 = AS.record_incoming_batch(st.db, 1, r22, rhash, '连发会话22', 3, DS.h('新3'), '新3')
            assert bid == bid2
            hist = json.loads(st.db.execute("SELECT preview_history_json FROM session_sync_batches WHERE id=?", (bid,)).fetchone()[0])
            assert len(hist) == 2, f"previous preview erased: {hist}"
            # If only 2 fetched so far -> count_mismatch (MUST NOT close before 3rd fetched!)
            st.put('连发会话22', [['m22-0', 'other', '甲', '基线', None], ['m22-1', 'other', '甲', '新1', None], ['m22-2', 'other', '甲', '新2', None]], mode='history')
            with st.db:
                res2 = AS.evaluate_batch_integrity(st.db, bid, room_id=r22, tail_preview_matched=True)
            assert res2['ok'] is False and res2['integrity_status'] == 'count_mismatch'
            # Once 3rd message arrives -> complete_verified!
            st.put('连发会话22', [['m22-0', 'other', '甲', '基线', None], ['m22-1', 'other', '甲', '新1', None], ['m22-2', 'other', '甲', '新2', None], ['m22-3', 'other', '甲', '新3', None]], mode='history')
            with st.db:
                res3 = AS.evaluate_batch_integrity(st.db, bid, room_id=r22, tail_preview_matched=True)
            assert res3['ok'] is True and res3['fetched_other_count'] == 3
            rec('T22', '[隔离测试]', 'PASS', "补录途中新来信追加进同批次preview_history并抬高未读期望(2->3)，不覆盖旧预览也不提前关闭")
        finally:
            st.close()

        # ── T23: 历史时间标签补录 -> 不伪造精确时间，不混入正文，气泡内20:48正常保留 ──
        t, _ = _mk_mem_timeline(td, 't23.sqlite3')
        try:
            obs = datetime.datetime(2026, 12, 21, 9, 0, 0)
            p_wd = parse_time_label('星期三 下午 2:15', observed_dt=obs)
            assert p_wd['sent_at'] is None and p_wd['resolved_at'] == '2026-12-16T14:15:00' and p_wd['precision'] == 'weekday_range'
            p_yr = parse_time_label('2025年12月31日 23:55', observed_dt=obs)
            assert p_yr['sent_at'] == '2025-12-31T23:55:00' and p_yr['source'] == 'explicit_year'
            rows_t = [
                [None, 'time', '', '昨天 14:20', None],
                ['m23-1', 'other', '甲', '第一句', None],
                ['m23-2', 'other', '甲', '20:48', None],
            ]
            evs_t = [
                {'direction': 'time', 'sender_type': 'time', 'sender_source': 'time_divider'},
                {'key': 'm23-1', 'direction': 'other', 'sender': '甲', 'sender_type': 'human', 'path': 'structured'},
                {'key': 'm23-2', 'direction': 'other', 'sender': '甲', 'sender_type': 'human', 'path': 'structured'},
            ]
            t.ingest('时间会话23', rows_t, evidence=evs_t, mode='history')
            ev_rows = t.db.execute("SELECT body, sent_at, time_source, time_precision, time_anchor FROM context_events ORDER BY position").fetchall()
            assert [r[0] for r in ev_rows] == ['第一句', '20:48'], f"divider leaked or 20:48 dropped: {ev_rows}"
            # Multi-message group under divider MUST NOT fabricate exact sent_at, MUST link time_anchor!
            assert all(r[1] is None and r[4] is not None and r[3] == 'range' for r in ev_rows), f"sent_at fabricated: {ev_rows}"
            rec('T23', '[隔离测试]', 'PASS', "时间分隔线入time_anchors不混入正文，多条共享不伪造sent_at(仅anchor_range)，气泡内「20:48」完整保留")
        finally:
            t.db.close()

        # ── T24: 任务身份与实际窗口不一致 -> 入库前拦截，零正式事件写入，隔离至conversation_conflicts ──
        st = _make_store(td, 't24')
        try:
            _enable_mode2(st.db)
            r0 = _seed_room_with_msgs(st, '原聊24', [['m24-0', 'other', '甲', '原聊', None]])
            rA = _seed_room_with_msgs(st, '同名客户', [['m24-a0', 'other', '张三', 'A公司原消息', None]],
                                      {'room_kind_hint': 'direct', 'header_direct_signal': True, 'organization': 'A公司'},
                                      [{'stable_user_id': 'uid_a_24', 'sender': '张三'}])
            DS.discover(st.db, _probe_payload([('同名客户', 'B公司新消息', 1, '10:09')]), 'session_list', current_room='原聊24')
            ev_before = st.db.execute("SELECT count(*) FROM events").fetchone()[0]
            conv_before = st.db.execute("SELECT count(*) FROM conversations").fetchone()[0]
            cur = {'title': '原聊24'}
            ins = lambda: {'ok': True, 'idle_seconds': 40.0, 'keyboard_idle_seconds': 40.0, 'mouse_x': 100.0, 'mouse_y': 100.0, 'frontmost_bundle_id': 'com.alibaba.DingTalkMac', 'app_active': True, 'input_has_draft': False, 'modal_active': False}
            sel = lambda t, synthetic_context=None: (cur.update(title=t) or {'ok': True, 'method': 'mouse_click', 'saved_mouse_x': 100.0, 'saved_mouse_y': 100.0})
            def _rd_mismatch():
                if cur['title'] == '同名客户':
                    # Opened window actually belongs to B公司 / uid_b_24 -> contradicts expected room rA!
                    return ('同名客户', [['m24-b1', 'other', '张三', 'B公司新消息', None]],
                            [{'stable_user_id': 'uid_b_24', 'sender': '张三'}],
                            {'room_kind_hint': 'direct', 'header_direct_signal': True, 'organization': 'B公司'})
                return ('原聊24', [['m24-0', 'other', '甲', '原聊', None]], None, {})
            rep = AS.execute_pending_sync_cycle(st, '原聊24', origin_room_id=r0, inspect_fn=ins, select_fn=sel, read_page_fn=_rd_mismatch, reconcile_fn=DS.reconcile_discovery, lock_path=Path(td)/'t24.lock')
            ev_after = st.db.execute("SELECT count(*) FROM events").fetchone()[0]
            conv_after = st.db.execute("SELECT count(*) FROM conversations").fetchone()[0]
            conf_cnt = st.db.execute("SELECT count(*) FROM conversation_conflicts WHERE status='open'").fetchone()[0]
            assert ev_after == ev_before and conv_after == conv_before, f"polluted formal DB! ev {ev_before}->{ev_after}, conv {conv_before}->{conv_after}"
            assert conf_cnt >= 1 and rep['processed'][0]['ok'] is False and 'pre_write_identity' in rep['processed'][0]['reason']
            rec('T24', '[模拟端到端]', 'PASS', f"入库前身份不一致成功拦截({rep['processed'][0]['reason']})，正式库events/conversations零写入，隔离conflicts={conf_cnt}")
        finally:
            st.close()

        # ── Extra P1-04 & Migration Drill on Isolated Copy of Official DB (Dynamic Baseline, Idempotent!) ──
        if OFFICIAL_DB.is_file():
            copy_db = Path(td) / 'official_copy.sqlite3'
            src = sqlite3.connect(f'file:{OFFICIAL_DB}?mode=ro', uri=True)
            dst = sqlite3.connect(str(copy_db))
            src.backup(dst)
            src.close()
            pre_ev = dst.execute("SELECT count(*) FROM events").fetchone()[0]
            pre_b = dst.execute("SELECT count(*) FROM session_sync_batches").fetchone()[0]
            mig1 = AS.migrate_historical_batches(dst)
            mig2 = AS.migrate_historical_batches(dst)
            ic = dst.execute('pragma integrity_check').fetchone()[0]
            fk = len(dst.execute('pragma foreign_key_check').fetchall())
            post_ev = dst.execute("SELECT count(*) FROM events").fetchone()[0]
            tot_b = dst.execute("SELECT count(*) FROM session_sync_batches").fetchone()[0]
            sup_b = dst.execute("SELECT count(*) FROM session_sync_batches WHERE superseded_by_batch_id IS NOT NULL").fetchone()[0]
            b7_err = dst.execute("SELECT last_error, integrity_status FROM session_sync_batches WHERE id=7").fetchone()
            att_cnt = dst.execute("SELECT count(*) FROM session_sync_attempts").fetchone()[0]
            dst.close()
            assert ic == 'ok' and fk == 0 and post_ev == pre_ev and tot_b == pre_b
            assert sup_b >= 6 and b7_err == (None, 'complete_verified') and att_cnt >= 8
            assert mig2 == {'superseded_linked': 0, 'cleared_stale_errors': 0, 'attempts_backfilled': 0}, f"migration not idempotent: {mig2}"
            rec('MIG', '[正式库隔离副本迁移演练]', 'PASS', f"动态基线({tot_b}批/events={post_ev})0删除、重复迁移完全幂等(superseded={sup_b}, attempts={att_cnt}, integrity=ok, fk=0)")

        # ── Extra P1-04 Bot Streaming Revision Guard ──
        t, _ = _mk_mem_timeline(td, 'p104_bot.sqlite3')
        try:
            with t.db:
                t.db.execute("INSERT INTO conversations(id,title,source_key,kind,kind_confidence,platform,account_id,identity_status) VALUES (1,'机器人测试','机器人测试','direct','confirmed','dingtalk','default','confirmed')")
                t.db.execute("INSERT INTO people(id,name,display_name,kind,identity_status,platform,account_id) VALUES (2,'AI小钉','AI小钉','bot','confirmed','dingtalk','default')")
                t.db.execute("INSERT INTO identities(id,room,label,sender_type,person) VALUES (1,1,'AI小钉','bot',2)")
                t.db.execute("INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible) VALUES (1,1,1,'other','正在思考中...',0,'live','mb-1',1)")
                t.db.execute("INSERT INTO revisions(event_id,room,old_body,new_body,reason) VALUES (1,1,'正在思考','正在思考中...','streaming')")
            b_bot = AI.assemble_ai_context(t.db, room_id=1, mode='reply_draft', depth=0)
            v_bot = AI.validate_ai_output('收到', context_bundle=b_bot)
            codes = [i['code'] for i in v_bot['issues']]
            assert 'bot_streaming_updating' in codes and v_bot['allow_auto_send'] is False
            rec('P104', '[隔离测试]', 'PASS', f"机器人动态修订流式更新拦截生效(codes={codes}, allow_auto_send=False)")
        finally:
            t.db.close()

    failed = [r for r in RESULTS if r[2] != 'PASS']
    print(f"\n=== Phase 3 Round 5 Verification Summary: {len(RESULTS)-len(failed)}/{len(RESULTS)} PASS, {len(failed)} FAIL ===")
    if failed:
        for f in failed:
            print("FAILED:", f)
        sys.exit(1)


if __name__ == '__main__':
    run_all()

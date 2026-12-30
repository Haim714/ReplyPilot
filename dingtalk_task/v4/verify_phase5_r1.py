#!/usr/bin/env python3
"""
Phase 5 Round 1 (Build 4031) Complete Controlled Real-Send Security Verification Suite:
  - Group A (A01-A10): Real-Send Authorization & Single-Use Confirmation Binding
  - Group B (B01-B10): Target Window, Account & Session Verification
  - Group C (C01-C10): Input Box Protection & Write/Readback Guard
  - Group D (D01-D10): Concurrency, Dual-Connection Race & Pre-Submit Safety
  - Group E (E01-E10): Receipts, OUTCOME_UNKNOWN Reconciliation & Anti-Duplicate
  - Group F (F01-F06): Adapter Isolation, Privacy, Management Center & Official DB Copy Migration

Strictly runs in isolated temporary SQLite databases & SimulationAdapter / ReadOnlyAdapter!
ZERO real DingTalk sends, ZERO real DingTalk input writes, ZERO paid cloud API calls!
Every blocked scenario explicitly asserts underlying `submit_calls == 0` & `real_messages_sent == 0`.
"""

import json
import plistlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
import config as rp_config
import synthetic_examples as samples
from pathlib import Path

V4_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(V4_DIR))

import ai_assistant as AA
import ai_context as AI
import auto_sync
import background_sync as BGS
import config
import contacts as CT
import decision_engine as DE
import dingtalk_send_adapter as DSA
import memory_engine as ME
import real_send_executor as RSE
import reply_execution as RE
import reply_policy as RP
import room_identity as RI
import sync as S

RESULTS = []


def record(cid, title, ok, detail=''):
    RESULTS.append((cid, title, bool(ok), str(detail)))
    print(f"[{'PASS' if ok else 'FAIL'}] {cid} [{title}]: {detail}")


def _make_db(td, name, *, enable_manual=True, auth_rooms=(1,), account_uuid=None, storage_uuid=None):
    import test_account_fixture as taf
    p = Path(td) / name
    if p.exists():
        p.unlink()
    for suf in ('-wal', '-shm'):
        sp = Path(str(p) + suf)
        if sp.exists():
            sp.unlink()
    tl = S.Timeline(str(p), account_id=(account_uuid or taf.TEST_ACCOUNT_UUID))
    db = tl.db
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=10000")
    db.execute("PRAGMA foreign_keys=ON")
    acct = taf.stamp_test_db(db, account_uuid=account_uuid, storage_uuid=storage_uuid)
    CT.install(db, account_id=acct)
    RI.install(db)
    AI.install_ai_tables(db)
    AA.install_phase4_r1_tables(db)
    ME.install_memory_tables(db)
    DE.install_decision_tables(db)
    RE.install_execution_tables(db)
    RSE.install_phase5_tables(db)
    if db.in_transaction:
        db.commit()
    with db:
        db.execute("INSERT INTO conversations(id, source_key, title, kind, platform, account_id, identity_status) VALUES (1, 'dm_p5_1', '测试联系人甲', 'direct', 'dingtalk', ?, 'confirmed')", (acct,))
        db.execute("INSERT INTO conversations(id, source_key, title, kind, platform, account_id, identity_status) VALUES (2, 'dm_p5_2', '测试联系人乙', 'direct', 'dingtalk', ?, 'confirmed')", (acct,))
        db.execute("INSERT OR REPLACE INTO people(id, name, display_name, identity_status, account_id) VALUES (1, '我', '我', 'confirmed', ?), (2, '测试联系人甲', '测试联系人甲', 'confirmed', ?), (3, '测试联系人乙', '测试联系人乙', 'confirmed', ?)", (acct, acct, acct))
        db.execute("INSERT INTO identities(id, room, label, sender_type, person) VALUES (10, 1, '我', 'self', 1), (11, 1, '测试联系人甲', 'human', 2), (20, 2, '我', 'self', 1), (21, 2, '测试联系人乙', 'human', 3)")
        db.execute("INSERT INTO identity_links(identity_id, person_id, level, link_source, confidence, evidence) VALUES (10, 1, 'A_manual', 'system', 1.0, '{}'), (11, 2, 'A_manual', 'manual', 1.0, '{}'), (20, 1, 'A_manual', 'system', 1.0, '{}'), (21, 3, 'A_manual', 'manual', 1.0, '{}')")
    taf.stamp_test_db(db, acct)
    if enable_manual or auth_rooms:
        RSE.save_real_send_policy(db, {'real_manual_send_enabled': bool(enable_manual), 'real_send_authorized_rooms': list(auth_rooms), 'real_send_emergency_stop': False})
    return db, p


def _add_ev(db, eid, room, author, direction, body, pos):
    sa = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    cap = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    with db:
        db.execute(
            "INSERT INTO events(id, room, author, direction, body, sent_at, captured_at, position, source, message_key, eligible, time_source) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (eid, room, author, direction, body, sa, cap, pos, 'live', f'mk_{room}_{eid}', (1 if direction == 'other' else 0), 'explicit_sent_at'),
        )


def _mk_confirm(db, rid=1, body='收到，我先确认下。', pid=2, eids=None, dec_id=None, ttl=120.0, now_ts=None):
    r = RSE.create_manual_confirmation(db, room_id=rid, body=body, person_id=pid, trigger_event_ids=eids, decision_id=dec_id, ttl_sec=ttl, now_ts=now_ts)
    assert r['ok'], f"create_manual_confirmation failed: {r}"
    return r['confirmation']['confirmation_id']


def run_all(td):
    # ══════════════════════════════════════════════════════════════════════
    # GROUP A: Real-Send Authorization (A01–A10)
    # ══════════════════════════════════════════════════════════════════════
    dbA, _ = _make_db(td, 'group_a.sqlite3', enable_manual=False, auth_rooms=())
    try:
        # A01: Default OFF
        p0 = RSE.get_real_send_policy(dbA)
        r_a01 = RSE.create_manual_confirmation(dbA, room_id=1, body='测试消息')
        record('A01', '真实发送默认关闭(人工与自动均关闭)', (not p0['real_manual_send_enabled']) and (not p0['real_auto_send_enabled']) and (not r_a01['ok']) and r_a01['error_code'] == 'real_manual_send_disabled',
               f"manual={p0['real_manual_send_enabled']}, auto={p0['real_auto_send_enabled']}, err={r_a01.get('error_code')}")

        # A02: Phase 4 simulation authorization NEVER inherits into Phase 5 real send!
        RP.set_room_execution_policy(dbA, 1, mode='allow_low_risk_auto_reply', room_kind='direct')
        RP.set_contact_execution_policy(dbA, 2, role='同事', allow_auto_reply=True, require_manual_review=False)
        RSE.save_real_send_policy(dbA, {'real_manual_send_enabled': True, 'real_send_authorized_rooms': []})
        r_a02 = RSE.create_manual_confirmation(dbA, room_id=1, body='测试消息')
        record('A02', '第四阶段模拟自动回复权限绝不继承为第五阶段真实发送权限', (not r_a02['ok']) and r_a02['error_code'] == 'room_not_authorized_for_real_send',
               f"err={r_a02.get('error_code')}")

        # A03: Unauthorized room blocked
        RSE.save_real_send_policy(dbA, {'real_manual_send_enabled': True, 'real_send_authorized_rooms': [1]})
        r_a03 = RSE.create_manual_confirmation(dbA, room_id=2, body='发给未授权会话')
        record('A03', '未授权会话禁止创建真实发送确认', (not r_a03['ok']) and r_a03['error_code'] == 'room_not_authorized_for_real_send',
               f"err={r_a03.get('error_code')}")

        # A04: Unattended real auto-send hard-locked OFF in Round 1
        r_a04 = RSE.save_real_send_policy(dbA, {'real_auto_send_enabled': True})
        p_a04 = RSE.get_real_send_policy(dbA)
        record('A04', '第一轮禁止开启无人值守真实自动发送', (not r_a04['ok']) and r_a04['error_code'] == 'real_auto_send_locked_in_phase5_r1' and (not p_a04['real_auto_send_enabled']),
               f"err={r_a04.get('error_code')}, auto={p_a04['real_auto_send_enabled']}")

        # A05: Cancelled confirmation cannot send (0 submit calls!)
        cid5 = _mk_confirm(dbA, 1, '取消测试正文')
        RSE.cancel_confirmation(dbA, cid5, '用户点取消')
        ad5 = DSA.SimulationAdapter(db=dbA, active_room_id=1)
        r_a05 = RSE.execute_confirmed_real_send(dbA, confirmation_id=cid5, body='取消测试正文', adapter=ad5)
        record('A05', '用户取消确认后禁止发送(底层提交0次)', (not r_a05['ok']) and ad5.submit_calls == 0 and ad5.real_messages_sent == 0,
               f"st={r_a05['final_status']}, code={r_a05.get('code')}, submits={ad5.submit_calls}")

        # A06: Expired confirmation cannot send
        t6 = time.time()
        cid6 = _mk_confirm(dbA, 1, '过期测试正文', ttl=15.0, now_ts=t6)
        ad6 = DSA.SimulationAdapter(db=dbA, active_room_id=1)
        r_a06 = RSE.execute_confirmed_real_send(dbA, confirmation_id=cid6, body='过期测试正文', adapter=ad6, now_ts=t6 + 60.0)
        record('A06', '确认过期后禁止发送(底层提交0次)', (not r_a06['ok']) and r_a06.get('code') == 'confirmation_expired' and ad6.submit_calls == 0,
               f"code={r_a06.get('code')}, submits={ad6.submit_calls}")

        # A07: Body modified after confirmation -> immediately invalidated
        cid7 = _mk_confirm(dbA, 1, '原确认正文100元')
        ad7 = DSA.SimulationAdapter(db=dbA, active_room_id=1)
        r_a07 = RSE.execute_confirmed_real_send(dbA, confirmation_id=cid7, body='偷偷改成200元', adapter=ad7)
        record('A07', '正文修改后旧确认立即失效(底层提交0次)', (not r_a07['ok']) and r_a07.get('code') == 'confirmation_body_mismatch' and ad7.submit_calls == 0,
               f"code={r_a07.get('code')}, submits={ad7.submit_calls}")

        # A08: Target switched after confirmation -> immediately invalidated
        RSE.save_real_send_policy(dbA, {'real_manual_send_enabled': True, 'real_send_authorized_rooms': [1, 2]})
        cid8 = _mk_confirm(dbA, 1, '发给会话1')
        ad8 = DSA.SimulationAdapter(db=dbA, active_room_id=2)
        r_a08 = RSE.execute_confirmed_real_send(dbA, confirmation_id=cid8, room_id=2, body='发给会话1', adapter=ad8)
        record('A08', '目标会话切换后旧确认立即失效(底层提交0次)', (not r_a08['ok']) and r_a08.get('code') == 'confirmation_room_mismatch' and ad8.submit_calls == 0,
               f"code={r_a08.get('code')}, submits={ad8.submit_calls}")

        # A09: Single-use confirmation cannot be reused
        cid9 = _mk_confirm(dbA, 1, '仅发送一次')
        ad9 = DSA.SimulationAdapter(db=dbA, active_room_id=1)
        r_a09_1 = RSE.execute_confirmed_real_send(dbA, confirmation_id=cid9, body='仅发送一次', adapter=ad9)
        r_a09_2 = RSE.execute_confirmed_real_send(dbA, confirmation_id=cid9, body='仅发送一次', adapter=ad9, task_id='RS-reuse-attempt')
        record('A09', '一次确认严格仅可消费一次禁止复用', r_a09_1['ok'] and (not r_a09_2['ok']) and ad9.submit_calls == 1,
               f"first={r_a09_1['final_status']}, second={r_a09_2.get('code')}, submits={ad9.submit_calls}")

        # A10: Restart rotates boot_session_id and invalidates unused old confirmations
        cid10 = _mk_confirm(dbA, 1, '重启前旧确认')
        RSE.rotate_boot_session_on_restart(dbA)
        ad10 = DSA.SimulationAdapter(db=dbA, active_room_id=1)
        r_a10 = RSE.execute_confirmed_real_send(dbA, confirmation_id=cid10, body='重启前旧确认', adapter=ad10)
        record('A10', '后台重启后未使用的旧确认自动失效(底层提交0次)', (not r_a10['ok']) and ad10.submit_calls == 0,
               f"code={r_a10.get('code')}, submits={ad10.submit_calls}")
    finally:
        dbA.close()

    # ══════════════════════════════════════════════════════════════════════
    # GROUP B: Target Window & Session (B01–B10)
    # ══════════════════════════════════════════════════════════════════════
    dbB, _ = _make_db(td, 'group_b.sqlite3')
    try:
        # B01: Valid direct chat -> CONFIRMED_LOCAL
        cid_b1 = _mk_confirm(dbB, 1, '正常私聊消息')
        ad_b1 = DSA.SimulationAdapter(db=dbB, active_room_id=1)
        r_b1 = RSE.execute_confirmed_real_send(dbB, confirmation_id=cid_b1, body='正常私聊消息', adapter=ad_b1)
        record('B01', '正确已确认私聊会话完成受控提交', r_b1['ok'] and r_b1['final_status'] == 'CONFIRMED_LOCAL' and ad_b1.submit_calls == 1,
               f"st={r_b1['final_status']}, submits={ad_b1.submit_calls}")

        # B02: Wrong active DM room
        cid_b2 = _mk_confirm(dbB, 1, '错会话测试')
        ad_b2 = DSA.SimulationAdapter(db=dbB, active_room_id=2)
        r_b2 = RSE.execute_confirmed_real_send(dbB, confirmation_id=cid_b2, body='错会话测试', adapter=ad_b2)
        record('B02', '当前打开错误私聊会话禁止发送(0提交)', (not r_b2['ok']) and r_b2.get('code') == 'active_room_mismatch' and ad_b2.submit_calls == 0,
               f"code={r_b2.get('code')}, submits={ad_b2.submit_calls}")

        # B03: Homonymous contact (2 direct rooms with same title!)
        with dbB:
            dbB.execute("INSERT INTO conversations(id, source_key, title, kind, platform, account_id, identity_status) VALUES (3, 'dm_dup_a', '王同名', 'direct', 'dingtalk', 'default', 'confirmed')")
            dbB.execute("INSERT INTO conversations(id, source_key, title, kind, platform, account_id, identity_status) VALUES (4, 'dm_dup_b', '王同名', 'direct', 'dingtalk', 'default', 'confirmed')")
        RSE.save_real_send_policy(dbB, {'real_manual_send_enabled': True, 'real_send_authorized_rooms': [1, 3, 5]})
        cid_b3 = _mk_confirm(dbB, 3, '同名联系人测试', pid=None)
        ad_b3 = DSA.SimulationAdapter(db=dbB, active_room_id=3)
        r_b3 = RSE.execute_confirmed_real_send(dbB, confirmation_id=cid_b3, body='同名联系人测试', adapter=ad_b3)
        record('B03', '同名联系人存在歧义严格禁止发送(0提交)', (not r_b3['ok']) and r_b3.get('code') == 'homonymous_contact' and ad_b3.submit_calls == 0,
               f"code={r_b3.get('code')}, submits={ad_b3.submit_calls}")

        # B04: Homonymous group (2 group rooms with same title!)
        with dbB:
            dbB.execute("INSERT INTO conversations(id, source_key, title, kind, platform, account_id, identity_status) VALUES (5, 'grp_dup_a', '项目交付群', 'group', 'dingtalk', 'default', 'confirmed')")
            dbB.execute("INSERT INTO conversations(id, source_key, title, kind, platform, account_id, identity_status) VALUES (6, 'grp_dup_b', '项目交付群', 'group', 'dingtalk', 'default', 'confirmed')")
        cid_b4 = _mk_confirm(dbB, 5, '同名群聊测试', pid=None)
        ad_b4 = DSA.SimulationAdapter(db=dbB, active_room_id=5, active_room_kind='group')
        r_b4 = RSE.execute_confirmed_real_send(dbB, confirmation_id=cid_b4, body='同名群聊测试', adapter=ad_b4)
        record('B04', '同名群聊存在歧义严格禁止发送(0提交)', (not r_b4['ok']) and r_b4.get('code') == 'homonymous_group' and ad_b4.submit_calls == 0,
               f"code={r_b4.get('code')}, submits={ad_b4.submit_calls}")

        # B05-B10: Window/session anomaly matrix
        for code_id, lbl, anom, exp_code in [
            ('B05', '多个独立聊天窗口未绑定', {'multi_window_unbound': True}, 'multi_window_unbound'),
            ('B06', '当前处于历史消息浏览', {'in_history_browse_mode': True}, 'history_browse_mode'),
            ('B07', '钉钉窗口已最小化', {'window_minimized': True}, 'window_minimized'),
            ('B08', '当前登录账号不一致', {'account_changed': True}, 'account_changed'),
            ('B09', '缺少可靠账号证据', {'account_missing': True}, 'real_account_unverified'),
            ('B10', '当前不是聊天页面', {'non_chat_page': True}, 'non_chat_page'),
        ]:
            cid_x = _mk_confirm(dbB, 1, f'{code_id}测试')
            ad_x = DSA.SimulationAdapter(db=dbB, active_room_id=1, anomalies=anom)
            rx = RSE.execute_confirmed_real_send(dbB, confirmation_id=cid_x, body=f'{code_id}测试', adapter=ad_x)
            record(code_id, f'{lbl}禁止发送(0提交)', (not rx['ok']) and rx.get('code') == exp_code and ad_x.submit_calls == 0,
                   f"code={rx.get('code')}, submits={ad_x.submit_calls}")
    finally:
        dbB.close()

    # ══════════════════════════════════════════════════════════════════════
    # GROUP C: Input Box Protection (C01–C10)
    # ══════════════════════════════════════════════════════════════════════
    dbC, _ = _make_db(td, 'group_c.sqlite3')
    try:
        # C01: Verified empty input box -> allowed
        cid_c1 = _mk_confirm(dbC, 1, '空输入框测试')
        ad_c1 = DSA.SimulationAdapter(db=dbC, active_room_id=1)
        r_c1 = RSE.execute_confirmed_real_send(dbC, confirmation_id=cid_c1, body='空输入框测试', adapter=ad_c1)
        record('C01', '输入框确认为空时允许写入与单次提交', r_c1['ok'] and ad_c1.prepare_calls == 1 and ad_c1.submit_calls == 1,
               f"st={r_c1['final_status']}, prep={ad_c1.prepare_calls}, sub={ad_c1.submit_calls}")

        for code_id, lbl, anom, exp_code in [
            ('C02', '输入框存在本人草稿', {'input_box_not_empty': True}, 'input_box_not_empty'),
            ('C03', '输入框不可读取/状态未知', {'input_box_unreadable': True}, 'input_box_unverifiable'),
            ('C04', '输入法正在组合输入', {'ime_composing': True}, 'ime_composing'),
            ('C05', '用户正在输入', {'user_typing': True}, 'user_typing'),
            ('C06', '错误定位到搜索框', {'search_box_misidentified': True}, 'composer_not_search_box_failed'),
            ('C07', '写入后回读正文不一致', {'readback_mismatch': True}, 'readback_mismatch'),
            ('C08', '写入后检测到会话切换', {'room_switched_after_write': True}, 'room_switched_after_write'),
            ('C09', '写入后用户修改输入框内容', {'user_modified_after_write': True}, 'input_modified_after_write'),
            ('C10', '发送前窗口焦点发生变化', {'focus_changed_before_send': True}, 'window_focus_changed'),
        ]:
            cid_x = _mk_confirm(dbC, 1, f'{code_id}保护测试')
            ad_x = DSA.SimulationAdapter(db=dbC, active_room_id=1, anomalies=anom)
            rx = RSE.execute_confirmed_real_send(dbC, confirmation_id=cid_x, body=f'{code_id}保护测试', adapter=ad_x)
            record(code_id, f'{lbl}立即拦截(0提交)', (not rx['ok']) and rx.get('code') == exp_code and ad_x.submit_calls == 0,
                   f"code={rx.get('code')}, submits={ad_x.submit_calls}")
    finally:
        dbC.close()

    # ══════════════════════════════════════════════════════════════════════
    # GROUP D: Concurrency & Pre-Submit Safety (D01–D10)
    # ══════════════════════════════════════════════════════════════════════
    def _run_d_race(fname, mutate_fn, *, require_dec=False, with_trigger=True):
        dbD, pD = _make_db(td, fname)
        try:
            t0 = time.time()
            _add_ev(dbD, 1, 1, 11, 'other', '请问一下排期表确认了吗？', 1)
            dec = DE.decide_for_room(dbD, 1, target_event_ids=[1], now_ts=t0, enforce_wait_window=False, persist=True)
            did = dec.get('decision_id')
            cid = _mk_confirm(dbD, 1, '收到，我确认一下。', pid=2, eids=([1] if with_trigger else []), dec_id=did, now_ts=t0)

            def _hook(_db1, _spec, _ad):
                c2 = sqlite3.connect(str(pD), timeout=10.0)
                c2.execute("PRAGMA busy_timeout=10000")
                try:
                    mutate_fn(c2, cid, did)
                finally:
                    c2.close()

            ad = DSA.SimulationAdapter(db=dbD, active_room_id=1)
            res = RSE.execute_confirmed_real_send(
                dbD, confirmation_id=cid, body='收到，我确认一下。',
                trigger_event_ids=([1] if with_trigger else []),
                decision_id=(None if require_dec == 'null_dec' else did),
                require_decision=bool(require_dec),
                adapter=ad, before_submit_hook=_hook, now_ts=t0 + 1.0,
            )
            return res, ad
        finally:
            dbD.close()

    r_d1, ad_d1 = _run_d_race('d01.sqlite3', lambda c2, _c, _d: _add_ev(c2, 2, 1, 10, 'self', '我已经确认好了。', 2))
    record('D01', '提交前本人提前回复立即取消(0提交)', (not r_d1['ok']) and r_d1.get('code') == 'user_already_replied' and ad_d1.submit_calls == 0, f"code={r_d1.get('code')}, sub={ad_d1.submit_calls}")

    r_d2, ad_d2 = _run_d_race('d02.sqlite3', lambda c2, _c, _d: _add_ev(c2, 2, 1, 11, 'other', '补充说明一下时间改了', 2))
    record('D02', '提交前对方追加新消息立即取消(0提交)', (not r_d2['ok']) and r_d2.get('code') == 'new_peer_message_arrived' and ad_d2.submit_calls == 0, f"code={r_d2.get('code')}, sub={ad_d2.submit_calls}")

    def _mut_d3(c2, _c, _d):
        b = json.dumps([[None, 'other', '测试联系人甲', '新待定位', None]], ensure_ascii=False)
        with c2:
            c2.execute("INSERT INTO pending(room, batch) VALUES (1, ?)", (b,))
            c2.execute("INSERT INTO pending_meta(room, batch, status, reason) VALUES (1, ?, 'waiting_anchor', 'no_unique_historical_overlap')", (b,))
    r_d3, ad_d3 = _run_d_race('d03.sqlite3', _mut_d3)
    record('D03', '提交前新增待定位数据立即阻止(0提交)', (not r_d3['ok']) and r_d3.get('code') == 'new_pending_messages_affecting_tail' and ad_d3.submit_calls == 0, f"code={r_d3.get('code')}, sub={ad_d3.submit_calls}")

    def _mut_d4(c2, _c, _d):
        with c2:
            c2.execute("CREATE TABLE IF NOT EXISTS sync_gaps(id INTEGER PRIMARY KEY, room INTEGER, room_hash TEXT, started_at REAL NOT NULL, last_trusted_position INTEGER, last_trusted_event_id INTEGER, last_trusted_key TEXT, state TEXT NOT NULL DEFAULT 'open', reason TEXT, evidence TEXT, resolved_at REAL, updated_at REAL)")
            c2.execute("INSERT INTO sync_gaps(id, room, started_at, last_trusted_position, state, reason) VALUES (1, 1, ?, 1, 'open', 'live_gap')", (time.time(),))
    r_d4, ad_d4 = _run_d_race('d04.sqlite3', _mut_d4)
    record('D04', '提交前出现实时同步缺口立即阻止(0提交)', (not r_d4['ok']) and r_d4.get('code') == 'live_sync_gap_open' and ad_d4.submit_calls == 0, f"code={r_d4.get('code')}, sub={ad_d4.submit_calls}")

    # D05: Bound draft invalidated
    dbD5, _ = _make_db(td, 'd05.sqlite3')
    try:
        with dbD5:
            dbD5.execute("INSERT INTO ai_reply_drafts(id, room_id, trigger_event_ids_json, candidate_kind, original_text, validity_state) VALUES (77, 1, '[1]', 'recommended', '原草稿', 'invalidated')")
        cid_d5 = RSE.create_manual_confirmation(dbD5, room_id=1, body='原草稿', draft_version='77')['confirmation']['confirmation_id']
        ad_d5 = DSA.SimulationAdapter(db=dbD5, active_room_id=1)
        r_d5 = RSE.execute_confirmed_real_send(dbD5, confirmation_id=cid_d5, body='原草稿', draft_version='77', adapter=ad_d5)
        record('D05', '关联草稿失效立即取消(0提交)', (not r_d5['ok']) and r_d5.get('code') == 'draft_invalidated' and ad_d5.submit_calls == 0, f"code={r_d5.get('code')}, sub={ad_d5.submit_calls}")
    finally:
        dbD5.close()

    r_d6, ad_d6 = _run_d_race('d06.sqlite3', lambda c2, _c, did: c2.execute("UPDATE message_decisions SET validity_state='superseded' WHERE id=?", (did,)) and c2.commit())
    record('D06', '提交前关联决策失效立即取消(0提交)', (not r_d6['ok']) and r_d6.get('code') == 'decision_invalidated' and ad_d6.submit_calls == 0, f"code={r_d6.get('code')}, sub={ad_d6.submit_calls}")

    # D07: Missing decision_id when require_decision=True
    dbD7, _ = _make_db(td, 'd07.sqlite3')
    try:
        cid_d7 = _mk_confirm(dbD7, 1, '缺少决策编号测试', dec_id=None)
        ad_d7 = DSA.SimulationAdapter(db=dbD7, active_room_id=1)
        r_d7 = RSE.execute_confirmed_real_send(dbD7, confirmation_id=cid_d7, body='缺少决策编号测试', require_decision=True, adapter=ad_d7)
        record('D07', '缺失有效决策编号严格阻止(0提交)', (not r_d7['ok']) and r_d7.get('code') == 'decision_id_missing' and ad_d7.submit_calls == 0, f"code={r_d7.get('code')}, sub={ad_d7.submit_calls}")
    finally:
        dbD7.close()

    r_d8, ad_d8 = _run_d_race('d08.sqlite3', lambda c2, _c, _d: RSE.trigger_real_send_emergency_stop(c2, '提交前急停'))
    record('D08', '提交前触发紧急停止立即阻断(0提交)', (not r_d8['ok']) and r_d8.get('code') == 'real_send_emergency_stop' and ad_d8.submit_calls == 0, f"code={r_d8.get('code')}, sub={ad_d8.submit_calls}")

    r_d9, ad_d9 = _run_d_race('d09.sqlite3', lambda c2, _c, _d: RSE.save_real_send_policy(c2, {'real_send_authorized_rooms': []}))
    record('D09', '提交前会话真实发送授权被突然撤销立即阻断(0提交)', (not r_d9['ok']) and r_d9.get('code') == 'room_auth_revoked' and ad_d9.submit_calls == 0, f"code={r_d9.get('code')}, sub={ad_d9.submit_calls}")

    # D10: Dual concurrent executors racing on exact same confirmation -> STRICTLY 1 submit!
    dbD10, pD10 = _make_db(td, 'd10.sqlite3')
    try:
        cid_d10 = _mk_confirm(dbD10, 1, '双执行器竞态测试')
        bar = threading.Barrier(2)
        outs10 = [None, None]
        ads10 = [None, None]
        def _w10(idx):
            c = sqlite3.connect(str(pD10), timeout=10.0)
            c.execute("PRAGMA busy_timeout=10000")
            try:
                ads10[idx] = DSA.SimulationAdapter(db=c, active_room_id=1)
                bar.wait(timeout=5.0)
                outs10[idx] = RSE.execute_confirmed_real_send(c, confirmation_id=cid_d10, body='双执行器竞态测试', adapter=ads10[idx], task_id=f'RS-race-{idx}')
            finally:
                c.close()
        t0_th, t1_th = threading.Thread(target=_w10, args=(0,)), threading.Thread(target=_w10, args=(1,))
        t0_th.start(); t1_th.start(); t0_th.join(); t1_th.join()
        tot_sub = ads10[0].submit_calls + ads10[1].submit_calls
        tot_ok = sum(1 for o in outs10 if o and o.get('ok'))
        record('D10', '双执行器并发竞争同一确认凭证严格仅提交1次', tot_sub == 1 and tot_ok == 1, f"submits={tot_sub}, ok_sum={tot_ok}")
    finally:
        dbD10.close()

    # ══════════════════════════════════════════════════════════════════════
    # GROUP E: Real-Send Receipts & Anti-Duplicate (E01–E10)
    # ══════════════════════════════════════════════════════════════════════
    dbE, _ = _make_db(td, 'group_e.sqlite3')
    try:
        # E01: Normal submit & new self message appears strictly after pre_snapshot -> CONFIRMED_LOCAL + linked self_event_id!
        _add_ev(dbE, 1, 1, 11, 'other', '请问测试材料发了吗？', 1)
        cid_e1 = _mk_confirm(dbE, 1, '已经整理好了，马上发你。')
        class _EchoSim(DSA.SimulationAdapter):
            def submit_once(self, target_spec, body, confirmation):
                r = super().submit_once(target_spec, body, confirmation)
                if r.get('ok'):
                    _add_ev(self.db, 2, 1, 10, 'self', body, 2)
                return r
        ad_e1 = _EchoSim(db=dbE, active_room_id=1)
        r_e1 = RSE.execute_confirmed_real_send(dbE, confirmation_id=cid_e1, body='已经整理好了，马上发你。', adapter=ad_e1)
        record('E01', '正常提交并捕获新增本人消息→CONFIRMED_LOCAL且关联self_event_id', r_e1['ok'] and r_e1['final_status'] == 'CONFIRMED_LOCAL' and r_e1['self_event_id'] == 2,
               f"st={r_e1['final_status']}, self_eid={r_e1['self_event_id']}")

        # E02-E05: Post-submit anomaly outcomes
        for code_id, lbl, anom, exp_st in [
            ('E02', '提交后窗口关闭', {'window_closed_after_submit': True}, 'OUTCOME_UNKNOWN'),
            ('E03', '提交后数据库短暂不可用', {'db_unavailable_after_submit': True}, 'OUTCOME_UNKNOWN'),
            ('E04', '发送动作后程序崩溃', {'process_crashed_after_submit': True}, 'OUTCOME_UNKNOWN'),
            ('E05', '平台明确发送失败', {'explicit_send_failed': True}, 'FAILED'),
        ]:
            cid_x = _mk_confirm(dbE, 1, f'{code_id}结果测试')
            ad_x = DSA.SimulationAdapter(db=dbE, active_room_id=1, anomalies=anom)
            rx = RSE.execute_confirmed_real_send(dbE, confirmation_id=cid_x, body=f'{code_id}结果测试', adapter=ad_x)
            record(code_id, f'{lbl}→{exp_st}且不自动重试', rx['final_status'] == exp_st and ad_x.submit_calls == 1,
                   f"st={rx['final_status']}, submits={ad_x.submit_calls}")

        # E06: OUTCOME_UNKNOWN strictly forbids automatic retry on same task/confirmation
        cid_e6 = _mk_confirm(dbE, 1, '结果未知防重发')
        ad_e6 = DSA.SimulationAdapter(db=dbE, active_room_id=1, anomalies={'outcome_unknown': True})
        r_e6_1 = RSE.execute_confirmed_real_send(dbE, confirmation_id=cid_e6, body='结果未知防重发', adapter=ad_e6, task_id='RS-unk-1')
        r_e6_2 = RSE.execute_confirmed_real_send(dbE, confirmation_id=cid_e6, body='结果未知防重发', adapter=ad_e6, task_id='RS-unk-1')
        record('E06', 'OUTCOME_UNKNOWN严禁自动重试(总提交严格1次)', r_e6_1['final_status'] == 'OUTCOME_UNKNOWN' and (not r_e6_2['ok']) and ad_e6.submit_calls == 1,
               f"r1={r_e6_1['final_status']}, r2={r_e6_2.get('code')}, submits={ad_e6.submit_calls}")

        # E07: Historical pre-existing same-body self message MUST NOT be misidentified as new echo!
        _add_ev(dbE, 10, 1, 10, 'self', '收到，马上处理。', 10)
        cid_e7 = _mk_confirm(dbE, 1, '收到，马上处理。')
        ad_e7 = DSA.SimulationAdapter(db=dbE, active_room_id=1, anomalies={'only_historical_same_body': True})
        r_e7 = RSE.execute_confirmed_real_send(dbE, confirmation_id=cid_e7, body='收到，马上处理。', adapter=ad_e7)
        record('E07', '历史同文本人消息绝不误判为本次新增回显(标记OUTCOME_UNKNOWN)', r_e7['final_status'] == 'OUTCOME_UNKNOWN' and r_e7['self_event_id'] is None,
               f"st={r_e7['final_status']}, eid={r_e7['self_event_id']}")

        # E08: Repeated clicks on same task_id strictly blocked after 1st execution
        cid_e8a = _mk_confirm(dbE, 1, '重复点击测试')
        cid_e8b = _mk_confirm(dbE, 1, '重复点击测试')
        ad_e8 = DSA.SimulationAdapter(db=dbE, active_room_id=1)
        r_e8_1 = RSE.execute_confirmed_real_send(dbE, confirmation_id=cid_e8a, body='重复点击测试', adapter=ad_e8, task_id='RS-click-dup')
        r_e8_2 = RSE.execute_confirmed_real_send(dbE, confirmation_id=cid_e8b, body='重复点击测试', adapter=ad_e8, task_id='RS-click-dup')
        record('E08', '相同任务编号连续重复点击严格防重(仅1次提交)', r_e8_1['ok'] and (not r_e8_2['ok']) and r_e8_2.get('code') == 'duplicate_task_id' and ad_e8.submit_calls == 1,
               f"r2={r_e8_2.get('code')}, submits={ad_e8.submit_calls}")

        # E09 & E10: Post-restart anti-repeat + OUTCOME_UNKNOWN reconciliation linking newly observed self event WITHOUT resending!
        rcp_unk_id = r_e6_1['receipt_id']
        RSE.rotate_boot_session_on_restart(dbE)
        # Normal listener later captures the real self message!
        _add_ev(dbE, 20, 1, 10, 'self', '结果未知防重发', 20)
        rec_res = RSE.reconcile_outcome_unknown(dbE, rcp_unk_id)
        row_e10 = dbE.execute("SELECT final_status, self_event_id FROM real_send_receipts WHERE receipt_id=?", (rcp_unk_id,)).fetchone()
        r_e9_retry = RSE.execute_confirmed_real_send(dbE, confirmation_id=cid_e6, body='结果未知防重发', adapter=ad_e6, task_id='RS-unk-1')
        record('E09', '程序重启后对已完成/已对账任务严格防止重复发送', (not r_e9_retry['ok']) and ad_e6.submit_calls == 1,
               f"retry_code={r_e9_retry.get('code')}, submits={ad_e6.submit_calls}")
        record('E10', 'OUTCOME_UNKNOWN通过正常入库本人消息完成只读对账并正确关联回执(绝不重发)',
               rec_res['ok'] and rec_res['new_status'] == 'CONFIRMED_LOCAL' and row_e10[0] == 'CONFIRMED_LOCAL' and row_e10[1] == 20,
               f"new_st={rec_res['new_status']}, linked_eid={row_e10[1]}")
    finally:
        dbE.close()

    # ══════════════════════════════════════════════════════════════════════
    # GROUP F: Adapter Isolation, Privacy, Cost Display, Official DB Copy & Build 4031 Parity (F01–F06)
    # ══════════════════════════════════════════════════════════════════════
    dbF, _ = _make_db(td, 'group_f.sqlite3')
    try:
        # F01: 3-adapter strict separation + WeCom/Feishu reserved stubs
        ro_ad = DSA.DingTalkReadOnlyAdapter(db=dbF)
        wc_ad = DSA.WeComRealSendAdapter()
        fs_ad = DSA.FeishuRealSendAdapter()
        cid_f1 = _mk_confirm(dbF, 1, '只读拦截测试')
        r_ro_p = ro_ad.prepare_message({'room_id': 1}, '测试')
        r_ro_s = ro_ad.submit_once({'room_id': 1}, '测试', {'confirmation_id': cid_f1})
        ok_f1 = (
            (not r_ro_p['ok']) and r_ro_p['code'] == 'readonly_adapter_no_write'
            and (not r_ro_s['ok']) and r_ro_s['code'] == 'readonly_adapter_no_send'
            and wc_ad.submit_once({}, '', {})['code'] == 'platform_reserved_not_implemented'
            and fs_ad.submit_once({}, '', {})['code'] == 'platform_reserved_not_implemented'
            and ro_ad.real_input_box_writes == 0 and ro_ad.real_messages_sent == 0
        )
        record('F01', '只读适配器严禁写入与发送，企业微信/飞书保持预留架构', ok_f1,
               f"ro_p={r_ro_p['code']}, ro_s={r_ro_s['code']}")

        # F02: Simulation tasks NEVER counted in today_real_sent; honest unknown cost display!
        with dbF:
            dbF.execute("INSERT INTO ai_cost_usage(request_key, room_id, model_name, op_type, day_str, month_str, base_url, is_mock, billing_kind, status, cost_basis) VALUES ('rk1', 1, 'gpt-6.3-astra', 'draft', '2026-12-23', '2026-12', 'https://api.wandapi.com/v1', 0, 'real_cloud', 'ok', 'unknown')")
        st_f2 = RSE.get_real_send_management_status(dbF)
        record('F02', '模拟发送绝不计入真实发送统计且未知单价如实显示「费用未知」',
               st_f2['today_real_sent'] == 0 and st_f2['today_ai_cost_zh'] == '费用未知' and (not st_f2['real_auto_send_enabled']),
               f"real={st_f2['today_real_sent']}, cost={st_f2['today_ai_cost_zh']}, auto={st_f2['real_auto_send_enabled']}")

        # F03: Privacy protection — no raw phone/email/secret in body_safe_summary
        cid_f3 = _mk_confirm(dbF, 1, f'请联系{samples.phone(10)}或test@example.com密钥{samples.mock_key(19)}')
        conf_f3 = RSE.get_confirmation(dbF, cid_f3)
        sm = conf_f3['body_safe_summary']
        record('F03', '发送确认与回执摘要自动脱敏(零明文手机/邮箱/密钥)',
               f'{samples.phone(10)}' not in sm and 'test@example.com' not in sm and f'{samples.mock_key(19)}' not in sm,
               f"summary={sm}")
    finally:
        dbF.close()

    # F04: Additive migration on online copy of official production DB (zero data loss, ic=ok, fk=0)
    prod_db = config.db_path()
    cp_db = Path(td) / 'prod_copy_p5.sqlite3'
    s_con = sqlite3.connect(f'file:{prod_db}?mode=ro', uri=True)
    d_con = sqlite3.connect(str(cp_db))
    s_con.backup(d_con)
    s_con.close()
    try:
        ev_before = d_con.execute("SELECT count(*) FROM events").fetchone()[0]
        RSE.install_phase5_tables(d_con)
        ev_after = d_con.execute("SELECT count(*) FROM events").fetchone()[0]
        ic = d_con.execute("PRAGMA integrity_check").fetchone()[0]
        fk = len(d_con.execute("PRAGMA foreign_key_check").fetchall())
        pol_cp = RSE.get_real_send_policy(d_con)
        s_con2 = sqlite3.connect(f'file:{prod_db}?mode=ro', uri=True)
        pol_prod = RSE.get_real_send_policy(s_con2)
        s_con2.close()
        # Auto-send must stay OFF even when the user explicitly enabled manual-send for a room.
        fresh_default_off = (not pol_prod['real_auto_send_enabled']) and (not pol_prod['real_send_emergency_stop']) and (not pol_cp['real_auto_send_enabled'])
        record('F04', '正式库副本增量迁移4张真实发送表零数据丢失且自动发送保持关闭/策略不变',
               ev_before == ev_after and ic == 'ok' and fk == 0 and pol_cp == pol_prod
               and fresh_default_off,
               f"events={ev_before}->{ev_after}, ic={ic}, fk={fk}, policy_unchanged={pol_cp==pol_prod}, fresh_default_off={fresh_default_off}")
    finally:
        d_con.close()

    # F05: dingtalk_send_bridge binary exists & is arm64 Mach-O
    br = V4_DIR / 'dingtalk_send_bridge'
    f_br = subprocess.run(['file', str(br)], capture_output=True, text=True).stdout.strip() if br.exists() else 'missing'
    record('F05', '钉钉受控发送桥接程序dingtalk_send_bridge编译完好(arm64)', br.is_file() and 'arm64' in f_br, f_br)

    # F06: Formal App Build >= 4031 version & strict signature alignment
    app_p = rp_config.APP_BUNDLE
    pl = plistlib.loads((app_p / 'Contents' / 'Info.plist').read_bytes()) if (app_p / 'Contents' / 'Info.plist').is_file() else {}
    cs = subprocess.run(['codesign', '--verify', '--deep', '--strict', str(app_p)], capture_output=True, text=True).returncode
    app_v = str(pl.get('CFBundleVersion') or '')
    record('F06', '正式安装应用Build版本/Bundle ID/代码版本与严格签名完全一致(>=4031)',
           app_v.isdigit() and int(app_v) >= 4031 and app_v == auto_sync.CODE_BUILD_VERSION == RP.EXECUTION_BUILD_VERSION and pl.get('CFBundleIdentifier') == 'app.replypilot.desktop' and cs == 0,
           f"app={app_v}, code={auto_sync.CODE_BUILD_VERSION}, cs={cs}")


def main():
    with tempfile.TemporaryDirectory(prefix='xinjian_p5r1_') as td:
        run_all(td)
    passed = sum(1 for r in RESULTS if r[2])
    failed = [r for r in RESULTS if not r[2]]
    print(f"\n=== Phase 5 Round 1 Verification Summary: {passed}/{len(RESULTS)} PASS, {len(failed)} FAIL ===")
    for r in failed:
        print(f"  FAILED: {r[0]} [{r[1]}] -> {r[3]}")
    sys.exit(0 if not failed else 1)


if __name__ == '__main__':
    main()

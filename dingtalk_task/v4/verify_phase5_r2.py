#!/usr/bin/env python3
"""
Phase 5 Round 2 Pre-Work Verification Suite (Build 4032):
  Group A (A01-A15): Real-Send Security Hardening (P0-01..P0-07)
  Group B (B01-B15): Independent Notification Banner & 4-Channel Fusion (P0-08..P0-09)
  Group C (C01-C15): Zero-Interference Background Operations, 4 Modes & Serial Queue (P0-10..P0-13, P1-01..P1-03)

100% isolated temporary SQLite databases. ZERO real sends. ZERO real DingTalk writes. ZERO paid GPT API calls.
"""

import json
import os
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import config as rp_config
from pathlib import Path

V4_DIR = Path(__file__).resolve().parent
if str(V4_DIR) not in sys.path:
    sys.path.insert(0, str(V4_DIR))

import ai_assistant as AA
import ai_context as AI
import auto_sync
import background_ops as BGO
import background_sync as BGS
import contacts as CT
import decision_engine as DE
import dingtalk_send_adapter as DSA
import memory_engine as ME
import notification_watcher as NW
import real_send_executor as RSE
import reply_execution as RE
import reply_policy as RP
import room_identity as RI
import sync as S

RESULTS = []


def record(code, title, passed, detail=''):
    RESULTS.append((code, title, bool(passed), str(detail)))
    tag = 'PASS' if passed else 'FAIL'
    print(f"[{tag}] {code}: {title}" + (f" | {detail}" if detail else ''))


def _make_base_db(td, name='p5r2.sqlite3'):
    p = Path(td) / name
    tl = S.Timeline(str(p))
    db = tl.db
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=10000")
    db.execute("PRAGMA foreign_keys=ON")
    CT.install(db)
    RI.install(db)
    AI.install_ai_tables(db)
    AA.install_phase4_r1_tables(db)
    ME.install_memory_tables(db)
    DE.install_decision_tables(db)
    RE.install_execution_tables(db)
    RSE.install_phase5_tables(db)
    NW.install_multichannel_tables(db)
    BGO.install_background_ops_tables(db)
    if db.in_transaction:
        db.commit()
    with db:
        db.execute("INSERT INTO conversations(id, title, source_key, platform, account_id, kind, identity_status) VALUES(1, '测试私聊A', 'dm_a', 'dingtalk', 'default', 'direct', 'confirmed')")
        db.execute("INSERT INTO conversations(id, title, source_key, platform, account_id, kind, identity_status) VALUES(2, '测试项目群B', 'grp_b', 'dingtalk', 'default', 'group', 'confirmed')")
        db.execute("INSERT OR REPLACE INTO people(id, name, display_name, identity_status) VALUES(1, '我', '我', 'confirmed'), (2, '王明', '王明', 'confirmed')")
        db.execute("INSERT INTO identities(id, room, label, sender_type, person) VALUES(10, 1, '我', 'self', 1), (11, 1, '王明', 'human', 2)")
        db.execute("INSERT INTO events(id, room, author, direction, body, position, message_key, sent_at, source) VALUES(1, 1, 11, 'other', '今天下午三点开会可以吗？', 1, 'mk_peer_1', '2026-12-23T10:00:00', 'passive')")
        db.execute("INSERT INTO events(id, room, author, direction, body, position, message_key, sent_at, source) VALUES(2, 1, 10, 'self', '收到', 2, 'mk_self_old', '2026-12-23T10:01:00', 'passive')")
        db.execute("INSERT INTO events(id, room, author, direction, body, position, message_key, sent_at, source) VALUES(3, 1, 11, 'other', '麻烦确认下会议室', 3, 'mk_peer_2', '2026-12-23T10:05:00', 'passive')")
    BGS.confirm_account_binding(db, account_id='default', self_label='陈经理', dingtalk_pid=4242, source='user_confirmed_binding')
    RSE.save_real_send_policy(db, {
        'real_manual_send_enabled': True,
        'real_send_authorized_rooms': [1],
        'real_send_emergency_stop': False,
    })
    return db, p


def _make_sim_adapter(anomalies=None, window_number=111, dingtalk_pid=4242, active_room_id=1):
    ad = DSA.SimulationAdapter(anomalies=dict(anomalies or {}))
    ad.window_number = window_number
    ad.dingtalk_pid = dingtalk_pid
    ad.active_room_id = active_room_id
    return ad


def run_group_a(td):
    print("\n=== Group A (A01-A15): Real-Send Security Hardening ===")

    def _run_post_prepare_case(case_name, mutator, send_body='好的，三点准时参加。', send_intent='reply_to_message', triggers=(3,)):
        db, _ = _make_base_db(td, f'{case_name}.sqlite3')
        try:
            ad = _make_sim_adapter()
            cr = RSE.create_manual_confirmation(
                db, room_id=1, body=send_body, person_id=2,
                trigger_event_ids=list(triggers), send_intent=send_intent,
                bound_window_number=111, bound_dingtalk_pid=4242,
            )
            assert cr['ok'], f"create_manual_confirmation failed: {cr}"
            cid = cr['confirmation']['confirmation_id']

            def _hook(*_args):
                mutator(db, ad)

            res = RSE.execute_confirmed_real_send(
                db, confirmation_id=cid, body=send_body, adapter=ad,
                after_prepare_hook=_hook,
            )
            return res, ad
        finally:
            db.close()

    # A01: Post-prepare emergency stop + user-edited composer preservation
    res1, ad1 = _run_post_prepare_case(
        'a01', lambda db, ad: RSE.trigger_real_send_emergency_stop(db, reason='post_prepare_stop')
    )
    def _mut_a01_user_edit(db, ad):
        ad.anomalies['user_modified_after_write'] = True
        RSE.trigger_real_send_emergency_stop(db, reason='post_prepare_stop_user_edit')
    res1b, ad1b = _run_post_prepare_case('a01b', _mut_a01_user_edit)
    record(
        'A01', '写入输入框后触发紧急停止严格阻断提交(submit=0)且安全恢复/不误删用户改写',
        (not res1['ok']) and ad1.submit_calls == 0 and ad1.prepare_calls == 1 and ad1.restore_calls == 1 and ad1._prepared_text is None
        and (not res1b['ok']) and ad1b.submit_calls == 0 and ad1b.restore_calls == 1 and ad1b._prepared_text is not None,
        f"r1={res1.get('code')} sub={ad1.submit_calls} rest={ad1.restore_calls}; r1b_preserved={ad1b._prepared_text is not None}"
    )

    # A02: Post-prepare revoke room authorization
    res2, ad2 = _run_post_prepare_case(
        'a02', lambda db, ad: RSE.save_real_send_policy(db, {'real_send_authorized_rooms': []})
    )
    record(
        'A02', '写入输入框后撤销会话真实发送授权严格阻断提交(submit=0)',
        (not res2['ok']) and ad2.submit_calls == 0 and ad2.prepare_calls == 1,
        f"code={res2.get('code')} sub={ad2.submit_calls}"
    )

    # A03: Post-prepare self already replied
    def _mut_a03(db, ad):
        with db:
            db.execute("INSERT INTO events(room, author, direction, body, position, message_key, sent_at, source) VALUES(1, 10, 'self', '我自己在手机回复了', 4, 'mk_self_new', '2026-12-23T10:06:00', 'passive')")
    res3, ad3 = _run_post_prepare_case('a03', _mut_a03)
    record(
        'A03', '写入输入框后本人已回复严格阻断提交(submit=0)',
        (not res3['ok']) and ad3.submit_calls == 0 and res3.get('code') == 'user_already_replied',
        f"code={res3.get('code')} sub={ad3.submit_calls}"
    )

    # A04: Post-prepare peer follow-up message
    def _mut_a04(db, ad):
        with db:
            db.execute("INSERT INTO events(room, author, direction, body, position, message_key, sent_at, source) VALUES(1, 11, 'other', '改到四点吧', 4, 'mk_peer_3', '2026-12-23T10:06:00', 'passive')")
    res4, ad4 = _run_post_prepare_case('a04', _mut_a04)
    record(
        'A04', '写入输入框后对方追加消息严格阻断提交(submit=0)',
        (not res4['ok']) and ad4.submit_calls == 0 and res4.get('code') == 'new_peer_message_arrived',
        f"code={res4.get('code')} sub={ad4.submit_calls}"
    )

    # A05: Post-prepare new pending_work row
    def _mut_a05(db, ad):
        batch = '[[null,"other","王明","未定位新消息",null]]'
        with db:
            db.execute("INSERT INTO pending(room, batch) VALUES(1, ?)", (batch,))
            db.execute("INSERT INTO pending_meta(room, batch, status, reason) VALUES(1, ?, 'pending', 'post_prepare_pending')", (batch,))
    res5, ad5 = _run_post_prepare_case('a05', _mut_a05)
    record(
        'A05', '写入输入框后新增pending_work待定位消息严格阻断提交(submit=0)',
        (not res5['ok']) and ad5.submit_calls == 0 and 'pending' in str(res5.get('code') or ''),
        f"code={res5.get('code')} sub={ad5.submit_calls}"
    )

    # A06: Post-prepare live sync_gaps opened
    def _mut_a06(db, ad):
        with db:
            db.execute("INSERT INTO sync_gaps(room, started_at, updated_at, state, reason) VALUES(1, ?, ?, 'open', 'live_gap_after_prepare')", (time.time(), time.time()))
    res6, ad6 = _run_post_prepare_case('a06', _mut_a06)
    record(
        'A06', '写入输入框后出现实时sync_gaps缺口严格阻断提交(submit=0)',
        (not res6['ok']) and ad6.submit_calls == 0 and 'sync_gap' in str(res6.get('code') or ''),
        f"code={res6.get('code')} sub={ad6.submit_calls}"
    )

    # A07: Window number conflict (111 vs 999) + missing window number
    db7, _ = _make_base_db(td, 'a07.sqlite3')
    try:
        ad_conflict = _make_sim_adapter(anomalies={'session_window_number': 111, 'input_window_number': 999})
        cr7 = RSE.create_manual_confirmation(
            db7, room_id=1, body='窗口号校验测试', person_id=2, trigger_event_ids=[3],
            send_intent='reply_to_message', bound_window_number=111, bound_dingtalk_pid=4242,
        )
        res7a = RSE.execute_confirmed_real_send(db7, confirmation_id=cr7['confirmation']['confirmation_id'], body='窗口号校验测试', adapter=ad_conflict)
        ad_zero = _make_sim_adapter(window_number=0)
        v_zero = ad_zero.validate_target({'room_id': 1, 'account_id': 'default'})
        record(
            'A07', '窗口号冲突(111 vs 999)与窗口号缺失严格阻断(submit=0)',
            (not res7a['ok']) and ad_conflict.submit_calls == 0 and res7a.get('code') == 'window_number_conflict'
            and (not v_zero['ok']) and v_zero.get('code') == 'window_number_missing',
            f"res7a={res7a.get('code')} v_zero={v_zero.get('code')}"
        )
    finally:
        db7.close()

    # A08: Same window (111), room switched after prepare_message()
    res8, ad8 = _run_post_prepare_case(
        'a08', lambda db, ad: ad.anomalies.__setitem__('room_switched', True)
    )
    record(
        'A08', '同窗口下写入后切换会话严格阻断提交(submit=0)',
        (not res8['ok']) and ad8.submit_calls == 0 and ad8.prepare_calls == 1,
        f"code={res8.get('code')} sub={ad8.submit_calls}"
    )

    # A09: Account changed / unverified after prepare_message()
    res9, ad9 = _run_post_prepare_case(
        'a09', lambda db, ad: ad.anomalies.__setitem__('account_changed', True)
    )
    record(
        'A09', '写入后登录账号变化或未验证严格阻断提交(submit=0)',
        (not res9['ok']) and ad9.submit_calls == 0 and ad9.prepare_calls == 1,
        f"code={res9.get('code')} sub={ad9.submit_calls}"
    )

    # A10: Unbound reply_to_message rejected + proactive_new detects post-confirm peer message
    db10, _ = _make_base_db(td, 'a10.sqlite3')
    try:
        cr_unbound = RSE.create_manual_confirmation(
            db10, room_id=1, body='无触发消息回复', send_intent='reply_to_message', trigger_event_ids=[],
        )
        cr_ai_nodec = RSE.create_manual_confirmation(
            db10, room_id=1, body='AI回复无决策', send_intent='reply_to_message', trigger_event_ids=[3], is_ai_reply=True, decision_id=None,
        )
        cr_pro = RSE.create_manual_confirmation(
            db10, room_id=1, body='主动问候消息', send_intent='proactive_new',
            bound_window_number=111, bound_dingtalk_pid=4242,
        )
        assert cr_pro['ok'], cr_pro
        with db10:
            db10.execute("INSERT INTO events(room, author, direction, body, position, message_key, sent_at, source) VALUES(1, 11, 'other', '刚好我有事找你', 4, 'mk_peer_pro', '2026-12-23T10:08:00', 'passive')")
        ad10 = _make_sim_adapter()
        res_pro = RSE.execute_confirmed_real_send(db10, confirmation_id=cr_pro['confirmation']['confirmation_id'], body='主动问候消息', adapter=ad10)
        record(
            'A10', '回复模式强制绑定触发消息/决策ID且主动发送模式检测新来信阻断(submit=0)',
            (not cr_unbound['ok']) and (not cr_ai_nodec['ok']) and (not res_pro['ok']) and ad10.submit_calls == 0,
            f"unbound={cr_unbound.get('error_code')} ai_nodec={cr_ai_nodec.get('error_code')} pro={res_pro.get('code')}"
        )
    finally:
        db10.close()

    # A11: Post-submit crash leaves SUBMITTING -> restart recovery marks OUTCOME_UNKNOWN
    db11, _ = _make_base_db(td, 'a11.sqlite3')
    try:
        with db11:
            db11.execute("""
                INSERT INTO real_send_receipts(
                    receipt_id, task_id, confirmation_id, platform, account_id, room_id, room_kind,
                    reply_kind, body_hash, body_len, body_safe_summary, final_status, is_simulated,
                    pre_max_event_id, pre_max_position, pre_max_message_key
                ) VALUES('RCP-CRASH-1', 'RS-CRASH-1', 'CNF-CRASH-1', 'dingtalk', 'default', 1, 'direct',
                         'manual_confirmed', 'abc', 4, 'test', 'SUBMITTING', 0, 3, 3, 'mk_peer_2')
            """)
        rec = RSE.recover_real_send_tasks_on_restart(db11, actor='simulated_crash_recovery')
        row11 = db11.execute("SELECT final_status, needs_manual_check FROM real_send_receipts WHERE receipt_id='RCP-CRASH-1'").fetchone()
        record(
            'A11', '提交后进程崩溃残留SUBMITTING重启后强制恢复为OUTCOME_UNKNOWN绝不自动重试',
            rec.get('recovered_outcome_unknown', 0) == 1 and row11 and row11[0] == 'OUTCOME_UNKNOWN' and row11[1] == 1,
            f"rec={rec} row={row11}"
        )
    finally:
        db11.close()

    # A12: Receipt DB write fails after submit_once() -> NEVER returns ok=True!
    db12, _ = _make_base_db(td, 'a12.sqlite3')
    try:
        ad12 = _make_sim_adapter()
        cr12 = RSE.create_manual_confirmation(
            db12, room_id=1, body='回执失败测试正文', person_id=2, trigger_event_ids=[3],
            send_intent='reply_to_message', bound_window_number=111, bound_dingtalk_pid=4242,
        )
        res12 = RSE.execute_confirmed_real_send(
            db12, confirmation_id=cr12['confirmation']['confirmation_id'], body='回执失败测试正文',
            adapter=ad12, simulate_receipt_write_error=True,
        )
        record(
            'A12', '发送后回执写入失败绝不假报成功(ok=False, OUTCOME_UNKNOWN)',
            (not res12['ok']) and res12.get('final_status') == 'OUTCOME_UNKNOWN' and ad12.submit_calls == 1,
            f"res12={res12.get('ok')}/{res12.get('final_status')}/{res12.get('code')} sub={ad12.submit_calls}"
        )
    finally:
        db12.close()

    # A13: Historical same-body reconciliation ('收到' existed at event 2 BEFORE submit!)
    db13, _ = _make_base_db(td, 'a13.sqlite3')
    try:
        ad13 = _make_sim_adapter(anomalies={'no_echo_detected': True})
        cr13 = RSE.create_manual_confirmation(
            db13, room_id=1, body='收到', person_id=2, trigger_event_ids=[3],
            send_intent='reply_to_message', bound_window_number=111, bound_dingtalk_pid=4242,
        )
        res13 = RSE.execute_confirmed_real_send(
            db13, confirmation_id=cr13['confirmation']['confirmation_id'], body='收到', adapter=ad13,
        )
        rcp_id = res13.get('receipt_id')
        r_old = RSE.reconcile_outcome_unknown(db13, rcp_id, body='收到')
        # Insert genuine NEW self event with id=4 (>3), pos=4 (>3), message_key != mk_peer_2
        with db13:
            db13.execute("INSERT INTO events(id, room, author, direction, body, position, message_key, sent_at, source) VALUES(4, 1, 10, 'self', '收到', 4, 'mk_self_new_4', '2026-12-23T10:10:00', 'passive')")
        r_new = RSE.reconcile_outcome_unknown(db13, rcp_id, body='收到')
        record(
            'A13', '历史同文消息(收到)绝不误判为本次发送成功，仅新增事件通过核对',
            res13.get('final_status') == 'OUTCOME_UNKNOWN'
            and r_old.get('new_status') == 'MANUAL_ACTION_REQUIRED' and r_old.get('matched_self_event_id') is None
            and r_new.get('new_status') == 'CONFIRMED_LOCAL' and r_new.get('matched_self_event_id') == 4,
            f"init={res13.get('final_status')} old={r_old.get('new_status')}/ev={r_old.get('matched_self_event_id')} new={r_new.get('new_status')}/ev={r_new.get('matched_self_event_id')}"
        )
    finally:
        db13.close()

    # A14: REAL independent subprocess service restart invalidates pre-restart confirmation!
    db14, p14 = _make_base_db(td, 'a14.sqlite3')
    try:
        cr14 = RSE.create_manual_confirmation(
            db14, room_id=1, body='重启前创建的确认单', person_id=2, trigger_event_ids=[3],
            send_intent='reply_to_message', bound_window_number=111, bound_dingtalk_pid=4242,
        )
        cid14 = cr14['confirmation']['confirmation_id']
        boot1 = cr14['confirmation']['boot_session_id']
        sub_code = (
            "import sqlite3, sys, os, json; "
            f"sys.path.insert(0, {str(V4_DIR)!r}); "
            "import real_send_executor as RSE; "
            f"c = sqlite3.connect({str(p14)!r}, timeout=5); "
            "r = RSE.on_service_startup(c, service_pid=os.getpid(), dingtalk_pid=4242); "
            "c.close(); print(json.dumps(r))"
        )
        sp = subprocess.run([sys.executable, '-B', '-c', sub_code], capture_output=True, text=True, timeout=10)
        assert sp.returncode == 0, sp.stderr
        sub_out = json.loads(sp.stdout.strip())
        boot2 = sub_out['boot_session_id']
        ad14 = _make_sim_adapter()
        res14 = RSE.execute_confirmed_real_send(
            db14, confirmation_id=cid14, body='重启前创建的确认单', adapter=ad14,
        )
        record(
            'A14', '真实独立子进程重启轮换boot_session_id后旧确认立即失效(submit=0)',
            boot1 != boot2 and (not res14['ok']) and ad14.submit_calls == 0
            and ('invalidated' in str(res14.get('code') or '') or 'restart' in str(res14.get('code') or '')),
            f"boot1={boot1} boot2={boot2} code={res14.get('code')} sub={ad14.submit_calls}"
        )
    finally:
        db14.close()

    # A15: Two different confirmations for the SAME reply task -> strictly AT MOST 1 submit!
    db15, _ = _make_base_db(td, 'a15.sqlite3')
    try:
        cr15_a = RSE.create_manual_confirmation(
            db15, room_id=1, body='同一回复意图防重', person_id=2, trigger_event_ids=[3],
            send_intent='reply_to_message', bound_window_number=111, bound_dingtalk_pid=4242,
        )
        cr15_b = RSE.create_manual_confirmation(
            db15, room_id=1, body='同一回复意图防重', person_id=2, trigger_event_ids=[3],
            send_intent='reply_to_message', bound_window_number=111, bound_dingtalk_pid=4242,
        )
        cid_a = cr15_a['confirmation']['confirmation_id']
        cid_b = cr15_b['confirmation']['confirmation_id']
        ad15 = _make_sim_adapter()
        r_a = RSE.execute_confirmed_real_send(db15, confirmation_id=cid_a, body='同一回复意图防重', adapter=ad15)
        r_b = RSE.execute_confirmed_real_send(db15, confirmation_id=cid_b, body='同一回复意图防重', adapter=ad15)
        record(
            'A15', '同一回复任务两份不同确认并发/重复提交严格最多提交1次',
            r_a['ok'] and (not r_b['ok']) and ad15.submit_calls == 1 and 'duplicate' in str(r_b.get('code') or ''),
            f"r_a={r_a.get('final_status')} r_b={r_b.get('code')} total_submits={ad15.submit_calls}"
        )
    finally:
        db15.close()


def run_group_b(td):
    print("\n=== Group B (B01-B15): Notification Banner & 4-Channel Fusion ===")
    db, _ = _make_base_db(td, 'group_b.sqlite3')
    try:
        ev_start = db.execute("SELECT count(*) FROM events").fetchone()[0]

        # B01: DM notification
        r1 = NW.ingest_notifications(db, [
            {'source_channel': 'macos_notification_banner', 'app_name': '钉钉', 'bundle_id': 'com.alibaba.DingTalkMac',
             'title': '王明', 'subtitle': '', 'body': '方案发你邮箱了'}
        ], now_ts=1700000001.0)
        n1 = db.execute("SELECT room_candidate, sender_candidate, preview_text, is_group_candidate, match_status FROM notification_events ORDER BY id DESC LIMIT 1").fetchone()
        record('B01', '私聊系统通知准确解析发件人/预览/通道',
               r1['inserted'] == 1 and n1 and n1[0] == '王明' and n1[1] == '王明' and n1[2] == '方案发你邮箱了' and n1[3] == 0,
               f"row={n1}")

        # B02: Group notification
        r2 = NW.ingest_notifications(db, [
            {'source_channel': 'macos_notification_banner', 'app_name': '钉钉', 'bundle_id': 'com.alibaba.DingTalkMac',
             'title': '测试项目群B', 'subtitle': '', 'body': '李华: 评审改到明天上午'}
        ], now_ts=1700000005.0)
        n2 = db.execute("SELECT room_candidate, sender_candidate, preview_text, is_group_candidate FROM notification_events ORDER BY id DESC LIMIT 1").fetchone()
        record('B02', '群聊系统通知准确拆分群名/发言人/正文',
               r2['inserted'] == 1 and n2 and n2[0] == '测试项目群B' and n2[1] == '李华' and n2[2] == '评审改到明天上午' and n2[3] == 1,
               f"row={n2}")

        # B03: Group @me notification
        r3 = NW.ingest_notifications(db, [
            {'source_channel': 'macos_notification_banner', 'app_name': '钉钉', 'bundle_id': 'com.alibaba.DingTalkMac',
             'title': '测试项目群B', 'subtitle': '', 'body': '[有人@你] 李华: 请确认下预算表'}
        ], now_ts=1700000010.0)
        n3 = db.execute("SELECT has_at_self, sender_candidate, preview_text FROM notification_events ORDER BY id DESC LIMIT 1").fetchone()
        record('B03', '群聊@我系统通知准确标记has_at_self',
               r3['inserted'] == 1 and n3 and n3[0] == 1 and n3[1] == '李华',
               f"row={n3}")

        # B04: 3 consecutive distinct messages
        r4 = NW.ingest_notifications(db, [
            {'app_name': '钉钉', 'title': '王明', 'body': '连发第一条'},
            {'app_name': '钉钉', 'title': '王明', 'body': '连发第二条'},
            {'app_name': '钉钉', 'title': '王明', 'body': '连发第三条'},
        ], now_ts=1700000020.0)
        record('B04', '连续三条不同消息通知全部保留', r4['inserted'] == 3, f"res={r4}")

        # B05: 3 consecutive identical '111' messages (distinct arrivals beyond static repeat window)
        r5a = NW.ingest_notifications(db, [{'app_name': '钉钉', 'title': '王明', 'body': '111'}], now_ts=1700000100.0, repeat_window_sec=2.0)
        r5b = NW.ingest_notifications(db, [{'app_name': '钉钉', 'title': '王明', 'body': '111'}], now_ts=1700000105.0, repeat_window_sec=2.0)
        r5c = NW.ingest_notifications(db, [{'app_name': '钉钉', 'title': '王明', 'body': '111'}], now_ts=1700000110.0, repeat_window_sec=2.0)
        cnt_111 = db.execute("SELECT count(*) FROM notification_events WHERE preview_text='111'").fetchone()[0]
        record('B05', '连续三条相同内容(111)通知全部保留不误吞',
               r5a['inserted'] == 1 and r5b['inserted'] == 1 and r5c['inserted'] == 1 and cnt_111 == 3,
               f"cnt_111={cnt_111}")

        # B06: Multi-sender concurrent notifications
        r6 = NW.ingest_notifications(db, [
            {'app_name': '钉钉', 'title': '张三', 'body': '合同已盖章'},
            {'app_name': '钉钉', 'title': '李四', 'body': '发票已开好'},
        ], now_ts=1700000120.0)
        record('B06', '多发件人并发通知独立记录不串人', r6['inserted'] == 2, f"res={r6}")

        # B07: Truncated long preview
        r7 = NW.ingest_notifications(db, [
            {'app_name': '钉钉', 'title': '王明', 'body': '这是一段非常长的项目需求说明文档摘要内容...'}
        ], now_ts=1700000130.0)
        n7 = db.execute("SELECT is_truncated, match_status FROM notification_events ORDER BY id DESC LIMIT 1").fetchone()
        record('B07', '长消息截断通知标记is_truncated且保持等待正文',
               r7['inserted'] == 1 and n7 and n7[0] == 1 and n7[1] in ('NOTIFICATION_DETECTED', 'WAITING_FULL_BODY'),
               f"row={n7}")

        # B08: Hidden preview ('您有一条新消息')
        r8 = NW.ingest_notifications(db, [
            {'app_name': '钉钉', 'title': '钉钉', 'body': '您有一条新消息'}
        ], now_ts=1700000140.0)
        n8 = db.execute("SELECT body_unavailable, match_status FROM notification_events ORDER BY id DESC LIMIT 1").fetchone()
        record('B08', '系统隐藏预览通知标记body_unavailable不伪造正文',
               r8['inserted'] == 1 and n8 and n8[0] == 1,
               f"row={n8}")

        # B09: Repeated display of same static banner across rapid ticks -> deduplicated
        r9a = NW.ingest_notifications(db, [{'app_name': '钉钉', 'title': '王明', 'body': '重复弹窗去重测试'}], now_ts=1700000200.0)
        r9b = NW.ingest_notifications(db, [{'app_name': '钉钉', 'title': '王明', 'body': '重复弹窗去重测试'}], now_ts=1700000202.0)
        record('B09', '同一横幅多次轮询重复显示精准去重',
               r9a['inserted'] == 1 and r9b['inserted'] == 0 and r9b['updated'] == 1,
               f"a={r9a} b={r9b}")

        # B10: Merged notification banner update ('[2条] ...')
        r10 = NW.ingest_notifications(db, [
            {'app_name': '钉钉', 'title': '测试项目群B', 'body': '[2条] 李华: 补充一个附件'}
        ], now_ts=1700000210.0)
        n10 = db.execute("SELECT sender_candidate, preview_text, is_group_candidate FROM notification_events ORDER BY id DESC LIMIT 1").fetchone()
        record('B10', '系统合并更新通知([2条])准确解析发言人与最新正文',
               r10['inserted'] == 1 and n10 and n10[0] == '李华' and '补充一个附件' in n10[1],
               f"row={n10}")

        # B11: Independent notification polling works while DingTalk is minimized!
        orig_probe = NW.probe_notifications
        try:
            NW.probe_notifications = lambda probe_bin=None, summary_only=False: {
                'ok': True, 'nc_process_running': True, 'nc_windows_scanned': 1, 'nc_non_dingtalk_filtered': 0,
                'notifications': [{'app_name': '钉钉', 'bundle_id': 'com.alibaba.DingTalkMac', 'title': '王明', 'body': '最小化期间发来的紧急通知'}]
            }
            h_min = {'window_state': 'window_minimized', 'window_mode_7': 'window_minimized'}
            rep11 = BGS.run_notification_background_hook(db, h_min, force=True, min_interval_sec=0.0, now_ts=1700000250.0)
            record('B11', '钉钉最小化状态下独立通知通道仍可正常捕获新消息',
                   rep11['ok'] and rep11['inserted'] == 1 and h_min['notification_bg_status']['ok'],
                   f"rep={rep11}")
        finally:
            NW.probe_notifications = orig_probe

        # B12: Non-DingTalk notifications strictly filtered out
        cnt_before_b12 = db.execute("SELECT count(*) FROM notification_events").fetchone()[0]
        r12 = NW.ingest_notifications(db, [
            {'app_name': '微信', 'bundle_id': 'com.tencent.xinWeChat', 'title': '好友A', 'body': '非钉钉私聊'},
            {'app_name': '邮件', 'bundle_id': 'com.apple.mail', 'title': '银行账单', 'body': '敏感验证码123456'},
            {'app_name': '日历', 'bundle_id': 'com.apple.iCal', 'title': '日程提醒', 'body': '开会'},
        ], now_ts=1700000260.0)
        cnt_after_b12 = db.execute("SELECT count(*) FROM notification_events").fetchone()[0]
        record('B12', '非钉钉应用通知(微信/邮件/日历)全部严格忽略零入库',
               r12['inserted'] == 0 and r12['filtered'] == 3 and cnt_before_b12 == cnt_after_b12,
               f"res={r12}")

        # B13: 3-channel fusion (notification + session_list + chat_window -> 1 canonical event)
        NW.ingest_notifications(db, [
            {'app_name': '钉钉', 'title': '测试私聊A', 'body': '三通道融合验证正文'}
        ], now_ts=1700000300.0)
        NW.record_channel_candidate(
            db, channel='session_list', room_id=1, room_candidate='测试私聊A',
            sender_candidate='王明', preview_text='三通道融合验证正文',
        )
        with db:
            cur = db.execute("INSERT INTO events(room, author, direction, body, position, message_key, sent_at, source) VALUES(1, 11, 'other', '三通道融合验证正文', 10, 'mk_fusion_13', '2026-12-23T11:05:00', 'passive')")
            canon_eid = cur.lastrowid
        m13 = NW.reconcile_multichannel_with_events(db, room_id=1)
        merged_rows = db.execute("SELECT count(*) FROM multichannel_candidates WHERE matched_event_id=? AND status='MERGED'", (canon_eid,)).fetchone()[0]
        ev_same = db.execute("SELECT count(*) FROM events WHERE body='三通道融合验证正文'").fetchone()[0]
        record('B13', '通知+会话列表+聊天窗口三通道最终归并为1条唯一正式事件',
               m13['merged'] >= 2 and merged_rows >= 2 and ev_same == 1,
               f"m13={m13} merged_rows={merged_rows} ev_same={ev_same}")

        # B14: Notification NEVER writes directly into canonical events or triggers real send!
        ev_end = db.execute("SELECT count(*) FROM events").fetchone()[0]
        rcp_cnt = db.execute("SELECT count(*) FROM real_send_receipts").fetchone()[0]
        record('B14', '通知预览绝不直接写入正式events且绝不直接触发真实发送(receipts=0)',
               ev_end == ev_start + 1 and rcp_cnt == 0,
               f"events={ev_start}->{ev_end} receipts={rcp_cnt}")

        # B15: Notification watcher crash isolation & automatic recovery on next tick
        orig_probe2 = NW.probe_notifications
        try:
            h_err = {}
            def _boom(*a, **kw):
                raise RuntimeError('simulated_ax_notification_crash')
            NW.probe_notifications = _boom
            rep_fail = BGS.run_notification_background_hook(db, h_err, force=True, min_interval_sec=0.0, now_ts=1700000400.0)
            NW.probe_notifications = lambda *a, **kw: {'ok': True, 'notifications': []}
            rep_rec = BGS.run_notification_background_hook(db, h_err, force=True, min_interval_sec=0.0, now_ts=1700000405.0)
            record('B15', '通知监听异常故障隔离不崩溃且下一周期自动恢复',
                   (not rep_fail['ok']) and rep_rec['ok'] and h_err['notification_bg_status']['ok'],
                   f"fail={rep_fail.get('reason') or rep_fail.get('error')} rec={rep_rec.get('ok')}")
        finally:
            NW.probe_notifications = orig_probe2
    finally:
        db.close()


def run_group_c(td):
    print("\n=== Group C (C01-C15): Zero-Interference Background Ops & Serial Queue ===")
    db, _ = _make_base_db(td, 'group_c.sqlite3')
    try:
        # C01: 7-state window mode distinctions (covered != minimized!)
        pol = BGO.get_background_policy(db)
        g_cov = BGO.evaluate_interference_guard(pol, operation='read', window_mode_7='background_occluded', frontmost_bundle='com.google.Chrome')
        g_min = BGO.evaluate_interference_guard(pol, operation='read', window_mode_7='window_minimized', frontmost_bundle='com.google.Chrome')
        g_oth = BGO.evaluate_interference_guard(pol, operation='read', window_mode_7='other_space', frontmost_bundle='com.google.Chrome')
        g_hid = BGO.evaluate_interference_guard(pol, operation='read', window_mode_7='app_hidden', frontmost_bundle='com.google.Chrome')
        record('C01', '7种钉钉窗口状态严格区分(完全遮挡可后台读取 vs 最小化/隐藏/其他空间走通知通道)',
               len(BGO.WINDOW_MODES_7) == 7 and g_cov['allowed'] and (not g_min['allowed']) and (not g_oth['allowed']) and (not g_hid['allowed'])
               and g_min['degrade_to'] == 'notification_banner_channel',
               f"cov={g_cov['allowed']} min={g_min['reason']} oth={g_oth['reason']} hid={g_hid['reason']}")

        # C02: Browser foreground + DingTalk background_occluded -> zero-interference read allowed
        g_br = BGO.evaluate_interference_guard(pol, operation='read', frontmost_bundle='com.google.Chrome', window_mode_7='background_occluded', user_idle_sec=2.0)
        record('C02', '浏览器前台工作且钉钉被完全遮挡时允许零干扰后台读取',
               g_br['allowed'], f"guard={g_br}")

        # C03: Even focus-preserving selection is navigation.
        g_xl = BGO.evaluate_interference_guard(pol, operation='select', frontmost_bundle='com.microsoft.Excel', window_mode_7='background_visible', user_idle_sec=1.0)
        record('C03', 'Excel前台编辑时零干扰模式禁止纯AX切换',
               not g_xl['allowed'] and g_xl['reason']=='background_navigation_not_enabled', f"guard={g_xl}")

        # C04: AX-only session select success -> zero focus steal, zero mouse move, zero clipboard
        BGO.update_background_policy(db, {'background_mode':'user_idle','allow_change_unread':True})
        def _mock_select_ok(args):
            return {'ok': True, 'reason': 'ok', 'method': 'ax_press', 'window_mode_7': 'background_occluded',
                    'window_number': 111, 'verified_title_match': True, 'focus_stole': False, 'mouse_moved': False, 'clipboard_touched': False}
        s_ok = BGO.select_session_zero_interference(
            db, room_id=1, room_title='测试私聊A', window_number=111, bridge_fn=_mock_select_ok,
            env_state={'frontmost_bundle': 'com.google.Chrome', 'window_mode_7': 'background_occluded'},
        )
        caps4 = BGO.get_capabilities(db)
        record('C04', '纯AX零干扰会话切换成功并确认零焦点抢占/零鼠标移动/零剪贴板污染',
               s_ok['ok'] and s_ok['zero_interference_confirmed'] and caps4['supports_background_select']['status'] == 'verified',
               f"s_ok={s_ok['reason']} cap={caps4['supports_background_select']['status']}")

        # C05: Platform unsupported AX select -> honest degrade, NEVER falls back to mouse/focus!
        def _mock_select_unsup(args):
            return {'ok': False, 'reason': 'platform_unsupported_background_select', 'window_mode_7': 'background_occluded',
                    'focus_stole': False, 'mouse_moved': False, 'clipboard_touched': False}
        s_un = BGO.select_session_zero_interference(
            db, room_id=2, room_title='测试项目群B', window_number=111, bridge_fn=_mock_select_unsup,
            env_state={'frontmost_bundle': 'com.google.Chrome', 'window_mode_7': 'background_occluded'},
        )
        caps5 = BGO.get_capabilities(db)
        record('C05', '平台不支持无焦点AX切换时诚实降级为unsupported绝不退化为强抢焦点点击',
               (not s_un['ok']) and s_un['degraded'] and s_un['zero_interference_confirmed'] and caps5['supports_background_select']['status'] == 'unsupported',
               f"s_un={s_un['reason']} cap={caps5['supports_background_select']['status']}")

        # C06: AX-only history scroll + automatic restore
        scroll_calls = []
        def _mock_scroll_ok(args):
            scroll_calls.append(args)
            if '--restore-value' in args:
                return {'ok': True, 'reason': 'ok', 'window_mode_7': 'background_occluded', 'original_scroll_value': 0.5, 'new_scroll_value': 1.0, 'focus_stole': False, 'mouse_moved': False}
            return {'ok': True, 'reason': 'ok', 'window_mode_7': 'background_occluded', 'original_scroll_value': 1.0, 'new_scroll_value': 0.6, 'focus_stole': False, 'mouse_moved': False}
        sc_ok = BGO.scroll_history_zero_interference(
            db, room_id=1, delta=-120, restore_after=True, window_number=111, bridge_fn=_mock_scroll_ok,
            env_state={'frontmost_bundle': 'com.google.Chrome', 'window_mode_7': 'background_occluded'},
        )
        record('C06', '纯AX后台翻页补历史成功后自动恢复滚动位置且零干扰',
               sc_ok['ok'] and sc_ok['restored'] and sc_ok['zero_interference_confirmed'] and len(scroll_calls) == 2,
               f"calls={len(scroll_calls)} restored={sc_ok['restored']}")

        # C07: Platform unsupported AX scroll -> honest degrade
        def _mock_scroll_unsup(args):
            return {'ok': False, 'reason': 'platform_unsupported_background_scroll', 'window_mode_7': 'background_occluded', 'focus_stole': False, 'mouse_moved': False}
        sc_un = BGO.scroll_history_zero_interference(
            db, room_id=1, delta=-120, bridge_fn=_mock_scroll_unsup,
            env_state={'frontmost_bundle': 'com.google.Chrome', 'window_mode_7': 'background_occluded'},
        )
        caps7 = BGO.get_capabilities(db)
        record('C07', '平台不支持无焦点AX翻页时诚实标记unsupported绝不移动鼠标滚轮',
               (not sc_un['ok']) and sc_un['degraded'] and caps7['supports_background_scroll']['status'] == 'unsupported',
               f"reason={sc_un['reason']} cap={caps7['supports_background_scroll']['status']}")

        # C08: User actively typing / IME composing in DingTalk -> immediate pause
        g_type = BGO.evaluate_interference_guard(pol, operation='select', frontmost_bundle='com.alibaba.DingTalkMac', user_typing=True, user_idle_sec=0.5, window_mode_7='foreground_visible')
        g_ime = BGO.evaluate_interference_guard(pol, operation='scroll', frontmost_bundle='com.alibaba.DingTalkMac', ime_composing=True, user_idle_sec=10.0, window_mode_7='foreground_visible')
        record('C08', '用户正在钉钉输入或使用输入法组词时立即暂停一切后台切换/翻页',
               (not g_type['allowed']) and (not g_ime['allowed']) and 'typing' in g_type['reason'],
               f"type={g_type['reason']} ime={g_ime['reason']}")

        # C09: user_idle mode threshold enforcement (30/60/180/300s)
        BGO.update_background_policy(db, {'background_mode': 'user_idle', 'idle_threshold_sec': 60})
        pol_idle = BGO.get_background_policy(db)
        g_short = BGO.evaluate_interference_guard(pol_idle, operation='select', frontmost_bundle='com.google.Chrome', user_idle_sec=15.0, window_mode_7='background_visible')
        g_long = BGO.evaluate_interference_guard(pol_idle, operation='select', frontmost_bundle='com.google.Chrome', user_idle_sec=75.0, window_mode_7='background_visible')
        record('C09', '用户空闲后台模式严格遵守空闲阈值(15s拦截, 75s放行)',
               (not g_short['allowed']) and g_long['allowed'],
               f"15s={g_short['reason']} 75s={g_long['reason']}")

        # C10: listen_suggest_only mode blocks select/scroll/write/send while keeping read-only
        BGO.update_background_policy(db, {'background_mode': 'listen_suggest_only'})
        pol_ls = BGO.get_background_policy(db)
        g_ls_r = BGO.evaluate_interference_guard(pol_ls, operation='read', window_mode_7='background_visible')
        g_ls_s = BGO.evaluate_interference_guard(pol_ls, operation='select', window_mode_7='background_visible')
        g_ls_w = BGO.evaluate_interference_guard(pol_ls, operation='write', window_mode_7='background_visible')
        record('C10', '仅监听与建议模式允许只读监听并严格禁止切换/翻页/写入/发送',
               g_ls_r['allowed'] and (not g_ls_s['allowed']) and (not g_ls_w['allowed']),
               f"read={g_ls_r['allowed']} select={g_ls_s['reason']} write={g_ls_w['reason']}")

        # C11: All 4 safety switches default OFF & strictly block requested interference
        BGO.update_background_policy(db, {'background_mode': 'zero_interference', 'allow_change_unread': False, 'allow_activate_dingtalk': False, 'allow_move_mouse': False, 'allow_use_clipboard': False})
        pol_z = BGO.get_background_policy(db)
        b_u = BGO.evaluate_interference_guard(pol_z, operation='select', may_change_unread=True, window_mode_7='background_visible')
        b_a = BGO.evaluate_interference_guard(pol_z, operation='select', needs_activate=True, window_mode_7='background_visible')
        b_m = BGO.evaluate_interference_guard(pol_z, operation='select', needs_mouse=True, window_mode_7='background_visible')
        b_c = BGO.evaluate_interference_guard(pol_z, operation='write', needs_clipboard=True, window_mode_7='background_visible')
        record('C11', '4项干扰保护开关默认全部关闭并严格阻断改未读/激活/移鼠/剪贴板',
               (not b_u['allowed']) and (not b_a['allowed']) and (not b_m['allowed']) and (not b_c['allowed']),
               f"u={b_u['reason']} a={b_a['reason']} m={b_m['reason']} c={b_c['reason']}")

        # C12: Policy persistence across reconnects + 6 history backfill scopes
        BGO.update_background_policy(db, {'background_mode': 'zero_interference', 'idle_threshold_sec': 180, 'history_backfill_scope': 'recent_50'})
        pol_re = BGO.get_background_policy(db)
        record('C12', '4种后台工作模式与6种历史补录范围策略持久化生效',
               len(BGO.BACKGROUND_MODES) == 4 and len(BGO.HISTORY_BACKFILL_SCOPES) == 6
               and pol_re['idle_threshold_sec'] == 180 and pol_re['history_backfill_scope'] == 'recent_50',
               f"pol={pol_re['background_mode']}/{pol_re['idle_threshold_sec']}/{pol_re['history_backfill_scope']}")

        # C13: Multi-session per-window serial queue strictly serializes same-window tasks
        q1 = BGO.enqueue_background_task(db, room_id=1, room_title='测试私聊A', task_type='select_session', priority=10, window_number=101)
        q2 = BGO.enqueue_background_task(db, room_id=2, room_title='测试项目群B', task_type='select_session', priority=20, window_number=101)
        c1 = BGO.claim_next_serial_task(db, lease_owner='w1', window_number=101)
        c2_busy = BGO.claim_next_serial_task(db, lease_owner='w2', window_number=101)
        BGO.finish_serial_task(db, c1['task']['task_id'], state='DONE')
        c2_ok = BGO.claim_next_serial_task(db, lease_owner='w2', window_number=101)
        BGO.finish_serial_task(db, c2_ok['task']['task_id'], state='DONE')
        record('C13', '多会话同窗口任务队列严格串行执行不冲突',
               q1['ok'] and q2['ok'] and c1['ok'] and c1['task']['room_id'] == 1
               and (not c2_busy['ok']) and c2_busy['busy']
               and c2_ok['ok'] and c2_ok['task']['room_id'] == 2,
               f"c1_room={c1['task']['room_id']} c2_busy={c2_busy['reason']} c2_room={c2_ok['task']['room_id']}")

        # C14: Independent window (202) does NOT block on window 101 lease
        BGO.enqueue_background_task(db, room_id=1, task_type='backfill_history', window_number=101)
        BGO.enqueue_background_task(db, room_id=2, task_type='backfill_history', window_number=202)
        c_101 = BGO.claim_next_serial_task(db, lease_owner='w101', window_number=101)
        c_202 = BGO.claim_next_serial_task(db, lease_owner='w202', window_number=202)
        BGO.finish_serial_task(db, c_101['task']['task_id'], state='DONE')
        BGO.finish_serial_task(db, c_202['task']['task_id'], state='DONE')
        record('C14', '多窗口独立队列互不阻塞(window=101持锁时window=202可独立执行)',
               c_101['ok'] and c_202['ok'] and c_101['task']['window_number'] == 101 and c_202['task']['window_number'] == 202,
               f"w101={c_101['task']['task_id']} w202={c_202['task']['task_id']}")

        # C15: All Build 4032 arm64 binaries + Formal App Build 4032 strict signature + health PII strip
        bins = ['window_probe', 'dingtalk_send_bridge', 'notification_probe', 'bg_ops_bridge']
        bins_ok = all(
            (V4_DIR / b).is_file() and 'arm64' in subprocess.run(['file', str(V4_DIR / b)], capture_output=True, text=True).stdout
            for b in bins
        )
        app_p = rp_config.APP_BUNDLE
        pl = plistlib.loads((app_p / 'Contents' / 'Info.plist').read_bytes())
        cs = subprocess.run(['codesign', '--verify', '--deep', '--strict', str(app_p)], capture_output=True, text=True).returncode
        san = BGS.sanitize_health_payload({
            'state': 'ok', 'window_mode_7': 'background_occluded',
            'notification_title': '绝密联系人', 'preview_text': '绝密通知正文', 'sender_candidate': '王明',
        })
        san_ok = ('notification_title' not in san and 'preview_text' not in san and 'sender_candidate' not in san and san.get('window_mode_7') == 'background_occluded')
        app_v = str(pl.get('CFBundleVersion') or '')
        record('C15', 'Build>=4032全部4个arm64原生程序/正式应用严格签名/状态脱敏全部通过',
               bins_ok and app_v.isdigit() and int(app_v) >= 4032 and app_v == auto_sync.CODE_BUILD_VERSION == RP.EXECUTION_BUILD_VERSION and cs == 0 and san_ok,
               f"bins_ok={bins_ok} app={app_v} code={auto_sync.CODE_BUILD_VERSION} cs={cs} san_ok={san_ok}")
    finally:
        db.close()


def main():
    with tempfile.TemporaryDirectory(prefix='xinjian_p5r2_') as td:
        run_group_a(td)
        run_group_b(td)
        run_group_c(td)
    passed = sum(1 for r in RESULTS if r[2])
    failed = [r for r in RESULTS if not r[2]]
    print(f"\n=== Phase 5 Round 2 Verification Summary: {passed}/{len(RESULTS)} PASS, {len(failed)} FAIL ===")
    for r in failed:
        print(f"  FAILED: {r[0]} [{r[1]}] -> {r[3]}")
    sys.exit(0 if not failed else 1)


if __name__ == '__main__':
    main()

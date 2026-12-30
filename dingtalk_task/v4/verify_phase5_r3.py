#!/usr/bin/env python3
"""
Phase 5 Round 2 Rectification Verification Suite (Build 4033):
  - Section S (S01-S08): All 7 GPT-reproduced Real-Send Security Bypass Cases (P0-01, P0-02) + Normal Control
  - Section N (N01-N06): All 5 GPT-reproduced Notification Merge Cases (P0-03) + 4-Channel Fusion (P1-01)
  - Section B (B01-B07): Formal Queue Scheduling (P0-04), Authorized Switch/Restore (P0-05),
                         History Backfill Verification (P0-06), Historical vs Live Account (P1-02),
                         Unreadable State Recovery (P1-03), Dynamic Capability Refresh (P1-04) & Build 4033 Alignment.

100% isolated temporary SQLite databases. ZERO real sends. ZERO real DingTalk writes. ZERO paid GPT calls.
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


def _make_db(td, name='p5r3.sqlite3', *, empty_room3=True, account_uuid=None, storage_uuid=None):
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
    NW.install_multichannel_tables(db)
    BGO.install_background_ops_tables(db)
    if db.in_transaction:
        db.commit()
    with db:
        db.execute("INSERT INTO conversations(id, title, source_key, platform, account_id, kind, identity_status) VALUES(1, '测试私聊甲', 'dm_1', 'dingtalk', ?, 'direct', 'confirmed')", (acct,))
        db.execute("INSERT INTO conversations(id, title, source_key, platform, account_id, kind, identity_status) VALUES(2, '测试私聊乙', 'dm_2', 'dingtalk', ?, 'direct', 'confirmed')", (acct,))
        if empty_room3:
            db.execute("INSERT INTO conversations(id, title, source_key, platform, account_id, kind, identity_status) VALUES(3, '全新空会话丙', 'dm_3', 'dingtalk', ?, 'direct', 'confirmed')", (acct,))
        db.execute("INSERT OR REPLACE INTO people(id, name, display_name, identity_status, account_id) VALUES(1, '我', '我', 'confirmed', ?), (2, '王明', '王明', 'confirmed', ?), (3, '李华', '李华', 'confirmed', ?)", (acct, acct, acct))
        db.execute("INSERT INTO identities(id, room, label, sender_type, person) VALUES(10, 1, '我', 'self', 1), (11, 1, '王明', 'human', 2), (12, 1, '未归属发言人', 'human', NULL), (20, 2, '我', 'self', 1), (21, 2, '李华', 'human', 3)")
        db.execute("INSERT INTO identity_links(identity_id, person_id, level, link_source, confidence, evidence) VALUES(10, 1, 'A_manual', 'system', 1.0, '{}'), (11, 2, 'A_manual', 'manual', 1.0, '{}'), (20, 1, 'A_manual', 'system', 1.0, '{}'), (21, 3, 'A_manual', 'manual', 1.0, '{}')")
        # Room 1 events: 1 (other 王明), 2 (self), 3 (other 王明), 4 (other 未归属)
        db.execute("INSERT INTO events(id, room, author, direction, body, position, message_key, sent_at, source, captured_at) VALUES(1, 1, 11, 'other', '请问方案定了吗？', 1, 'mk_r1_1', '2026-12-23T09:00:00', 'passive', '2026-12-23 09:00:00')")
        db.execute("INSERT INTO events(id, room, author, direction, body, position, message_key, sent_at, source, captured_at) VALUES(2, 1, 10, 'self', '正在核对', 2, 'mk_r1_2', '2026-12-23T09:05:00', 'passive', '2026-12-23 09:05:00')")
        db.execute("INSERT INTO events(id, room, author, direction, body, position, message_key, sent_at, source, captured_at) VALUES(3, 1, 11, 'other', '收到', 3, 'mk_r1_3', '2026-12-23T09:10:00', 'passive', '2026-12-23 09:10:00')")
        db.execute("INSERT INTO events(id, room, author, direction, body, position, message_key, sent_at, source, captured_at) VALUES(5, 1, 12, 'other', '未知联系人发言', 4, 'mk_r1_5', '2026-12-23T09:11:00', 'passive', '2026-12-23 09:11:00')")
        # Room 2 event: 10 (other 李华)
        db.execute("INSERT INTO events(id, room, author, direction, body, position, message_key, sent_at, source, captured_at) VALUES(10, 2, 21, 'other', '另一个会话的来信', 1, 'mk_r2_10', '2026-12-23T09:12:00', 'passive', '2026-12-23 09:12:00')")
    taf.stamp_test_db(db, acct)
    BGS.confirm_account_binding(db, account_id=acct, self_label='陈经理', dingtalk_pid=54190, source='user_confirmed_binding')
    RSE.save_real_send_policy(db, {
        'real_manual_send_enabled': True,
        'real_send_authorized_rooms': [1, 2, 3],
        'real_send_emergency_stop': False,
    })
    return db, p


def _sim(room_id=1, window_number=111, dingtalk_pid=54190, anomalies=None):
    import test_account_fixture as _taf
    ad = DSA.SimulationAdapter(anomalies=dict(anomalies or {}), account_id=_taf.TEST_ACCOUNT_UUID)
    ad.active_room_id = room_id
    ad.window_number = window_number
    ad.dingtalk_pid = dingtalk_pid
    return ad


def run_section_s(td):
    print("\n=== Section S (S01-S08): GPT-Reproduced Real-Send Security Cases ===")

    # S01: Non-existent trigger_event_id (creation + execution!)
    db1, _ = _make_db(td, 's01.sqlite3')
    try:
        cr1 = RSE.create_manual_confirmation(db1, room_id=1, body='测试S01', person_id=2, trigger_event_ids=[99999], send_intent='reply_to_message', bound_window_number=111)
        # Also create valid confirmation then delete/quarantine event before execute!
        cr1b = RSE.create_manual_confirmation(db1, room_id=1, body='测试S01B', person_id=2, trigger_event_ids=[3], send_intent='reply_to_message', bound_window_number=111)
        with db1:
            db1.execute("INSERT INTO event_review(event_id, kind, evidence) VALUES(3, 'control_review', 'excluded_after_confirm')")
        ad1 = _sim(room_id=1, window_number=111)
        ex1b = RSE.execute_confirmed_real_send(db1, confirmation_id=cr1b['confirmation']['confirmation_id'], body='测试S01B', adapter=ad1)
        record('S01', '触发消息编号不存在或被排除时创建与执行均严格阻断(submit=0, prepare=0)',
               (not cr1['ok']) and cr1.get('error_code') == 'trigger_event_not_found'
               and (not ex1b['ok']) and ex1b.get('code') == 'trigger_event_not_found'
               and ad1.prepare_calls == 0 and ad1.submit_calls == 0,
               f"cr={cr1.get('error_code')} ex={ex1b.get('code')} prep={ad1.prepare_calls} sub={ad1.submit_calls}")
    finally:
        db1.close()

    # S02: Trigger event belongs to another conversation (room 2 event 10 passed for room 1!)
    db2, _ = _make_db(td, 's02.sqlite3')
    try:
        cr2 = RSE.create_manual_confirmation(db2, room_id=1, body='测试S02', person_id=3, trigger_event_ids=[10], send_intent='reply_to_message', bound_window_number=111)
        # Also test bypassing create via execute override trigger_event_ids=[10]
        cr2b = RSE.create_manual_confirmation(db2, room_id=1, body='测试S02B', person_id=2, trigger_event_ids=[3], send_intent='reply_to_message', bound_window_number=111)
        ad2 = _sim(room_id=1, window_number=111)
        ex2b = RSE.execute_confirmed_real_send(db2, confirmation_id=cr2b['confirmation']['confirmation_id'], body='测试S02B', trigger_event_ids=[10], adapter=ad2)
        record('S02', '触发消息属于另一个会话时创建与执行均严格阻断(submit=0, prepare=0)',
               (not cr2['ok']) and cr2.get('error_code') == 'trigger_event_room_mismatch'
               and (not ex2b['ok']) and ex2b.get('code') == 'trigger_event_room_mismatch'
               and ad2.prepare_calls == 0 and ad2.submit_calls == 0,
               f"cr={cr2.get('error_code')} ex={ex2b.get('code')} prep={ad2.prepare_calls} sub={ad2.submit_calls}")
    finally:
        db2.close()

    # S03: Self message passed as peer trigger (event 2 is direction='self')
    db3, _ = _make_db(td, 's03.sqlite3')
    try:
        cr3 = RSE.create_manual_confirmation(db3, room_id=1, body='测试S03', person_id=1, trigger_event_ids=[2], send_intent='reply_to_message', bound_window_number=111)
        cr3b = RSE.create_manual_confirmation(db3, room_id=1, body='测试S03B', person_id=2, trigger_event_ids=[3], send_intent='reply_to_message', bound_window_number=111)
        ad3 = _sim(room_id=1, window_number=111)
        ex3b = RSE.execute_confirmed_real_send(db3, confirmation_id=cr3b['confirmation']['confirmation_id'], body='测试S03B', trigger_event_ids=[2], adapter=ad3)
        record('S03', '把本人消息当成对方来信触发回复严格阻断(submit=0, prepare=0)',
               (not cr3['ok']) and cr3.get('error_code') == 'trigger_event_not_peer_message'
               and (not ex3b['ok']) and ex3b.get('code') == 'trigger_event_not_peer_message'
               and ad3.prepare_calls == 0 and ad3.submit_calls == 0,
               f"cr={cr3.get('error_code')} ex={ex3b.get('code')} prep={ad3.prepare_calls} sub={ad3.submit_calls}")
    finally:
        db3.close()

    # S04: Confirmed contact != trigger speaker (person 3 vs speaker person 2) AND unverified speaker (event 5)
    db4, _ = _make_db(td, 's04.sqlite3')
    try:
        cr4_mis = RSE.create_manual_confirmation(db4, room_id=1, body='测试S04错人', person_id=3, trigger_event_ids=[3], send_intent='reply_to_message', bound_window_number=111)
        cr4_unk = RSE.create_manual_confirmation(db4, room_id=1, body='测试S04未知', person_id=2, trigger_event_ids=[5], send_intent='reply_to_message', bound_window_number=111)
        # Also test runtime person_id mismatch override
        cr4_ok = RSE.create_manual_confirmation(db4, room_id=1, body='测试S04运行时', person_id=2, trigger_event_ids=[3], send_intent='reply_to_message', bound_window_number=111)
        ad4 = _sim(room_id=1, window_number=111)
        ex4 = RSE.execute_confirmed_real_send(db4, confirmation_id=cr4_ok['confirmation']['confirmation_id'], body='测试S04运行时', person_id=3, adapter=ad4)
        record('S04', '确认联系人非实际发言人或发言人未归属时严格阻断(submit=0, prepare=0)',
               (not cr4_mis['ok']) and cr4_mis.get('error_code') == 'trigger_speaker_person_mismatch'
               and (not cr4_unk['ok']) and cr4_unk.get('error_code') == 'trigger_speaker_unverified'
               and (not ex4['ok']) and ex4.get('code') == 'trigger_speaker_person_mismatch'
               and ad4.prepare_calls == 0 and ad4.submit_calls == 0,
               f"mis={cr4_mis.get('error_code')} unk={cr4_unk.get('error_code')} ex={ex4.get('code')} prep={ad4.prepare_calls} sub={ad4.submit_calls}")
    finally:
        db4.close()

    # S05: Empty room confirmed, then FIRST message arrives before execute!
    db5, _ = _make_db(td, 's05.sqlite3', empty_room3=True)
    try:
        cr5 = RSE.create_manual_confirmation(db5, room_id=3, body='空会话主动问候', send_intent='proactive_new', bound_window_number=111)
        assert cr5['ok'] and cr5['confirmation']['baseline_was_empty'] is True and cr5['confirmation']['baseline_event_id'] == 0
        # First ever message arrives in Room 3 AFTER confirmation!
        with db5:
            db5.execute("INSERT INTO identities(id, room, label, sender_type, person) VALUES(31, 3, '王明', 'human', 2)")
            db5.execute("INSERT INTO events(id, room, author, direction, body, position, message_key, sent_at, source) VALUES(301, 3, 31, 'other', '我先发第一条消息了', 1, 'mk_r3_1', '2026-12-23T09:20:00', 'passive')")
        ad5 = _sim(room_id=3, window_number=111)
        ex5 = RSE.execute_confirmed_real_send(db5, confirmation_id=cr5['confirmation']['confirmation_id'], body='空会话主动问候', adapter=ad5)
        record('S05', '空会话确认后出现第一条新消息严格拦截不覆盖基线(submit=0, prepare=0)',
               (not ex5['ok']) and ex5.get('code') == 'new_peer_message_arrived'
               and ad5.prepare_calls == 0 and ad5.submit_calls == 0,
               f"ex={ex5.get('code')} prep={ad5.prepare_calls} sub={ad5.submit_calls}")
    finally:
        db5.close()

    # S06: Confirmation bound window 111 != live execution window 999 (and same window room switch!)
    db6, _ = _make_db(td, 's06.sqlite3')
    try:
        cr6 = RSE.create_manual_confirmation(db6, room_id=1, body='测试S06窗口绑定', person_id=2, trigger_event_ids=[3], send_intent='reply_to_message', bound_window_number=111, bound_dingtalk_pid=54190)
        ad6_diff_win = _sim(room_id=1, window_number=999, dingtalk_pid=54190)
        ex6a = RSE.execute_confirmed_real_send(db6, confirmation_id=cr6['confirmation']['confirmation_id'], body='测试S06窗口绑定', adapter=ad6_diff_win)
        # Same window 111, different chat room 2!
        ad6_same_win_diff_room = _sim(room_id=2, window_number=111, dingtalk_pid=54190)
        ex6b = RSE.execute_confirmed_real_send(db6, confirmation_id=cr6['confirmation']['confirmation_id'], body='测试S06窗口绑定', adapter=ad6_same_win_diff_room)
        record('S06', '确认绑定窗口与执行窗口不一致及同窗切换会话严格阻断(submit=0, prepare=0)',
               (not ex6a['ok']) and ex6a.get('code') == 'bound_window_number_mismatch'
               and ad6_diff_win.prepare_calls == 0 and ad6_diff_win.submit_calls == 0
               and (not ex6b['ok']) and ex6b.get('code') == 'active_room_mismatch'
               and ad6_same_win_diff_room.prepare_calls == 0 and ad6_same_win_diff_room.submit_calls == 0,
               f"diff_win={ex6a.get('code')}(prep={ad6_diff_win.prepare_calls},sub={ad6_diff_win.submit_calls}) same_win_diff_room={ex6b.get('code')}(sub={ad6_same_win_diff_room.submit_calls})")
    finally:
        db6.close()

    # S07: After prepare_message() completes, receipt is cancelled in DB -> atomic claim MUST abort (rowcount!=1)!
    db7, _ = _make_db(td, 's07.sqlite3')
    try:
        cr7 = RSE.create_manual_confirmation(db7, room_id=1, body='测试S07回执取消', person_id=2, trigger_event_ids=[3], send_intent='reply_to_message', bound_window_number=111, bound_dingtalk_pid=54190)
        cid7 = cr7['confirmation']['confirmation_id']
        ad7 = _sim(room_id=1, window_number=111, dingtalk_pid=54190)

        def _cancel_receipt_after_prepare(conn, tspec, adapter):
            # External actor cancels the receipt AND user edits composer text!
            with conn:
                conn.execute("UPDATE real_send_receipts SET final_status='CANCELLED' WHERE confirmation_id=?", (cid7,))
            adapter.anomalies['user_modified_after_write'] = True

        ex7 = RSE.execute_confirmed_real_send(
            db7, confirmation_id=cid7, body='测试S07回执取消', adapter=ad7,
            after_prepare_hook=_cancel_receipt_after_prepare,
        )
        # Also verify pure DB-only S07 (without adapter user_modified_after_write) so we hit _final_atomic_claim!
        cr7b = RSE.create_manual_confirmation(db7, room_id=1, body='测试S07B纯回执取消', person_id=2, trigger_event_ids=[3], send_intent='reply_to_message', bound_window_number=111, bound_dingtalk_pid=54190)
        cid7b = cr7b['confirmation']['confirmation_id']
        ad7b = _sim(room_id=1, window_number=111, dingtalk_pid=54190)

        def _cancel_receipt_only(conn, tspec, adapter):
            with conn:
                conn.execute("UPDATE real_send_receipts SET final_status='CANCELLED' WHERE confirmation_id=?", (cid7b,))

        ex7b = RSE.execute_confirmed_real_send(
            db7, confirmation_id=cid7b, body='测试S07B纯回执取消', adapter=ad7b,
            after_prepare_hook=_cancel_receipt_only,
        )
        c7b_after = RSE.get_confirmation(db7, cid7b)
        record('S07', '准备完成后回执被取消时原子事务严格回滚且禁止提交(submit=0)且不误删用户改写',
               (not ex7['ok']) and ad7.submit_calls == 0 and ad7._prepared_text is not None
               and (not ex7b['ok']) and ex7b.get('code') == 'receipt_not_in_prepared_state'
               and ad7b.submit_calls == 0 and c7b_after['use_count'] == 0 and c7b_after['status'] == 'pending',
               f"ex7={ex7.get('code')}(sub={ad7.submit_calls},kept={ad7._prepared_text is not None}) ex7b={ex7b.get('code')}(sub={ad7b.submit_calls},use={c7b_after['use_count']})")
    finally:
        db7.close()

    # S08: Normal valid control -> submits strictly ONCE!
    db8, _ = _make_db(td, 's08.sqlite3')
    try:
        # Remove event 5 so event 3 is the latest peer event in Room 1
        with db8:
            db8.execute("DELETE FROM events WHERE id=5")
        cr8 = RSE.create_manual_confirmation(db8, room_id=1, body='正常对照回复', person_id=2, trigger_event_ids=[3], send_intent='reply_to_message', bound_window_number=111, bound_dingtalk_pid=54190)
        ad8 = _sim(room_id=1, window_number=111, dingtalk_pid=54190)
        ex8 = RSE.execute_confirmed_real_send(db8, confirmation_id=cr8['confirmation']['confirmation_id'], body='正常对照回复', adapter=ad8)
        record('S08', '正常有效回复对照严格单次提交(submit=1, CONFIRMED_LOCAL)',
               ex8['ok'] and ex8.get('final_status') == 'CONFIRMED_LOCAL' and ad8.prepare_calls == 1 and ad8.submit_calls == 1,
               f"status={ex8.get('final_status')} prep={ad8.prepare_calls} sub={ad8.submit_calls}")
    finally:
        db8.close()


def run_section_n(td):
    print("\n=== Section N (N01-N06): GPT-Reproduced Notification Merge & 4-Channel Cases ===")

    # N01: Old & New same-body message ('收到' already exists as Event 3!)
    db1, _ = _make_db(td, 'n01.sqlite3')
    try:
        NW.ingest_notifications(db1, [
            {'app_name': '钉钉', 'title': '测试私聊甲', 'body': '收到', 'instance_id': 'nc:n01'}
        ], now_ts=1797960000.0)
        m_before = NW.reconcile_multichannel_with_events(db1, room_id=1)
        row_before = db1.execute("SELECT matched_event_id, status FROM multichannel_candidates ORDER BY id DESC LIMIT 1").fetchone()
        # Now genuinely NEW Event 400 ('收到') arrives!
        with db1:
            db1.execute("INSERT INTO events(id, room, author, direction, body, position, message_key, sent_at, source) VALUES(400, 1, 11, 'other', '收到', 10, 'mk_r1_400', '2026-12-23T10:00:00', 'passive')")
        m_after = NW.reconcile_multichannel_with_events(db1, room_id=1)
        row_after = db1.execute("SELECT matched_event_id, status FROM multichannel_candidates ORDER BY id DESC LIMIT 1").fetchone()
        record('N01', '新旧消息同文(收到)：新通知绝不误匹配旧事件3，新事件400到达后精准归并到400',
               m_before['merged'] == 0 and row_before[0] is None
               and m_after['merged'] == 1 and row_after[0] == 400 and row_after[1] == 'MERGED',
               f"before={row_before} after={row_after}")
    finally:
        db1.close()

    # N02: Short non-truncated text happens to be prefix of a longer message!
    db2, _ = _make_db(td, 'n02.sqlite3')
    try:
        NW.ingest_notifications(db2, [
            {'app_name': '钉钉', 'title': '测试私聊甲', 'body': '明天下午', 'instance_id': 'nc:n02_short'},
            {'app_name': '钉钉', 'title': '测试私聊甲', 'body': '明天下午...', 'instance_id': 'nc:n02_trunc'},
        ], now_ts=1797960100.0)
        with db2:
            db2.execute("INSERT INTO events(id, room, author, direction, body, position, message_key, sent_at, source) VALUES(401, 1, 11, 'other', '明天下午三点请到三楼会议室确认最终方案', 10, 'mk_r1_401', '2026-12-23T10:01:00', 'passive')")
        NW.reconcile_multichannel_with_events(db2, room_id=1)
        r_short = db2.execute("SELECT matched_event_id, status FROM multichannel_candidates WHERE instance_id='nc:n02_short'").fetchone()
        r_trunc = db2.execute("SELECT matched_event_id, status FROM multichannel_candidates WHERE instance_id='nc:n02_trunc'").fetchone()
        record('N02', '未截断短文本绝不按前缀误合并至长消息，仅明确截断通知按前缀归并',
               r_short[0] is None and r_short[1] != 'MERGED'
               and r_trunc[0] == 401 and r_trunc[1] == 'MERGED',
               f"short={r_short} trunc={r_trunc}")
    finally:
        db2.close()

    # N03: Stable message_key conflict NEVER falls back to body matching!
    db3, _ = _make_db(td, 'n03.sqlite3')
    try:
        NW.record_channel_candidate(
            db3, channel='session_list', room_id=1, room_candidate='测试私聊甲',
            sender_candidate='王明', preview_text='收到', message_key='mk_conflict_999',
        )
        m3 = NW.reconcile_multichannel_with_events(db3, room_id=1)
        r3 = db3.execute("SELECT matched_event_id, status FROM multichannel_candidates ORDER BY id DESC LIMIT 1").fetchone()
        record('N03', '稳定消息编号冲突时禁止回退正文匹配旧事件并标AMBIGUOUS保留证据',
               m3['merged'] == 0 and r3[0] is None and r3[1] == 'AMBIGUOUS',
               f"m3={m3} row={r3}")
    finally:
        db3.close()

    # N04: Repeated polling of SAME instance_id (3 times -> 1 candidate with occurrence_count=3!)
    db4, _ = _make_db(td, 'n04.sqlite3')
    try:
        for i in range(3):
            NW.ingest_notifications(db4, [
                {'app_name': '钉钉', 'title': '测试私聊甲', 'body': '同一横幅反复轮询', 'instance_id': 'nc:same-42'}
            ], now_ts=1797960200.0 + i * 2.0)
        ne_cnt, ne_occ = db4.execute("SELECT count(*), max(occurrence_count) FROM notification_events WHERE instance_id='nc:same-42'").fetchone()
        mc_cnt, mc_occ = db4.execute("SELECT count(*), max(occurrence_count) FROM multichannel_candidates WHERE instance_id='nc:same-42'").fetchone()
        record('N04', '相同instance_id重复轮询3次仅更新观测次数(occurrence_count=3)不建3条候选',
               ne_cnt == 1 and ne_occ == 3 and mc_cnt == 1 and mc_occ == 3,
               f"ne=({ne_cnt},{ne_occ}) mc=({mc_cnt},{mc_occ})")
    finally:
        db4.close()

    # N05: 3 identical banners with NO instance_id in same batch -> 1 candidate, occurrence_count=3, needs_count_verify=1!
    db5, _ = _make_db(td, 'n05.sqlite3')
    try:
        ev_before = db5.execute("SELECT count(*) FROM events").fetchone()[0]
        NW.ingest_notifications(db5, [
            {'app_name': '钉钉', 'title': '测试私聊甲', 'body': '无编号同文横幅'},
            {'app_name': '钉钉', 'title': '测试私聊甲', 'body': '无编号同文横幅'},
            {'app_name': '钉钉', 'title': '测试私聊甲', 'body': '无编号同文横幅'},
        ], now_ts=1797960300.0)
        ev_after = db5.execute("SELECT count(*) FROM events").fetchone()[0]
        mc_row = db5.execute("SELECT count(*), max(occurrence_count), max(needs_count_verify) FROM multichannel_candidates WHERE preview_text='无编号同文横幅'").fetchone()
        record('N05', '无编号同批3条同文横幅保留观测次数(3)与待全文核对标记(needs_count_verify=1)且零虚假事件',
               ev_before == ev_after and mc_row == (1, 3, 1),
               f"events={ev_before}->{ev_after} mc={mc_row}")
    finally:
        db5.close()

    # N06 (P1-01): 4-channel fusion -> 4 channel evidences merged onto 1 canonical event!
    db6, _ = _make_db(td, 'n06.sqlite3')
    try:
        NW.ingest_notifications(db6, [
            {'app_name': '钉钉', 'title': '测试私聊甲', 'body': '四通道统一归并正文', 'instance_id': 'nc:4ch'}
        ], now_ts=1797960400.0)
        NW.record_channel_candidate(db6, channel='session_list', room_id=1, room_candidate='测试私聊甲', sender_candidate='王明', preview_text='四通道统一归并正文')
        with db6:
            db6.execute("INSERT INTO events(id, room, author, direction, body, position, message_key, sent_at, source) VALUES(450, 1, 11, 'other', '四通道统一归并正文', 12, 'mk_4ch_450', '2026-12-23T10:15:00', 'passive')")
        NW.record_channel_candidate(db6, channel='chat_window', room_id=1, room_candidate='测试私聊甲', sender_candidate='王明', preview_text='四通道统一归并正文', message_key='mk_4ch_450')
        NW.record_channel_candidate(db6, channel='independent_chat_window', room_id=1, room_candidate='测试私聊甲', sender_candidate='王明', preview_text='四通道统一归并正文', message_key='mk_4ch_450')
        NW.reconcile_multichannel_with_events(db6, room_id=1)
        chs = sorted(r[0] for r in db6.execute("SELECT DISTINCT channel FROM multichannel_candidates WHERE matched_event_id=450 AND status='MERGED'").fetchall())
        ev_cnt = db6.execute("SELECT count(*) FROM events WHERE body='四通道统一归并正文'").fetchone()[0]
        record('N06', '四通道(通知/会话列表/主窗/独立窗)保留独立证据并归并至1条规范事件',
               chs == ['chat_window', 'independent_chat_window', 'notification_banner', 'session_list'] and ev_cnt == 1,
               f"channels={chs} ev_cnt={ev_cnt}")
    finally:
        db6.close()


def run_section_b(td):
    print("\n=== Section B (B01-B07): Formal Queue, Switch/Restore, Backfill, Account & Capabilities ===")

    # B01 (P0-04): Formal task queue auto-enqueues from notifications, deduplicates, recovers after restart!
    db1, _ = _make_db(td, 'b01.sqlite3')
    try:
        NW.ingest_notifications(db1, [
            {'app_name': '钉钉', 'title': '测试私聊甲', 'body': '队列调度来信', 'instance_id': 'nc:b01'}
        ], now_ts=1797960500.0)
        h1 = {'window_mode_7': 'background_occluded', 'window_number': 111}
        t1 = BGO.run_background_ops_tick(db1, h1, window_number=111, bridge_fn=lambda a: {'ok': True, 'window_mode_7': 'background_occluded', 'web_area_readable': True})
        t2 = BGO.run_background_ops_tick(db1, h1, window_number=111, bridge_fn=lambda a: {'ok': True, 'window_mode_7': 'background_occluded', 'web_area_readable': True})
        q_tot = db1.execute("SELECT count(*) FROM background_task_queue").fetchone()[0]
        # Simulate crash leaving task RUNNING -> restart recovery must restore to QUEUED!
        with db1:
            db1.execute("UPDATE background_task_queue SET state='RUNNING', lease_owner='dead-worker'")
        rec_q = BGO.recover_background_queue_on_restart(db1)
        st_after = db1.execute("SELECT state, reason FROM background_task_queue LIMIT 1").fetchone()
        record('B01', '正式后台任务队列自动接入通知/防重复入队/重启恢复可追踪',
               t1['enqueued'] == 1 and t2['enqueued'] == 0 and q_tot == 1
               and rec_q['recovered_running'] == 1 and st_after == ('QUEUED', 'recovered_after_restart'),
               f"t1={t1['enqueued']} t2={t2['enqueued']} tot={q_tot} rec={rec_q} after={st_after}")
    finally:
        db1.close()

    # B02 (P0-05): Authorized switch + read + restore origin; consent required for unread change; restore failure returns ok=False!
    db2, _ = _make_db(td, 'b02.sqlite3')
    try:
        # Without allow_change_unread consent -> blocked!
        r_no_consent = BGO.select_session_zero_interference(
            db2, room_id=2, room_title='测试私聊乙', origin_room_title='测试私聊甲',
            may_change_unread=True, env_state={'window_mode_7': 'background_occluded'},
        )
        # Grant consent -> switch + read + restore succeeds!
        BGO.update_background_policy(db2, {'background_mode':'user_idle','allow_change_unread': True})
        calls = []
        def _ax_switch_ok(args):
            calls.append(args)
            return {'ok': True, 'reason': 'ok', 'method': 'ax_press', 'window_mode_7': 'background_occluded', 'window_number': 111, 'focus_stole': False, 'mouse_moved': False}
        read_called = []
        r_ok = BGO.select_session_zero_interference(
            db2, room_id=2, room_title='测试私聊乙', origin_room_title='测试私聊甲',
            window_number=111, bridge_fn=_ax_switch_ok,
            read_body_fn=lambda **kw: (read_called.append(kw) or {'ok': True, 'rows': 3}),
            may_change_unread=True, env_state={'window_mode_7': 'background_occluded'},
        )
        # Restore failure MUST return ok=False!
        step_n = [0]
        def _ax_restore_fail(args):
            step_n[0] += 1
            if step_n[0] == 1:
                return {'ok': True, 'reason': 'ok', 'method': 'ax_press', 'window_mode_7': 'background_occluded', 'focus_stole': False, 'mouse_moved': False}
            return {'ok': False, 'reason': 'origin_not_found', 'window_mode_7': 'background_occluded', 'focus_stole': False, 'mouse_moved': False}
        r_fail_rest = BGO.select_session_zero_interference(
            db2, room_id=2, room_title='测试私聊乙', origin_room_title='测试私聊甲',
            window_number=111, bridge_fn=_ax_restore_fail,
            may_change_unread=True, env_state={'window_mode_7': 'background_occluded'},
        )
        record('B02', '授权后台切换(需改未读同意)+读取+恢复原会话且恢复失败不报成功',
               (not r_no_consent['ok']) and r_no_consent['reason'] == 'forbidden_change_unread_state'
               and r_ok['ok'] and r_ok['origin_restored'] and len(calls) == 2 and len(read_called) == 1
               and (not r_fail_rest['ok']) and r_fail_rest['reason'] == 'origin_session_restore_failed',
               f"no_c={r_no_consent['reason']} ok={r_ok['ok']}/rest={r_ok['origin_restored']} fail_rest={r_fail_rest['reason']}")
    finally:
        db2.close()

    # B03 (P0-06): History backfill MUST verify scroll change, capture BEFORE restore, AND fail if unchanged or restore fails!
    db3, _ = _make_db(td, 'b03.sqlite3')
    try:
        BGO.update_background_policy(db3, {'background_mode':'user_idle'})
        # Case 1: Position unchanged -> MUST return ok=False!
        r_unch = BGO.scroll_history_zero_interference(
            db3, room_id=1, delta=-120,
            bridge_fn=lambda a: {'ok': True, 'window_mode_7': 'background_occluded', 'original_scroll_value': 1.0, 'new_scroll_value': 1.0, 'focus_stole': False, 'mouse_moved': False},
            env_state={'window_mode_7': 'background_occluded'},
        )
        # Case 2: Position moved, capture ran, restore FAILED -> MUST return ok=False!
        def _bridge_restore_fail(args):
            if '--restore-value' in args:
                return {'ok': False, 'reason': 'scroll_restore_failed', 'window_mode_7': 'background_occluded', 'original_scroll_value': 0.5, 'new_scroll_value': 0.5, 'focus_stole': False, 'mouse_moved': False}
            return {'ok': True, 'window_mode_7': 'background_occluded', 'original_scroll_value': 1.0, 'new_scroll_value': 0.5, 'focus_stole': False, 'mouse_moved': False}
        r_rf = BGO.scroll_history_zero_interference(
            db3, room_id=1, delta=-120, restore_after=True, bridge_fn=_bridge_restore_fail,
            capture_history_fn=lambda **kw: {'ok': True, 'inserted': 2, 'duplicates': 1},
            env_state={'window_mode_7': 'background_occluded'},
        )
        # Case 3: Full valid scroll -> capture BEFORE restore -> verified restore -> ok=True!
        order = []
        def _bridge_ok(args):
            if '--restore-value' in args:
                order.append('restore')
                return {'ok': True, 'window_mode_7': 'background_occluded', 'original_scroll_value': 0.5, 'new_scroll_value': 1.0, 'focus_stole': False, 'mouse_moved': False}
            order.append('scroll')
            return {'ok': True, 'window_mode_7': 'background_occluded', 'original_scroll_value': 1.0, 'new_scroll_value': 0.5, 'focus_stole': False, 'mouse_moved': False}
        r_full = BGO.scroll_history_zero_interference(
            db3, room_id=1, delta=-120, restore_after=True, bridge_fn=_bridge_ok,
            capture_history_fn=lambda **kw: (order.append('capture') or {'ok': True, 'inserted': 3, 'duplicates': 0}),
            env_state={'window_mode_7': 'background_occluded'},
        )
        record('B03', '历史补录严格校验滚动位移/先采后复原/恢复失败不报成功',
               (not r_unch['ok']) and r_unch['reason'] == 'scroll_position_unchanged'
               and (not r_rf['ok']) and r_rf['reason'] == 'scroll_restore_failed'
               and r_full['ok'] and r_full['restored'] and order == ['scroll', 'capture', 'restore'],
               f"unch={r_unch['reason']} rf={r_rf['reason']} full={r_full['ok']} order={order}")
    finally:
        db3.close()

    # B04 (P1-02): Historical binding vs Live verified identity!
    db4, _ = _make_db(td, 'b04.sqlite3')
    try:
        ev_live = BGS.resolve_real_account_evidence(db4, observed_self_label='陈经理', observed_dingtalk_pid=54190, window_readable=True)
        ev_unr = BGS.resolve_real_account_evidence(db4, observed_dingtalk_pid=54190, window_readable=False)
        ev_chg = BGS.resolve_real_account_evidence(db4, observed_self_label='其他人账号', observed_dingtalk_pid=54190, window_readable=True)
        record('B04', '严格区分历史账号绑定与实时账号核验(不可读/切换账号禁止实时确认)',
               ev_live['account_verified'] and ev_live['live_account_verified'] and ev_live['historical_account_binding_valid']
               and (not ev_unr['account_verified']) and (not ev_unr['live_account_verified']) and ev_unr['historical_account_binding_valid']
               and ev_unr['account_evidence_source'] == 'historical_binding_only_window_unreadable'
               and (not ev_chg['account_verified']) and (not ev_chg['live_account_verified']),
               f"live={ev_live['live_account_verified']} unr={ev_unr['account_evidence_source']} chg={ev_chg['account_evidence_source']}")
    finally:
        db4.close()

    # B05 (P1-03): Unreadable states (other_space / minimized / hidden) pause tasks without focus steal, then auto-resume!
    db5, _ = _make_db(td, 'b05.sqlite3')
    try:
        NW.ingest_notifications(db5, [
            {'app_name': '钉钉', 'title': '测试私聊甲', 'body': '不可读态暂存验证', 'instance_id': 'nc:b05'}
        ], now_ts=1797960600.0)
        h5 = {'window_mode_7': 'other_space', 'window_number': 111}
        t_os = BGO.run_background_ops_tick(db5, h5, window_number=111, bridge_fn=lambda a: {'ok': True, 'window_mode_7': 'other_space'})
        st_os = db5.execute("SELECT state, reason FROM background_task_queue LIMIT 1").fetchone()
        # Now window recovers to background_occluded AND event arrives -> auto-resumes & reconciles!
        with db5:
            db5.execute("INSERT INTO events(id, room, author, direction, body, position, message_key, sent_at, source) VALUES(501, 1, 11, 'other', '不可读态暂存验证', 20, 'mk_b05', '2026-12-23T10:30:00', 'passive')")
        h5['window_mode_7'] = 'background_occluded'
        t_rec = BGO.run_background_ops_tick(db5, h5, window_number=111, bridge_fn=lambda a: {'ok': True, 'window_mode_7': 'background_occluded', 'web_area_readable': True})
        st_rec = db5.execute("SELECT state, reason FROM background_task_queue LIMIT 1").fetchone()
        record('B05', '不可读态(other_space)保留待办不抢焦点不猜正文，窗口恢复后自动继续完成',
               st_os == ('PAUSED_UNREADABLE', 'window_unreadable:other_space')
               and st_rec[0] == 'DONE' and 'merged:1' in st_rec[1],
               f"other_space={st_os} recovered={st_rec}")
    finally:
        db5.close()

    # B06 (P1-04): Dynamic capability refresh distinguishes controls_detected / temporarily_unavailable / awaiting_user_authorization / verified!
    db6, _ = _make_db(td, 'b06.sqlite3')
    try:
        h6 = {'window_mode_7': 'other_space', 'window_number': 111}
        BGO.run_background_ops_tick(db6, h6, window_number=111, bridge_fn=lambda a: {'ok': True, 'window_mode_7': 'other_space'})
        c_os = BGO.get_capabilities(db6)
        h6['window_mode_7'] = 'background_occluded'
        BGO.run_background_ops_tick(
            db6, h6, window_number=111,
            bridge_fn=lambda a: {
                'ok': True, 'window_mode_7': 'background_occluded',
                'web_area_readable': True, 'sidebar_row_axselected_settable': True,
                'chat_scrollbar_found': False, 'chat_scrollbar_value_settable': False,
                'composer_unique': True, 'composer_value_settable': True,
                'send_button_unique': True, 'send_button_axpress': True,
            },
        )
        c_occ = BGO.get_capabilities(db6)
        record('B06', '窗口状态变化自动刷新能力表并区分暂不可用/检测到控件/等待授权/已执行成功',
               c_os['supports_background_select']['status'] == 'temporarily_unavailable'
               and c_occ['supports_background_read']['status'] == 'verified'
               and c_occ['supports_background_select']['status'] == 'controls_detected'
               and c_occ['supports_background_scroll']['status'] == 'unsupported'
               and c_occ['supports_background_write']['status'] == 'awaiting_user_authorization'
               and c_occ['supports_background_send']['status'] == 'awaiting_user_authorization',
               f"os_sel={c_os['supports_background_select']['status']} occ=({c_occ['supports_background_read']['status']},{c_occ['supports_background_select']['status']},{c_occ['supports_background_scroll']['status']},{c_occ['supports_background_write']['status']})")
    finally:
        db6.close()

    # B07: Build 4033 full version, binary, and strict signature alignment
    app_p = rp_config.APP_BUNDLE
    pl = plistlib.loads((app_p / 'Contents' / 'Info.plist').read_bytes())
    cs = subprocess.run(['codesign', '--verify', '--deep', '--strict', str(app_p)], capture_output=True, text=True).returncode
    bins_ok = all((V4_DIR / b).is_file() for b in ('window_probe', 'dingtalk_send_bridge', 'notification_probe', 'bg_ops_bridge'))
    app_v = str(pl.get('CFBundleVersion') or '')
    record('B07', 'Build>=4033正式应用/全部代码常量/原生二进制与严格签名100%对齐',
           app_v.isdigit() and int(app_v) >= 4033 and pl.get('CFBundleIdentifier') == 'app.replypilot.desktop'
           and auto_sync.CODE_BUILD_VERSION == app_v and RP.EXECUTION_BUILD_VERSION == app_v
           and RSE.PHASE5_BUILD_VERSION == app_v and cs == 0 and bins_ok,
           f"app={app_v} auto={auto_sync.CODE_BUILD_VERSION} rse={RSE.PHASE5_BUILD_VERSION} cs={cs}")


def main():
    with tempfile.TemporaryDirectory(prefix='xinjian_p5r3_') as td:
        run_section_s(td)
        run_section_n(td)
        run_section_b(td)
    passed = sum(1 for r in RESULTS if r[2])
    failed = [r for r in RESULTS if not r[2]]
    print(f"\n=== Phase 5 Round 2 Rectification (Build 4033) Summary: {passed}/{len(RESULTS)} PASS, {len(failed)} FAIL ===")
    for r in failed:
        print(f"  FAILED: {r[0]} [{r[1]}] -> {r[3]}")
    sys.exit(0 if not failed else 1)


if __name__ == '__main__':
    main()

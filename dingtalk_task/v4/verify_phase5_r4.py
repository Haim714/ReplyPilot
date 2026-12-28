#!/usr/bin/env python3
"""
Phase 5 Round 2+ Verification Suite (Build 4034):
  4-Layer Multi-Contact Zero-Interference Background Viewing Engine (M01-M10):
  - Layer 0: 4-tier priority triage & low-priority ack-only group deferral
  - Layer 1: Independent popped-out window zero-click bypass
  - Layer 2+3: Pure-AX single-batch multi-contact viewing + origin restore
  - Unread Red-Dot Compensation Ledger (`assistant_read_records`)
  - Mid-batch user-activity instant abort & real-send mutual exclusion lock

100% isolated temporary SQLite databases. ZERO real sends. ZERO real DingTalk writes.
"""

import base64
import json
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
import config as rp_config
from pathlib import Path

V4_DIR = Path(__file__).resolve().parent
if str(V4_DIR) not in sys.path:
    sys.path.insert(0, str(V4_DIR))

import auto_sync
import background_ops as BGO
import contacts as CT
import notification_watcher as NW
import real_send_executor as RSE
import reply_policy as RP
import room_identity as RI
import sync as S

RESULTS = []


def record(code, title, passed, detail=''):
    RESULTS.append((code, title, bool(passed), str(detail)))
    tag = 'PASS' if passed else 'FAIL'
    print(f"[{tag}] {code}: {title}" + (f" | {detail}" if detail else ''))


def _make_db(td, name='p5r4.sqlite3'):
    p = Path(td) / name
    tl = S.Timeline(str(p))
    db = tl.db
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    CT.install(db)
    RI.install(db)
    RSE.install_phase5_tables(db)
    NW.install_multichannel_tables(db)
    BGO.install_background_ops_tables(db)
    if db.in_transaction:
        db.commit()
    with db:
        db.execute("INSERT INTO conversations(id, title, source_key, platform, account_id, kind, identity_status) VALUES(1, '当前原会话', 'dm_0', 'dingtalk', 'default', 'direct', 'confirmed')")
        db.execute("INSERT INTO conversations(id, title, source_key, platform, account_id, kind, identity_status) VALUES(2, '张总VIP', 'dm_vip', 'dingtalk', 'default', 'direct', 'confirmed')")
        db.execute("INSERT INTO conversations(id, title, source_key, platform, account_id, kind, identity_status) VALUES(3, '研发项目群', 'grp_at', 'dingtalk', 'default', 'group', 'confirmed')")
        db.execute("INSERT INTO conversations(id, title, source_key, platform, account_id, kind, identity_status) VALUES(4, '普通同事小李', 'dm_norm', 'dingtalk', 'default', 'direct', 'confirmed')")
        db.execute("INSERT INTO conversations(id, title, source_key, platform, account_id, kind, identity_status) VALUES(5, '闲聊通知群', 'grp_low', 'dingtalk', 'default', 'group', 'confirmed')")
        db.execute("INSERT OR REPLACE INTO people(id, name, display_name, job_title, identity_status) VALUES(1, '我', '我', '', 'confirmed'), (2, '张总', '张总', '老板/VIP', 'confirmed'), (3, '小李', '小李', '同事', 'confirmed')")
        db.execute("INSERT INTO identities(id, room, label, sender_type, person) VALUES(11, 2, '张总', 'human', 2), (12, 4, '小李', 'human', 3)")
    return db


def _decode_title(args):
    if '--title-b64' in args:
        i = args.index('--title-b64')
        return base64.b64decode(args[i + 1]).decode('utf-8')
    return ''


def run_all(td):
    print("\n=== Phase 5 Round 2+ (Build 4034): 4-Layer Zero-Interference Multi-Contact Viewing ===")

    # M01: Layer 0 4-tier priority triage & ack-only group deferral
    db1 = _make_db(td, 'm01.sqlite3')
    try:
        t_vip = BGO.classify_room_priority(db1, room_id=2, preview_text='下午发我报价')
        t_at = BGO.classify_room_priority(db1, room_id=3, has_at_self=True, preview_text='@你 请确认接口')
        t_dm = BGO.classify_room_priority(db1, room_id=4, preview_text='在吗')
        t_grp = BGO.classify_room_priority(db1, room_id=5, preview_text='明天评审材料已上传')
        t_ack = BGO.classify_room_priority(db1, room_id=5, preview_text='收到')
        record('M01', '第0层4级优先级分流(VIP>群@我>私聊>普通群)且群内纯「收到」延后免切窗',
               t_vip['priority'] < t_at['priority'] < t_dm['priority'] < t_grp['priority']
               and (not t_vip['defer']) and t_ack['defer'],
               f"vip={t_vip['priority']} at={t_at['priority']} dm={t_dm['priority']} grp={t_grp['priority']} ack_defer={t_ack['defer']}")
    finally:
        db1.close()

    # M02: Layer 1 independent popped-out window zero-click bypass
    db2 = _make_db(td, 'm02.sqlite3')
    try:
        with db2:
            db2.execute("""CREATE TABLE IF NOT EXISTS session_sync_tasks(
                id INTEGER PRIMARY KEY, room_id INTEGER, room_title TEXT, unread_count INTEGER, last_preview TEXT, status TEXT
            )""")
            db2.execute("INSERT INTO session_sync_tasks(room_id, room_title, unread_count, last_preview, status) VALUES(2, '张总VIP', 2, '看看方案', 'waiting_recheck')")
            db2.execute("INSERT INTO session_sync_tasks(room_id, room_title, unread_count, last_preview, status) VALUES(4, '普通同事小李', 1, '发你了', 'waiting_recheck')")
            db2.execute("INSERT INTO session_sync_tasks(room_id, room_title, unread_count, last_preview, status) VALUES(5, '闲聊通知群', 1, '收到', 'waiting_recheck')")
        enq = BGO.enqueue_from_pending_sources(db2, window_number=111, popout_room_titles=['张总VIP'])
        q_rooms = [r[0] for r in db2.execute("SELECT room_id FROM background_task_queue ORDER BY priority ASC").fetchall()]
        record('M02', '第1层独立弹出副窗自动跳过点击切换且低优群预览自动延后',
               enq['covered_by_popout'] == 1 and enq['deferred_low_priority'] == 1 and q_rooms == [4],
               f"enq={enq} queued_rooms={q_rooms}")
    finally:
        db2.close()

    # M03 + M04: Single-batch 3-contact priority viewing + origin restore + unread red-dot compensation!
    db3 = _make_db(td, 'm03.sqlite3')
    try:
        BGO.update_background_policy(db3, {'background_mode': 'user_idle', 'allow_change_unread': True})
        # Enqueue in REVERSE priority order (normal DM first, @me second, VIP last) to prove priority sorting!
        BGO.enqueue_background_task(db3, room_id=4, room_title='普通同事小李', task_type='select_session', priority=30, window_number=111, payload={'unread_before': 1})
        BGO.enqueue_background_task(db3, room_id=3, room_title='研发项目群', task_type='select_session', priority=20, window_number=111, payload={'unread_before': 2})
        BGO.enqueue_background_task(db3, room_id=2, room_title='张总VIP', task_type='select_session', priority=10, window_number=111, payload={'unread_before': 3})

        switch_seq = []
        def _mock_ax(args):
            t = _decode_title(args)
            switch_seq.append(t)
            return {'ok': True, 'reason': 'ok', 'method': 'ax_selected', 'window_mode_7': 'background_occluded',
                    'window_number': 111, 'focus_stole': False, 'mouse_moved': False, 'clipboard_touched': False}

        rep = BGO.run_multi_contact_batch_view(
            db3, origin_room_title='当前原会话', window_number=111,
            bridge_fn=_mock_ax,
            read_and_ingest_fn=lambda **kw: {'ok': True, 'inserted': 2, 'first_event_id': 10, 'last_event_id': 11},
            env_state={'frontmost_bundle': 'com.google.Chrome', 'window_mode_7': 'background_occluded'},
        )
        record('M03', '多联系人单批零干扰纯AX按优先级顺序切换(VIP→@群→私聊)并自动复原原会话',
               rep['ok'] and rep['processed_count'] == 3 and rep['origin_restored'] and rep['zero_interference_confirmed']
               and switch_seq == ['张总VIP', '研发项目群', '普通同事小李', '当前原会话'],
               f"seq={switch_seq} rep={rep['reason']}")

        reads = BGO.list_unacknowledged_assistant_reads(db3)
        ack_r = BGO.acknowledge_assistant_reads(db3)
        reads_after = BGO.list_unacknowledged_assistant_reads(db3)
        record('M04', '助手后台代读未读红点补偿账本完整落库并支持标记已查阅',
               len(reads) == 3 and all(r['new_events_fetched'] == 2 and (not r['focus_stole']) and (not r['mouse_moved']) for r in reads)
               and ack_r['acknowledged_count'] == 3 and len(reads_after) == 0,
               f"reads={len(reads)} acked={ack_r['acknowledged_count']} rem={len(reads_after)}")
    finally:
        db3.close()

    # M05: Mid-batch user-activity instant abort + guaranteed origin restore!
    db5 = _make_db(td, 'm05.sqlite3')
    try:
        BGO.update_background_policy(db5, {'background_mode': 'user_idle', 'allow_change_unread': True})
        BGO.enqueue_background_task(db5, room_id=2, room_title='张总VIP', task_type='select_session', priority=10, window_number=111)
        BGO.enqueue_background_task(db5, room_id=4, room_title='普通同事小李', task_type='select_session', priority=30, window_number=111)
        seq5 = []
        active_flag = [False]
        def _mock_ax5(args):
            t = _decode_title(args)
            seq5.append(t)
            if t == '张总VIP':
                active_flag[0] = True  # User touches mouse/keyboard right after Room 1!
            return {'ok': True, 'reason': 'ok', 'method': 'ax_selected', 'window_mode_7': 'background_occluded', 'focus_stole': False, 'mouse_moved': False}
        rep5 = BGO.run_multi_contact_batch_view(
            db5, origin_room_title='当前原会话', window_number=111,
            bridge_fn=_mock_ax5, is_user_active_fn=lambda: active_flag[0],
            env_state={'frontmost_bundle': 'com.google.Chrome', 'window_mode_7': 'background_occluded'},
        )
        rem_q = db5.execute("SELECT count(*) FROM background_task_queue WHERE state='QUEUED'").fetchone()[0]
        record('M05', '批量查看中途用户一动键鼠立即中断剩余会话并自动复原原会话',
               rep5['reason'] == 'user_became_active_mid_batch' and rep5['processed_count'] == 1
               and rep5['origin_restored'] and seq5 == ['张总VIP', '当前原会话'] and rem_q == 1,
               f"seq={seq5} reason={rep5['reason']} rem_q={rem_q}")
    finally:
        db5.close()

    # M06: Real-Send mutual exclusion lock!
    db6 = _make_db(td, 'm06.sqlite3')
    try:
        BGO.update_background_policy(db6, {'background_mode': 'user_idle', 'allow_change_unread': True})
        BGO.enqueue_background_task(db6, room_id=2, room_title='张总VIP', task_type='select_session', priority=10, window_number=111)
        with db6:
            db6.execute("""
                INSERT INTO real_send_receipts(
                    receipt_id, task_id, confirmation_id, platform, account_id, room_id, room_kind,
                    reply_kind, body_hash, body_len, body_safe_summary, final_status, is_simulated
                ) VALUES('RCP-MUTEX', 'RS-MUTEX', 'CNF-MUTEX', 'dingtalk', 'default', 1, 'direct',
                         'manual_confirmed', 'h', 2, 'ok', 'SUBMITTING', 0)
            """)
        rep6 = BGO.run_multi_contact_batch_view(db6, origin_room_title='当前原会话', window_number=111, env_state={'window_mode_7': 'background_occluded'})
        record('M06', '真实发送执行中严格互斥锁禁止后台切窗防串会话',
               (not rep6['ok']) and rep6['reason'] == 'real_send_in_flight_mutex' and rep6['processed_count'] == 0,
               f"rep={rep6}")
    finally:
        db6.close()

    # M07: Unread consent gate (default allow_change_unread=False strictly blocks!)
    db7 = _make_db(td, 'm07.sqlite3')
    try:
        BGO.enqueue_background_task(db7, room_id=2, room_title='张总VIP', task_type='select_session', priority=10, window_number=111)
        rep7 = BGO.run_multi_contact_batch_view(db7, origin_room_title='当前原会话', window_number=111, env_state={'window_mode_7': 'background_occluded'})
        record('M07', '默认关闭allow_change_unread时严格拦截后台代看切换',
               (not rep7['ok']) and rep7['reason'] == 'forbidden_change_unread_state' and rep7['processed_count'] == 0,
               f"rep={rep7['reason']}")
    finally:
        db7.close()

    # M08: Origin restore failure honestly returns ok=False!
    db8 = _make_db(td, 'm08.sqlite3')
    try:
        BGO.update_background_policy(db8, {'background_mode': 'user_idle', 'allow_change_unread': True})
        BGO.enqueue_background_task(db8, room_id=2, room_title='张总VIP', task_type='select_session', priority=10, window_number=111)
        def _mock_restore_fail(args):
            t = _decode_title(args)
            if t == '当前原会话':
                return {'ok': False, 'reason': 'target_session_not_found', 'window_mode_7': 'background_occluded', 'focus_stole': False, 'mouse_moved': False}
            return {'ok': True, 'reason': 'ok', 'method': 'ax_selected', 'window_mode_7': 'background_occluded', 'focus_stole': False, 'mouse_moved': False}
        rep8 = BGO.run_multi_contact_batch_view(db8, origin_room_title='当前原会话', window_number=111, bridge_fn=_mock_restore_fail, env_state={'window_mode_7': 'background_occluded'})
        record('M08', '批量查看结束后若原会话恢复失败如实返回ok=False绝不虚报成功',
               (not rep8['ok']) and (not rep8['origin_restored']) and rep8['reason'] == 'origin_session_restore_failed',
               f"rep={rep8['ok']}/{rep8['reason']}")
    finally:
        db8.close()

    # M09: run_background_ops_tick delegates seamlessly to batch viewer when opted-in!
    db9 = _make_db(td, 'm09.sqlite3')
    try:
        BGO.update_background_policy(db9, {'background_mode': 'user_idle', 'allow_change_unread': True})
        BGO.enqueue_background_task(db9, room_id=2, room_title='张总VIP', task_type='select_session', priority=10, window_number=111)
        h9 = {'window_mode_7': 'background_occluded', 'window_number': 111, '_last_cap_window_mode_7': 'background_occluded'}
        rep9 = BGO.run_background_ops_tick(
            db9, h9, window_number=111, origin_room_title='当前原会话',
            bridge_fn=lambda a: {'ok': True, 'reason': 'ok', 'method': 'ax_selected', 'window_mode_7': 'background_occluded', 'focus_stole': False, 'mouse_moved': False},
            read_body_fn=lambda **kw: {'ok': True, 'inserted': 1},
            allow_live_window_ops=True,
            env_state={'window_mode_7': 'background_occluded'},
        )
        record('M09', '明确允许空闲代看时后台调度心跳接通多联系人批量代看',
               rep9['ok'] and rep9['last_action'].startswith('batch_view:1:ok') and len(BGO.list_unacknowledged_assistant_reads(db9)) == 1,
               f"action={rep9['last_action']}")
    finally:
        db9.close()

    # M10: Build 4034 full alignment
    app_p = rp_config.APP_BUNDLE
    pl = plistlib.loads((app_p / 'Contents' / 'Info.plist').read_bytes())
    cs = subprocess.run(['codesign', '--verify', '--deep', '--strict', str(app_p)], capture_output=True, text=True).returncode
    record('M10', 'Build 4034正式应用/全部代码版本/严格签名完全一致',
           pl.get('CFBundleVersion') == '4034' and auto_sync.CODE_BUILD_VERSION == '4034'
           and RP.EXECUTION_BUILD_VERSION == '4034' and RSE.PHASE5_BUILD_VERSION == '4034' and cs == 0,
           f"app={pl.get('CFBundleVersion')} auto={auto_sync.CODE_BUILD_VERSION} rse={RSE.PHASE5_BUILD_VERSION} cs={cs}")


def main():
    with tempfile.TemporaryDirectory(prefix='xinjian_p5r4_') as td:
        run_all(td)
    passed = sum(1 for r in RESULTS if r[2])
    failed = [r for r in RESULTS if not r[2]]
    print(f"\n=== Phase 5 Round 2+ (Build 4034) Summary: {passed}/{len(RESULTS)} PASS, {len(failed)} FAIL ===")
    for r in failed:
        print(f"  FAILED: {r[0]} [{r[1]}] -> {r[3]}")
    sys.exit(0 if not failed else 1)


if __name__ == '__main__':
    main()

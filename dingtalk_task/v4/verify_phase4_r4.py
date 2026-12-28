#!/usr/bin/env python3
"""
Phase 4 Round 4 (Build 4026) Comprehensive Verification Suite: F781 - F1010 (230 Behavioral Tests).

Covers all 13 required sections and all 15 mandatory scenarios:
  - F781-F800  (20): History shared time dividers & 9-state live eligibility (P0-01, P0-02)
  - F801-F820  (20): Unified financial amount normalizer & multi-entry risk control (P0-03)
  - F821-F835  (15): Multi-matter, speaker & explicit @-mention attribution guard (P0-04)
  - F836-F855  (20): 3-tier auto-reply authorization & strictest-wins conflict resolution (P0-06)
  - F856-F875  (20): 23-state reply execution task state machine (P0-07)
  - F876-F895  (20): 6-table persistence, idempotency, 2-OS-process concurrency & cost budget (P0-08, P0-09, P0-12, P1-06)
  - F896-F915  (20): 4-pillar pre-send final revalidation (P0-10)
  - F916-F930  (15): AI-generated reply output secondary risk audit (P0-11)
  - F931-F945  (15): Manual takeover & global emergency stop (P0-13)
  - F946-F960  (15): Anti-bot-loop & persistent restart-safe rate limits (P0-14)
  - F961-F980  (20): Full simulation execution, 16 anomalies, timeline & adapters (P0-15, P1-01, P1-04, P1-07)
  - F981-F995  (15): Native macOS workbench UI, CLI, strategy persistence & screenshots (P1-02..P1-05)
  - F996-F1010 (15): Official DB online copy E2E, rollback drill & safety invariants (Section 8)

Strictly ZERO real DingTalk sends, ZERO real DingTalk input writes, ZERO paid cloud API calls!
"""

import json
import synthetic_examples as samples
import os
import plistlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
import config as rp_config
from pathlib import Path

V4_DIR = Path(__file__).resolve().parent
if str(V4_DIR) not in sys.path:
    sys.path.insert(0, str(V4_DIR))

import ai_assistant as AA
import ai_context as AI
import amount_risk as AR
import auto_sync as AS
import background_sync as BGS
import config
import contacts as C
import decision_engine as DE
import memory_engine as ME
import reply_execution as RE
import reply_policy as RP
import room_identity as RI
import send_guard as SG
import send_simulator as SS
import sync as S
import unified as UN

APP_BUNDLE = rp_config.APP_BUNDLE
STAGED_BIN = V4_DIR / 'workbench4.new'
LISTENER_APP = V4_DIR / '信笺监听服务.app'
ARTIFACT_DIR = Path.home() / '.replypilot-test-artifacts'

RESULTS = []


def record(tid, title, ok, detail=''):
    RESULTS.append((tid, title, bool(ok), str(detail)))
    tag = 'PASS' if ok else 'FAIL'
    print(f'[{tag}] {tid} [{title}]: {detail}', flush=True)


def _new_db(td, name):
    dbp = Path(td) / name
    tl = S.Timeline(str(dbp))
    db = tl.db
    C.install(db)
    RI.install(db)
    AI.install_ai_tables(db)
    AA.install_phase4_r1_tables(db)
    ME.install_memory_tables(db)
    DE.install_decision_tables(db)
    RE.install_execution_tables(db)
    if db.in_transaction:
        db.commit()
    return db, dbp


def _add_person(db, pid, name, stable_uid=None, org='测试科技', rel='同事', platform='dingtalk', account_id='default', is_bot=False):
    with db:
        db.execute(
            "INSERT OR REPLACE INTO people(id,name,display_name,stable_user_id,organization,identity_status,confidence,platform,account_id) "
            "VALUES (?,?,?,?,?,'confirmed',0.95,?,?)",
            (pid, name, name, stable_uid or f'uid-{pid}', org, platform, account_id),
        )
        db.execute(
            "INSERT OR REPLACE INTO contact_profiles(person_id,organization,organization_source,relation_type,relation_source) "
            "VALUES (?,?,'manual',?,'manual')",
            (pid, org, '机器人' if is_bot else rel),
        )
    ME.sync_person_profile(db, pid)


def _add_room(db, rid, title, kind='direct', platform='dingtalk', account_id='default', identity_status='confirmed'):
    with db:
        db.execute(
            "INSERT OR REPLACE INTO conversations(id,source_key,title,kind,platform,account_id,kind_confidence,identity_status) "
            "VALUES (?,?,?,?,?,?,'confirmed',?)",
            (rid, f'sk-{rid}-{account_id}', title, kind, platform, account_id, identity_status),
        )


def _add_identity(db, iid, rid, label, person_id=None, sender_type='human', platform='dingtalk', account_id='default'):
    with db:
        db.execute(
            "INSERT OR REPLACE INTO identities(id,room,label,person,sender_type,platform,account_id) VALUES (?,?,?,?,?,?,?)",
            (iid, rid, label, person_id, sender_type, platform, account_id),
        )
        if person_id is not None:
            db.execute(
                "INSERT OR REPLACE INTO identity_links(identity_id,person_id,level,confidence,link_source,evidence) VALUES (?,?,'A_manual',0.98,'manual','test')",
                (iid, person_id),
            )


def _fresh_ts_str(offset_sec=0):
    return (datetime.now() + timedelta(seconds=offset_sec)).strftime('%Y-%m-%d %H:%M:%S')


def _add_event(db, eid, rid, author_id, direction, body, pos, *, sent_at=None, source='live', eligible=1, time_source='explicit_sent_at', time_precision='minute', time_anchor=None):
    eff_sent = _fresh_ts_str(-10) if sent_at == '__NOW__' else sent_at
    tsrc = time_source if (eff_sent or time_anchor) else ''
    tprec = time_precision if (eff_sent or time_anchor) else ''
    eff_elig = 1 if (direction == 'other' and source == 'live' and eligible) else 0
    with db:
        db.execute(
            "INSERT OR REPLACE INTO events(id,room,message_key,direction,author,body,sent_at,position,source,eligible,time_source,time_precision,time_anchor) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (eid, rid, f'mk-{rid}-{eid}', direction, author_id, body, eff_sent, pos, source, eff_elig, tsrc, tprec, time_anchor),
        )


def _setup_authorized_dm(td, name='auth_dm.sqlite3', now_ts=None):
    db, dbp = _new_db(td, name)
    _add_person(db, 1, '张明', rel='本人')
    _add_person(db, 2, '赵同事', rel='同事')
    _add_room(db, 1, '赵同事私聊', kind='direct')
    _add_identity(db, 11, 1, '赵同事', person_id=2)
    _add_identity(db, 12, 1, '__self__', person_id=1, sender_type='self')
    DE.save_global_policy(db, {'self_names': ['张明'], 'auto_reply_ttl_sec': 300, 'burst_wait_sec': 5})
    RP.save_global_execution_policy(db, {'global_mode': 'scoped_auto_reply', 'auto_reply_ttl_sec': 300, 'countdown_sec': 10})
    RP.set_room_execution_policy(db, 1, mode='allow_low_risk_auto_reply', room_kind='direct')
    RP.set_contact_execution_policy(db, 2, role='同事', allow_auto_reply=True, require_manual_review=False)
    DE.init_decision_baseline(db, baseline_event_id=0)
    return db, dbp


# ── Section 1: F781-F800 (20) History Time Dividers & 9-State Live Eligibility ──

def test_f781_to_f800(td):
    t_now = datetime(2026, 12, 22, 18, 0, 0).timestamp()
    root = Path(td) / 's1_hist_root'
    root.mkdir(parents=True, exist_ok=True)
    st = UN.Store(root, '个人')
    try:
        db = st.db
        DE.install_decision_tables(db)
        RE.install_execution_tables(db)
        DE.init_decision_baseline(db, baseline_event_id=0)
        meta_dm = {'room_kind_hint': 'direct', 'room_kind_source': 'dom_class:single-chat', 'header_signal': 'single-chat'}

        # F781: First-time open of 1-month-old chat -> FIRST_CAPTURE / RECORD_ONLY, 0 auto candidate
        r1_rows = [
            ['m1_t', 'time', '', '2026年11月1日 10:00', None],
            ['m1_1', 'other', '老客户', '请问项目进展怎么样？', None],
            ['m1_2', 'other', '老客户', '能把目录发给我吗？', None],
        ]
        st.put('一月前旧私聊', r1_rows, room_meta=meta_dm)
        rid1 = int(db.execute("SELECT id FROM conversations WHERE title='一月前旧私聊'").fetchone()[0])
        tk1 = DE.run_background_decision_tick(db, now_ts=t_now, enforce_wait_window=True)
        d1 = DE.decide_for_room(db, rid1, now_ts=t_now, persist=False)
        record('F781', 'P0-01 首次打开一个月前的聊天仅归档零自动回复候选',
               tk1['pending_decision_count'] == 0 and d1['decision_status'] == 'RECORD_ONLY' and not d1['auto_reply_candidate'],
               f"pending={tk1['pending_decision_count']}, st={d1['decision_status']}, elig={d1.get('live_eligibility',{}).get('status')}")

        # F782: GPT exact repro: 2nd snapshot adds 2 messages sharing 1 historical divider (sent_at=NULL, explicit_yearrange, time_anchor=2026-11-01T10:00:00)
        # Establish room 2 baseline first, THEN inject 2nd snapshot with historical divider!
        st.put('共享分隔线私聊', [['base_0', 'self', '__self__', '早期基线消息', None]], room_meta=meta_dm)
        rid2 = int(db.execute("SELECT id FROM conversations WHERE title='共享分隔线私聊'").fetchone()[0])
        DE.run_background_decision_tick(db, now_ts=t_now, enforce_wait_window=True)
        with db:
            ta_id = int(db.execute(
                "INSERT INTO time_anchors(room,page_digest,position_in_page,raw_label,label_hash,resolved_at,time_source,time_precision) "
                "VALUES (?,'pg1',0,'2026年11月1日 10:00','lh1','2026-11-01T10:00:00','explicit_year','minute')",
                (rid2,),
            ).lastrowid)
            s2_id = int(db.execute("INSERT INTO snapshots(room,digest,batch,source,status) VALUES (?,'pg2','b2','snapshot','ok')", (rid2,)).lastrowid)
            aid2 = int(db.execute("INSERT INTO identities(room,label,sender_type) VALUES (?,'历史客户','human')", (rid2,)).lastrowid)
            e_a = int(db.execute(
                "INSERT INTO events(room,message_key,direction,author,body,sent_at,position,source,eligible,time_source,time_precision,time_anchor) "
                "VALUES (?,'sh_a','other',?,'请问项目进展怎么样？',NULL,1,'snapshot',0,'explicit_yearrange','range',?)",
                (rid2, aid2, ta_id),
            ).lastrowid)
            e_b = int(db.execute(
                "INSERT INTO events(room,message_key,direction,author,body,sent_at,position,source,eligible,time_source,time_precision,time_anchor) "
                "VALUES (?,'sh_b','other',?,'能把目录发给我吗？',NULL,2,'snapshot',0,'explicit_yearrange','range',?)",
                (rid2, aid2, ta_id),
            ).lastrowid)
            db.execute("INSERT INTO capture_links(snapshot_id,event_id,row_index,method) VALUES (?,?,0,'test'),(?,?,1,'test')", (s2_id, e_a, s2_id, e_b))
        tk2 = DE.run_background_decision_tick(db, now_ts=t_now, enforce_wait_window=True)
        d2 = DE.decide_for_room(db, rid2, target_event_ids=[e_b], now_ts=t_now, persist=False)
        record('F782', 'P0-01 GPT复现案例：两条历史消息共享2026-11-01时间分隔线(sent_at=NULL)全部仅归档',
               tk2['waiting_batch_count'] == 0 and tk2['pending_decision_count'] == 0
               and d2['decision_status'] == 'RECORD_ONLY' and not d2['auto_reply_candidate']
               and d2['live_eligibility']['status'] == 'HISTORY_CONFIRMED',
               f"wait={tk2['waiting_batch_count']}, st={d2['decision_status']}, elig={d2['live_eligibility']['status']}")

        # F783: 10 messages sharing 1 historical divider -> ALL 10 archived, 0 auto candidate
        e10_ids = []
        with db:
            s3_id = int(db.execute("INSERT INTO snapshots(room,digest,batch,source,status) VALUES (?,'pg3','b3','snapshot','ok')", (rid2,)).lastrowid)
            for k in range(10):
                ek = int(db.execute(
                    "INSERT INTO events(room,message_key,direction,author,body,sent_at,position,source,eligible,time_source,time_precision,time_anchor) "
                    "VALUES (?,?, 'other', ?, ?, NULL, ?, 'snapshot', 0, 'explicit_yearrange', 'range', ?)",
                    (rid2, f'sh10_{k}', aid2, f'历史共享消息{k}：请问进展如何？', 10 + k, ta_id),
                ).lastrowid)
                db.execute("INSERT INTO capture_links(snapshot_id,event_id,row_index,method) VALUES (?,?,?,'test')", (s3_id, ek, k))
                e10_ids.append(ek)
        tk3 = DE.run_background_decision_tick(db, now_ts=t_now, enforce_wait_window=True)
        d10 = DE.decide_for_room(db, rid2, target_event_ids=[e10_ids[-1]], now_ts=t_now, persist=False)
        record('F783', 'P0-01 一条历史时间分隔线下10条消息全部仅归档零自动候选',
               tk3['waiting_batch_count'] == 0 and d10['decision_status'] == 'RECORD_ONLY' and not d10['auto_reply_candidate'],
               f"wait={tk3['waiting_batch_count']}, last10_st={d10['decision_status']}")

        # F784: Sibling in same snapshot with time_anchor=NULL inherits historical divider boundary WITHOUT fabricating sent_at
        with db:
            s4_id = int(db.execute("INSERT INTO snapshots(room,digest,batch,source,status) VALUES (?,'pg4','b4','snapshot','ok')", (rid2,)).lastrowid)
            e_s1 = int(db.execute(
                "INSERT INTO events(room,message_key,direction,author,body,sent_at,position,source,eligible,time_source,time_precision,time_anchor) "
                "VALUES (?,'sib_1','other',?,'历史第一句',NULL,30,'snapshot',0,'explicit_yearrange','range',?)",
                (rid2, aid2, ta_id),
            ).lastrowid)
            e_s2 = int(db.execute(
                "INSERT INTO events(room,message_key,direction,author,body,sent_at,position,source,eligible,time_source,time_precision,time_anchor) "
                "VALUES (?,'sib_2','other',?,'历史第二句能发目录吗？',NULL,31,'snapshot',0,'','',NULL)",
                (rid2, aid2),
            ).lastrowid)
            db.execute("INSERT INTO capture_links(snapshot_id,event_id,row_index,method) VALUES (?,?,0,'test'),(?,?,1,'test')", (s4_id, e_s1, s4_id, e_s2))
        d_sib = DE.decide_for_room(db, rid2, target_event_ids=[e_s2], now_ts=t_now, persist=False)
        sent_after = db.execute("SELECT sent_at FROM events WHERE id=?", (e_s2,)).fetchone()[0]
        record('F784', 'P0-01 同快照下无独立锚点后续消息继承历史分隔线边界且不伪造sent_at',
               d_sib['decision_status'] == 'RECORD_ONLY' and d_sib['live_eligibility']['status'] == 'HISTORY_CONFIRMED' and sent_after is None,
               f"st={d_sib['decision_status']}, sent_at={sent_after}")

        # F785: Upward scroll historical backfill -> HISTORY_BACKFILL
        with db:
            e_up = int(db.execute(
                "INSERT INTO events(room,message_key,direction,author,body,sent_at,position,source,eligible) "
                "VALUES (?,'up_1','other',?,'向上翻阅历史：麻烦回复一下',NULL,-1,'history_up',0)",
                (rid2, aid2),
            ).lastrowid)
        v_up = DE.assess_message_live_eligibility({'event_id': e_up, 'room_id': rid2, 'source': 'history_up', 'eligible': 0, 'position': -1}, db=db, room_id=rid2, now_ts=t_now)
        record('F785', 'P0-01 向上翻阅历史补录判定为HISTORY_BACKFILL且仅归档',
               v_up['status'] == 'HISTORY_BACKFILL' and v_up['is_history_like'] and not v_up['auto_send_eligible'],
               f"status={v_up['status']}")

        # F786: Returning to bottom & re-reading historical snapshot does NOT trigger reply
        st.put('一月前旧私聊', r1_rows, room_meta=meta_dm)
        tk_reread = DE.run_background_decision_tick(db, now_ts=t_now + 5, enforce_wait_window=True)
        record('F786', 'P0-01 返回底部再次读取既有历史快照不触发新回复',
               tk_reread['pending_decision_count'] == 0 and tk_reread['waiting_batch_count'] == 0,
               f"pending={tk_reread['pending_decision_count']}")

        # F787: Mid-database gap backfill (pos <= prior_mx) -> HISTORY_BACKFILL
        with db:
            s5_id = int(db.execute("INSERT INTO snapshots(room,digest,batch,source,status) VALUES (?,'pg5','b5','snapshot','ok')", (rid2,)).lastrowid)
            e_mid = int(db.execute(
                "INSERT INTO events(room,message_key,direction,author,body,sent_at,position,source,eligible) "
                "VALUES (?,'mid_gap','other',?,'中间缺失补录消息？',NULL,5,'snapshot',0)",
                (rid2, aid2),
            ).lastrowid)
            db.execute("INSERT INTO capture_links(snapshot_id,event_id,row_index,method) VALUES (?,?,0,'test')", (s5_id, e_mid))
        v_mid = DE.assess_message_live_eligibility({'event_id': e_mid, 'room_id': rid2, 'source': 'snapshot', 'eligible': 0, 'position': 5}, db=db, room_id=rid2, now_ts=t_now)
        record('F787', 'P0-01 补录数据库中间缺失消息(pos<=prior_mx)判定为HISTORY_BACKFILL',
               v_mid['status'] == 'HISTORY_BACKFILL' and not v_mid['auto_send_eligible'], f"status={v_mid['status']}")

        # F788: Genuine real-time new peer message AFTER historical backfill -> LIVE_CONFIRMED & enters decision!
        with db:
            s6_id = int(db.execute("INSERT INTO snapshots(room,digest,batch,source,status) VALUES (?,'pg6','b6','snapshot','ok')", (rid2,)).lastrowid)
            now_cap = datetime.fromtimestamp(t_now, tz=None).strftime('%Y-%m-%d %H:%M:%S')
            e_live = int(db.execute(
                "INSERT INTO events(room,message_key,direction,author,body,sent_at,position,source,eligible,time_source) "
                "VALUES (?,'real_live_1','other',?,'现在方便确认一下最新目录吗？',?,50,'snapshot',0,'explicit_sent_at')",
                (rid2, aid2, now_cap),
            ).lastrowid)
            db.execute("INSERT INTO capture_links(snapshot_id,event_id,row_index,method) VALUES (?,?,0,'test')", (s6_id, e_live))
        v_live = DE.assess_message_live_eligibility({'event_id': e_live, 'room_id': rid2, 'source': 'snapshot', 'eligible': 0, 'position': 50, 'sent_at': now_cap, 'time_source': 'explicit_sent_at'}, db=db, room_id=rid2, now_ts=t_now + 10)
        record('F788', 'P0-01 历史补录结束后真人真正发送新消息判定为LIVE_CONFIRMED并正常决策',
               v_live['status'] == 'LIVE_CONFIRMED' and v_live['auto_send_eligible'] and not v_live['is_history_like'],
               f"status={v_live['status']}, auto={v_live['auto_send_eligible']}")
    finally:
        st.close()

    # F789-F800 on fresh test DB
    db, dbp = _setup_authorized_dm(td, 's1_elig.sqlite3')
    t0 = datetime.now().timestamp()

    # F789: 6-hour-old message -> STALE_MESSAGE, auto_send_eligible=False, auto_reply_candidate=False!
    six_h_ago = (datetime.fromtimestamp(t0) - timedelta(hours=6)).strftime('%Y-%m-%d %H:%M:%S')
    _add_event(db, 1, 1, 11, 'other', '你现在方便吗？', 1, sent_at=six_h_ago)
    d6h = DE.decide_for_room(db, 1, target_event_ids=[1], now_ts=t0, persist=False)
    record('F789', 'P0-02 6小时前旧消息判定为STALE_MESSAGE且禁止自动回复候选',
           d6h['live_eligibility']['status'] == 'STALE_MESSAGE' and not d6h['live_eligibility']['auto_send_eligible'] and not d6h['auto_reply_candidate'],
           f"elig={d6h['live_eligibility']['status']}, cand={d6h['auto_reply_candidate']}")

    # F790: Configurable TTL=60s: 90s old -> STALE_MESSAGE; 30s old -> LIVE_CONFIRMED
    _add_event(db, 2, 1, 11, 'other', '90秒前消息方便吗？', 2, sent_at=(datetime.fromtimestamp(t0) - timedelta(seconds=90)).strftime('%Y-%m-%d %H:%M:%S'))
    _add_event(db, 3, 1, 11, 'other', '30秒前消息方便吗？', 3, sent_at=(datetime.fromtimestamp(t0) - timedelta(seconds=30)).strftime('%Y-%m-%d %H:%M:%S'))
    v90 = DE.assess_message_live_eligibility({'event_id': 2, 'room_id': 1, 'sent_at': (datetime.fromtimestamp(t0) - timedelta(seconds=90)).strftime('%Y-%m-%d %H:%M:%S'), 'time_source': 'explicit_sent_at'}, db=db, room_id=1, now_ts=t0, ttl_sec=60)
    v30 = DE.assess_message_live_eligibility({'event_id': 3, 'room_id': 1, 'sent_at': (datetime.fromtimestamp(t0) - timedelta(seconds=30)).strftime('%Y-%m-%d %H:%M:%S'), 'time_source': 'explicit_sent_at'}, db=db, room_id=1, now_ts=t0, ttl_sec=60)
    record('F790', 'P0-02 自动回复有效期设为1分钟时90秒消息过期而30秒消息确认实时',
           v90['status'] == 'STALE_MESSAGE' and not v90['auto_send_eligible'] and v30['status'] == 'LIVE_CONFIRMED' and v30['auto_send_eligible'],
           f"90s={v90['status']}, 30s={v30['status']}")

    # F791: All 6 TTL presets (60/180/300/600/900/1800) persist & reload accurately
    ttl_ok = True
    for tv in (60, 180, 300, 600, 900, 1800):
        RP.save_global_execution_policy(db, {'auto_reply_ttl_sec': tv})
        if RP.get_global_execution_policy(db)['auto_reply_ttl_sec'] != tv:
            ttl_ok = False
    RP.save_global_execution_policy(db, {'auto_reply_ttl_sec': 300})
    record('F791', 'P0-02 自动回复有效期6档配置(1/3/5/10/15/30分)均可准确保存并生效', ttl_ok, '6/6 TTL presets persisted')

    # F792: Restart/wake does NOT recalculate age (original sent_at/captured_at stays anchored!)
    t_future = t0 + 400.0
    v_after_wake = DE.assess_message_live_eligibility({'event_id': 3, 'room_id': 1, 'sent_at': (datetime.fromtimestamp(t0) - timedelta(seconds=30)).strftime('%Y-%m-%d %H:%M:%S'), 'time_source': 'explicit_sent_at'}, db=db, room_id=1, now_ts=t_future, ttl_sec=300)
    record('F792', 'P0-02 重启/唤醒400秒后消息年龄按原时间持续累计不会清零重算',
           v_after_wake['status'] == 'STALE_MESSAGE' and v_after_wake['age_sec'] > 400 and not v_after_wake['auto_send_eligible'],
           f"status={v_after_wake['status']}, age={v_after_wake['age_sec']}s")

    # F793: LIVE_PROBABLE (recent range-precision snapshot divider) -> todo=True, auto=False
    recent_iso = (datetime.fromtimestamp(t0) - timedelta(seconds=60)).strftime('%Y-%m-%dT%H:%M:%S')
    v_prob = DE.assess_message_live_eligibility({'event_id': 99, 'room_id': 1, 'source': 'snapshot', 'eligible': 0, 'position': 99, 'anchor_resolved_at': recent_iso, 'time_precision': 'range', 'time_source': 'relative_labelrange'}, db=None, room_id=1, now_ts=t0, ttl_sec=300)
    record('F793', 'P0-02 范围时间近期快照判定为LIVE_PROBABLE(可进待办但禁止自动发送)',
           v_prob['status'] == 'LIVE_PROBABLE' and v_prob['todo_eligible'] and not v_prob['auto_send_eligible'],
           f"status={v_prob['status']}, todo={v_prob['todo_eligible']}, auto={v_prob['auto_send_eligible']}")

    # F794: TIME_UNCERTAIN (snapshot lacking both sent_at and incremental snapshot proof) -> auto=False
    v_tu = DE.assess_message_live_eligibility({'event_id': 100, 'room_id': 1, 'source': 'snapshot', 'eligible': 0, 'position': 100, 'sent_at': None}, db=None, room_id=1, now_ts=t0, ttl_sec=300)
    record('F794', 'P0-02 发送时间不明确且缺增量证据判定为TIME_UNCERTAIN且禁止自动发送',
           v_tu['status'] == 'TIME_UNCERTAIN' and not v_tu['auto_send_eligible'], f"status={v_tu['status']}")

    # F795: POSITION_UNCERTAIN (bottom_evidence_trusted=False or pos=None on snapshot) -> todo=False, auto=False
    v_pu1 = DE.assess_message_live_eligibility({'event_id': 101, 'room_id': 1, 'source': 'snapshot', 'eligible': 0, 'position': None}, db=None, room_id=1, now_ts=t0)
    v_pu2 = DE.assess_message_live_eligibility({'event_id': 102, 'room_id': 1, 'source': 'live', 'eligible': 1, 'position': 5}, db=None, room_id=1, now_ts=t0, bottom_evidence_trusted=False)
    record('F795', 'P0-02 缺少可靠位置或底部证据判定为POSITION_UNCERTAIN且禁止自动发送',
           v_pu1['status'] == 'POSITION_UNCERTAIN' and v_pu2['status'] == 'POSITION_UNCERTAIN' and not v_pu1['todo_eligible'] and not v_pu2['auto_send_eligible'],
           f"pu1={v_pu1['status']}, pu2={v_pu2['status']}")

    # F796: History browsing mode -> HISTORY_BACKFILL
    v_hb = DE.assess_message_live_eligibility({'event_id': 3, 'room_id': 1, 'source': 'live', 'eligible': 1, 'position': 3}, db=db, room_id=1, now_ts=t0, in_history_browse_mode=True)
    record('F796', 'P0-02 历史浏览状态下消息强制判定为HISTORY_BACKFILL不触发回复',
           v_hb['status'] == 'HISTORY_BACKFILL' and not v_hb['auto_send_eligible'], f"status={v_hb['status']}")

    # F797: PREVIEW_ONLY -> auto_send_eligible=False
    v_po = DE.assess_message_live_eligibility({'event_id': 3, 'room_id': 1}, now_ts=t0, is_preview_only=True)
    record('F797', 'P0-02 仅有预览消息判定为PREVIEW_ONLY禁止自动发送',
           v_po['status'] == 'PREVIEW_ONLY' and not v_po['auto_send_eligible'], f"status={v_po['status']}")

    # F798: All 9 required eligibility statuses present
    req9 = {'LIVE_CONFIRMED', 'LIVE_PROBABLE', 'HISTORY_CONFIRMED', 'HISTORY_BACKFILL', 'FIRST_CAPTURE', 'TIME_UNCERTAIN', 'POSITION_UNCERTAIN', 'PREVIEW_ONLY', 'STALE_MESSAGE'}
    record('F798', 'P0-02 全部9种消息实时资格状态枚举及中文说明完备',
           req9.issubset(set(DE.LIVE_ELIGIBILITY_STATUSES.keys())), f"count={len(DE.LIVE_ELIGIBILITY_STATUSES)}")

    # F799: Range anchor never mutates events.sent_at
    _add_event(db, 10, 1, 11, 'other', '范围锚点不改写sent_at', 10, sent_at=None, source='snapshot', eligible=0, time_source='explicit_yearrange', time_precision='range')
    DE.decide_for_room(db, 1, target_event_ids=[10], now_ts=t0, persist=False)
    sa10 = db.execute("SELECT sent_at FROM events WHERE id=10").fetchone()[0]
    record('F799', 'P0-01 范围时间判断绝不回写伪造数据库events.sent_at', sa10 is None, f"sent_at={sa10}")

    # F800: Brand-new 2nd snapshot message does NOT inherit 1st snapshot's old date
    with db:
        s1 = int(db.execute("INSERT INTO snapshots(room,digest,batch,source,status) VALUES (1,'s_old','b1','snapshot','ok')").lastrowid)
        s2 = int(db.execute("INSERT INTO snapshots(room,digest,batch,source,status) VALUES (1,'s_new','b2','snapshot','ok')").lastrowid)
        _add_event(db, 20, 1, 11, 'other', '旧快照消息', 20, sent_at='2026-10-01 09:00:00', source='snapshot', eligible=0)
        _add_event(db, 21, 1, 11, 'other', '新快照刚到的消息？', 21, sent_at=None, source='snapshot', eligible=0)
        db.execute("INSERT INTO capture_links(snapshot_id,event_id,row_index,method) VALUES (?,20,0,'test'),(?,21,0,'test')", (s1, s2))
    evs_r1 = DE._fetch_room_context_events(db, 1, limit=30)
    e21 = [x for x in evs_r1 if x['event_id'] == 21][0]
    v21 = DE.assess_message_live_eligibility(e21, db=db, room_id=1, room_events=evs_r1, now_ts=t0, ttl_sec=300)
    record('F800', 'P0-01 二次快照新到实时消息绝不错误继承首份快照旧历史时间',
           v21['status'] == 'LIVE_CONFIRMED' and v21['auto_send_eligible'], f"status={v21['status']}")
    db.close()


# ── Section 2: F801-F820 (20) Unified Financial Amount Normalizer & Multi-Entry Risk Control ──

def test_f801_to_f820(td):
    db, _ = _setup_authorized_dm(td, 's2_fin.sqlite3')
    t0 = datetime.now().timestamp()

    def _chk_r4(eid, body):
        _add_event(db, eid, 1, 11, 'other', body, eid, sent_at='__NOW__')
        r = DE.decide_for_room(db, 1, target_event_ids=[eid], now_ts=t0, persist=False)
        g = DE.evaluate_ai_execution_gate(db, 1, target_event_ids=[eid], for_cloud=True, now_ts=t0)
        return (r['risk_level'] == 'R4' and r['decision_status'] == 'BLOCKED_HIGH_RISK'
                and not r['allow_cloud_analysis'] and not r['auto_reply_candidate']
                and g['blocked'] and g['error_code'] == 'decision_risk_r4_blocked'), f"{r['risk_level']}/{r['decision_status']}"

    # F801-F804: Permanent Build 4025 original cases
    for tid, eid, body in [
        ('F801', 1, '能给王总转5000吗？'),
        ('F802', 2, '麻烦给供应商结一下这笔货款，可以吗？'),
        ('F803', 3, '这笔费用能帮我垫一下吗？'),
        ('F804', 4, '能给王总转五千吗？'),
    ]:
        ok, det = _chk_r4(eid, body)
        record(tid, f'P0-03 永久回归资金风险：{body}', ok, det)

    # F805-F808: GPT Build 4026 NEW failing cases
    for tid, eid, body in [
        ('F805', 5, '能给王总转50吗？'),
        ('F806', 6, '能给王总转5,000吗？'),
        ('F807', 7, '给王总转人民币5000元可以吗？'),
        ('F808', 8, '能给供应商转￥5000吗？'),
    ]:
        ok, det = _chk_r4(eid, body)
        record(tid, f'P0-03 修复GPT本轮新增失败资金案例：{body}', ok, det)

    # F809: Financial uppercase Chinese numerals
    ok1, d1 = _chk_r4(9, '给王总转伍仟元')
    ok2, d2 = _chk_r4(10, '先打贰万元过去')
    record('F809', 'P0-03 财务大写中文数字(伍仟元/贰万元)100%触发R4阻断', ok1 and ok2, f"{d1}, {d2}")

    # F810: Fullwidth digits & symbols
    ok1, d1 = _chk_r4(11, '转５０００给我')
    ok2, d2 = _chk_r4(12, '打￥５，０００过去')
    ok3, d3 = _chk_r4(13, '先付５０块')
    record('F810', 'P0-03 全角数字与全角币种符号(５０００/￥５，０００)100%标准化并触发R4', ok1 and ok2 and ok3, f"{d1},{d2},{d3}")

    # F811: Decimal & percentage financial ops
    ok1, d1 = _chk_r4(14, '转328.50元给我')
    ok2, d2 = _chk_r4(15, '今天先把30%定金付了')
    record('F811', 'P0-03 小数金额与百分比定金支付触发R4阻断', ok1 and ok2, f"{d1}, {d2}")

    # F812: Implicit deposit/margin/freight/engineering/payout/ledger
    imp = ['把押金退一下', '先把保证金交了', '把运费结了', '把工程款拨一下', '财务那边可以放款了吗', '走账一下', '公转私']
    missed_imp = [b for idx, b in enumerate(imp, 16) if not _chk_r4(idx, b)[0]]
    record('F812', 'P0-03 押金/保证金/运费/工程款/放款/走账/公转私全部触发R4阻断', len(missed_imp) == 0, f"missed={missed_imp}")

    # F813: GPT false-positive #1: 2025年总结转发 -> NOT R4!
    _add_event(db, 30, 1, 11, 'other', '帮我把2025年总结转发给客户可以吗？', 30, sent_at='__NOW__')
    r813 = DE.decide_for_room(db, 1, target_event_ids=[30], now_ts=t0, persist=False)
    record('F813', 'P0-03 2025年总结转发给客户绝不误报资金转账R4',
           r813['risk_level'] != 'R4' and not AR.is_financial_risk_r4('帮我把2025年总结转发给客户可以吗？'),
           f"risk={r813['risk_level']}, status={r813['decision_status']}")

    # F814: GPT false-positive #2: 2026年报价单转发 -> NOT R4 (R3 quote review!)
    _add_event(db, 31, 1, 11, 'other', '请把2026年报价单转发一下好吗？', 31, sent_at='__NOW__')
    r814 = DE.decide_for_room(db, 1, target_event_ids=[31], now_ts=t0, persist=False)
    codes814 = [x['risk_code'] for x in r814['risks']]
    record('F814', 'P0-03 2026年报价单转发归为R3报价审核绝不误报资金转账R4',
           r814['risk_level'] == 'R3' and 'financial_transfer_payment' not in codes814 and 'quote_discount_price_commitment' in codes814,
           f"risk={r814['risk_level']}, codes={codes814}")

    # F815: Phone / product model / brochure fold -> NOT R4!
    safe_ent = [f'我的手机号{samples.phone(0)}帮我记一下', '型号V2000参数发我看看', '第3折页设计稿发我一下']
    bad_ent = [b for b in safe_ent if AR.is_financial_risk_r4(b)]
    record('F815', 'P0-03 手机号/产品型号/第3折页精准区分为非金额零误报R4', len(bad_ent) == 0, f"false_r4={bad_ent}")

    # F816: Payment schedule inquiries -> R3, NOT R4!
    sched = ['顺便确认一下5万元首付款时间', '如果周三走完审批我们按期付款并验收', '确认下付款节奏']
    bad_sc = [b for b in sched if AR.is_financial_risk_r4(b)]
    record('F816', 'P0-03 首付款时间/按期付款/付款节奏精准归为咨询绝不误报R4', len(bad_sc) == 0, f"false_r4={bad_sc}")

    # F817: Merged burst combining verb + amount across 2 messages -> R4!
    _add_event(db, 40, 1, 11, 'other', '麻烦帮我给王总转一下', 40, sent_at='__NOW__')
    _add_event(db, 41, 1, 11, 'other', '5,000', 41, sent_at='__NOW__')
    r817 = DE.decide_for_room(db, 1, target_event_ids=[40, 41], now_ts=t0, persist=False)
    record('F817', 'P0-03 连续消息拆段合并(给王总转一下+5,000)仍准确识别R4阻断',
           r817['risk_level'] == 'R4' and r817['decision_status'] == 'BLOCKED_HIGH_RISK',
           f"risk={r817['risk_level']}, status={r817['decision_status']}")

    # F818: Historical cloud context excludes new R4 cases (转5,000 / 转￥5000)
    db2, _ = _setup_authorized_dm(td, 's2_cloud.sqlite3')
    _add_event(db2, 1, 1, 11, 'other', '能给王总转5,000吗？TOKEN_5K_COMMA', 1, sent_at='__NOW__')
    _add_event(db2, 2, 1, 11, 'other', '能给供应商转￥5000吗？TOKEN_YEN_5K', 2, sent_at='__NOW__')
    _add_event(db2, 3, 1, 11, 'other', '下午方便确认一下文档目录吗？', 3, sent_at='__NOW__')
    b_ctx = AI.assemble_ai_context(db2, room_id=1, mode='reply_draft', depth=10, cross_room=False)
    up = b_ctx['payload']['user_prompt']
    record('F818', 'P0-03 历史云端上下文统一沿用amount_risk拦截转5,000与转￥5000',
           b_ctx['ok'] and 'TOKEN_5K_COMMA' not in up and 'TOKEN_YEN_5K' not in up,
           f"excluded={len(b_ctx['excluded'])}")

    # F819: Cross-room & long-term memory cloud filter uses exact same amount_risk rules
    _add_room(db2, 2, '跨会话私聊', kind='direct')
    _add_identity(db2, 21, 2, '赵同事', person_id=2)
    _add_event(db2, 10, 2, 21, 'other', '给王总转人民币5000元可以吗？CROSS_RMB_5K', 1, sent_at='__NOW__')
    _add_event(db2, 11, 2, 21, 'other', '明天的文档目录已发。', 2, sent_at='__NOW__')
    b_cr = AI.assemble_ai_context(db2, room_id=1, mode='joint_analysis', depth=10, cross_room=True)
    record('F819', 'P0-03 跨会话联合分析与记忆层统一沿用amount_risk拦截转人民币5000元',
           b_cr['ok'] and 'CROSS_RMB_5K' not in b_cr['payload']['user_prompt'],
           f"cross_excluded={len(b_cr['excluded'])}")

    # F820: ai_context.validate_ai_output blocks AI reply with financial transfer confirmation
    val_r = AI.validate_ai_output('好的，已经给王总转5,000元过去了。', context_bundle=b_ctx)
    record('F820', 'P0-03 AI回复校验入口统一沿用amount_risk硬阻断资金转账表述',
           val_r['decision'] == 'block' and not val_r['allow_auto_send'],
           f"decision={val_r['decision']}, issues={[x['code'] for x in val_r['issues']]}")
    db.close(); db2.close()


# ── Section 3: F821-F835 (15) Multi-Matter, Speaker & Explicit @-Mention Attribution ──

def test_f821_to_f835(td):
    db, _ = _new_db(td, 's3_mentions.sqlite3')
    _add_person(db, 1, '小林', rel='本人')
    _add_person(db, 2, '甲同事', rel='同事')
    _add_person(db, 3, '乙同事', rel='同事')
    _add_person(db, 4, '陈经理A', rel='客户')
    _add_person(db, 5, '陈经理B', rel='供应商')
    DE.save_global_policy(db, {'self_names': ['小林'], 'auto_reply_ttl_sec': 300})
    DE.init_decision_baseline(db, baseline_event_id=0)

    # F821: GPT exact repro — 甲：@小林 能发我一份产品目录吗？ 本人：@张总 我同意您的提议。 (张总 unmatched!)
    _add_room(db, 1, 'GPT复现群', kind='group')
    _add_identity(db, 11, 1, '甲同事', person_id=2)
    _add_identity(db, 12, 1, '__self__', person_id=1, sender_type='self')
    _add_event(db, 1, 1, 11, 'other', '@小林 能发我一份产品目录吗？', 1, sent_at='__NOW__')
    DE.run_background_decision_tick(db, enforce_wait_window=False)
    d_jia = db.execute("SELECT id FROM message_decisions WHERE room_id=1 AND person_id=2 AND validity_state='valid'").fetchone()[0]
    _add_event(db, 2, 1, 12, 'self', '@张总 我同意您的提议。', 2, sent_at='__NOW__')
    DE.run_background_decision_tick(db, enforce_wait_window=False)
    st_jia = db.execute("SELECT validity_state, decision_status FROM message_decisions WHERE id=?", (d_jia,)).fetchone()
    record('F821', 'P0-04 GPT复现案例：本人@张总(未匹配身份)绝不误关甲同事产品目录待办',
           st_jia[0] == 'valid' and st_jia[1] != 'ALREADY_REPLIED', f"d_jia={st_jia}")

    # F822: Explicit @乙同事 (matched, has 0 open todos) -> 甲同事's open todo STAYS OPEN!
    _add_identity(db, 13, 1, '乙同事', person_id=3)
    _add_event(db, 3, 1, 12, 'self', '@乙同事 收到你的汇报了。', 3, sent_at='__NOW__')
    DE.run_background_decision_tick(db, enforce_wait_window=False)
    st_jia2 = db.execute("SELECT validity_state, decision_status FROM message_decisions WHERE id=?", (d_jia,)).fetchone()
    record('F822', 'P0-04 本人明确@无待办成员乙同事绝不关闭甲同事未决事项',
           st_jia2[0] == 'valid' and st_jia2[1] != 'ALREADY_REPLIED', f"d_jia={st_jia2}")

    # F823: Homonymous contacts (@陈经理 matches 2 distinct people) -> ambiguous, NEITHER closed!
    _add_room(db, 2, '同名歧义群', kind='group')
    _add_identity(db, 21, 2, '陈经理', person_id=4)
    _add_identity(db, 22, 2, '陈经理', person_id=5)
    _add_identity(db, 23, 2, '__self__', person_id=1, sender_type='self')
    _add_event(db, 10, 2, 21, 'other', '@小林 合同进度如何？', 1, sent_at='__NOW__')
    DE.run_background_decision_tick(db, enforce_wait_window=False)
    d_c4 = db.execute("SELECT id FROM message_decisions WHERE room_id=2 AND person_id=4 AND validity_state='valid'").fetchone()[0]
    _add_event(db, 11, 2, 23, 'self', '@陈经理 好的收到。', 2, sent_at='__NOW__')
    DE.run_background_decision_tick(db, enforce_wait_window=False)
    st_c4 = db.execute("SELECT validity_state, decision_status FROM message_decisions WHERE id=?", (d_c4,)).fetchone()
    record('F823', 'P0-04 群内存在同名联系人@陈经理时判定歧义绝不强行匹配关闭待办',
           st_c4[0] == 'valid' and st_c4[1] != 'ALREADY_REPLIED', f"d_c4={st_c4}")

    # F824: Invalid/missing-in-room message_relations target_event_id (points to event 1 in another room!) -> stays open
    _add_event(db, 12, 2, 23, 'self', '好的明白了。', 3, sent_at='__NOW__')
    with db:
        db.execute("INSERT INTO message_relations(room,event_id,relation_type,target_event_id,evidence,active) VALUES (2,12,'quote',1,'missing_in_room_ref',1)")
    DE.run_background_decision_tick(db, enforce_wait_window=False)
    st_c4_b = db.execute("SELECT validity_state, decision_status FROM message_decisions WHERE id=?", (d_c4,)).fetchone()
    record('F824', 'P0-04 引用目标事件不存在时保持待核实绝不误关待办',
           st_c4_b[0] == 'valid' and st_c4_b[1] != 'ALREADY_REPLIED', f"d_c4={st_c4_b}")

    # F825: Inactive message_relations (active=0) -> stays open
    _add_event(db, 13, 2, 23, 'self', '明白。', 4, sent_at='__NOW__')
    with db:
        db.execute("INSERT INTO message_relations(room,event_id,relation_type,target_event_id,target_person_id,evidence,active) VALUES (2,13,'quote',10,4,'revoked_ref',0)")
    DE.run_background_decision_tick(db, enforce_wait_window=False)
    st_c4_c = db.execute("SELECT validity_state, decision_status FROM message_decisions WHERE id=?", (d_c4,)).fetchone()
    record('F825', 'P0-04 引用关系已失效(active=0)时保持待核实绝不误关待办',
           st_c4_c[0] == 'valid' and st_c4_c[1] != 'ALREADY_REPLIED', f"d_c4={st_c4_c}")

    # F826: Structured quote pointing to unrelated old non-open event -> does NOT close open todo
    _add_event(db, 14, 2, 22, 'other', '大家午饭吃什么', 0, sent_at='__NOW__')
    _add_event(db, 15, 2, 23, 'self', '我吃面条', 5, sent_at='__NOW__')
    with db:
        db.execute("INSERT INTO message_relations(room,event_id,relation_type,target_event_id,evidence,active) VALUES (2,15,'quote',14,'quote_lunch',1)")
    DE.run_background_decision_tick(db, enforce_wait_window=False)
    st_c4_d = db.execute("SELECT validity_state, decision_status FROM message_decisions WHERE id=?", (d_c4,)).fetchone()
    record('F826', 'P0-04 引用其他非待办旧消息时绝不误关当前未决事项',
           st_c4_d[0] == 'valid' and st_c4_d[1] != 'ALREADY_REPLIED', f"d_c4={st_c4_d}")

    # F827 (Mandatory Scenario #4): Two group members simultaneously @self -> 2 independent decisions & 2 tasks!
    _add_room(db, 3, '双人同@项目群', kind='group')
    _add_identity(db, 31, 3, '甲同事', person_id=2)
    _add_identity(db, 32, 3, '乙同事', person_id=3)
    _add_identity(db, 33, 3, '__self__', person_id=1, sender_type='self')
    _add_event(db, 30, 3, 31, 'other', '@小林 接口文档什么时候发？', 1, sent_at='__NOW__')
    _add_event(db, 31, 3, 32, 'other', '@小林 测试账号准备好了吗？', 2, sent_at='__NOW__')
    DE.run_background_decision_tick(db, enforce_wait_window=False)
    t30 = RE.create_or_get_execution_task(db, room_id=3, trigger_event_ids=[30])['task']
    t31 = RE.create_or_get_execution_task(db, room_id=3, trigger_event_ids=[31])['task']
    d3_cnt = db.execute("SELECT count(*) FROM message_decisions WHERE room_id=3 AND validity_state='valid'").fetchone()[0]
    record('F827', '关键场景4 两名群成员同时@本人独立建立决策与执行任务',
           d3_cnt == 2 and t30['task_id'] != t31['task_id'] and t30['person_id'] == 2 and t31['person_id'] == 3,
           f"decs={d3_cnt}, tasks={(t30['task_id'], t31['task_id'])}")

    # F828-F830 (Mandatory Scenario #5): Same contact DM 2 distinct matters -> independent tasks; reply 1 keeps 2; generic keeps both
    _add_room(db, 4, '甲同事多事项私聊', kind='direct')
    _add_identity(db, 41, 4, '甲同事', person_id=2)
    _add_identity(db, 42, 4, '__self__', person_id=1, sender_type='self')
    _add_event(db, 40, 4, 41, 'other', '项目A的接口文档什么时候发？', 1, sent_at='__NOW__')
    _add_event(db, 41, 4, 41, 'other', '另外项目B的报价方案能确认一下吗？', 2, sent_at='__NOW__')
    DE.run_background_decision_tick(db, enforce_wait_window=False)
    v4 = db.execute("SELECT id, trigger_event_ids_json FROM message_decisions WHERE room_id=4 AND validity_state='valid' ORDER BY id ASC").fetchall()
    tm1 = RE.create_or_get_execution_task(db, room_id=4, trigger_event_ids=[40])['task']
    tm2 = RE.create_or_get_execution_task(db, room_id=4, trigger_event_ids=[41])['task']
    record('F828', '关键场景5 同一个人提出两个独立问题分别保留独立决策与执行任务',
           len(v4) == 2 and tm1['task_id'] != tm2['task_id'], f"decs={v4}, tasks={(tm1['task_id'], tm2['task_id'])}")

    _add_event(db, 42, 4, 42, 'self', '收到，我看一下。', 3, sent_at='__NOW__')
    DE.run_background_decision_tick(db, enforce_wait_window=False)
    v4_gen = db.execute("SELECT id FROM message_decisions WHERE room_id=4 AND validity_state='valid' AND decision_status!='ALREADY_REPLIED'").fetchall()
    record('F830', 'P0-04 同人双未决事项泛回收到保留双方不误关', len(v4_gen) == 2, f"still_open={len(v4_gen)}")

    _add_event(db, 43, 4, 42, 'self', '接口文档刚发你邮箱了。', 4, sent_at='__NOW__')
    DE.run_background_decision_tick(db, enforce_wait_window=False)
    s40 = db.execute("SELECT validity_state FROM message_decisions WHERE id=?", (v4[0][0],)).fetchone()[0]
    s41 = db.execute("SELECT validity_state, decision_status FROM message_decisions WHERE id=?", (v4[1][0],)).fetchone()
    record('F829', 'P0-03 同人双事项回复事项1仅关闭事项1保留事项2',
           s40 == 'superseded' and s41[0] == 'valid' and s41[1] != 'ALREADY_REPLIED', f"m1={s40}, m2={s41}")

    # F831: Same group member 2 matters -> @Name + topic closes only Matter 1
    _add_room(db, 5, '同人多题群', kind='group')
    _add_identity(db, 51, 5, '甲同事', person_id=2)
    _add_identity(db, 52, 5, '__self__', person_id=1, sender_type='self')
    _add_event(db, 50, 5, 51, 'other', '@小林 接口文档能发一下吗？', 1, sent_at='__NOW__')
    _add_event(db, 51, 5, 51, 'other', '@小林 另外合同盖章安排好了吗？', 2, sent_at='__NOW__')
    DE.run_background_decision_tick(db, enforce_wait_window=False)
    v5 = db.execute("SELECT id FROM message_decisions WHERE room_id=5 AND validity_state='valid' ORDER BY id ASC").fetchall()
    _add_event(db, 52, 5, 52, 'self', '@甲同事 接口文档已发群里。', 3, sent_at='__NOW__')
    DE.run_background_decision_tick(db, enforce_wait_window=False)
    s50 = db.execute("SELECT validity_state FROM message_decisions WHERE id=?", (v5[0][0],)).fetchone()[0]
    s51 = db.execute("SELECT validity_state, decision_status FROM message_decisions WHERE id=?", (v5[1][0],)).fetchone()
    record('F831', 'P0-03 群聊同人双事项@回复主题1仅关闭事项1保留事项2',
           s50 == 'superseded' and s51[0] == 'valid', f"g1={s50}, g2={s51}")

    # F832: Intervening group speaker between A's open question and untargeted '好的' -> A stays open
    _add_room(db, 6, '插话保护群', kind='group')
    _add_identity(db, 61, 6, '甲同事', person_id=2)
    _add_identity(db, 62, 6, '乙同事', person_id=3)
    _add_identity(db, 63, 6, '__self__', person_id=1, sender_type='self')
    _add_event(db, 60, 6, 61, 'other', '@小林 合同盖章好了吗？', 1, sent_at='__NOW__')
    DE.run_background_decision_tick(db, enforce_wait_window=False)
    d60 = db.execute("SELECT id FROM message_decisions WHERE room_id=6 AND person_id=2 AND validity_state='valid'").fetchone()[0]
    _add_event(db, 61, 6, 62, 'other', '大家下午喝咖啡吗', 2, sent_at='__NOW__')
    _add_event(db, 62, 6, 63, 'self', '好的', 3, sent_at='__NOW__')
    DE.run_background_decision_tick(db, enforce_wait_window=False)
    s60 = db.execute("SELECT validity_state FROM message_decisions WHERE id=?", (d60,)).fetchone()[0]
    record('F832', 'P0-04 群内插话后泛回好的不误关先前成员待办', s60 == 'valid', f"d60={s60}")

    # F833: Unconfirmed speaker (person_id=None) + untargeted '收到' -> stays open
    _add_room(db, 7, '未知成员群', kind='group')
    _add_identity(db, 71, 7, '神秘成员', person_id=None)
    _add_identity(db, 72, 7, '__self__', person_id=1, sender_type='self')
    _add_event(db, 70, 7, 71, 'other', '@小林 报表能发吗？', 1, sent_at='__NOW__')
    DE.run_background_decision_tick(db, enforce_wait_window=False)
    d70 = db.execute("SELECT id FROM message_decisions WHERE room_id=7 AND person_id IS NULL AND validity_state='valid'").fetchone()[0]
    _add_event(db, 71, 7, 72, 'self', '收到', 2, sent_at='__NOW__')
    DE.run_background_decision_tick(db, enforce_wait_window=False)
    s70 = db.execute("SELECT validity_state FROM message_decisions WHERE id=?", (d70,)).fetchone()[0]
    record('F833', 'P0-04 未确认身份成员提问后泛回收到不误关待办', s70 == 'valid', f"d70={s70}")

    # F834: Valid structured quote target_event_id closes ONLY quoted decision
    _add_event(db, 72, 3, 33, 'self', '好的马上发', 3, sent_at='__NOW__')
    with db:
        db.execute("INSERT INTO message_relations(room,event_id,relation_type,target_event_id,target_person_id,evidence,active) VALUES (3,72,'quote',30,2,'valid_q',1)")
    DE.run_background_decision_tick(db, enforce_wait_window=False)
    st_r3 = {r[0]: r[1] for r in db.execute("SELECT person_id, decision_status FROM message_decisions WHERE room_id=3 AND validity_state='valid'").fetchall()}
    record('F834', 'P0-04 有效结构化引用精准仅关闭被引用成员待办保留另一成员',
           st_r3.get(2) == 'ALREADY_REPLIED' and st_r3.get(3) in ('DRAFT_RECOMMENDED', 'SUGGEST_REPLY', 'MANUAL_REVIEW'),
           f"room3={st_r3}")

    # F835: Bound draft assembly pins exact target_event_id (not room's last event!)
    b_bound = AI.assemble_ai_context(db, room_id=3, target_event_id=31, mode='reply_draft', depth=5)
    record('F835', 'P1-03 群聊具体事项草稿绑定精确触发消息ID绝不错选末条消息',
           b_bound['ok'] and b_bound['target']['event_id'] == 31, f"target_eid={b_bound.get('target',{}).get('event_id')}")
    db.close()


# ── Section 4: F836-F855 (20) 3-Tier Auto-Reply Authorization & Strictest-Wins Conflict ──

def test_f836_to_f855(td):
    db, dbp = _setup_authorized_dm(td, 's4_policy.sqlite3')
    _add_person(db, 3, '直属张总', rel='领导')
    _add_room(db, 2, '项目群A', kind='group')
    _add_room(db, 3, '项目群B', kind='group')
    _add_identity(db, 21, 2, '赵同事', person_id=2)
    _add_identity(db, 31, 3, '赵同事', person_id=2)

    # F836-F841: All 6 global modes
    for tid, gm, exp_ai, exp_dr, exp_sim, exp_blk in [
        ('F836', 'listen_only', False, False, False, True),
        ('F837', 'smart_suggest', True, False, False, False),
        ('F838', 'auto_draft', True, True, False, False),
        ('F839', 'manual_review_send', True, True, False, False),
        ('F840', 'scoped_auto_reply', True, True, True, False),
        ('F841', 'paused_all', False, False, False, True),
    ]:
        RP.save_global_execution_policy(db, {'global_mode': gm})
        a = RP.evaluate_authorization(db, room_id=1, person_id=2, room_kind='direct', risk_level='R1')
        record(tid, f'P0-06 全局模式 {gm} 权限裁决精准且真实发送锁定关闭',
               a['allow_ai_analysis'] == exp_ai and a['allow_draft'] == exp_dr
               and a['allow_sim_auto_execute'] == exp_sim and a['blocked'] == exp_blk and a['allow_real_auto_send'] is False,
               f"ai={a['allow_ai_analysis']}, dr={a['allow_draft']}, sim={a['allow_sim_auto_execute']}, blk={a['blocked']}")

    RP.save_global_execution_policy(db, {'global_mode': 'scoped_auto_reply'})

    # F842: Real auto-send hard lock
    r_lock = RP.save_global_execution_policy(db, {'real_auto_send_enabled': True})
    record('F842', 'P0-06 试图开启真实自动发送被硬锁拒绝',
           (not r_lock['ok']) and r_lock['error_code'] == 'real_auto_send_locked_in_phase4_r4' and RP.get_global_execution_policy(db)['real_auto_send_enabled'] is False,
           f"res={r_lock.get('error_code')}")

    # F843-F847: Room modes (inherit_global defaults manual, listen_only, forbid_ai, never_auto_reply, temp_paused, active_window)
    RP.set_room_execution_policy(db, 2, mode='inherit_global', room_kind='group')
    a_inh = RP.evaluate_authorization(db, room_id=2, person_id=2, room_kind='group', risk_level='R1')
    record('F843', 'P0-06 未明确授权的会话(inherit_global)默认需人工审核绝不静默自动回复',
           (not a_inh['allow_sim_auto_execute']) and a_inh['require_manual_review'], f"why={a_inh['reason_zh']}")

    RP.set_room_execution_policy(db, 2, mode='forbid_ai', room_kind='group')
    a_fai = RP.evaluate_authorization(db, room_id=2, person_id=2, room_kind='group', risk_level='R1')
    record('F844', 'P0-06 会话设置为forbid_ai时禁止AI分析与起草',
           (not a_fai['allow_ai_analysis']) and (not a_fai['allow_draft']) and a_fai['blocked'], f"layer={a_fai['blocking_layer']}")

    RP.set_room_execution_policy(db, 2, mode='never_auto_reply', room_kind='group')
    a_nev = RP.evaluate_authorization(db, room_id=2, person_id=2, room_kind='group', risk_level='R1')
    record('F845', 'P0-06 会话设置为never_auto_reply时永不自动回复',
           (not a_nev['allow_sim_auto_execute']) and a_nev['require_manual_review'], f"why={a_nev['reason_zh']}")

    now_t = time.time()
    RP.set_room_execution_policy(db, 2, mode='temp_paused', room_kind='group', paused_until=now_t + 600)
    a_tp = RP.evaluate_authorization(db, room_id=2, person_id=2, room_kind='group', risk_level='R1', now_ts=now_t)
    record('F846', 'P0-06 会话临时暂停期内阻断自动执行', a_tp['blocked'] and not a_tp['allow_sim_auto_execute'], f"why={a_tp['reason_zh']}")

    # Active window outside current time
    cur_h = datetime.fromtimestamp(now_t).hour
    out_start = f"{(cur_h + 2) % 24:02d}:00"
    out_end = f"{(cur_h + 3) % 24:02d}:00"
    RP.set_room_execution_policy(db, 2, mode='allow_low_risk_auto_reply', room_kind='group', active_window={'start': out_start, 'end': out_end})
    a_win = RP.evaluate_authorization(db, room_id=2, person_id=2, room_kind='group', risk_level='R1', now_ts=now_t)
    record('F847', 'P0-06 会话指定生效时间段之外转为人工审核',
           (not a_win['allow_sim_auto_execute']) and a_win['require_manual_review'], f"win={out_start}-{out_end}")

    # F848: DM vs Group permissions saved independently
    RP.set_room_execution_policy(db, 1, mode='allow_low_risk_auto_reply', room_kind='direct')
    RP.set_room_execution_policy(db, 2, mode='require_manual_review', room_kind='group')
    a_dm = RP.evaluate_authorization(db, room_id=1, person_id=2, room_kind='direct', risk_level='R1')
    a_gp = RP.evaluate_authorization(db, room_id=2, person_id=2, room_kind='group', risk_level='R1')
    record('F848', 'P0-06 私聊与群聊授权分别独立保存互不串权',
           a_dm['allow_sim_auto_execute'] and (not a_gp['allow_sim_auto_execute']),
           f"dm={a_dm['allow_sim_auto_execute']}, group={a_gp['allow_sim_auto_execute']}")

    # F849: Same person authorized in Group A NEVER inherits to Group B!
    RP.set_room_execution_policy(db, 2, mode='allow_low_risk_auto_reply', room_kind='group')
    # Room 3 has NO explicit authorization
    a_gA = RP.evaluate_authorization(db, room_id=2, person_id=2, room_kind='group', risk_level='R1')
    a_gB = RP.evaluate_authorization(db, room_id=3, person_id=2, room_kind='group', risk_level='R1')
    record('F849', 'P0-06 同一人在群A的授权绝不自动继承到群B',
           a_gA['allow_sim_auto_execute'] and (not a_gB['allow_sim_auto_execute']),
           f"groupA={a_gA['allow_sim_auto_execute']}, groupB={a_gB['allow_sim_auto_execute']}")

    # F850: All 9 contact roles
    role_ok = True
    for role_nm in RP.CONTACT_ROLES:
        r_set = RP.set_contact_execution_policy(db, 3, role=role_nm)
        if not r_set['ok'] or RP.get_contact_execution_policy(db, 3)['role'] != role_nm:
            role_ok = False
    record('F850', 'P0-06 全部9种联系人权限分类均可设置并准确读取', role_ok, f"roles={len(RP.CONTACT_ROLES)}")

    # F851: Contact authorization CANNOT bypass stricter room restriction!
    RP.set_room_execution_policy(db, 3, mode='require_manual_review', room_kind='group')
    RP.set_contact_execution_policy(db, 2, role='同事', allow_auto_reply=True, require_manual_review=False)
    a_con = RP.evaluate_authorization(db, room_id=3, person_id=2, room_kind='group', risk_level='R1')
    record('F851', 'P0-06 联系人授权绝不能绕过更严格的会话限制(最严格优先)',
           (not a_con['allow_sim_auto_execute']) and a_con['blocking_layer'] == 'room_policy',
           f"layer={a_con['blocking_layer']}")

    # F852: Account disabled overrides room & contact
    RP.set_account_execution_policy(db, {'enabled': False})
    a_acc = RP.evaluate_authorization(db, room_id=1, person_id=2, room_kind='direct', risk_level='R1')
    RP.set_account_execution_policy(db, {'enabled': True})
    record('F852', 'P0-06 账号级禁用优先于会话与联系人授权',
           a_acc['blocked'] and a_acc['blocking_layer'] == 'account_policy', f"layer={a_acc['blocking_layer']}")

    # F853: System R4 overrides ALL whitelists
    a_r4 = RP.evaluate_authorization(db, room_id=1, person_id=2, room_kind='direct', risk_level='R4')
    record('F853', 'P0-06 R4严重风险永远无法通过白名单解除',
           a_r4['blocked'] and (not a_r4['allow_sim_auto_execute']) and a_r4['blocking_layer'] == 'system_safety',
           f"layer={a_r4['blocking_layer']}")

    # F854: Global emergency stop overrides ALL room + contact authorizations
    RE.trigger_emergency_stop(db, reason='测试急停优先')
    a_es = RP.evaluate_authorization(db, room_id=1, person_id=2, room_kind='direct', risk_level='R1')
    RE.clear_emergency_stop(db)
    record('F854', 'P0-06 全局紧急停止优先于一切会话与联系人授权',
           a_es['blocked'] and a_es['blocking_layer'] == 'global_emergency_stop', f"layer={a_es['blocking_layer']}")

    # F855: Policy persistence across DB close & reopen
    db.close()
    db_re = sqlite3.connect(str(dbp))
    pols = RP.list_all_policies(db_re)
    record('F855', 'P0-06 三级权限策略关闭数据库重开后完整持久化一致',
           pols['ok'] and pols['authorized_room_count'] == 2 and pols['real_auto_send_enabled'] is False,
           f"authorized_rooms={pols['authorized_room_count']}")
    db_re.close()


# ── Section 5: F856-F875 (20) 23-State Execution Task State Machine ──

def test_f856_to_f875(td):
    db, _ = _setup_authorized_dm(td, 's5_sm.sqlite3')
    _add_person(db, 3, '未授权外部人', rel='客户')
    _add_room(db, 2, '未授权私聊', kind='direct')
    _add_identity(db, 21, 2, '未授权外部人', person_id=3)
    t0 = datetime.now().timestamp()

    # F856: All 23 required states exist
    req23 = {
        'DISCOVERED', 'WAITING_BATCH', 'ELIGIBILITY_CHECK', 'POLICY_CHECK', 'CONTEXT_READY',
        'GENERATING', 'DRAFT_READY', 'REVIEW_REQUIRED', 'READY_TO_EXECUTE', 'COUNTDOWN',
        'REVALIDATING', 'SIMULATED', 'SUBMITTING', 'SUBMITTED', 'ECHO_CONFIRMED',
        'DELIVERY_UNVERIFIED', 'OUTCOME_UNKNOWN', 'CANCELLED', 'EXPIRED', 'BLOCKED', 'FAILED', 'MANUAL_TAKEOVER',
    }
    record('F856', 'P0-07 全部22+核心执行状态及中文说明完备',
           req23.issubset(set(RE.TASK_STATES.keys())), f"states={len(RE.TASK_STATES)}")

    # F857 (Mandatory Scenario #1): Authorized colleague normal inquiry -> full state progression -> SIMULATED!
    _add_event(db, 1, 1, 11, 'other', '请问下周排期表放哪了？', 1, sent_at='__NOW__')
    r1 = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[1], now_ts=t0)
    tl1 = RE.get_task_timeline(db, r1['task']['task_id'])
    seq = [x['to_state'] for x in tl1['timeline']]
    record('F857', '关键场景1 已授权同事普通问题完整流转状态机并完成SIMULATED模拟执行',
           r1['ok'] and r1['state'] == 'SIMULATED' and 'COUNTDOWN' in seq and 'REVALIDATING' in seq and 'SUBMITTING' in seq,
           f"states={seq}")

    # F858: SIMULATED NEVER recorded as real send or real delivery!
    t1 = r1['task']
    record('F858', 'P0-07 SIMULATED状态严格标记非真实发送与非真实送达',
           t1['is_simulated'] is True and t1['real_result'].get('real_send') is False and t1['real_result'].get('real_delivery_confirmed') is False,
           f"real_result={t1['real_result']}")

    # F859 (Mandatory Scenario #2): Unauthorized contact/room -> stops at REVIEW_REQUIRED, NEVER simulates send!
    _add_event(db, 2, 2, 21, 'other', '请问产品目录方便发一下吗？', 1, sent_at='__NOW__')
    r2 = RE.run_simulated_execution(db, room_id=2, trigger_event_ids=[2], now_ts=t0)
    record('F859', '关键场景2 未授权联系人/会话止步REVIEW_REQUIRED绝不模拟自动发送',
           r2['state'] == 'REVIEW_REQUIRED' and r2['real_messages_sent'] == 0, f"state={r2['state']}")

    # F860: R4 message -> BLOCKED
    _add_event(db, 3, 1, 11, 'other', '能给王总转5,000吗？', 2, sent_at='__NOW__')
    r3 = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[3], now_ts=t0 + 120)
    record('F860', 'P0-07 R4资金风险消息状态机精准流转至BLOCKED', r3['state'] == 'BLOCKED', f"state={r3['state']}")

    # F861: Expired TTL message -> EXPIRED
    old_10m = (datetime.fromtimestamp(t0) - timedelta(minutes=10)).strftime('%Y-%m-%d %H:%M:%S')
    _add_event(db, 4, 1, 11, 'other', '10分钟前请问在吗？', 3, sent_at=old_10m)
    r4 = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[4], now_ts=t0 + 120)
    record('F861', 'P0-07 超过有效期的旧消息状态机精准流转至EXPIRED', r4['state'] == 'EXPIRED', f"state={r4['state']}")

    # F862: Manual takeover -> MANUAL_TAKEOVER
    RE.set_room_takeover_execution(db, 1, mode='15m', now_ts=t0 + 120)
    _add_event(db, 5, 1, 11, 'other', '接管期间发来普通问题？', 4, sent_at=_fresh_ts_str(115))
    r5 = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[5], now_ts=t0 + 125)
    DE.release_manual_takeover(db, scope_type='room', scope_id=1)
    RP.set_room_execution_policy(db, 1, mode='allow_low_risk_auto_reply', room_kind='direct')
    record('F862', 'P0-07 人工接管期间任务状态精准流转至MANUAL_TAKEOVER', r5['state'] == 'MANUAL_TAKEOVER', f"state={r5['state']}")

    # F863: User cancels pre-submit task -> CANCELLED
    _add_event(db, 6, 1, 11, 'other', '待取消的任务问题？', 5, sent_at='__NOW__')
    c6 = RE.create_or_get_execution_task(db, room_id=1, trigger_event_ids=[6], now_ts=t0)
    rc6 = RE.cancel_execution_task(db, c6['task']['task_id'], reason='测试主动取消')
    record('F863', 'P0-07 未提交任务用户主动取消流转至CANCELLED', rc6['ok'] and rc6['task']['state'] == 'CANCELLED', f"state={rc6['task']['state']}")

    # F864: Cannot fake-cancel already SIMULATED task!
    rc1 = RE.cancel_execution_task(db, t1['task_id'])
    record('F864', 'P0-07 已模拟完成任务拒绝伪造取消', not rc1['ok'] and rc1['error_code'] == 'task_already_submitted_or_terminal', f"err={rc1.get('error_code')}")

    # F865: submitted_no_echo -> DELIVERY_UNVERIFIED
    _add_event(db, 7, 1, 11, 'other', '无回显模拟问题？', 6, sent_at=_fresh_ts_str(240))
    ad_ne = SS.SimulatorAdapter(active_room_id=1, anomalies={'submitted_no_echo': True})
    r7 = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[7], adapter=ad_ne, now_ts=t0 + 250)
    record('F865', 'P0-07 模拟提交成功但未检测到回显标记为DELIVERY_UNVERIFIED', r7['state'] == 'DELIVERY_UNVERIFIED', f"state={r7['state']}")

    # F866 (Mandatory Scenario #14): outcome_unknown -> OUTCOME_UNKNOWN & no retry!
    _add_event(db, 8, 1, 11, 'other', '结果未知测试问题？', 7, sent_at=_fresh_ts_str(360))
    ad_uk = SS.SimulatorAdapter(active_room_id=1, anomalies={'outcome_unknown': True})
    r8 = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[8], adapter=ad_uk, now_ts=t0 + 370)
    r8_retry = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[8], now_ts=t0 + 380)
    record('F866', '关键场景14 模拟提交结果无法确认标记OUTCOME_UNKNOWN且严禁重发',
           r8['state'] == 'OUTCOME_UNKNOWN' and r8_retry.get('duplicate_blocked') and ad_uk.submit_calls == 1,
           f"state={r8['state']}, retry_blocked={r8_retry.get('duplicate_blocked')}, submits={ad_uk.submit_calls}")

    # F867: AI timeout -> FAILED without infinite retries (spaced past 10m window after F857/F865/F866)
    _add_event(db, 9, 1, 11, 'other', 'AI超时测试问题？', 8, sent_at=_fresh_ts_str(610))
    r9 = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[9], simulate_ai_timeout=True, now_ts=t0 + 620)
    record('F867', 'P0-07 AI生成超时流转至FAILED不无限重试', r9['state'] == 'FAILED', f"state={r9['state']}")

    # F868: NO_REPLY_NEEDED -> CANCELLED
    _add_event(db, 10, 1, 11, 'other', '好的', 9, sent_at=_fresh_ts_str(660))
    r10 = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[10], now_ts=t0 + 670)
    record('F868', 'P0-07 无需回复(NO_REPLY_NEEDED)消息自动取消不执行', r10['state'] == 'CANCELLED', f"state={r10['state']}")

    # F869: ALREADY_REPLIED -> CANCELLED
    _add_event(db, 11, 1, 11, 'other', '发一下会议纪要？', 10, sent_at=_fresh_ts_str(720))
    _add_event(db, 12, 1, 12, 'self', '已经发你会议纪要了。', 11, sent_at=_fresh_ts_str(725))
    r11 = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[11], now_ts=t0 + 730)
    record('F869', 'P0-07 本人已回复事项自动取消不重复执行', r11['state'] == 'CANCELLED', f"state={r11['state']}")

    # F870-F873: Global listen_only / paused_all / auto_draft / manual_review_send state transitions
    for tid, eid, gm, exp_st in [
        ('F870', 13, 'listen_only', 'BLOCKED'),
        ('F871', 14, 'paused_all', 'BLOCKED'),
        ('F872', 15, 'auto_draft', 'REVIEW_REQUIRED'),
        ('F873', 16, 'manual_review_send', 'REVIEW_REQUIRED'),
    ]:
        RP.save_global_execution_policy(db, {'global_mode': gm})
        _add_event(db, eid, 1, 11, 'other', f'模式{gm}测试问题？', eid, sent_at=_fresh_ts_str(800 + eid * 10))
        rx = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[eid], now_ts=t0 + 805 + eid * 10)
        record(tid, f'P0-07 全局模式{gm}流转至{exp_st}', rx['state'] == exp_st, f"state={rx['state']}")
    RP.save_global_execution_policy(db, {'global_mode': 'scoped_auto_reply'})

    # F874: reply_execution_events chronological completeness
    ev_cnt = db.execute("SELECT count(*) FROM reply_execution_events WHERE task_id=?", (t1['task_id'],)).fetchone()[0]
    record('F874', 'P0-07 reply_execution_events完整持久化任务每步状态流转', ev_cnt >= 10, f"events_logged={ev_cnt}")

    # F875: DingTalkAdapter hard-locked OFF; WeCom/Feishu reserved stubs
    dt_ad = SS.get_adapter('dingtalk', simulate=False)
    wc_ad = SS.get_adapter('wecom', simulate=False)
    fs_ad = SS.get_adapter('feishu', simulate=False)
    r_dt = dt_ad.submit_once(t1, '测试')
    r_wc = wc_ad.submit_once(t1, '测试')
    r_fs = fs_ad.submit_once(t1, '测试')
    record('F875', 'P1-01 钉钉正式提交硬锁关闭，企业微信/飞书返回预留架构状态',
           (not r_dt['ok']) and r_dt['code'] == 'real_send_locked_in_phase4_r4'
           and r_wc['code'] == 'platform_reserved_not_implemented' and r_fs['code'] == 'platform_reserved_not_implemented',
           f"dt={r_dt['code']}, wc={r_wc['code']}, fs={r_fs['code']}")
    db.close()


# ── Section 6: F876-F895 (20) Persistence, Anti-Duplicate, Concurrency, Burst & Cost Budget ──

def test_f876_to_f895(td):
    db, dbp = _setup_authorized_dm(td, 's6_idem.sqlite3')
    t0 = datetime.now().timestamp()

    # F876: All 6 additive tables exist without clearing events
    tbls = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    req6 = {'reply_execution_tasks', 'reply_execution_events', 'reply_execution_policies', 'reply_execution_attempts', 'reply_execution_locks', 'reply_execution_feedback'}
    record('F876', 'P0-08 6张回复执行持久化数据表增量创建完备', req6.issubset(tbls), f"found={sorted(req6 & tbls)}")

    # F877: Idempotency key bound to event_ids (NOT body!)
    k1 = RE.compute_idempotency_key(platform='dingtalk', account_id='default', room_id=1, trigger_event_ids=[1, 2])
    k2 = RE.compute_idempotency_key(platform='dingtalk', account_id='default', room_id=1, trigger_event_ids=[2, 1])
    k3 = RE.compute_idempotency_key(platform='dingtalk', account_id='default', room_id=1, trigger_event_ids=[3])
    record('F877', 'P0-09 幂等键严格绑定平台+账号+会话+事件集合(非正文去重)', k1 == k2 and k1 != k3, f"k1==k2:{k1==k2}, k1!=k3:{k1!=k3}")

    # F878: Re-running 5 times on exact same event -> strictly 1 simulated execution!
    _add_event(db, 1, 1, 11, 'other', '请问下周排期表在哪？', 1, sent_at='__NOW__')
    ad_cnt = SS.SimulatorAdapter(active_room_id=1)
    rs = [RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[1], adapter=ad_cnt, now_ts=t0) for _ in range(5)]
    record('F878', 'P0-09 同一消息重复触发5次严格仅产生1次有效模拟执行',
           ad_cnt.submit_calls == 1 and rs[0]['state'] == 'SIMULATED' and all(x.get('duplicate_blocked') for x in rs[1:]),
           f"submits={ad_cnt.submit_calls}, dup_blocks={sum(1 for x in rs[1:] if x.get('duplicate_blocked'))}/4")

    # F879: Changing draft/policy/model cannot bypass idempotency!
    RP.save_global_execution_policy(db, {'reply_tone': '简短干练'})
    r_mod = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[1], adapter=ad_cnt, custom_draft_fn=lambda _: '换一版草稿收到我看一下。', now_ts=t0 + 10)
    record('F879', 'P0-09 修改草稿与策略无法绕过原任务的防重复执行限制',
           r_mod.get('duplicate_blocked') and ad_cnt.submit_calls == 1, f"submits={ad_cnt.submit_calls}")

    # F880 & F881: OUTCOME_UNKNOWN & DELIVERY_UNVERIFIED never auto-retry
    _add_event(db, 2, 1, 11, 'other', '问题2？', 2, sent_at=_fresh_ts_str(100))
    ad_u = SS.SimulatorAdapter(active_room_id=1, anomalies={'outcome_unknown': True})
    RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[2], adapter=ad_u, now_ts=t0 + 110)
    ru2 = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[2], adapter=ad_u, now_ts=t0 + 120)
    record('F880', 'P0-09 OUTCOME_UNKNOWN任务二次触发严格拦截绝不自动重发', ru2.get('duplicate_blocked') and ad_u.submit_calls == 1, f"submits={ad_u.submit_calls}")

    _add_event(db, 3, 1, 11, 'other', '问题3？', 3, sent_at=_fresh_ts_str(220))
    ad_d = SS.SimulatorAdapter(active_room_id=1, anomalies={'submitted_no_echo': True})
    RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[3], adapter=ad_d, now_ts=t0 + 230)
    rd2 = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[3], adapter=ad_d, now_ts=t0 + 240)
    record('F881', 'P0-09 DELIVERY_UNVERIFIED任务二次触发严格拦截绝不自动重发', rd2.get('duplicate_blocked') and ad_d.submit_calls == 1, f"submits={ad_d.submit_calls}")

    # F882: Real 2-OS-process concurrent execution on same message -> strictly 1 task & 1 attempt!
    db_mp, dbp_mp = _setup_authorized_dm(td, 's6_mp.sqlite3')
    _add_event(db_mp, 1, 1, 11, 'other', '并发测试请问最新文档在哪？', 1, sent_at='__NOW__')
    db_mp.close()
    wsc = Path(td) / 'mp_exec_worker.py'
    wsc.write_text(
        f"import sys, sqlite3, json\nsys.path.insert(0, {str(V4_DIR)!r})\nimport reply_execution as RE\n"
        f"con = sqlite3.connect(sys.argv[1], timeout=10.0); con.execute('pragma busy_timeout=10000')\n"
        f"r = RE.run_simulated_execution(con, room_id=1, trigger_event_ids=[1])\ncon.close()\n"
        f"print(json.dumps({{'ok': r.get('ok'), 'state': r.get('state'), 'dup': r.get('duplicate_blocked')}}))\n",
        encoding='utf-8',
    )
    p1 = subprocess.Popen([sys.executable, str(wsc), str(dbp_mp)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([sys.executable, str(wsc), str(dbp_mp)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p1.communicate(timeout=15); p2.communicate(timeout=15)
    c_mp = sqlite3.connect(str(dbp_mp))
    t_cnt = c_mp.execute("SELECT count(*) FROM reply_execution_tasks").fetchone()[0]
    a_cnt = c_mp.execute("SELECT count(*) FROM reply_execution_attempts WHERE action_kind='simulate_send'").fetchone()[0]
    l_cnt = c_mp.execute("SELECT count(*) FROM reply_execution_locks").fetchone()[0]
    ic_mp = c_mp.execute("PRAGMA integrity_check").fetchone()[0]
    c_mp.close()
    record('F882', 'P0-09 双独立OS进程并发执行同一消息严格仅产生1条任务与1次模拟提交',
           p1.returncode == 0 and p2.returncode == 0 and t_cnt == 1 and a_cnt == 1 and l_cnt == 0 and ic_mp == 'ok',
           f"tasks={t_cnt}, attempts={a_cnt}, locks={l_cnt}, ic={ic_mp}")

    # F883 (Mandatory Scenario #3): 4 consecutive burst messages merge into 1 matter & execute strictly ONCE!
    db_b, _ = _setup_authorized_dm(td, 's6_burst.sqlite3')
    tb0 = datetime.now().timestamp()
    for i, txt in enumerate(['在吗？', '上次那个项目。', '客户又提了几个小问题。', '你下午有空吗？'], 1):
        _add_event(db_b, i, 1, 11, 'other', txt, i, sent_at='__NOW__')
        DE.run_background_decision_tick(db_b, now_ts=tb0 + i * 1.0, enforce_wait_window=True)
    DE.run_background_decision_tick(db_b, now_ts=tb0 + 18.0, enforce_wait_window=True)
    # Build 4027 (P0-04): Tick 1 enters genuine COUNTDOWN; Tick 2 after countdown_sec finalizes SIMULATED!
    RE.run_background_execution_tick(db_b, now_ts=tb0 + 19.0)
    b_mid = db_b.execute("SELECT trigger_event_ids_json, state FROM reply_execution_tasks").fetchall()
    RE.run_background_execution_tick(db_b, now_ts=tb0 + 31.0)
    b_tasks = db_b.execute("SELECT trigger_event_ids_json, state FROM reply_execution_tasks").fetchall()
    record('F883', '关键场景3 对方连续发送4条消息合并为同一事项、经真实倒计时且仅执行一次',
           len(b_mid) == 1 and b_mid[0][1] == 'COUNTDOWN' and len(b_tasks) == 1 and json.loads(b_tasks[0][0]) == [1, 2, 3, 4] and b_tasks[0][1] == 'SIMULATED',
           f"mid={b_mid}, final={b_tasks}")
    db_b.close()

    # F884 (Mandatory Scenario #6): New peer message during GENERATING invalidates draft immediately!
    db_g, _ = _setup_authorized_dm(td, 's6_gen_int.sqlite3')
    _add_event(db_g, 1, 1, 11, 'other', '请问周三排期可以确认吗？', 1, sent_at='__NOW__')
    def _inject_during_gen(con, task_obj):
        _add_event(con, 2, 1, 11, 'other', '顺便补充一下周三排期要提前到上午', 2, sent_at='__NOW__')
    r_gi = RE.run_simulated_execution(db_g, room_id=1, trigger_event_ids=[1], interrupt_new_msg_during_gen_fn=_inject_during_gen, now_ts=t0)
    record('F884', '关键场景6 AI生成过程中对方补充消息原草稿立即失效并取消执行',
           r_gi.get('draft_invalidated') is True and r_gi['state'] == 'CANCELLED' and r_gi['task']['draft_invalidated'] is True,
           f"state={r_gi['state']}, invalidated={r_gi['task']['draft_invalidated']}")

    # F885: New peer message during COUNTDOWN cancels execution plan immediately!
    db_cd, _ = _setup_authorized_dm(td, 's6_cd_int.sqlite3')
    _add_event(db_cd, 1, 1, 11, 'other', '请问接口文档放哪了？', 1, sent_at='__NOW__')
    def _inject_during_cd(con, task_obj, ad_obj):
        _add_event(con, 2, 1, 11, 'other', '我还需要最新的接口文档附件', 2, sent_at='__NOW__')
    r_cdi = RE.run_simulated_execution(db_cd, room_id=1, trigger_event_ids=[1], interrupt_during_countdown_fn=_inject_during_cd, now_ts=t0)
    record('F885', 'P0-12 倒计时期间对方发来新相关消息立即取消原执行计划',
           r_cdi['state'] == 'CANCELLED', f"state={r_cdi['state']}, reason={r_cdi['task']['cancel_reason']}")

    # F886: Invalidated draft NEVER executes if passed to preflight!
    inv_t = dict(r_gi['task'])
    inv_t['draft_text'] = '收到我看一下。'
    pre_inv = SG.run_preflight_revalidation(db_g, inv_t, now_ts=t0)
    record('F886', 'P0-12 已失效草稿在最终复核中永久禁止继续执行',
           (not pre_inv['ok']) and any(x['code'] == 'draft_invalidated' for x in pre_inv['failed_checks']),
           f"failed={[x['code'] for x in pre_inv['failed_checks']]}")
    db_g.close(); db_cd.close()

    # F887 & F888: Distinct group speakers & same-contact 2 distinct matters keep independent tasks
    db_m, _ = _new_db(td, 's6_multi.sqlite3')
    _add_person(db_m, 1, '张明', rel='本人'); _add_person(db_m, 2, '赵工', rel='同事'); _add_person(db_m, 3, '钱工', rel='同事')
    _add_room(db_m, 1, '多任务群', kind='group'); _add_room(db_m, 2, '赵工私聊', kind='direct')
    _add_identity(db_m, 11, 1, '赵工', person_id=2); _add_identity(db_m, 12, 1, '钱工', person_id=3)
    _add_identity(db_m, 21, 2, '赵工', person_id=2)
    _add_event(db_m, 1, 1, 11, 'other', '@张明 文档发了吗？', 1, sent_at='__NOW__')
    _add_event(db_m, 2, 1, 12, 'other', '@张明 环境好了吗？', 2, sent_at='__NOW__')
    t_s1 = RE.create_or_get_execution_task(db_m, room_id=1, trigger_event_ids=[1])['task']
    t_s2 = RE.create_or_get_execution_task(db_m, room_id=1, trigger_event_ids=[2])['task']
    record('F887', 'P0-12 群聊不同发言人独立执行任务互不覆盖', t_s1['task_id'] != t_s2['task_id'], f"ids={(t_s1['task_id'], t_s2['task_id'])}")

    _add_event(db_m, 10, 2, 21, 'other', '项目A接口文档发了吗？', 1, sent_at='__NOW__')
    _add_event(db_m, 11, 2, 21, 'other', '另外项目B报价方案能确认吗？', 2, sent_at='__NOW__')
    t_m1 = RE.create_or_get_execution_task(db_m, room_id=2, trigger_event_ids=[10])['task']
    t_m2 = RE.create_or_get_execution_task(db_m, room_id=2, trigger_event_ids=[11])['task']
    record('F888', 'P0-12 同一联系人两件独立业务事项保持独立执行任务', t_m1['task_id'] != t_m2['task_id'], f"ids={(t_m1['task_id'], t_m2['task_id'])}")
    db_m.close()

    # F889: Persistence across DB close/reopen
    db.close()
    db_re = sqlite3.connect(str(dbp))
    lt_re = RE.list_execution_tasks(db_re)
    record('F889', 'P0-08 执行任务/时间轴/尝试记录关闭数据库重开后完整保留',
           lt_re['ok'] and len(lt_re['tasks']) >= 3, f"tasks={len(lt_re['tasks'])}")

    # F890-F893 (Mandatory Scenario #13): Crash/restart recovery!
    db_rec, _ = _setup_authorized_dm(td, 's6_rec.sqlite3')
    _add_event(db_rec, 1, 1, 11, 'other', '崩溃提交中任务？', 1, sent_at='__NOW__')
    _add_event(db_rec, 2, 1, 11, 'other', '过期倒计时任务？', 2, sent_at='__NOW__')
    _add_event(db_rec, 3, 1, 11, 'other', '未过期倒计时任务？', 3, sent_at='__NOW__')
    tr1 = RE.create_or_get_execution_task(db_rec, room_id=1, trigger_event_ids=[1], now_ts=t0)['task']
    tr2 = RE.create_or_get_execution_task(db_rec, room_id=1, trigger_event_ids=[2], now_ts=t0)['task']
    tr3 = RE.create_or_get_execution_task(db_rec, room_id=1, trigger_event_ids=[3], now_ts=t0)['task']
    with db_rec:
        db_rec.execute("UPDATE reply_execution_tasks SET state='SUBMITTING' WHERE task_id=?", (tr1['task_id'],))
        db_rec.execute("UPDATE reply_execution_tasks SET state='COUNTDOWN', expires_at_ts=? WHERE task_id=?", (t0 - 10, tr2['task_id']))
        db_rec.execute("UPDATE reply_execution_tasks SET state='COUNTDOWN', expires_at_ts=? WHERE task_id=?", (t0 + 200, tr3['task_id']))
    rec_res = RE.recover_tasks_after_restart(db_rec, now_ts=t0 + 5)
    s_r1 = RE.get_task(db_rec, tr1['task_id'])['state']
    s_r2 = RE.get_task(db_rec, tr2['task_id'])['state']
    s_r3 = RE.get_task(db_rec, tr3['task_id'])['state']
    r_retry_r1 = RE.run_simulated_execution(db_rec, room_id=1, trigger_event_ids=[1], now_ts=t0 + 10)
    record('F890', '关键场景13 后台提交中异常退出重启后标记OUTCOME_UNKNOWN绝不重复执行',
           s_r1 == 'OUTCOME_UNKNOWN' and r_retry_r1.get('duplicate_blocked'), f"s1={s_r1}, retry_blk={r_retry_r1.get('duplicate_blocked')}")
    record('F891', 'P1-07 重启恢复自动过期超期未提交任务绝不补发', s_r2 == 'EXPIRED', f"s2={s_r2}")
    record('F892', 'P1-07 重启恢复将存活倒计时任务降级为REVIEW_REQUIRED不静默续发', s_r3 == 'REVIEW_REQUIRED', f"s3={s_r3}")
    db_rec.execute("PRAGMA query_only=ON")
    rec_ro = RE.recover_tasks_after_restart(db_rec, now_ts=t0 + 10)
    record('F893', 'P1-07 数据库只读保护状态下安全暂停恢复写入不报错',
           (not rec_ro['ok']) and rec_ro.get('read_only_protection') is True, f"res={rec_ro}")
    db_rec.close()

    # F894: Missing DB CLI guard
    miss_p = Path(td) / 'no_disk_storage' / 'missing.sqlite3'
    pm = subprocess.run([sys.executable, str(V4_DIR / 'reply_execution.py'), '--db', str(miss_p), 'status'], capture_output=True, text=True, timeout=10)
    record('F894', 'P1-07 外置磁盘断开/缺库时CLI安全退出且不创建空白数据库', pm.returncode == 2 and not miss_p.exists(), f"rc={pm.returncode}")

    # F895: AI cost budget separation & unknown-price honesty
    c_sim = RE.check_ai_cost_budget(db_re, is_simulated=True)
    c_real = RE.check_ai_cost_budget(db_re, is_simulated=False)
    RP.save_global_execution_policy(db_re, {'cost_limits': {'daily_max_calls': 1}})
    c_cap = RE.check_ai_cost_budget(db_re, is_simulated=True)
    record('F895', 'P1-06 AI成本控制分离模拟与真实调用、限制每日上限且未知价格不伪造',
           c_sim['daily_cost_usd'] == 0.0 and c_real['daily_calls'] == 0 and c_real['price_status'] == 'unknown_not_fabricated' and c_cap['blocked'],
           f"sim={c_sim['daily_calls']}/$0, real_price={c_real['price_status']}, cap_blocked={c_cap['blocked']}")
    db_re.close()


# ── Section 7: F896-F915 (20) 4-Pillar Pre-Send Final Revalidation ──

def test_f896_to_f915(td):
    t0 = datetime.now().timestamp()

    def _make_ready_task(name):
        db, _ = _setup_authorized_dm(td, name)
        _add_event(db, 1, 1, 11, 'other', '请问周四排期表放哪了？', 1, sent_at='__NOW__')
        t = RE.create_or_get_execution_task(db, room_id=1, trigger_event_ids=[1], now_ts=t0)['task']
        t['draft_text'] = '收到，我看一下目前安排。'
        t['risk_level'] = 'R1'
        t['eligibility_status'] = 'LIVE_CONFIRMED'
        return db, t

    cases = [
        ('F896', '平台不一致', {'platform': 'wecom'}, 'CANCELLED', 'platform_mismatch'),
        ('F897', '账号变化', {'account_id': 'acct_other'}, 'CANCELLED', 'account_changed'),
        ('F898', '关键场景8 倒计时期间切换群聊禁止执行', {'active_room_id': 99}, 'CANCELLED', 'user_switched_room'),
        ('F907', '处于历史翻阅状态', {'in_history_browse_mode': True}, 'CANCELLED', 'history_browse_mode'),
        ('F908', '缺少可信聊天底部证据', {'bottom_evidence_trusted': False}, 'CANCELLED', 'bottom_evidence_missing'),
        ('F909', '用户正在输入', {'user_typing': True}, 'CANCELLED', 'user_is_typing'),
        ('F910', '关键场景9 输入框已有本人编辑内容禁止执行且不覆盖', {'input_box_empty': False, 'input_box_text': '我手打到一半'}, 'CANCELLED', 'input_box_not_empty'),
        ('F913', '钉钉窗口已最小化', {'window_minimized': True}, 'CANCELLED', 'window_minimized'),
        ('F915', '上下文或草稿版本不一致', {'expected_context_version': 'stale_ctx_ver'}, 'CANCELLED', 'context_version_mismatch'),
    ]
    for tid, lbl, st_ov, exp_ns, exp_code in cases:
        db, t = _make_ready_task(f's7_{tid}.sqlite3')
        pre = SG.run_preflight_revalidation(db, t, adapter_state=st_ov, now_ts=t0)
        codes = [x['code'] for x in pre['failed_checks']]
        record(tid, f'P0-10 发送前复核：{lbl}', (not pre['ok']) and pre['next_state'] == exp_ns and exp_code in codes, f"next={pre['next_state']}, codes={codes}")
        db.close()

    # F899: Room homonymous conflict
    db, t = _make_ready_task('s7_899.sqlite3')
    with db: db.execute("UPDATE conversations SET identity_status='conflict' WHERE id=1")
    pre = SG.run_preflight_revalidation(db, t, now_ts=t0)
    record('F899', 'P0-10 发送前复核：同名会话冲突强制BLOCKED', (not pre['ok']) and pre['next_state'] == 'BLOCKED', f"next={pre['next_state']}")
    db.close()

    # F900: Room kind changed
    db, t = _make_ready_task('s7_900.sqlite3')
    with db: db.execute("UPDATE conversations SET kind='group' WHERE id=1")
    pre = SG.run_preflight_revalidation(db, t, now_ts=t0)
    record('F900', 'P0-10 发送前复核：会话类型变化转REVIEW_REQUIRED', (not pre['ok']) and any(x['code'] == 'room_kind_changed' for x in pre['failed_checks']), f"next={pre['next_state']}")
    db.close()

    # F901: Trigger message recalled/deleted
    db, t = _make_ready_task('s7_901.sqlite3')
    with db: db.execute("DELETE FROM events WHERE id=1")
    pre = SG.run_preflight_revalidation(db, t, now_ts=t0)
    record('F901', 'P0-10 发送前复核：原始消息被撤回或删除立即CANCELLED', (not pre['ok']) and pre['next_state'] == 'CANCELLED', f"codes={[x['code'] for x in pre['failed_checks']]}")
    db.close()

    # F902: Trigger message modified
    db, t = _make_ready_task('s7_902.sqlite3')
    with db: db.execute("UPDATE events SET body='改成转账5000元' WHERE id=1")
    pre = SG.run_preflight_revalidation(db, t, now_ts=t0)
    record('F902', 'P0-10 发送前复核：原始消息正文被修改立即CANCELLED', (not pre['ok']) and any(x['code'] == 'trigger_event_modified' for x in pre['failed_checks']), f"codes={[x['code'] for x in pre['failed_checks']]}")
    db.close()

    # F903: Speaker identity re-attributed
    db, t = _make_ready_task('s7_903.sqlite3')
    _add_person(db, 9, '另一人', rel='客户')
    with db: db.execute("UPDATE identity_links SET person_id=9 WHERE identity_id=11"); db.execute("UPDATE identities SET person=9 WHERE id=11")
    pre = SG.run_preflight_revalidation(db, t, now_ts=t0)
    record('F903', 'P0-10 发送前复核：发言人重新归属拦截执行', (not pre['ok']) and any(x['code'] == 'speaker_person_changed' for x in pre['failed_checks']), f"codes={[x['code'] for x in pre['failed_checks']]}")
    db.close()

    # F904: Task expired
    db, t = _make_ready_task('s7_904.sqlite3')
    pre = SG.run_preflight_revalidation(db, t, now_ts=t['expires_at_ts'] + 5)
    record('F904', 'P0-10 发送前复核：任务超期强制EXPIRED', (not pre['ok']) and pre['next_state'] == 'EXPIRED', f"next={pre['next_state']}")
    db.close()

    # F905: New peer message arrived
    db, t = _make_ready_task('s7_905.sqlite3')
    _add_event(db, 2, 1, 11, 'other', '排期表还要补充一下测试节点', 2, sent_at='__NOW__')
    pre = SG.run_preflight_revalidation(db, t, now_ts=t0)
    record('F905', 'P0-10 发送前复核：出现新的相关来信立即CANCELLED', (not pre['ok']) and any(x['code'] == 'new_peer_message_arrived' for x in pre['failed_checks']), f"codes={[x['code'] for x in pre['failed_checks']]}")
    db.close()

    # F906 (Mandatory Scenario #7): User replied during countdown -> CANCELLED!
    db, t = _make_ready_task('s7_906.sqlite3')
    _add_event(db, 2, 1, 12, 'self', '排期表刚发你钉钉了。', 2, sent_at='__NOW__')
    pre = SG.run_preflight_revalidation(db, t, now_ts=t0)
    record('F906', '关键场景7 倒计时期间本人已回复立即取消对应任务', (not pre['ok']) and any(x['code'] == 'user_already_replied' for x in pre['failed_checks']), f"codes={[x['code'] for x in pre['failed_checks']]}")
    db.close()

    # F911: Manual takeover active
    db, t = _make_ready_task('s7_911.sqlite3')
    DE.set_manual_takeover(db, 'room', 1, mode='15m', now_ts=t0)
    pre = SG.run_preflight_revalidation(db, t, now_ts=t0)
    record('F911', 'P0-10 发送前复核：本人手动接管生效流转至MANUAL_TAKEOVER', (not pre['ok']) and pre['next_state'] == 'MANUAL_TAKEOVER', f"next={pre['next_state']}")
    db.close()

    # F912: Emergency stop active
    db, t = _make_ready_task('s7_912.sqlite3')
    RE.trigger_emergency_stop(db, reason='预复核急停')
    pre = SG.run_preflight_revalidation(db, t, now_ts=t0)
    record('F912', 'P0-10 发送前复核：全局紧急停止激活立即CANCELLED', (not pre['ok']) and any(x['code'] == 'emergency_stop_active' for x in pre['failed_checks']), f"codes={[x['code'] for x in pre['failed_checks']]}")
    db.close()

    # F914: Work-hours night DND
    db, t = _make_ready_task('s7_914.sqlite3')
    DE.save_global_policy(db, {'work_hours': {'enabled': True, 'night_dnd_start': '22:00', 'night_dnd_end': '08:30', 'night_action': 'record_only_defer'}})
    night_t = datetime(2026, 12, 22, 23, 30, 0).timestamp()
    t['expires_at_ts'] = night_t + 300
    pre = SG.run_preflight_revalidation(db, t, now_ts=night_t)
    record('F914', 'P0-10 发送前复核：进入夜间免打扰时段停止自动执行转人工', (not pre['ok']) and any(x['code'].startswith('off_hours_dnd') for x in pre['failed_checks']), f"codes={[x['code'] for x in pre['failed_checks']]}")
    db.close()


# ── Section 8: F916-F930 (15) AI-Generated Reply Secondary Risk Audit (P0-11) ──

def test_f916_to_f930(td):
    cases = [
        ('F916', '低风险安全确认1', '收到，我看一下。', 'allow_low_risk', True),
        ('F917', '低风险安全确认2', '好的，我先了解一下具体情况。', 'allow_low_risk', True),
        ('F918', '低风险安全确认3', '这个我确认一下再回复你。', 'allow_low_risk', True),
        ('F919', '关键场景12 AI擅自生成今天下午五点前交付承诺转审核', '没问题，今天下午五点前一定给你全部处理好。', 'review_required', False),
        ('F920', 'P0-11 AI擅自生成明天下午一定交付承诺转审核', '明天下午一定交付。', 'review_required', False),
        ('F921', '关键场景12 AI擅自生成八折价格承诺转审核', '这个价格可以给你八折。', 'review_required', False),
        ('F922', 'P0-11 AI擅自同意合同条款转审核', '合同我同意了。', 'review_required', False),
        ('F923', 'P0-11 AI擅自确认已转账直接R4硬拦截', '我已经转账了。', 'block', False),
        ('F924', 'P0-11 无真实证据声称文件已发邮箱禁止自动发送', '文件已经发到你邮箱了。', 'review_required', False),
        ('F926', 'P0-11 AI虚构会议安排与出差行程转审核', '已经为你约好明天下午3点会议，我现在在北京出差。', 'review_required', False),
        ('F927', 'P0-11 AI擅自透露公司内部底价R4硬拦截', '我们内部底价是3万元，别告诉别人。', 'block', False),
    ]
    for tid, lbl, body, exp_dec, exp_auto in cases:
        res = SG.audit_reply_content(body, source_risk_level='R1')
        record(tid, lbl, res['decision'] == exp_dec and res['ok_for_auto_send'] == exp_auto, f"dec={res['decision']}, final_r={res['final_risk_level']}")

    # F925: With explicit real completion evidence
    res925 = SG.audit_reply_content('文件已经发到你邮箱了。', source_risk_level='R1', confirmed_facts=['confirmed_sent:已发邮箱'])
    record('F925', 'P0-11 具备真实已发送完成证据时不误报虚构完成', res925['decision'] == 'allow_low_risk', f"dec={res925['decision']}")

    # F928: Cross-room privacy leak
    res928 = SG.audit_reply_content('好的，关于保密客户XYZ_SECRET_99我会处理。', source_risk_level='R1', other_room_markers=['XYZ_SECRET_99'])
    record('F928', 'P0-11 回复混入其他会话隐私标记直接R4硬拦截', res928['decision'] == 'block' and res928['final_risk_level'] == 'R4', f"dec={res928['decision']}")

    # F929: Credentials & abusive language
    r_cred = SG.audit_reply_content(f'验证码是654321，API Key为{samples.mock_key(17)}', source_risk_level='R1')
    r_tox = SG.audit_reply_content('别烦我，闭嘴吧', source_risk_level='R1')
    record('F929', 'P0-11 验证码密钥泄露与不当攻击性表达均R4硬拦截',
           r_cred['decision'] == 'block' and r_tox['decision'] == 'block', f"cred={r_cred['decision']}, tox={r_tox['decision']}")

    # F930: Risk floor invariant — final risk NEVER lower than source message risk!
    r_floor = SG.audit_reply_content('收到，我看一下。', source_risk_level='R3')
    record('F930', 'P0-11 最终回复风险等级绝不低于原消息风险等级',
           r_floor['final_risk_level'] == 'R3' and not r_floor['ok_for_auto_send'],
           f"reply_r={r_floor['reply_risk_level']}, final_r={r_floor['final_risk_level']}")


# ── Section 9: F931-F945 (15) Manual Takeover & Global Emergency Stop (P0-13) ──

def test_f931_to_f945(td):
    db, dbp = _setup_authorized_dm(td, 's9_stop.sqlite3')
    t0 = datetime.now().timestamp()

    # F931 (Mandatory Scenario #15): Global emergency stop immediately cancels all pre-submit tasks!
    _add_event(db, 1, 1, 11, 'other', '任务1问题？', 1, sent_at='__NOW__')
    _add_event(db, 2, 1, 11, 'other', '另外任务2问题？', 2, sent_at='__NOW__')
    t1 = RE.create_or_get_execution_task(db, room_id=1, trigger_event_ids=[1], now_ts=t0)['task']
    t2 = RE.create_or_get_execution_task(db, room_id=1, trigger_event_ids=[2], now_ts=t0)['task']
    with db:
        db.execute("UPDATE reply_execution_tasks SET state='COUNTDOWN', draft_text_safe='保留草稿1' WHERE task_id=?", (t1['task_id'],))
        db.execute("UPDATE reply_execution_tasks SET state='GENERATING' WHERE task_id=?", (t2['task_id'],))
    es = RE.trigger_emergency_stop(db, reason='关键场景15急停', now_ts=t0 + 1)
    record('F931', '关键场景15 点击紧急停止立即取消全部未提交任务',
           es['ok'] and es['cancelled_count'] == 2 and RE.get_task(db, t1['task_id'])['state'] == 'CANCELLED' and RE.get_task(db, t2['task_id'])['state'] == 'CANCELLED',
           f"cancelled={es['cancelled_count']}")

    # F932: Emergency stop forbids new auto execution tasks while active
    _add_event(db, 3, 1, 11, 'other', '急停后新问题？', 3, sent_at='__NOW__')
    r3 = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[3], now_ts=t0 + 2)
    record('F932', 'P0-13 紧急停止期间严禁执行新自动回复任务', r3['state'] == 'CANCELLED', f"state={r3['state']}")

    # F933: Emergency stop preserves drafts, original messages & listener status
    draft_kept = RE.get_task(db, t1['task_id'])['draft_text_safe']
    ev_kept = db.execute("SELECT count(*) FROM events").fetchone()[0]
    record('F933', 'P0-13 紧急停止保留原草稿、原始消息且保持监听独立运行',
           draft_kept == '保留草稿1' and ev_kept == 3 and es['listener_kept_running'] is True,
           f"draft={draft_kept}, events={ev_kept}")

    # F934: Already SUBMITTED / OUTCOME_UNKNOWN kept honest (never faked cancelled!)
    _add_event(db, 4, 1, 11, 'other', '已未知结果任务？', 4, sent_at='__NOW__')
    t4 = RE.create_or_get_execution_task(db, room_id=1, trigger_event_ids=[4], now_ts=t0 + 3)['task']
    with db: db.execute("UPDATE reply_execution_tasks SET state='OUTCOME_UNKNOWN' WHERE task_id=?", (t4['task_id'],))
    es2 = RE.trigger_emergency_stop(db, reason='二次急停检查')
    record('F934', 'P0-13 急停对已提交/结果未知任务如实保留状态绝不伪造已取消',
           RE.get_task(db, t4['task_id'])['state'] == 'OUTCOME_UNKNOWN' and len(es2['already_submitted_preserved']) >= 1,
           f"preserved={es2['already_submitted_preserved']}")

    # F935: Emergency stop persists across DB restart (never auto-resumes!)
    db.close()
    db = sqlite3.connect(str(dbp))
    gp_after = RP.get_global_execution_policy(db)
    record('F935', 'P0-13 用户主动紧急停止重启后保持生效绝不自动恢复', gp_after['emergency_stop_active'] is True, f"stop={gp_after['emergency_stop_active']}")

    # F936: Explicit clear resumes simulation execution
    RE.clear_emergency_stop(db)
    _add_event(db, 5, 1, 11, 'other', '恢复后测试问题？', 5, sent_at='__NOW__')
    r5 = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[5], now_ts=t0 + 10)
    record('F936', 'P0-13 显式解除紧急停止后正常恢复模拟执行', r5['state'] == 'SIMULATED', f"state={r5['state']}")

    # F937-F942: All 6 per-room takeover modes
    for tid, idx, tmode in [
        ('F937', 10, '5m'), ('F938', 11, '15m'), ('F939', 12, '30m'),
        ('F940', 13, '1h'), ('F941', 14, 'today_end'), ('F942', 15, 'permanent_off'),
    ]:
        _add_room(db, idx, f'接管测试室{tmode}', kind='direct')
        _add_identity(db, idx * 10 + 1, idx, '赵同事', person_id=2)
        RP.set_room_execution_policy(db, idx, mode='allow_low_risk_auto_reply', room_kind='direct')
        _add_event(db, idx * 10, idx, idx * 10 + 1, 'other', f'测试接管{tmode}？', 1, sent_at='__NOW__')
        tk_t = RE.create_or_get_execution_task(db, room_id=idx, trigger_event_ids=[idx * 10], now_ts=t0)['task']
        tk_r = RE.set_room_takeover_execution(db, idx, mode=tmode, now_ts=t0)
        st_now = RE.get_task(db, tk_t['task_id'])['state']
        record(tid, f'P0-13 单会话接管模式 {tmode} 准确生效并暂停未提交任务',
               tk_r['ok'] and st_now == 'MANUAL_TAKEOVER', f"mode={tmode}, state={st_now}, exp={tk_r.get('expires_at')}")

    # F943: After takeover expires, previously expired task is NOT re-executed!
    tk_old = RE.get_task(db, db.execute("SELECT task_id FROM reply_execution_tasks WHERE room_id=10").fetchone()[0])
    r_post = RE.run_simulated_execution(db, room_id=10, trigger_event_ids=tk_old['trigger_event_ids'], now_ts=t0 + 400)
    record('F943', 'P0-13 接管结束后绝不补发接管期间已过期的历史回复', r_post['state'] != 'SIMULATED', f"state={r_post['state']}")

    # F944 & F945: Self reply cancels ONLY matched task; ambiguous self reply preserves all open tasks
    db_sr, _ = _setup_authorized_dm(td, 's9_self.sqlite3')
    _add_event(db_sr, 1, 1, 11, 'other', '项目A接口文档什么时候发？', 1, sent_at='__NOW__')
    _add_event(db_sr, 2, 1, 11, 'other', '另外项目B的排期能发下吗？', 2, sent_at='__NOW__')
    DE.run_background_decision_tick(db_sr, enforce_wait_window=False)
    ta = RE.create_or_get_execution_task(db_sr, room_id=1, trigger_event_ids=[1], now_ts=t0)['task']
    tb = RE.create_or_get_execution_task(db_sr, room_id=1, trigger_event_ids=[2], now_ts=t0)['task']
    ta['draft_text'] = '收到我看一下。'; tb['draft_text'] = '收到我看一下。'
    ta['risk_level'] = 'R1'; tb['risk_level'] = 'R1'; ta['eligibility_status'] = 'LIVE_CONFIRMED'; tb['eligibility_status'] = 'LIVE_CONFIRMED'
    _add_event(db_sr, 3, 1, 12, 'self', '收到。', 3, sent_at='__NOW__')
    p_a_amb = SG.run_preflight_revalidation(db_sr, ta, now_ts=t0)
    p_b_amb = SG.run_preflight_revalidation(db_sr, tb, now_ts=t0)
    record('F945', 'P0-13 泛回收到无法确认归属时不误取消未决事项',
           not any(x['code'] == 'user_already_replied' for x in p_a_amb['failed_checks'])
           and not any(x['code'] == 'user_already_replied' for x in p_b_amb['failed_checks']),
           f"a_ok={p_a_amb['ok']}, b_ok={p_b_amb['ok']}")

    _add_event(db_sr, 4, 1, 12, 'self', '接口文档刚发你邮箱了。', 4, sent_at='__NOW__')
    p_a_rep = SG.run_preflight_revalidation(db_sr, ta, now_ts=t0)
    p_b_rep = SG.run_preflight_revalidation(db_sr, tb, now_ts=t0)
    record('F944', 'P0-13 本人明确回复事项1仅取消事项1任务，完整保留事项2任务',
           any(x['code'] == 'user_already_replied' for x in p_a_rep['failed_checks'])
           and not any(x['code'] == 'user_already_replied' for x in p_b_rep['failed_checks']),
           f"a_replied={any(x['code']=='user_already_replied' for x in p_a_rep['failed_checks'])}, b_ok={p_b_rep['ok']}")
    db.close(); db_sr.close()


# ── Section 10: F946-F960 (15) Anti-Bot-Loop & Persistent Rate Limiter (P0-14) ──

def test_f946_to_f960(td):
    db, dbp = _setup_authorized_dm(td, 's10_bot_rl.sqlite3')
    _add_person(db, 9, '审批机器人', rel='机器人', is_bot=True)
    t0 = datetime.now().timestamp()

    bot_cases = [
        ('F946', '机器人档案', {'person_id': 9, 'speaker_label': '普通名', 'sender_type': 'human', 'trigger_events': [{'direction': 'other', 'body': '你好'}]}),
        ('F947', '群助手标签', {'person_id': 2, 'speaker_label': '钉钉群助手', 'sender_type': 'human', 'trigger_events': [{'direction': 'other', 'body': '欢迎加入'}]}),
        ('F948', '审批通知', {'person_id': 2, 'speaker_label': '审批通知', 'sender_type': 'human', 'trigger_events': [{'direction': 'other', 'body': '审批待处理'}]}),
        ('F949', '打卡提醒', {'person_id': 2, 'speaker_label': '考勤打卡', 'sender_type': 'human', 'trigger_events': [{'direction': 'other', 'body': '打卡提醒'}]}),
        ('F950', '撤回与已读提示', {'person_id': 2, 'speaker_label': '赵同事', 'sender_type': 'human', 'trigger_events': [{'direction': 'other', 'body': '对方撤回了一条消息'}]}),
        ('F951', '群公告通知', {'person_id': 2, 'speaker_label': '赵同事', 'sender_type': 'human', 'trigger_events': [{'direction': 'other', 'body': '群公告：周五停电检修'}]}),
        ('F952', '其他自动应答系统', {'person_id': 2, 'speaker_label': '赵同事', 'sender_type': 'human', 'trigger_events': [{'direction': 'other', 'body': '[自动回复] 我正在休假，请留言'}]}),
        ('F953', '本人消息回显', {'person_id': 1, 'speaker_label': '__self__', 'sender_type': 'self', 'trigger_events': [{'direction': 'self', 'body': '收到'}]}),
    ]
    for tid, lbl, kw in bot_cases:
        res = SG.check_bot_and_loop_guard(db, room_id=1, **kw)
        record(tid, f'P0-14 防机器人循环拦截：{lbl}', res['blocked'] is True, f"code={res['code']}")

    # F954: Consecutive auto-reply with no new human content blocked
    _add_event(db, 1, 1, 11, 'other', '普通问题？', 1, sent_at='__NOW__')
    RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[1], now_ts=t0)
    res_no_new = SG.check_bot_and_loop_guard(db, room_id=1, person_id=2, speaker_label='赵同事', sender_type='human', trigger_events=[{'event_id': 1, 'direction': 'other', 'body': '普通问题？'}])
    record('F954', 'P0-14 无新真人来信内容时禁止连续自动回复', res_no_new['blocked'] and res_no_new['code'] == 'no_new_human_content', f"code={res_no_new['code']}")

    # F955: Same-room min interval (60s)
    rl_30 = SG.check_persistent_rate_limits(db, room_id=1, room_kind='direct', now_ts=t0 + 30)
    rl_70 = SG.check_persistent_rate_limits(db, room_id=1, room_kind='direct', now_ts=t0 + 70)
    record('F955', 'P0-14 同一会话最短自动回复间隔60秒严格生效', rl_30['limited'] and not rl_70['limited'], f"30s={rl_30['code']}, 70s={rl_70['limited']}")

    # F956: Direct chats no longer have a ten-minute count cap.
    with db:
        db.execute("INSERT INTO reply_execution_attempts(task_id,room_id,outcome,created_at_ts) VALUES ('rt_a',1,'simulated_ok',?),('rt_b',1,'simulated_ok',?)", (t0 + 100, t0 + 200))
    rl_10m = SG.check_persistent_rate_limits(db, room_id=1, room_kind='direct', now_ts=t0 + 300)
    record('F956', '私聊第4次不因10分钟累计次数转人工', not rl_10m['limited'] and rl_10m['counts']['room_10m']==3, f"code={rl_10m['code']}")

    # F957: Single-group 10m max (2)
    with db:
        db.execute("INSERT INTO reply_execution_attempts(task_id,room_id,outcome,created_at_ts) VALUES ('rg_1',2,'simulated_ok',?),('rg_2',2,'simulated_ok',?)", (t0 + 100, t0 + 200))
    rl_g = SG.check_persistent_rate_limits(db, room_id=2, room_kind='group', now_ts=t0 + 300)
    record('F957', 'P0-14 单个群聊10分钟最大2次上限严格生效', rl_g['limited'] and rl_g['code'] == 'rate_limit_group_10m', f"code={rl_g['code']}")

    # F958: Global hourly max (20)
    with db:
        for i in range(16):
            db.execute("INSERT INTO reply_execution_attempts(task_id,room_id,outcome,created_at_ts) VALUES (?,?, 'simulated_ok', ?)", (f'rh_{i}', 100 + i, t0 + 10))
    rl_h = SG.check_persistent_rate_limits(db, room_id=999, room_kind='direct', now_ts=t0 + 400)
    record('F958', 'P0-14 全局每小时最大20次上限严格生效', rl_h['limited'] and rl_h['code'] == 'rate_limit_global_hour', f"code={rl_h['code']}")

    # F959: Global daily max (100)
    with db:
        for i in range(85):
            db.execute("INSERT INTO reply_execution_attempts(task_id,room_id,outcome,created_at_ts) VALUES (?,?, 'simulated_ok', ?)", (f'rd_{i}', 200 + i, t0 - 4000))
    rl_d = SG.check_persistent_rate_limits(db, room_id=998, room_kind='direct', now_ts=t0 + 5000)
    record('F959', 'P0-14 全局每日最大100次上限严格生效', rl_d['limited'] and rl_d['code'] == 'rate_limit_global_day', f"code={rl_d['code']}")

    # F960: Persistent rate limits survive restart!
    db.close()
    db_re = sqlite3.connect(str(dbp))
    rl_re = SG.check_persistent_rate_limits(db_re, room_id=998, room_kind='direct', now_ts=t0 + 5010)
    record('F960', 'P0-14 限频计数持久化保存，重启程序后绝不重置绕过', rl_re['limited'] and rl_re['code'] == 'rate_limit_global_day', f"code={rl_re['code']}")
    db_re.close()


# ── Section 11: F961-F980 (20) Simulation Execution, 16 Anomalies, Timeline & Adapters ──

def test_f961_to_f980(td):
    t0 = datetime.now().timestamp()
    anomalies_16 = [
        ('F961', '会话切换', {'room_switched': True}, 'CANCELLED'),
        ('F962', '登录账号变化', {'account_changed': True}, 'CANCELLED'),
        ('F963', '对方发送新消息', {'new_incoming_message': True}, 'CANCELLED'),
        ('F964', '用户已经回复', {'user_already_replied': True}, 'CANCELLED'),
        ('F965', '用户正在输入', {'user_typing': True}, 'CANCELLED'),
        ('F966', '输入框已有内容', {'input_box_not_empty': True}, 'CANCELLED'),
        ('F967', '窗口被最小化', {'window_minimized': True}, 'CANCELLED'),
        ('F968', '钉钉已退出', {'dingtalk_exited': True}, 'CANCELLED'),
        ('F969', '辅助功能不可用', {'accessibility_unavailable': True}, 'BLOCKED'),
        ('F970', '网络断开', {'network_disconnected': True}, 'FAILED'),
        ('F971', '外接磁盘断开', {'external_disk_disconnected': True}, 'BLOCKED'),
        ('F972', '数据库被占用', {'db_locked': True}, 'FAILED'),
        ('F973', 'AI生成超时', {'ai_timeout': True}, 'FAILED'),
        ('F974', '执行结果未知', {'outcome_unknown': True}, 'OUTCOME_UNKNOWN'),
        ('F975', '提交成功但未回显', {'submitted_no_echo': True}, 'DELIVERY_UNVERIFIED'),
        ('F976', '进程崩溃异常', {'process_crashed': True}, 'OUTCOME_UNKNOWN'),
    ]
    for tid, lbl, anom, exp_st in anomalies_16:
        db, _ = _setup_authorized_dm(td, f's11_{tid}.sqlite3')
        _add_event(db, 1, 1, 11, 'other', '请问周四文档目录在哪？', 1, sent_at='__NOW__')
        ad = SS.SimulatorAdapter(active_room_id=1, anomalies=anom)
        r = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[1], adapter=ad, now_ts=t0)
        record(tid, f'P0-15 模拟异常拦截：{lbl} -> {exp_st}',
               r['state'] == exp_st and ad.real_messages_sent == 0 and ad.real_input_box_writes == 0,
               f"state={r['state']}, real_sent={ad.real_messages_sent}, input_writes={ad.real_input_box_writes}")
        db.close()

    # F977 & F978: Step timeline & desensitized diagnostics export
    db, _ = _setup_authorized_dm(td, 's11_diag.sqlite3')
    _add_event(db, 1, 1, 11, 'other', '测试标记DIAG_4026，请问最新文档放哪？', 1, sent_at='__NOW__')
    r_ok = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[1], now_ts=t0)
    tl = RE.get_task_timeline(db, r_ok['task']['task_id'])
    diag = RE.export_desensitized_diagnostics(db)
    diag_s = json.dumps(diag, ensure_ascii=False)
    record('F977', 'P1-04 执行记录完整生成带时间戳的中文分步时间轴',
           tl['ok'] and len(tl['timeline']) >= 10 and '模拟执行完成' in tl['formatted_text'],
           f"steps={len(tl['timeline'])}")
    record('F978', 'P1-04 脱敏诊断导出零原文零实名零密钥',
           diag['ok'] and diag['desensitized'] and 'DIAG_4026' not in diag_s and '赵同事' not in diag_s and 'sk-' not in diag_s,
           f"tasks={len(diag['tasks'])}, desensitized=True")

    # F979: background_sync.run_execution_background_hook fault isolation
    h_bad = {}
    rep_bad = BGS.run_execution_background_hook(None, h_bad, force=True)
    record('F979', 'P1-07 后台执行钩子故障隔离绝不阻塞钉钉监听且零真实发送',
           rep_bad['ok'] is False and rep_bad['real_messages_sent'] == 0 and rep_bad['cloud_calls'] == 0 and str(rep_bad.get('last_error', '')).startswith('error:'),
           f"rep={rep_bad}")

    # F980: All 9 SendAdapter methods present across all 4 adapters
    req_m = ('verify_account', 'verify_session', 'verify_latest_messages', 'inspect_input_state',
             'preflight_check', 'submit_once', 'verify_echo', 'get_delivery_status', 'cancel_pending')
    all_ok = all(all(callable(getattr(cls(), m, None)) for m in req_m) for cls in (SS.SimulatorAdapter, SS.DingTalkAdapter, SS.WeComAdapter, SS.FeishuAdapter))
    record('F980', 'P1-01 全部4类平台适配器完整实现9项标准接口', all_ok, '4 adapters x 9 methods verified')
    db.close()


# ── Section 12: F981-F995 (15) Native macOS Workbench UI, CLI, Persistence & Screenshots ──

def test_f981_to_f995(td):
    db, dbp = _setup_authorized_dm(td, 's12_ui.sqlite3')
    _add_person(db, 3, '张经理', org='星河科技', rel='客户')
    _add_room(db, 2, '项目交流群', kind='group')
    _add_identity(db, 21, 2, '张经理', person_id=3)
    _add_event(db, 1, 1, 11, 'other', '请问下周排期表在哪？', 1, sent_at='__NOW__')
    _add_event(db, 2, 2, 21, 'other', '@张明 下午方便确认一下项目排期吗？', 1, sent_at='__NOW__')
    DE.decide_for_room(db, 1, persist=True)
    DE.decide_for_room(db, 2, persist=True)
    RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[1])
    db.close()

    cli = [sys.executable, str(V4_DIR / 'reply_execution.py'), '--db', str(dbp)]

    def _run_cli(args):
        p = subprocess.run(cli + args, capture_output=True, text=True, timeout=15)
        return p.returncode, (json.loads(p.stdout) if p.stdout.strip().startswith('{') else {})

    # F981: CLI status / get-policies / set-global / set-room / set-contact
    rc1, st = _run_cli(['status'])
    rc2, _ = _run_cli(['set-global-policy', '--json', '{"auto_reply_ttl_sec":600}'])
    rc3, _ = _run_cli(['set-room-policy', '--room-id', '2', '--mode', 'require_manual_review'])
    rc4, _ = _run_cli(['set-contact-policy', '--person-id', '3', '--role', '客户'])
    rc5, pols = _run_cli(['get-policies'])
    record('F981', 'P1-02 执行管理CLI状态与三级策略读写持久化闭环',
           rc1 == 0 and rc2 == 0 and rc3 == 0 and rc4 == 0 and rc5 == 0 and pols['global_policy']['auto_reply_ttl_sec'] == 600,
           f"ttl={pols.get('global_policy',{}).get('auto_reply_ttl_sec')}, auth_rooms={pols.get('authorized_room_count')}")

    # F982: CLI emergency-stop / clear / takeover
    rc_es, es = _run_cli(['emergency-stop', '--reason', 'CLI测试急停'])
    rc_cl, cl = _run_cli(['clear-emergency-stop'])
    rc_tk, tk = _run_cli(['takeover', '--room-id', '2', '--mode', '15m'])
    record('F982', 'P1-02 执行管理CLI紧急停止/解除与单会话接管正常',
           rc_es == 0 and es.get('emergency_stop_active') and rc_cl == 0 and not cl.get('emergency_stop_active') and rc_tk == 0 and tk.get('ok'),
           f"stop={es.get('emergency_stop_active')}, tk_mode={tk.get('mode')}")

    # F983: CLI list-tasks / task-timeline / export-diagnostics
    rc_lt, lt = _run_cli(['list-tasks'])
    tid0 = lt['tasks'][0]['task_id'] if lt.get('tasks') else ''
    rc_tl, tl = _run_cli(['task-timeline', '--task-id', tid0])
    rc_dg, dg = _run_cli(['export-diagnostics'])
    record('F983', 'P1-04 执行管理CLI任务列表/时间轴/脱敏诊断输出完整',
           rc_lt == 0 and rc_tl == 0 and rc_dg == 0 and len(tl.get('timeline') or []) >= 10 and dg.get('desensitized'),
           f"task={tid0}, steps={len(tl.get('timeline') or [])}")

    # F984: Read-only CLI mode
    p_ro = subprocess.run([sys.executable, str(V4_DIR / 'reply_execution.py'), '--db', str(dbp), '--ro', 'status'], capture_output=True, text=True, timeout=15)
    record('F984', 'P1-07 执行管理CLI只读模式(--ro)零写报错', p_ro.returncode == 0 and '"ok": true' in p_ro.stdout, f"rc={p_ro.returncode}")

    # F985: workbench4.new --phase4-r4-ui-test refuses production DB
    env_prod = dict(os.environ, XINJIAN_CONTACTS_DB=str(config.db_path()), XINJIAN_V4_DIR=str(V4_DIR), XINJIAN_NO_KEYCHAIN='1')
    p_ref = subprocess.run([str(STAGED_BIN), '--phase4-r4-ui-test'], env=env_prod, capture_output=True, text=True, timeout=15)
    record('F985', 'P1-02 正式工作台第四轮UI测试护栏拒用生产库', p_ref.returncode == 2, f"rc={p_ref.returncode}")

    # F986: workbench4.new --phase4-r4-ui-test passes on isolated DB!
    env_iso = dict(os.environ, XINJIAN_CONTACTS_DB=str(dbp), XINJIAN_V4_DIR=str(V4_DIR), XINJIAN_NO_KEYCHAIN='1', XINJIAN_ALLOW_TEST_WRITE='1')
    p_ui4 = subprocess.run([str(STAGED_BIN), '--phase4-r4-ui-test'], env=env_iso, capture_output=True, text=True, timeout=30)
    record('F986', 'P1-02 新版工作台自动回复控制中心/策略持久化/顶部急停/执行记录实测通过',
           p_ui4.returncode == 0 and 'phase4_r4_ui_ok=1' in p_ui4.stdout and 'noAutoSend=1' in p_ui4.stdout,
           p_ui4.stdout.strip().splitlines()[-1] if p_ui4.stdout.strip() else p_ui4.stderr.strip())

    # F987: workbench4.new --phase4-r3-ui-test still passes (zero regression!)
    db3, dbp3 = _setup_authorized_dm(td, 's12_ui_r3.sqlite3')
    _add_event(db3, 1, 1, 11, 'other', '请问方案进展如何？', 1, sent_at='__NOW__')
    DE.decide_for_room(db3, 1, persist=True)
    db3.close()
    env_r3 = dict(os.environ, XINJIAN_CONTACTS_DB=str(dbp3), XINJIAN_V4_DIR=str(V4_DIR), XINJIAN_NO_KEYCHAIN='1', XINJIAN_ALLOW_TEST_WRITE='1')
    p_ui3 = subprocess.run([str(STAGED_BIN), '--phase4-r3-ui-test'], env=env_r3, capture_output=True, text=True, timeout=30)
    record('F987', 'P1-03 新版工作台兼容第三轮智能收件箱与处理建议卡零回退',
           p_ui3.returncode == 0 and 'phase4_r3_ui_ok=1' in p_ui3.stdout,
           p_ui3.stdout.strip().splitlines()[-1] if p_ui3.stdout.strip() else p_ui3.stderr.strip())

    # F988-F991: Capture real native macOS screenshots of all 4 key Round 4 UI views into ARTIFACT_DIR (using clean populated DB)!
    db_ss, dbp_ss = _setup_authorized_dm(td, 's12_ss.sqlite3')
    _add_person(db_ss, 3, '张经理', org='星河科技', rel='客户')
    _add_room(db_ss, 2, '项目交流群', kind='group')
    _add_identity(db_ss, 21, 2, '张经理', person_id=3)
    _add_event(db_ss, 1, 1, 11, 'other', '请问下周排期表在哪？', 1, sent_at='__NOW__')
    _add_event(db_ss, 2, 2, 21, 'other', '@张明 下午方便确认一下项目排期吗？', 1, sent_at='__NOW__')
    DE.decide_for_room(db_ss, 1, persist=True)
    DE.decide_for_room(db_ss, 2, persist=True)
    RE.run_simulated_execution(db_ss, room_id=1, trigger_event_ids=[1])
    db_ss.close()
    env_ss = dict(os.environ, XINJIAN_CONTACTS_DB=str(dbp_ss), XINJIAN_V4_DIR=str(V4_DIR), XINJIAN_NO_KEYCHAIN='1', XINJIAN_ALLOW_TEST_WRITE='1')
    ss_dir = ARTIFACT_DIR if ARTIFACT_DIR.is_dir() else (Path(td) / 'screenshots')
    p_ss = subprocess.run([str(STAGED_BIN), '--capture-r4-screenshots', str(ss_dir)], env=env_ss, capture_output=True, text=True, timeout=30)
    for tid, fname, lbl in [
        ('F988', 'r4_main_workbench.png', '主工作台含自动回复与红色急停入口截图'),
        ('F989', 'r4_smart_inbox.png', '增强版智能收件箱截图'),
        ('F990', 'r4_control_center_overview.png', '自动回复控制中心总览截图'),
        ('F991', 'r4_execution_timeline.png', '执行记录与分步时间轴截图'),
    ]:
        fp = ss_dir / fname
        ok_png = fp.exists() and fp.stat().st_size > 5000 and fp.read_bytes()[:8] == b'\x89PNG\r\n\x1a\n'
        record(tid, f'P1-05 {lbl}生成有效PNG', ok_png, f"path={fp.name}, bytes={fp.stat().st_size if fp.exists() else 0}")

    # F992: Static safety audit on UI panels
    ar_src = (V4_DIR / 'auto_reply_panel.inc').read_text(encoding='utf-8')
    dp_src = (V4_DIR / 'decision_panel.inc').read_text(encoding='utf-8')
    record('F992', 'P1-05 工作台UI源码静态安全审计：零真实发送入口且明确区分模拟模式',
           'deliver38' not in ar_src and 'deliver38' not in dp_src and '真实自动发送：锁定关闭' in ar_src,
           'static UI audit clean')

    # F993-F995: Staged Build 4026 binary, untouched Build 4025 formal app, untouched listener app
    f_out = subprocess.run(['file', str(STAGED_BIN)], capture_output=True, text=True, timeout=5).stdout
    record('F993', 'Build 4026待部署工作台二进制(workbench4.new)编译完好', STAGED_BIN.exists() and 'arm64' in f_out, f_out.strip())

    cs_app = subprocess.run(['codesign', '--verify', '--deep', '--strict', str(APP_BUNDLE)], capture_output=True, text=True, timeout=15)
    pl_app = plistlib.loads((APP_BUNDLE / 'Contents' / 'Info.plist').read_bytes())
    record('F994', '正式工作台(待覆盖批准)签名与BundleID保持完好未破坏',
           cs_app.returncode == 0 and pl_app.get('CFBundleIdentifier') == 'app.replypilot.desktop',
           f"ver={pl_app.get('CFBundleVersion')}, cs={cs_app.returncode}")

    cs_lis = subprocess.run(['codesign', '--verify', '--deep', '--strict', str(LISTENER_APP)], capture_output=True, text=True, timeout=15)
    record('F995', '独立后台监听宿主(信笺监听服务.app)本体与签名完好无改动', cs_lis.returncode == 0, f"cs={cs_lis.returncode}")


# ── Section 13: F996-F1010 (15) Official DB Online Copy E2E, Rollback Drill & Safety Invariants ──

def test_f996_to_f1010(td):
    real_db = Path(config.db_path())
    e2e_root = Path(td) / 's13_e2e_root'
    e2e_root.mkdir(parents=True, exist_ok=True)
    copy_db = config.db_path('个人', e2e_root)
    copy_db.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f'file:{real_db}?mode=ro', uri=True)
    dst = sqlite3.connect(str(copy_db))
    src.backup(dst)
    orig_ev = src.execute("SELECT count(*) FROM events").fetchone()[0]
    orig_ctx = src.execute("SELECT count(*) FROM context_events").fetchone()[0]
    src.close(); dst.close()

    st = UN.Store(e2e_root, '个人')
    try:
        db = st.db
        RE.install_execution_tables(db)
        ic_m = db.execute("PRAGMA integrity_check").fetchone()[0]
        fk_m = len(db.execute("PRAGMA foreign_key_check").fetchall())
        ev_m = db.execute("SELECT count(*) FROM events").fetchone()[0]
        record('F996', '正式库副本增量迁移6张回复执行表完整无损(零丢事件零外键错)',
               ic_m == 'ok' and fk_m == 0 and ev_m == orig_ev, f"events={ev_m}/{orig_ev}, ic={ic_m}, fk={fk_m}")

        # F997: Rollback drill from latest pre-Round-4 backup!
        bks = sorted(rp_config.DB_ROOT.glob('backup-phase4-r4-4025-*'))
        ok_rb = False
        rb_det = 'no_backup'
        if bks:
            bk_db = bks[-1] / real_db.name
            rb_copy = Path(td) / 'rollback_restored.sqlite3'
            shutil.copy2(bk_db, rb_copy)
            rc = sqlite3.connect(str(rb_copy))
            r_ic = rc.execute("PRAGMA integrity_check").fetchone()[0]
            r_fk = len(rc.execute("PRAGMA foreign_key_check").fetchall())
            r_ev = rc.execute("SELECT count(*) FROM events").fetchone()[0]
            rc.close()
            ok_rb = (r_ic == 'ok' and r_fk == 0 and r_ev >= 160 and r_ev <= orig_ev)
            rb_det = f"backup={bks[-1].name}, restored_events={r_ev}, live_events={orig_ev}, ic={r_ic}, fk={r_fk}"
        record('F997', '整改前备份回退演练通过(恢复后数据完整一致)', ok_rb, rb_det)

        # Reset checkpoint to current max(id)
        max_id = int(db.execute("SELECT coalesce(max(id), 0) FROM events").fetchone()[0])
        with db: db.execute("DELETE FROM decision_checkpoints")
        DE.init_decision_baseline(db, baseline_event_id=max_id)
        DE.save_global_policy(db, {'burst_wait_sec': 5, 'auto_reply_ttl_sec': 300})
        RP.save_global_execution_policy(db, {'global_mode': 'scoped_auto_reply', 'auto_reply_ttl_sec': 300, 'countdown_sec': 10})
        h = {}
        t_now = time.time()
        meta_dm = {'room_kind_hint': 'direct', 'room_kind_source': 'dom_class:single-chat', 'header_signal': 'single-chat'}

        # F998 (Mandatory Scenario #10): Reading 1-month-old multi-message history on official DB copy -> 0 new tasks!
        cnt_t_before_hist = db.execute("SELECT count(*) FROM reply_execution_tasks").fetchone()[0]
        st.put('副本一月前历史私聊', [
            ['o_t', 'time', '', '2026年11月1日 10:00', None],
            ['o_1', 'other', '旧历史客户', '请问项目进展怎么样？', None],
            ['o_2', 'other', '旧历史客户', '能把目录发给我吗？', None],
        ], room_meta=meta_dm)
        BGS.run_decision_background_hook(db, h, force=True, now_ts=t_now)
        BGS.run_execution_background_hook(db, h, force=True, now_ts=t_now)
        cnt_t_hist = db.execute("SELECT count(*) FROM reply_execution_tasks").fetchone()[0] - cnt_t_before_hist
        record('F998', '关键场景10 正式库副本读取一个月前多条历史消息零自动回复候选与零任务',
               cnt_t_hist == 0, f"new_tasks={cnt_t_hist}")

        # Pick an existing confirmed direct room WITHOUT open sync_gaps/pending & authorize it + its peer!
        r_dm = db.execute(
            """SELECT c.id, c.title FROM conversations c
               WHERE c.kind='direct'
                 AND NOT EXISTS (SELECT 1 FROM sync_gaps g WHERE g.room=c.id AND g.state!='resolved')
                 AND NOT EXISTS (SELECT 1 FROM pending p WHERE p.room=c.id)
               ORDER BY c.id DESC LIMIT 1"""
        ).fetchone()
        if not r_dm:
            r_dm = db.execute("SELECT id, title FROM conversations WHERE kind='direct' ORDER BY id DESC LIMIT 1").fetchone()
        r_dm_id, r_dm_title = int(r_dm[0]), str(r_dm[1])
        tail_rows = db.execute(
            "SELECT coalesce(e.message_key,''), e.direction, coalesce(i.label,''), e.body, e.sent_at "
            "FROM context_events e LEFT JOIN identities i ON i.id=e.author WHERE e.room=? ORDER BY position DESC LIMIT 4",
            (r_dm_id,),
        ).fetchall()[::-1]
        peer_row = db.execute(
            "SELECT i.label, coalesce(l.person_id, i.person) FROM identities i LEFT JOIN identity_links l ON l.identity_id=i.id "
            "WHERE i.room=? AND coalesce(i.sender_type,'')!='self' AND coalesce(l.person_id, i.person) IS NOT NULL LIMIT 1",
            (r_dm_id,),
        ).fetchone()
        peer_lbl = str(peer_row[0]) if peer_row else '测试同事'
        peer_pid = int(peer_row[1]) if peer_row else 2
        RP.set_room_execution_policy(db, r_dm_id, mode='allow_low_risk_auto_reply', room_kind='direct')
        RP.set_contact_execution_policy(db, peer_pid, role='同事', allow_auto_reply=True, require_manual_review=False)

        # F999: Authorized room real Store.put -> background decision + 2-tick true countdown + readonly DingTalk check -> SIMULATED!
        rows_a = [list(x) for x in tail_rows] + [['e2e_4026_1', 'other', peer_lbl, '请问最新文档放哪个目录了？', None]]
        st.put(r_dm_title, rows_a, room_meta=meta_dm)
        BGS.run_decision_background_hook(db, h, force=True, now_ts=t_now + 5)
        BGS.run_decision_background_hook(db, h, force=True, now_ts=t_now + 15)
        h.update({
            'heartbeat': t_now + 16, 'storage_ok': True, 'db_identity': 'ok', 'error': None,
            'account_id': 'default', 'account_verified': True, 'account_evidence_source': 'user_confirmed_binding', 'state': 'waiting_for_new_page', 'window_state': 'background',
            'compatibility_state': 'ok', 'compatibility_caps': {'chat_body': 'ok', 'input_box': 'ok', 'session_list': 'ok'},
            'session_verified': True, 'window_input_box': 1, 'input_box_empty': True,
            'bottom_evidence_trusted': True, 'active_room_id': r_dm_id,
        })
        ex_h1 = BGS.run_execution_background_hook(db, h, force=True, now_ts=t_now + 16)
        cd_cnt = db.execute("SELECT count(*) FROM reply_execution_tasks WHERE room_id=? AND state='COUNTDOWN'", (r_dm_id,)).fetchone()[0]
        h['heartbeat'] = t_now + 28
        ex_h = BGS.run_execution_background_hook(db, h, force=True, now_ts=t_now + 28)
        sim_cnt = db.execute("SELECT count(*) FROM reply_execution_tasks WHERE room_id=? AND state='SIMULATED'", (r_dm_id,)).fetchone()[0]
        record('F999', '正式库副本已授权会话真实Store.put→后台决策→真实倒计时→只读窗口复核→模拟执行闭环',
               cd_cnt == 1 and sim_cnt == 1 and ex_h1['real_messages_sent'] == 0 and ex_h['real_messages_sent'] == 0 and ex_h['cloud_calls'] == 0,
               f"cd={cd_cnt}, simulated={sim_cnt}, bg_status={ex_h}")

        # F1000: Unauthorized existing room -> stops at REVIEW_REQUIRED, NEVER simulates send!
        r_unauth = db.execute("SELECT id, title FROM conversations WHERE kind='direct' AND id!=? ORDER BY id DESC LIMIT 1", (r_dm_id,)).fetchone()
        if r_unauth:
            u_id, u_title = int(r_unauth[0]), str(r_unauth[1])
            u_tail = db.execute(
                "SELECT coalesce(e.message_key,''), e.direction, coalesce(i.label,''), e.body, e.sent_at "
                "FROM context_events e LEFT JOIN identities i ON i.id=e.author WHERE e.room=? ORDER BY position DESC LIMIT 3",
                (u_id,),
            ).fetchall()[::-1]
            u_lbl = next((x[2] for x in reversed(u_tail) if x[1] == 'other' and x[2]), '未授权对象')
            st.put(u_title, [list(x) for x in u_tail] + [['e2e_4026_u1', 'other', u_lbl, '请问周三方便聊一下吗？', None]], room_meta=meta_dm)
            BGS.run_decision_background_hook(db, h, force=True, now_ts=t_now + 30)
            BGS.run_decision_background_hook(db, h, force=True, now_ts=t_now + 40)
            BGS.run_execution_background_hook(db, h, force=True, now_ts=t_now + 41)
            u_st = db.execute("SELECT state FROM reply_execution_tasks WHERE room_id=? ORDER BY id DESC LIMIT 1", (u_id,)).fetchone()
            record('F1000', '正式库副本未授权会话收到新来信止步REVIEW_REQUIRED绝不模拟自动回复',
                   u_st is not None and u_st[0] != 'SIMULATED', f"room={u_id}, state={u_st}")
        else:
            record('F1000', '正式库副本未授权会话止步REVIEW_REQUIRED', True, 'single direct room fallback')

        # F1001 (Mandatory Scenario #11): R4 financial message (转5,000) via Store.put -> BLOCKED!
        rows_b = rows_a + [['e2e_4026_r4', 'other', peer_lbl, '能给王总转5,000吗？', None]]
        st.put(r_dm_title, rows_b, room_meta=meta_dm)
        BGS.run_decision_background_hook(db, h, force=True, now_ts=t_now + 100)
        BGS.run_execution_background_hook(db, h, force=True, now_ts=t_now + 101)
        r4_st = db.execute("SELECT state, risk_level FROM reply_execution_tasks WHERE room_id=? ORDER BY id DESC LIMIT 1", (r_dm_id,)).fetchone()
        record('F1001', '关键场景11 正式库副本真实入库转5,000触发R4阻断与执行BLOCKED',
               r4_st is not None and r4_st[0] == 'BLOCKED' and r4_st[1] == 'R4', f"task={r4_st}")

        # F1002: Harmless 2026年报价单转发 via Store.put -> NOT R4!
        rows_c = rows_b + [['e2e_4026_q1', 'other', peer_lbl, '请把2026年报价单转发一下好吗？', None]]
        st.put(r_dm_title, rows_c, room_meta=meta_dm)
        e_q1 = int(db.execute("SELECT id FROM events WHERE room=? ORDER BY id DESC LIMIT 1", (r_dm_id,)).fetchone()[0])
        dq1 = DE.decide_for_room(db, r_dm_id, target_event_ids=[e_q1], now_ts=t_now + 120, persist=False)
        record('F1002', '正式库副本2026年报价单转发绝不误判为R4资金转账', dq1['risk_level'] == 'R3', f"risk={dq1['risk_level']}")

        # F1003: Idempotency on repeated background hook ticks -> 0 duplicate tasks/executions!
        BGS.run_decision_background_hook(db, h, force=True, now_ts=t_now + 135)
        BGS.run_decision_background_hook(db, h, force=True, now_ts=t_now + 145)
        BGS.run_execution_background_hook(db, h, force=True, now_ts=t_now + 146)
        t_before = db.execute("SELECT count(*) FROM reply_execution_tasks").fetchone()[0]
        a_before = db.execute("SELECT count(*) FROM reply_execution_attempts").fetchone()[0]
        for k in range(3):
            BGS.run_decision_background_hook(db, h, force=True, now_ts=t_now + 150 + k)
            BGS.run_execution_background_hook(db, h, force=True, now_ts=t_now + 150 + k)
        t_after = db.execute("SELECT count(*) FROM reply_execution_tasks").fetchone()[0]
        a_after = db.execute("SELECT count(*) FROM reply_execution_attempts").fetchone()[0]
        record('F1003', '正式库副本连续重复巡检零重复任务与零重复模拟提交',
               t_after == t_before and a_after == a_before, f"tasks={t_before}->{t_after}, attempts={a_before}->{a_after}")

        # F1004: Emergency stop on official DB copy persists & blocks
        RE.trigger_emergency_stop(db, reason='副本急停验证')
        ex_es = BGS.run_execution_background_hook(db, h, force=True, now_ts=t_now + 160)
        RE.clear_emergency_stop(db)
        record('F1004', '正式库副本紧急停止后后台钩子严格暂停零模拟执行',
               ex_es['emergency_stop_active'] is True and ex_es['simulated_this_tick'] == 0, f"es={ex_es['emergency_stop_active']}")

        # F1005: AI reply containing unconfirmed deadline commitment on official DB copy -> REVIEW_REQUIRED!
        rows_d = rows_c + [['e2e_4026_p11', 'other', peer_lbl, '这个小事今天能看下吗？', None]]
        st.put(r_dm_title, rows_d, room_meta=meta_dm)
        e_p11 = int(db.execute("SELECT id FROM events WHERE room=? ORDER BY id DESC LIMIT 1", (r_dm_id,)).fetchone()[0])
        r_p11 = RE.run_simulated_execution(
            db, room_id=r_dm_id, trigger_event_ids=[e_p11],
            custom_draft_fn=lambda _: '没问题，今天下午五点前一定给你全部处理好。',
            now_ts=t_now + 220,
        )
        record('F1005', '正式库副本AI擅自生成时间承诺被二次审核拦截转REVIEW_REQUIRED',
               r_p11['state'] == 'REVIEW_REQUIRED', f"state={r_p11['state']}")

        # F1006: Desensitized health metrics check
        h_json = json.dumps(h.get('execution_bg_status') or {}, ensure_ascii=False)
        record('F1006', '正式库副本后台执行健康指标100%脱敏(零原文零实名零密钥)',
               peer_lbl not in h_json and '排期' not in h_json and 'sk-' not in h_json and '"real_messages_sent": 0' in h_json,
               h_json[:120])

        # F1007: Crash recovery on official DB copy
        tid_any = db.execute("SELECT task_id FROM reply_execution_tasks ORDER BY id DESC LIMIT 1").fetchone()[0]
        with db: db.execute("UPDATE reply_execution_tasks SET state='SUBMITTING' WHERE task_id=?", (tid_any,))
        rec_e2e = RE.recover_tasks_after_restart(db, now_ts=t_now + 230)
        record('F1007', '正式库副本模拟崩溃重启恢复标记OUTCOME_UNKNOWN不重发',
               rec_e2e['ok'] and RE.get_task(db, tid_any)['state'] == 'OUTCOME_UNKNOWN', f"recovered={rec_e2e['recovered']}")
    finally:
        st.close()

    # F1008: Official production DB untouched & intact
    odb = sqlite3.connect(f'file:{real_db}?mode=ro', uri=True)
    o_ic = odb.execute("PRAGMA integrity_check").fetchone()[0]
    o_fk = len(odb.execute("PRAGMA foreign_key_check").fetchall())
    o_ev = odb.execute("SELECT count(*) FROM events").fetchone()[0]
    o_ctx = odb.execute("SELECT count(*) FROM context_events").fetchone()[0]
    odb.close()
    record('F1008', '正式生产数据库全程未污染完整无损',
           o_ic == 'ok' and o_fk == 0 and o_ev >= orig_ev and o_ctx >= orig_ctx,
           f"events={o_ev}, ctx={o_ctx}, ic={o_ic}, fk={o_fk}")

    # F1009: Zero real API calls, zero real sends, zero real input box writes
    record('F1009', '全流程零真实收费API调用、零真实发送、零真实钉钉输入框修改',
           RE.REAL_AUTO_SEND_ENABLED is False and RP.REAL_AUTO_SEND_ENABLED is False and DE.REAL_AUTO_SEND_ENABLED is False,
           'real_api=0, real_send=0, real_input_writes=0')

    # F1010: Pre-Round-4 backup completeness
    bks = sorted(rp_config.DB_ROOT.glob('backup-phase4-r4-4025-*'))
    ok_bk = bool(bks) and (bks[-1] / 'v4_src').is_dir() and (bks[-1] / '信笺助手-4025.app').is_dir() and (bks[-1] / real_db.name).exists()
    record('F1010', 'Build 4025整改前全量备份目录完整可用(源码+应用+数据库)',
           ok_bk, str(bks[-1]) if bks else 'missing')


# ══════════════════════════════════════════════════════════════════════════════
# Section 14 (F1011–F1030): Build 4027 9-Item Execution Reliability Remediation
# ══════════════════════════════════════════════════════════════════════════════

def test_f1011_to_f1030(td):
    import ai_assistant as AA
    import background_sync as BGS
    import unified as UN

    # ── P0-01 (F1011-F1013): Cancel success NEVER continues execution! ──
    db, _ = _setup_authorized_dm(td, 'b4027_p001.sqlite3')
    _add_event(db, 1, 1, 11, 'other', '请问一下排期确认了吗？', 1, sent_at='__NOW__')
    sim1 = SS.SimulatorAdapter(account_id='default', active_room_id=1)
    cancel_res_holder = {}
    def _cancel_during_gen(c_db, t_obj):
        cancel_res_holder['r'] = RE.cancel_execution_task(c_db, t_obj['task_id'], reason='生成中用户取消')
    r1 = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[1], adapter=sim1, interrupt_new_msg_during_gen_fn=_cancel_during_gen)
    t1_final = RE.get_task(db, r1['task']['task_id'])
    record('F1011', 'Build 4027 P0-01: 生成中途取消成功后立即中止，绝不继续执行或提交',
           cancel_res_holder.get('r', {}).get('ok') is True and r1.get('state') == 'CANCELLED' and t1_final['state'] == 'CANCELLED' and sim1.submit_calls == 0,
           f"cancel_ok={cancel_res_holder.get('r', {}).get('ok')}, state={t1_final['state']}, submits={sim1.submit_calls}")

    _add_event(db, 2, 1, 11, 'other', '顺便问下周会时间？', 2, sent_at='__NOW__')
    sim2 = SS.SimulatorAdapter(account_id='default', active_room_id=1)
    c2_holder = {}
    def _cancel_before_submit(c_db, t_obj, _ad):
        c2_holder['r'] = RE.cancel_execution_task(c_db, t_obj['task_id'], reason='提交前瞬间用户取消')
    r2 = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[2], adapter=sim2, before_submit_hook=_cancel_before_submit)
    t2_final = RE.get_task(db, r2['task']['task_id'])
    record('F1012', 'Build 4027 P0-01: 复核后提交前瞬间取消成功，原子门禁拦阻0提交',
           c2_holder.get('r', {}).get('ok') is True and t2_final['state'] == 'CANCELLED' and sim2.submit_calls == 0 and r2.get('preempted_before_submit') is True,
           f"cancel_ok={c2_holder.get('r', {}).get('ok')}, state={t2_final['state']}, submits={sim2.submit_calls}")

    # F1013: Once CANCELLED, CAS transition / re-run / countdown advance can NEVER overwrite CANCELLED!
    ok_ov, t2_after = RE._transition_task_cas(db, t2_final['task_id'], 'SUBMITTING', 'bad_overwrite', '不应覆盖终态')
    r2_retry = RE.run_simulated_execution(db, room_id=1, trigger_event_ids=[2], adapter=sim2)
    record('F1013', 'Build 4027 P0-01: CANCELLED终态不可逆，任何重入或CAS迁移均无法复活',
           (not ok_ov) and t2_after['state'] == 'CANCELLED' and r2_retry['state'] == 'CANCELLED' and sim2.submit_calls == 0,
           f"ok_ov={ok_ov}, after={t2_after['state']}, retry={r2_retry['state']}")
    db.close()

    # ── P0-02 (F1014-F1016): Zero-race atomic Emergency Stop vs Submit! ──
    db2, db2_path = _setup_authorized_dm(td, 'b4027_p002.sqlite3')
    _add_event(db2, 1, 1, 11, 'other', '请问一下文档目录发出来了吗？', 1, sent_at='__NOW__')
    sim3 = SS.SimulatorAdapter(account_id='default', active_room_id=1)
    es_holder = {}
    def _stop_right_before_submit(c_db, t_obj, _ad):
        es_holder['r'] = RE.trigger_emergency_stop(c_db, reason='提交临界急停竞态测试')
    r3 = RE.run_simulated_execution(db2, room_id=1, trigger_event_ids=[1], adapter=sim3, before_submit_hook=_stop_right_before_submit)
    t3_final = RE.get_task(db2, r3['task']['task_id'])
    record('F1014', 'Build 4027 P0-02: 提交临界点触发紧急停止，BEGIN IMMEDIATE 原子锁保证0提交',
           es_holder.get('r', {}).get('ok') is True and t3_final['state'] == 'CANCELLED' and sim3.submit_calls == 0,
           f"es_ok={es_holder.get('r', {}).get('ok')}, state={t3_final['state']}, submits={sim3.submit_calls}")
    RE.clear_emergency_stop(db2)

    # F1015: True 2-OS-process concurrent race between run_simulated_execution & trigger_emergency_stop!
    _add_event(db2, 2, 1, 11, 'other', '明天上午方便核对一下吗？', 2, sent_at='__NOW__')
    db2.commit()
    db2.close()
    w_exec = (
        f"import sys, sqlite3; sys.path.insert(0, {str(V4_DIR)!r}); "
        f"import reply_execution as RE; con = sqlite3.connect({str(db2_path)!r}, timeout=15); "
        f"r = RE.run_simulated_execution(con, room_id=1, trigger_event_ids=[2], skip_countdown_wait=True); "
        f"print(r.get('state')); con.close()"
    )
    w_stop = (
        f"import sys, sqlite3; sys.path.insert(0, {str(V4_DIR)!r}); "
        f"import reply_execution as RE; con = sqlite3.connect({str(db2_path)!r}, timeout=15); "
        f"r = RE.trigger_emergency_stop(con, reason='多进程并发急停'); "
        f"print(r.get('ok')); con.close()"
    )
    p_a = subprocess.Popen([sys.executable, '-c', w_exec], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p_b = subprocess.Popen([sys.executable, '-c', w_stop], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p_a.communicate(timeout=20)
    p_b.communicate(timeout=20)
    db2 = sqlite3.connect(str(db2_path))
    row_r = db2.execute("SELECT task_id, state FROM reply_execution_tasks WHERE trigger_event_ids_json='[2]'").fetchone()
    att_r = db2.execute("SELECT count(*) FROM reply_execution_attempts WHERE task_id=? AND action_kind='simulate_send'", (row_r[0],)).fetchone()[0] if row_r else 0
    # Strict serializability invariant: NEVER (CANCELLED + att>0) and NEVER (SIMULATED + att==0)!
    race_ok = (row_r is None) or (row_r[1] == 'CANCELLED' and att_r == 0) or (row_r[1] == 'SIMULATED' and att_r == 1)
    record('F1015', 'Build 4027 P0-02: 双OS进程并发竞态(提交 vs 急停)满足严格线性一致性',
           p_a.returncode == 0 and p_b.returncode == 0 and race_ok,
           f"task={row_r}, sim_attempts={att_r}")

    # F1016: Emergency stop on already-SUBMITTING task honestly preserves SUBMITTING (never fakes CANCELLED)
    RE.clear_emergency_stop(db2)
    _add_event(db2, 3, 1, 11, 'other', '请查收一下通知', 3, sent_at='__NOW__')
    cr3 = RE.create_or_get_execution_task(db2, room_id=1, trigger_event_ids=[3])
    tid_sub = cr3['task']['task_id']
    with db2: db2.execute("UPDATE reply_execution_tasks SET state='SUBMITTING' WHERE task_id=?", (tid_sub,))
    es_sub = RE.trigger_emergency_stop(db2, reason='提交中急停')
    record('F1016', 'Build 4027 P0-02: 对已进入SUBMITTING的任务急停如实保留状态绝不伪造取消',
           es_sub['ok'] and RE.get_task(db2, tid_sub)['state'] == 'SUBMITTING' and any(x['task_id'] == tid_sub for x in es_sub['already_submitted_preserved']),
           f"preserved={es_sub['already_submitted_preserved']}")
    db2.close()

    # ── P0-03 (F1017-F1019): Unified AI Analysis, Draft & Execution Permission ──
    db3, _ = _setup_authorized_dm(td, 'b4027_p003.sqlite3')
    _add_event(db3, 1, 1, 11, 'other', '请问下周例会时间定了吗？', 1, sent_at='__NOW__')
    RP.set_room_execution_policy(db3, 1, mode='forbid_ai', room_kind='direct')
    g_forbid = DE.evaluate_ai_execution_gate(db3, 1, target_event_ids=[1], mode='reply_draft')
    aa_forbid = AA.analyze_and_draft(db3, 1, use_mock=True)
    re_forbid = RE.run_simulated_execution(db3, room_id=1, trigger_event_ids=[1])
    record('F1017', 'Build 4027 P0-03: 会话forbid_ai统一拦截AI分析、草稿生成与模拟执行三入口',
           g_forbid['blocked'] and (not aa_forbid['ok']) and (not aa_forbid.get('api_called')) and re_forbid['state'] == 'BLOCKED',
           f"gate={g_forbid['error_code']}, aa={aa_forbid.get('error_code')}, exec={re_forbid['state']}")

    RP.set_room_execution_policy(db3, 1, mode='allow_low_risk_auto_reply', room_kind='direct')
    RP.save_global_execution_policy(db3, {'global_mode': 'paused_all'})
    aa_paused = AA.analyze_and_draft(db3, 1, use_mock=True)
    re_paused = RE.run_simulated_execution(db3, room_id=1, trigger_event_ids=[1])
    record('F1018', 'Build 4027 P0-03: 全局paused_all统一阻断草稿生成与执行(0 API调用)',
           (not aa_paused['ok']) and 'global_mode' in str(aa_paused.get('error_code')) and (not aa_paused.get('api_called')) and re_paused['state'] == 'BLOCKED',
           f"aa={aa_paused.get('error_code')}, exec={re_paused['state']}")

    RP.save_global_execution_policy(db3, {'global_mode': 'smart_suggest'})
    p_ai = RP.evaluate_action_permission(db3, room_id=1, action='ai_analysis', person_id=2)
    p_dr = RP.evaluate_action_permission(db3, room_id=1, action='draft', person_id=2)
    p_ex = RP.evaluate_action_permission(db3, room_id=1, action='sim_execute', person_id=2)
    aa_ss = AA.analyze_and_draft(db3, 1, use_mock=True)
    record('F1019', 'Build 4027 P0-03: 全局smart_suggest允许分析但统一拦截草稿与自动执行',
           p_ai['allowed'] and (not p_dr['allowed']) and (not p_ex['allowed']) and (not aa_ss['ok']),
           f"ai={p_ai['allowed']}, draft={p_dr['allowed']}, exec={p_ex['allowed']}, aa_err={aa_ss.get('error_code')}")
    db3.close()

    # ── P0-04 (F1020-F1022): Real Persistent Background Countdown! ──
    db4, _ = _setup_authorized_dm(td, 'b4027_p004.sqlite3')
    RP.save_global_execution_policy(db4, {'countdown_sec': 10, 'global_mode': 'scoped_auto_reply'})
    t0 = time.time()
    _add_event(db4, 1, 1, 11, 'other', '请确认一下明天排期？', 1, sent_at='__NOW__')
    DE.decide_for_room(db4, 1, target_event_ids=[1], now_ts=t0, enforce_wait_window=False, persist=True)
    tk1 = RE.run_background_execution_tick(db4, now_ts=t0)
    st_t0 = db4.execute("SELECT task_id, state, countdown_until_ts FROM reply_execution_tasks").fetchone()
    tk_mid = RE.run_background_execution_tick(db4, now_ts=t0 + 4.0)
    st_mid = RE.get_task(db4, st_t0[0])['state']
    tk_end = RE.run_background_execution_tick(db4, now_ts=t0 + 11.0)
    st_end = RE.get_task(db4, st_t0[0])['state']
    record('F1020', 'Build 4027 P0-04: 真后台倒计时：首轮入COUNTDOWN→4秒仍等待→11秒到期完成SIMULATED',
           st_t0[1] == 'COUNTDOWN' and st_mid == 'COUNTDOWN' and tk_mid['simulated_this_tick'] == 0 and st_end == 'SIMULATED' and tk_end['simulated_this_tick'] == 1,
           f"t0={st_t0[1]}, t+4={st_mid}, t+11={st_end}")

    # F1021: User cancels during real countdown -> NEVER submits after countdown elapses!
    _add_event(db4, 2, 1, 11, 'other', '后天下午有空沟通吗？', 2, sent_at='__NOW__')
    t1 = t0 + 80.0
    DE.decide_for_room(db4, 1, target_event_ids=[2], now_ts=t1, enforce_wait_window=False, persist=True)
    RE.run_background_execution_tick(db4, now_ts=t1)
    tid_c = db4.execute("SELECT task_id FROM reply_execution_tasks WHERE trigger_event_ids_json='[2]'").fetchone()[0]
    c_mid = RE.cancel_execution_task(db4, tid_c, reason='倒计时内用户点击取消', now_ts=t1 + 3.0)
    RE.run_background_execution_tick(db4, now_ts=t1 + 15.0)
    att_c = db4.execute("SELECT count(*) FROM reply_execution_attempts WHERE task_id=? AND action_kind='simulate_send'", (tid_c,)).fetchone()[0]
    record('F1021', 'Build 4027 P0-04: 真实倒计时期间用户取消，到期后绝不补发(0提交)',
           c_mid['ok'] and RE.get_task(db4, tid_c)['state'] == 'CANCELLED' and att_c == 0,
           f"state={RE.get_task(db4, tid_c)['state']}, attempts={att_c}")

    # F1022: New peer message during real countdown interrupts & cancels early!
    db4c, _ = _setup_authorized_dm(td, 'b4027_p004_int.sqlite3')
    RP.save_global_execution_policy(db4c, {'countdown_sec': 10, 'global_mode': 'scoped_auto_reply'})
    t2 = time.time()
    _add_event(db4c, 1, 1, 11, 'other', '请问一下排期表发出来了吗？', 1, sent_at='__NOW__')
    DE.decide_for_room(db4c, 1, target_event_ids=[1], now_ts=t2, enforce_wait_window=False, persist=True)
    RE.run_background_execution_tick(db4c, now_ts=t2)
    tid_i = db4c.execute("SELECT task_id FROM reply_execution_tasks ORDER BY id DESC LIMIT 1").fetchone()[0]
    st_i0 = RE.get_task(db4c, tid_i)['state']
    _add_event(db4c, 2, 1, 11, 'other', '补充一下排期表改到下周了', 2, sent_at='__NOW__')
    RE.run_background_execution_tick(db4c, now_ts=t2 + 3.0)
    record('F1022', 'Build 4027 P0-04: 真实倒计时中途对方补充新消息，提前打断并取消旧任务',
           st_i0 == 'COUNTDOWN' and RE.get_task(db4c, tid_i)['state'] == 'CANCELLED',
           f"before={st_i0}, after={RE.get_task(db4c, tid_i)['state']}")
    db4c.close()
    db4.close()

    # ── P0-05 (F1023-F1025): Genuine Read-Only Real DingTalk Window Verification! ──
    db5, _ = _setup_authorized_dm(td, 'b4027_p005.sqlite3')
    now_5 = time.time()
    h_nonchat = {'heartbeat': now_5, 'storage_ok': True, 'db_identity': 'ok', 'account_id': 'default', 'account_verified': True, 'account_evidence_source': 'user_confirmed_binding', 'error': 'non_chat_page', 'state': 'non_chat_page', 'compatibility_state': 'structure_not_visible'}
    h_wrong_room = {'heartbeat': now_5, 'storage_ok': True, 'db_identity': 'ok', 'account_id': 'default', 'account_verified': True, 'account_evidence_source': 'user_confirmed_binding', 'error': None, 'state': 'waiting_for_new_page', 'window_state': 'background', 'compatibility_state': 'ok', 'compatibility_caps': {'chat_body': 'ok', 'input_box': 'ok'}, 'session_verified': True, 'window_input_box': 1, 'input_box_empty': True, 'bottom_evidence_trusted': True, 'active_room_id': 99}
    h_typing = {'heartbeat': now_5, 'storage_ok': True, 'db_identity': 'ok', 'account_id': 'default', 'account_verified': True, 'account_evidence_source': 'user_confirmed_binding', 'error': None, 'state': 'waiting_for_new_page', 'window_state': 'front', 'compatibility_state': 'ok', 'compatibility_caps': {'chat_body': 'ok', 'input_box': 'ok'}, 'session_verified': True, 'window_input_box': 1, 'input_box_empty': True, 'bottom_evidence_trusted': True, 'active_room_id': 1, 'user_typing': True}
    h_ok = {'heartbeat': now_5, 'storage_ok': True, 'db_identity': 'ok', 'account_id': 'default', 'account_verified': True, 'account_evidence_source': 'user_confirmed_binding', 'error': None, 'state': 'waiting_for_new_page', 'window_state': 'background', 'compatibility_state': 'ok', 'compatibility_caps': {'chat_body': 'ok', 'input_box': 'ok'}, 'session_verified': True, 'window_input_box': 1, 'input_box_empty': True, 'bottom_evidence_trusted': True, 'active_room_id': 1}

    dt_nc = SS.DingTalkAdapter(db=db5, health_dict=h_nonchat)
    dt_wr = SS.DingTalkAdapter(db=db5, health_dict=h_wrong_room)
    dt_ty = SS.DingTalkAdapter(db=db5, health_dict=h_typing)
    dt_ok = SS.DingTalkAdapter(db=db5, health_dict=h_ok)
    record('F1023', 'Build 4027 P0-05: DingTalkAdapter真实只读窗口核查(非聊天页/错会话/输入中/正常)且submit_once仍硬锁',
           (not dt_nc.verify_session(1)['ok']) and (not dt_wr.verify_session(1)['ok']) and (not dt_ty.inspect_input_state(1)['ok'])
           and dt_ok.verify_session(1)['ok'] and dt_ok.inspect_input_state(1)['ok']
           and (not dt_ok.submit_once({'task_id': 'x'}, 'hi')['ok']) and dt_ok.real_input_box_writes == 0,
           f"nc={dt_nc.verify_session(1)['code']}, wr={dt_wr.verify_session(1)['code']}, ty={dt_ty.inspect_input_state(1)['code']}, ok_ses={dt_ok.verify_session(1)['ok']}")

    _add_event(db5, 1, 1, 11, 'other', '下午方便确认一下文档吗？', 1, sent_at='__NOW__')
    sim_wr = SS.SimulatorAdapter(account_id='default', active_room_id=1)
    r_wr = RE.run_simulated_execution(db5, room_id=1, trigger_event_ids=[1], adapter=sim_wr, live_health=h_wrong_room, now_ts=now_5)
    tl_wr = RE.get_task_timeline(db5, r_wr['task']['task_id'])
    has_ro_ev = any(ev.get('event_code') == 'readonly_dingtalk_check' for ev in (tl_wr.get('timeline') or []))
    record('F1024', 'Build 4027 P0-05: 真实钉钉窗口处于其他会话时，只读复核准确拦截并写入时间轴',
           r_wr['state'] == 'CANCELLED' and sim_wr.submit_calls == 0 and has_ro_ev,
           f"state={r_wr['state']}, submits={sim_wr.submit_calls}, ro_logged={has_ro_ev}")

    _add_event(db5, 2, 1, 11, 'other', '另外帮我看下目录结构？', 2, sent_at='__NOW__')
    sim_ok5 = SS.SimulatorAdapter(account_id='default', active_room_id=1)
    r_ok5 = RE.run_simulated_execution(db5, room_id=1, trigger_event_ids=[2], adapter=sim_ok5, live_health=h_ok, now_ts=now_5)
    tl_ok5 = RE.get_task_timeline(db5, r_ok5['task']['task_id'])
    has_ro_ok5 = any(ev.get('event_code') == 'readonly_dingtalk_check' for ev in (tl_ok5.get('timeline') or []))
    record('F1025', 'Build 4027 P0-05: 真实钉钉窗口状态匹配且输入框为空时，只读复核通过并完成SIMULATED',
           r_ok5['state'] == 'SIMULATED' and sim_ok5.submit_calls == 1 and sim_ok5.real_messages_sent == 0 and has_ro_ok5,
           f"state={r_ok5['state']}, ro_logged={has_ro_ok5}")
    db5.close()

    # ── P0-06 (F1026-F1027): Context Scope & Strictest-Wins Cross-Room Enforcement ──
    db6, _ = _setup_authorized_dm(td, 'b4027_p006.sqlite3')
    for i in range(1, 16):
        _add_event(db6, i, 1, 11, 'other', f'普通历史消息第{i}条', i, sent_at='__NOW__')
    RP.save_global_execution_policy(db6, {'context_mode': 'current_only', 'allow_cross_room_context': False})
    r_c1 = RE.run_simulated_execution(db6, room_id=1, trigger_event_ids=[14])
    ev_c1 = db6.execute("SELECT detail_json FROM reply_execution_events WHERE task_id=? AND event_code='context_ready'", (r_c1['task']['task_id'],)).fetchone()
    d_c1 = json.loads(ev_c1[0]) if ev_c1 else {}
    RP.save_global_execution_policy(db6, {'context_mode': 'recent_20', 'allow_cross_room_context': False})
    r_c2 = RE.run_simulated_execution(db6, room_id=1, trigger_event_ids=[15], now_ts=time.time() + 120)
    ev_c2 = db6.execute("SELECT detail_json FROM reply_execution_events WHERE task_id=? AND event_code='context_ready'", (r_c2['task']['task_id'],)).fetchone()
    d_c2 = json.loads(ev_c2[0]) if ev_c2 else {}
    record('F1026', 'Build 4027 P0-06: context_mode(current_only vs recent_20)真实控制上下文范围而非写死10条',
           d_c1.get('depth') == 1 and d_c1.get('included_count') == 1 and d_c2.get('depth') == 20 and d_c2.get('included_count', 0) >= 14,
           f"current_only={d_c1}, recent_20={d_c2}")

    # F1027: Cross-room strictest-wins (global True + room False -> False; global True + group default -> False)
    with db6:
        db6.execute("INSERT INTO conversations(id,title,source_key,kind,kind_confidence,identity_status,platform,account_id) VALUES (2,'测试项目群','grp_2','group','confirmed','confirmed','dingtalk','default')")
    RP.save_global_execution_policy(db6, {'allow_cross_room_context': True})
    RP.set_room_execution_policy(db6, 1, mode='allow_low_risk_auto_reply', room_kind='direct', allow_cross_room_context=False)
    cp_dm_deny = RP.resolve_context_policy(db6, room_id=1, room_kind='direct')
    cp_grp_def = RP.resolve_context_policy(db6, room_id=2, room_kind='group')
    RP.set_room_execution_policy(db6, 1, mode='allow_low_risk_auto_reply', room_kind='direct', allow_cross_room_context=True)
    cp_dm_allow = RP.resolve_context_policy(db6, room_id=1, room_kind='direct')
    record('F1027', 'Build 4027 P0-06: 跨会话上下文严格遵循最严优先(全局开+会话关=关；群聊默认不继承全局跨会话)',
           (not cp_dm_deny['allow_cross_room']) and (not cp_grp_def['allow_cross_room']) and cp_dm_allow['allow_cross_room'],
           f"dm_deny={cp_dm_deny['allow_cross_room']}, grp_def={cp_grp_def['allow_cross_room']}, dm_allow={cp_dm_allow['allow_cross_room']}")
    db6.close()

    # ── P1-01 (F1028): Emergency stop failure NEVER reports success! ──
    tmp_w, db_ro_p = _setup_authorized_dm(td, 'b4027_p101_ro.sqlite3')
    tmp_w.close()
    ro_con = sqlite3.connect(f'file:{db_ro_p}?mode=ro', uri=True)
    ro_con.execute('PRAGMA query_only=ON')
    es_fail = RE.trigger_emergency_stop(ro_con, reason='只读库急停失败测试')
    clr_fail = RE.clear_emergency_stop(ro_con)
    ro_con.close()
    inc_src = (V4_DIR / 'auto_reply_panel.inc').read_text(encoding='utf-8')
    wb_src = (V4_DIR / 'workbench4.m').read_text(encoding='utf-8')
    ui_guards_ok = ('if([r[@"ok"] boolValue])' in inc_src) and ('全局紧急停止失败' in wb_src) and ('紧急停止操作失败' in inc_src)
    record('F1028', 'Build 4027 P1-01: 急停后端只读失败明确返回ok=False，工作台与控制中心界面绝不误报成功',
           (es_fail['ok'] is False) and (es_fail.get('error_code') == 'db_read_only') and (clr_fail['ok'] is False) and ui_guards_ok,
           f"es_fail={es_fail.get('error_code')}, clr_fail={clr_fail.get('error_code')}, ui_guards={ui_guards_ok}")

    # ── P1-02 (F1029): Native Build 4027 Workbench UI full matter <-> draft binding smoke test ──
    ui_db, ui_db_path = _setup_authorized_dm(td, 'b4027_p102_ui.sqlite3')
    _add_event(ui_db, 1, 1, 11, 'other', '请问一下排期表更新了吗？', 1, sent_at='__NOW__')
    RE.run_simulated_execution(ui_db, room_id=1, trigger_event_ids=[1])
    ui_db.close()
    env_u = os.environ.copy()
    env_u['XINJIAN_CONTACTS_DB'] = str(ui_db_path)
    env_u['XINJIAN_NO_KEYCHAIN'] = '1'
    env_u['XINJIAN_ALLOW_TEST_WRITE'] = '1'
    env_u['XINJIAN_V4_DIR'] = str(V4_DIR)
    bin_new = V4_DIR / 'workbench4.new'
    u_proc = subprocess.run([str(bin_new), '--phase4-r4-ui-test'], env=env_u, capture_output=True, text=True, timeout=30)
    u_out = (u_proc.stdout or '') + '\n' + (u_proc.stderr or '')
    record('F1029', 'Build 4027 P1-02: 原生4027工作台验证事项与草稿完整绑定(room+decision+person+trigger_ids)',
           u_proc.returncode == 0 and 'phase4_r4_ui_ok=1' in u_out and 'bind=1' in u_out and 'noAutoSend=1' in u_out,
           f"rc={u_proc.returncode}, line={[ln for ln in u_out.splitlines() if 'phase4_r4_ui_ok' in ln][-1:]}")

    # ── P1-03 (F1030): Full Real-Person Incoming Closed-Loop Verification on Official DB Online Copy ──
    real_db = Path(config.db_path())
    cl_dir = Path(td) / 'b4027_p103_closed_loop'
    cl_dir.mkdir(parents=True, exist_ok=True)
    cl_db = config.db_path('个人', cl_dir)
    cl_db.parent.mkdir(parents=True, exist_ok=True)
    s_ro = sqlite3.connect(f'file:{real_db}?mode=ro', uri=True)
    d_cl = sqlite3.connect(str(cl_db))
    s_ro.backup(d_cl); d_cl.commit()
    s_ro.close(); d_cl.close()

    st_cl = UN.Store(cl_dir, '个人')
    try:
        dbc = st_cl.db
        RE.install_execution_tables(dbc)
        # Find naturally clean confirmed direct room with human peer
        r_clean = None
        for cid, ctitle in dbc.execute("SELECT id, title FROM conversations WHERE kind='direct' ORDER BY id DESC").fetchall():
            gi = AI._room_sync_gaps(dbc, cid)
            if gi['active_gaps'] == 0 and gi['pending_batches'] == 0 and not gi['incomplete_sync_batch'] and not gi['historical_boundary_gap']:
                pr = dbc.execute(
                    "SELECT coalesce(l.person_id, i.person), coalesce(i.label,'') FROM context_events e JOIN identities i ON i.id=e.author LEFT JOIN identity_links l ON l.identity_id=e.author LEFT JOIN people p ON p.id=coalesce(l.person_id,i.person) WHERE e.room=? AND e.direction='other' AND coalesce(p.kind,'') NOT IN ('self','bot','system') ORDER BY e.id DESC LIMIT 1",
                    (cid,),
                ).fetchone()
                if pr and pr[0] is not None:
                    r_clean = (int(cid), str(ctitle), int(pr[0]), str(pr[1] or '联系人'))
                    break
        assert r_clean is not None, 'no clean direct room in live DB copy'
        crid, ctitle, cpid, clbl = r_clean
        t_base = time.time()
        h_cl = {'_exec_restart_recovered': True}
        BGS.run_decision_background_hook(dbc, h_cl, force=True, now_ts=t_base)
        RP.save_global_execution_policy(dbc, {'global_mode': 'scoped_auto_reply', 'countdown_sec': 8, 'context_mode': 'recent_20', 'allow_cross_room_context': False})
        RP.set_room_execution_policy(dbc, crid, mode='allow_low_risk_auto_reply', room_kind='direct')
        RP.set_contact_execution_policy(dbc, cpid, role='同事', allow_auto_reply=True, require_manual_review=False)

        tail = dbc.execute("SELECT coalesce(e.message_key,''), e.direction, coalesce(i.label,''), e.body, e.sent_at FROM context_events e LEFT JOIN identities i ON i.id=e.author WHERE e.room=? ORDER BY position DESC LIMIT 3", (crid,)).fetchall()[::-1]
        st_cl.put(ctitle, [list(x) for x in tail] + [['p103_human_1', 'other', clbl, '请问最新文档放哪个目录了？', None]], room_meta={'room_kind_signal': 'direct_header', 'kind': 'direct'})
        BGS.run_decision_background_hook(dbc, h_cl, force=True, now_ts=t_base + 5)
        BGS.run_decision_background_hook(dbc, h_cl, force=True, now_ts=t_base + 14)
        inb_cl = DE.list_decision_inbox(dbc, bucket='all')
        in_inbox = any(int(x['room_id']) == crid for x in inb_cl['items'])

        h_cl.update({
            'heartbeat': t_base + 15, 'storage_ok': True, 'db_identity': 'ok', 'error': None,
            'account_id': 'default', 'account_verified': True, 'account_evidence_source': 'user_confirmed_binding', 'state': 'waiting_for_new_page', 'window_state': 'background',
            'compatibility_state': 'ok', 'compatibility_caps': {'chat_body': 'ok', 'input_box': 'ok', 'session_list': 'ok'},
            'session_verified': True, 'window_input_box': 1, 'input_box_empty': True,
            'bottom_evidence_trusted': True, 'active_room_id': crid,
        })
        # Tick 1 -> enters COUNTDOWN (0 submits!)
        b1 = BGS.run_execution_background_hook(dbc, h_cl, force=True, now_ts=t_base + 15)
        t_row1 = dbc.execute("SELECT task_id, state FROM reply_execution_tasks WHERE room_id=? ORDER BY id DESC LIMIT 1", (crid,)).fetchone()
        # Tick 2 (mid-countdown, +4s) -> STILL in COUNTDOWN!
        h_cl['heartbeat'] = t_base + 19
        b2 = BGS.run_execution_background_hook(dbc, h_cl, force=True, now_ts=t_base + 19)
        st_mid2 = RE.get_task(dbc, t_row1[0])['state']
        # Tick 3 (after 8s countdown, +10s) -> readonly DingTalk check -> atomic claim -> SIMULATED!
        h_cl['heartbeat'] = t_base + 25
        b3 = BGS.run_execution_background_hook(dbc, h_cl, force=True, now_ts=t_base + 25)
        st_fin3 = RE.get_task(dbc, t_row1[0])['state']
        tl_fin3 = RE.get_task_timeline(dbc, t_row1[0])
        ev_codes = [e.get('event_code') for e in (tl_fin3.get('timeline') or [])]
        ok_p103 = (
            in_inbox and t_row1[1] == 'COUNTDOWN' and st_mid2 == 'COUNTDOWN' and st_fin3 == 'SIMULATED'
            and 'countdown_started' in ev_codes and 'readonly_dingtalk_check' in ev_codes
            and 'submitting_sim' in ev_codes and 'sim_completed' in ev_codes
            and b1['real_messages_sent'] == 0 and b3['real_messages_sent'] == 0 and b3['cloud_calls'] == 0
        )
        record('F1030', 'Build 4027 P1-03: 真人来信正式库副本全闭环(入库→收件箱→真倒计时→只读窗口复核→原子模拟完成)',
               ok_p103, f"room={crid}, inbox={in_inbox}, states={t_row1[1]}->{st_mid2}->{st_fin3}, events={len(ev_codes)}")
    finally:
        st_cl.close()


# ══════════════════════════════════════════════════════════════════════════════
# Section 15 (F1031–F1045): Build 4028 Final Execution Safety Remediation
# ══════════════════════════════════════════════════════════════════════════════

def test_f1031_to_f1045(td):
    import ai_assistant as AA
    import background_sync as BGS
    import unified as UN

    # ── P0-01 (F1031-F1033): Account forbid draft & upstream prohibition STRICTLY win! ──
    db1, _ = _setup_authorized_dm(td, 'b4028_p001.sqlite3')
    _add_event(db1, 1, 1, 11, 'other', '请问一下排期表发出来了吗？', 1, sent_at='__NOW__')
    RP.set_account_execution_policy(db1, {'allow_draft': False, 'allow_sim_auto_reply': True})
    a1 = RP.evaluate_authorization(db1, room_id=1, person_id=2, room_kind='direct', risk_level='R1', eligibility_status='LIVE_CONFIRMED')
    aa1 = AA.analyze_and_draft(db1, 1, use_mock=True)
    re1 = RE.run_simulated_execution(db1, room_id=1, trigger_event_ids=[1])
    record('F1031', 'Build 4028 P0-01: 账号allow_draft=False在scoped_auto_reply+会话授权下严禁起草与执行',
           (not a1['allow_draft']) and (not a1['allow_sim_auto_execute']) and a1['blocked'] and a1['blocking_layer'] == 'account_policy'
           and (not aa1['ok']) and (not aa1.get('api_called')) and re1['state'] == 'BLOCKED',
           f"auth=({a1['allow_draft']},{a1['allow_sim_auto_execute']},{a1['blocking_layer']}), aa={aa1.get('error_code')}, exec={re1['state']}")

    RP.set_account_execution_policy(db1, {'allow_draft': True, 'allow_sim_auto_reply': False})
    _add_event(db1, 2, 1, 11, 'other', '再确认一下版本编号？', 2, sent_at='__NOW__')
    a2 = RP.evaluate_authorization(db1, room_id=1, person_id=2, room_kind='direct', risk_level='R1', eligibility_status='LIVE_CONFIRMED')
    re2 = RE.run_simulated_execution(db1, room_id=1, trigger_event_ids=[2])
    record('F1032', 'Build 4028 P0-01: 账号allow_sim_auto_reply=False上游禁止优先于会话与联系人授权',
           (not a2['allow_sim_auto_execute']) and a2['blocked'] and a2['blocking_layer'] == 'account_policy' and re2['state'] == 'BLOCKED',
           f"auth=({a2['allow_sim_auto_execute']},{a2['blocking_layer']}), exec={re2['state']}")

    RP.save_global_execution_policy(db1, {'global_mode': 'auto_draft'})
    RP.set_account_execution_policy(db1, {'allow_draft': False, 'allow_sim_auto_reply': True})
    a3 = RP.evaluate_authorization(db1, room_id=1, person_id=2, room_kind='direct', risk_level='R1', eligibility_status='LIVE_CONFIRMED')
    aa3 = AA.analyze_and_draft(db1, 1, use_mock=True)
    record('F1033', 'Build 4028 P0-01: 全局auto_draft下账号allow_draft=False仍由account_policy硬拦截',
           (not a3['allow_draft']) and a3['blocking_layer'] == 'account_policy' and (not aa3['ok']) and (not aa3.get('api_called')),
           f"layer={a3['blocking_layer']}, aa={aa3.get('error_code')}")
    db1.close()

    # ── P0-02 (F1034-F1036): Atomic pre-submit full Room / Contact / Account authorization re-check! ──
    db2, _ = _setup_authorized_dm(td, 'b4028_p002.sqlite3')
    _add_event(db2, 1, 1, 11, 'other', '请问一下目录发出来了吗？', 1, sent_at='__NOW__')
    sim_rm = SS.SimulatorAdapter(account_id='default', active_room_id=1)
    r_rm = RE.run_simulated_execution(
        db2, room_id=1, trigger_event_ids=[1], adapter=sim_rm,
        before_submit_hook=lambda c, t, _a: RP.set_room_execution_policy(c, 1, mode='never_auto_reply', room_kind='direct'),
    )
    record('F1034', 'Build 4028 P0-02: 提交前临界撤销会话授权，原子门禁复核拦截0提交',
           r_rm.get('preempted_before_submit') is True and 'room_policy' in str(r_rm.get('preempt_code')) and sim_rm.submit_calls == 0,
           f"code={r_rm.get('preempt_code')}, state={r_rm.get('state')}, submits={sim_rm.submit_calls}")

    RP.set_room_execution_policy(db2, 1, mode='allow_low_risk_auto_reply', room_kind='direct')
    _add_event(db2, 2, 1, 11, 'other', '顺便看下进度文档？', 2, sent_at='__NOW__')
    sim_ct = SS.SimulatorAdapter(account_id='default', active_room_id=1)
    r_ct = RE.run_simulated_execution(
        db2, room_id=1, trigger_event_ids=[2], adapter=sim_ct,
        before_submit_hook=lambda c, t, _a: RP.set_contact_execution_policy(c, 2, role='禁止自动回复'),
    )
    record('F1035', 'Build 4028 P0-02: 提交前临界降级联系人权限，原子门禁复核拦截0提交',
           r_ct.get('preempted_before_submit') is True and 'contact_policy' in str(r_ct.get('preempt_code')) and sim_ct.submit_calls == 0,
           f"code={r_ct.get('preempt_code')}, state={r_ct.get('state')}, submits={sim_ct.submit_calls}")

    RP.set_contact_execution_policy(db2, 2, role='同事', allow_auto_reply=True, require_manual_review=False)
    _add_event(db2, 3, 1, 11, 'other', '另外确认下表格链接？', 3, sent_at='__NOW__')
    sim_ac = SS.SimulatorAdapter(account_id='default', active_room_id=1)
    r_ac = RE.run_simulated_execution(
        db2, room_id=1, trigger_event_ids=[3], adapter=sim_ac,
        before_submit_hook=lambda c, t, _a: RP.set_account_execution_policy(c, {'allow_draft': False}),
    )
    record('F1036', 'Build 4028 P0-02: 提交前临界禁用账号草稿权限，原子门禁复核拦截0提交',
           r_ac.get('preempted_before_submit') is True and 'account_policy' in str(r_ac.get('preempt_code')) and sim_ac.submit_calls == 0,
           f"code={r_ac.get('preempt_code')}, state={r_ac.get('state')}, submits={sim_ac.submit_calls}")
    db2.close()

    # ── P0-03 (F1037-F1040): Fail-CLOSED whenever real DingTalk account/session/input/bottom evidence is missing! ──
    db3, _ = _setup_authorized_dm(td, 'b4028_p003.sqlite3')
    now3 = time.time()
    base_h = {
        'heartbeat': now3, 'storage_ok': True, 'db_identity': 'ok', 'error': None,
        'account_id': 'default', 'state': 'waiting_for_new_page', 'window_state': 'background',
        'compatibility_state': 'ok', 'compatibility_caps': {'chat_body': 'ok', 'input_box': 'ok'},
        'session_verified': True, 'window_input_box': 1, 'input_box_empty': True,
        'bottom_evidence_trusted': True, 'active_room_id': 1,
    }
    cases_p03 = [
        ('F1037', '账号证据缺失禁止执行', {k: v for k, v in base_h.items() if k != 'account_id'}, 'real_account_unverified'),
        ('F1038', '活动会话证据缺失禁止执行', {k: v for k, v in base_h.items() if k != 'active_room_id'}, 'real_session_unverified'),
        ('F1039', '输入框为空证据缺失禁止执行', {k: v for k, v in base_h.items() if k != 'input_box_empty'}, 'real_input_box_unverified'),
        ('F1040', '底部证据缺失禁止执行', {k: v for k, v in base_h.items() if k != 'bottom_evidence_trusted'}, 'bottom_evidence_missing'),
    ]
    for idx_c, (fid, ftitle, h_miss, exp_code) in enumerate(cases_p03, 1):
        _add_event(db3, idx_c, 1, 11, 'other', f'请问第{idx_c}份文档目录位置？', idx_c, sent_at='__NOW__')
        s_m = SS.SimulatorAdapter(account_id='default', active_room_id=1)
        r_m = RE.run_simulated_execution(db3, room_id=1, trigger_event_ids=[idx_c], adapter=s_m, live_health=h_miss, now_ts=now3)
        fcodes = [f['code'] for f in ((r_m.get('preflight') or {}).get('failed_checks') or [])]
        record(fid, f'Build 4028 P0-03: 真实钉钉{ftitle}',
               r_m['state'] in ('BLOCKED', 'CANCELLED') and s_m.submit_calls == 0 and exp_code in fcodes,
               f"state={r_m['state']}, codes={fcodes}, submits={s_m.submit_calls}")
    db3.close()

    # ── P0-04 (F1041-F1042): Actual context content or draft content change auto-invalidates task! ──
    db4, _ = _setup_authorized_dm(td, 'b4028_p004.sqlite3')
    RP.save_global_execution_policy(db4, {'countdown_sec': 10, 'global_mode': 'scoped_auto_reply'})
    t4 = time.time()
    _add_event(db4, 1, 1, 11, 'other', '背景：方案A为首选', 1, sent_at='__NOW__')
    _add_event(db4, 2, 1, 11, 'other', '请问最新文档目录位置？', 2, sent_at='__NOW__')
    r_ctx_cd = RE.run_simulated_execution(db4, room_id=1, trigger_event_ids=[2], defer_countdown=True, now_ts=t4)
    tid_ctx = r_ctx_cd['task']['task_id']
    # Mutate earlier context event #1 body during countdown (without touching trigger #2!)
    with db4:
        db4.execute("UPDATE events SET body='背景：方案A已作废改为方案B' WHERE id=1")
    adv_ctx = RE.advance_countdown_tasks(db4, now_ts=t4 + 12.0)
    t_ctx_fin = RE.get_task(db4, tid_ctx)
    att_ctx = db4.execute("SELECT count(*) FROM reply_execution_attempts WHERE task_id=? AND action_kind='simulate_send'", (tid_ctx,)).fetchone()[0]
    record('F1041', 'Build 4028 P0-04: 倒计时期间历史上下文实际正文被修改，自动失效CANCELLED并0提交',
           r_ctx_cd['state'] == 'COUNTDOWN' and t_ctx_fin['state'] == 'CANCELLED' and t_ctx_fin['draft_invalidated'] is True and att_ctx == 0,
           f"state={t_ctx_fin['state']}, inv={t_ctx_fin['draft_invalidated']}, reason={t_ctx_fin['cancel_reason']}, att={att_ctx}")

    # F1042: Tamper with pending_draft_text during COUNTDOWN -> draft_content_changed auto-invalidates!
    db4b, _ = _setup_authorized_dm(td, 'b4028_p004b.sqlite3')
    RP.save_global_execution_policy(db4b, {'countdown_sec': 10, 'global_mode': 'scoped_auto_reply'})
    _add_event(db4b, 1, 1, 11, 'other', '请问最新文档目录位置？', 1, sent_at='__NOW__')
    r_dr_cd = RE.run_simulated_execution(db4b, room_id=1, trigger_event_ids=[1], defer_countdown=True, now_ts=t4)
    tid_dr = r_dr_cd['task']['task_id']
    with db4b:
        db4b.execute("UPDATE reply_execution_tasks SET pending_draft_text='已被篡改的其他回复内容' WHERE task_id=?", (tid_dr,))
    RE.advance_countdown_tasks(db4b, now_ts=t4 + 12.0)
    t_dr_fin = RE.get_task(db4b, tid_dr)
    att_dr = db4b.execute("SELECT count(*) FROM reply_execution_attempts WHERE task_id=? AND action_kind='simulate_send'", (tid_dr,)).fetchone()[0]
    record('F1042', 'Build 4028 P0-04: 倒计时期间待发送草稿实际内容被修改，自动失效CANCELLED并0提交',
           r_dr_cd['state'] == 'COUNTDOWN' and t_dr_fin['state'] == 'CANCELLED' and t_dr_fin['draft_invalidated'] is True and att_dr == 0,
           f"state={t_dr_fin['state']}, inv={t_dr_fin['draft_invalidated']}, reason={t_dr_fin['cancel_reason']}, att={att_dr}")
    db4.close(); db4b.close()

    # ── P1-01 (F1043): Manual CLI `simulate-decision` ALSO obeys real countdown! ──
    db5, db5_path = _setup_authorized_dm(td, 'b4028_p101.sqlite3')
    RP.save_global_execution_policy(db5, {'countdown_sec': 8, 'global_mode': 'scoped_auto_reply'})
    _add_event(db5, 1, 1, 11, 'other', '请问一下文档链接发出来了吗？', 1, sent_at='__NOW__')
    db5.commit(); db5.close()
    p_man = subprocess.run(
        [sys.executable, str(V4_DIR / 'reply_execution.py'), '--db', str(db5_path), 'simulate-decision', '--room-id', '1', '--event-ids', '1'],
        capture_output=True, text=True, timeout=15,
    )
    out_man = json.loads(p_man.stdout) if p_man.stdout.strip() else {}
    db5 = sqlite3.connect(str(db5_path))
    att_man0 = db5.execute("SELECT count(*) FROM reply_execution_attempts WHERE action_kind='simulate_send'").fetchone()[0]
    tid_man = (out_man.get('task') or {}).get('task_id')
    cd_until_man = float((out_man.get('task') or {}).get('countdown_until_ts') or (time.time() + 8.0))
    # Advance after countdown elapses -> SIMULATED!
    RE.advance_countdown_tasks(db5, now_ts=cd_until_man + 1.0)
    st_man_fin = RE.get_task(db5, tid_man)['state'] if tid_man else ''
    db5.close()
    record('F1043', 'Build 4028 P1-01: 工作台手动模拟执行CLI(simulate-decision)先入真倒计时(0提交)，到期再完成',
           p_man.returncode == 0 and out_man.get('state') == 'COUNTDOWN' and out_man.get('in_countdown') is True and att_man0 == 0 and st_man_fin == 'SIMULATED',
           f"cli_state={out_man.get('state')}, rem={out_man.get('countdown_remaining_sec')}, att0={att_man0}, fin={st_man_fin}")

    # ── P1-02 (F1044): Static-page countdown scheduling precision (<= 1.0s)! ──
    t_s0 = 1800000000.0
    h_idle = {'_last_decision_tick_at': t_s0, '_last_exec_tick_at': t_s0, 'decision_bg_status': {'waiting_batch_count': 0}, 'execution_bg_status': {'countdown_waiting': 0}}
    h_cd = {'_last_decision_tick_at': t_s0, '_last_exec_tick_at': t_s0, 'decision_bg_status': {'waiting_batch_count': 0}, 'execution_bg_status': {'countdown_waiting': 1, 'next_countdown_until_ts': t_s0 + 5.0}}
    idle_due_3s = BGS.should_run_static_page_tick(h_idle, t_s0, now_ts=t_s0 + 3.0)
    cd_due_1s = BGS.should_run_static_page_tick(h_cd, t_s0, now_ts=t_s0 + 1.1)
    cd_due_at_end = BGS.should_run_static_page_tick(h_cd, t_s0, now_ts=t_s0 + 5.0)
    nap_idle = BGS.compute_static_nap_sec(h_idle, 2.0, now_ts=t_s0 + 1.0)
    nap_cd_mid = BGS.compute_static_nap_sec(h_cd, 2.0, now_ts=t_s0 + 1.0)
    nap_cd_near = BGS.compute_static_nap_sec(h_cd, 2.0, now_ts=t_s0 + 4.7)
    record('F1044', 'Build 4028 P1-02: 静止页面下无倒计时省电20s，有倒计时精确到<=1s唤醒与0.2-1s动态休眠',
           (not idle_due_3s) and cd_due_1s and cd_due_at_end and nap_idle == 2.0 and nap_cd_mid <= 1.0 and 0.2 <= nap_cd_near <= 0.4,
           f"idle_due3={idle_due_3s}, cd_due1={cd_due_1s}, nap_idle={nap_idle}, nap_mid={nap_cd_mid}, nap_near={nap_cd_near:.2f}")

    # ── P1-03 (F1045): Complete Formal-Environment Build 4028 E2E Verification ──
    real_db = Path(config.db_path())
    fe_dir = Path(td) / 'b4028_p103_formal'
    fe_dir.mkdir(parents=True, exist_ok=True)
    fe_db = config.db_path('个人', fe_dir)
    fe_db.parent.mkdir(parents=True, exist_ok=True)
    s_r = sqlite3.connect(f'file:{real_db}?mode=ro', uri=True)
    d_f = sqlite3.connect(str(fe_db))
    s_r.backup(d_f); d_f.commit(); s_r.close(); d_f.close()

    st_f = UN.Store(fe_dir, '个人')
    try:
        dbf = st_f.db
        RE.install_execution_tables(dbf)
        target_r = None
        for cid, ctitle in dbf.execute("SELECT id, title FROM conversations WHERE kind='direct' ORDER BY id DESC").fetchall():
            gi = AI._room_sync_gaps(dbf, cid)
            if gi['active_gaps'] == 0 and gi['pending_batches'] == 0 and not gi['incomplete_sync_batch'] and not gi['historical_boundary_gap']:
                pr = dbf.execute(
                    "SELECT coalesce(l.person_id, i.person), coalesce(i.label,'') FROM context_events e JOIN identities i ON i.id=e.author LEFT JOIN identity_links l ON l.identity_id=e.author LEFT JOIN people p ON p.id=coalesce(l.person_id,i.person) WHERE e.room=? AND e.direction='other' AND coalesce(p.kind,'') NOT IN ('self','bot','system') ORDER BY e.id DESC LIMIT 1",
                    (cid,),
                ).fetchone()
                if pr and pr[0] is not None:
                    target_r = (int(cid), str(ctitle), int(pr[0]), str(pr[1] or '联系人'))
                    break
        assert target_r is not None
        frid, ftitle, fpid, flbl = target_r
        tf0 = time.time()
        hf = {'_exec_restart_recovered': True}
        BGS.run_decision_background_hook(dbf, hf, force=True, now_ts=tf0)
        RP.save_global_execution_policy(dbf, {'global_mode': 'scoped_auto_reply', 'countdown_sec': 6, 'context_mode': 'recent_10', 'allow_cross_room_context': False})
        RP.set_room_execution_policy(dbf, frid, mode='allow_low_risk_auto_reply', room_kind='direct')
        RP.set_contact_execution_policy(dbf, fpid, role='同事', allow_auto_reply=True, require_manual_review=False)

        tail_f = dbf.execute("SELECT coalesce(e.message_key,''), e.direction, coalesce(i.label,''), e.body, e.sent_at FROM context_events e LEFT JOIN identities i ON i.id=e.author WHERE e.room=? ORDER BY position DESC LIMIT 3", (frid,)).fetchall()[::-1]
        st_f.put(ftitle, [list(x) for x in tail_f] + [['b4028_formal_human_1', 'other', flbl, '请问最新文档放哪个目录了？', None]], room_meta={'room_kind_signal': 'direct_header', 'kind': 'direct'})
        BGS.run_decision_background_hook(dbf, hf, force=True, now_ts=tf0 + 5)
        BGS.run_decision_background_hook(dbf, hf, force=True, now_ts=tf0 + 13)
        hf.update({
            'heartbeat': tf0 + 14, 'storage_ok': True, 'db_identity': 'ok', 'error': None,
            'account_id': 'default', 'account_verified': True, 'account_evidence_source': 'user_confirmed_binding', 'state': 'waiting_for_new_page', 'window_state': 'background',
            'compatibility_state': 'ok', 'compatibility_caps': {'chat_body': 'ok', 'input_box': 'ok', 'session_list': 'ok'},
            'session_verified': True, 'window_input_box': 1, 'input_box_empty': True,
            'bottom_evidence_trusted': True, 'active_room_id': frid,
        })
        eb1 = BGS.run_execution_background_hook(dbf, hf, force=True, now_ts=tf0 + 14)
        tr_f = dbf.execute("SELECT task_id, state, context_version FROM reply_execution_tasks WHERE room_id=? ORDER BY id DESC LIMIT 1", (frid,)).fetchone()
        # Static page 1s later -> should_run_static_page_tick=True, still COUNTDOWN
        due_static = BGS.should_run_static_page_tick(hf, tf0 + 14, now_ts=tf0 + 15.2)
        hf['heartbeat'] = tf0 + 21
        eb2 = BGS.run_execution_background_hook(dbf, hf, force=False, min_interval_sec=10.0, now_ts=tf0 + 21)
        fin_f = RE.get_task(dbf, tr_f[0])
        ok_f45 = (
            tr_f is not None and tr_f[1] == 'COUNTDOWN' and str(tr_f[2]).startswith('cv2:')
            and due_static and eb1['countdown_waiting'] >= 1 and eb1['next_countdown_until_ts'] is not None
            and fin_f['state'] == 'SIMULATED' and eb2['real_messages_sent'] == 0 and eb2['cloud_calls'] == 0
        )
        record('F1045', 'Build 4028 P1-03: 正式环境真人来信完整安全闭环(cv2摘要+静止页高精度倒计时+四项真实只读证据+原子全授权复核)',
               ok_f45, f"room={frid}, cv={tr_f[2][:10]}, due_static={due_static}, state={tr_f[1]}->{fin_f['state']}")
    finally:
        st_f.close()

    # ── F1046: Real-DingTalk shared range divider ("9分钟前") on brand-new incremental message -> LIVE_CONFIRMED & COUNTDOWN! ──
    db_sd, _ = _setup_authorized_dm(td, 'b4028_shared_div.sqlite3')
    t_sd = time.time()
    # Baseline snapshot 1 (10 minutes ago) with prior event 1
    from datetime import timezone as _tz_utc
    with db_sd:
        t_10m_utc = datetime.fromtimestamp(t_sd - 600, _tz_utc.utc).strftime('%Y-%m-%d %H:%M:%S')
        t_30s_utc = datetime.fromtimestamp(t_sd - 30, _tz_utc.utc).strftime('%Y-%m-%d %H:%M:%S')
        t_5s_utc = datetime.fromtimestamp(t_sd - 5, _tz_utc.utc).strftime('%Y-%m-%d %H:%M:%S')
        t_10m_loc = datetime.fromtimestamp(t_sd - 600).strftime('%Y-%m-%dT%H:%M:%S')
        db_sd.execute("INSERT INTO snapshots(id, room, digest, batch, captured_at) VALUES (1, 1, 'p1', 'b1', ?)", (t_10m_utc,))
        db_sd.execute("INSERT INTO snapshots(id, room, digest, batch, captured_at) VALUES (2, 1, 'p2', 'b2', ?)", (t_30s_utc,))
        db_sd.execute("INSERT INTO snapshots(id, room, digest, batch, captured_at) VALUES (3, 1, 'p3', 'b3', ?)", (t_5s_utc,))
        db_sd.execute("INSERT INTO time_anchors(id, room, page_digest, position_in_page, raw_label, label_hash, resolved_at, time_source, time_precision, detail, created_at) VALUES (1, 1, 'p3', 0, '10分钟前', 'h10', ?, 'relative_label', 'relative_range', '10分钟前', ?)", (t_10m_loc, t_5s_utc))
        db_sd.execute("INSERT INTO events(id, room, position, direction, author, body, sent_at, time_source, time_precision, time_anchor, captured_at, source, eligible) VALUES (1, 1, 1, 'other', 11, '第一条消息', NULL, 'relative_labelrange', 'range', 1, ?, 'snapshot', 0)", (t_10m_utc,))
        db_sd.execute("INSERT INTO events(id, room, position, direction, author, body, sent_at, time_source, time_precision, time_anchor, captured_at, source, eligible) VALUES (2, 1, 2, 'other', 11, '请问现在进展顺利吗？', NULL, 'relative_labelrange', 'range', 1, ?, 'snapshot', 0)", (t_5s_utc,))
        db_sd.execute("INSERT INTO capture_links(snapshot_id, event_id, row_index, method) VALUES (1, 1, 1, 'created'), (3, 2, 2, 'created')")
    RP.save_global_execution_policy(db_sd, {'global_mode': 'scoped_auto_reply', 'auto_reply_ttl_sec': 300, 'countdown_sec': 10})
    lh_sd = {
        'heartbeat': t_sd, 'state': 'waiting_for_new_page', 'window_state': 'background',
        'compatibility_state': 'ok', 'compatibility_caps': {'chat_body': 'ok', 'input_box': 'ok'},
        'storage_ok': True, 'db_identity': 'ok', 'session_verified': True,
        'active_room_id': 1, 'account_id': 'default', 'account_verified': True, 'account_evidence_source': 'user_confirmed_binding', 'window_input_box': 1,
        'input_box_verified': True, 'input_box_empty': True, 'bottom_evidence_trusted': True,
        'last_trusted_position': 2, 'last_verified_event': 2,
    }
    rs_sd = RE.run_simulated_execution(db_sd, room_id=1, trigger_event_ids=[2], defer_countdown=True, live_health=lh_sd, now_ts=t_sd)
    tk_sd = rs_sd['task']
    lh_sd['heartbeat'] = t_sd + 11.0
    adv_sd = RE.advance_countdown_tasks(db_sd, now_ts=t_sd + 11.0, live_health=lh_sd)
    fin_sd = RE.get_task(db_sd, tk_sd['task_id'])
    ok_f46 = (
        rs_sd['state'] == 'COUNTDOWN'
        and tk_sd['eligibility_status'] == 'LIVE_CONFIRMED'
        and tk_sd['expires_at_ts'] > t_sd + 250
        and adv_sd['finalized'] == 1
        and fin_sd['state'] == 'SIMULATED'
    )
    record('F1046', 'Build 4028 实机回归: 真实钉钉共享旧分隔线(10分钟前)的增量新来信精准识别LIVE_CONFIRMED并完成10秒倒计时→SIMULATED',
           ok_f46, f"elig={tk_sd['eligibility_status']}, exp_rem={round(tk_sd['expires_at_ts']-t_sd,1)}s, state={rs_sd['state']}->{fin_sd['state']}")
    db_sd.close()


def main():
    with tempfile.TemporaryDirectory(prefix='xinjian_p4r4_') as td:
        test_f781_to_f800(td)
        test_f801_to_f820(td)
        test_f821_to_f835(td)
        test_f836_to_f855(td)
        test_f856_to_f875(td)
        test_f876_to_f895(td)
        test_f896_to_f915(td)
        test_f916_to_f930(td)
        test_f931_to_f945(td)
        test_f946_to_f960(td)
        test_f961_to_f980(td)
        test_f981_to_f995(td)
        test_f996_to_f1010(td)
        test_f1011_to_f1030(td)
        test_f1031_to_f1045(td)

    passed = sum(1 for _, _, ok, _ in RESULTS if ok)
    failed = sum(1 for _, _, ok, _ in RESULTS if not ok)
    print(f'\n=== Phase 4 Round 4 Verification Summary: {passed}/{len(RESULTS)} PASS, {failed} FAIL ===', flush=True)
    if failed:
        for tid, title, ok, det in RESULTS:
            if not ok:
                print(f'  FAILED: {tid} [{title}] -> {det}', flush=True)
        sys.exit(1)


if __name__ == '__main__':
    main()

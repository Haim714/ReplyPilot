#!/usr/bin/env python3
"""
Phase 4 Round 5 (Build 4029) Execution Safety & Real-Environment Readiness Verification Suite:
G01 - G20 (20 Dedicated Security, Concurrency, Unified-Policy, Evidence & Privacy Test Groups).

Covers every Build 4029 P0/P1 requirement with real production execution paths, real SQLite files,
dual independent DB connections, offline cloud interceptors, and real wall-clock countdown timing:
  - G01: Final pre-submit concurrent message changes (recall/delete/contact/manual-review)
  - G02: Last-millisecond self reply before submit (2 independent DB connections)
  - G03: Last-millisecond peer follow-up before submit (2 independent DB connections)
  - G04: Last-millisecond draft modification before submit (2 independent DB connections)
  - G05: Last-millisecond context revision before submit (2 independent DB connections)
  - G06: Global draft disabled (background + direct + last-ms + manual cloud interceptor -> 0 calls)
  - G07: Decision vs execution permission conflicts & 8-permission monotonicity
  - G08: Auto-execution candidate invalidation/supersession & background candidate filter
  - G09: Missing / unverified / changed real account evidence (bare 'default' rejected!)
  - G10: Missing real chat bottom evidence (DB max position never fakes bottom trust!)
  - G11: History browsing protection & recovery upon returning to bottom
  - G12: Multi-window composer binding protection
  - G13: Unknown input box state / unsent text / IME composing / typing protection
  - G14: Formal execution task remaining TTL & shared-divider incremental arrival
  - G15: Dual executor race on the same COUNTDOWN task (strictly 1 submit)
  - G16: Post-execution restart & duplicate read anti-repeat
  - G17: Pending batch 10-category classification & historical vs current tail gap isolation
  - G18: Diagnostic file (.sync-health & export) privacy / zero-PII check
  - G19: Formal workbench Chinese execution status consistency & normal single-submit path
  - G20: Real wall-clock countdown (unaccelerated) -> SIMULATED (0 real sends, 0 input writes)

Strictly ZERO real DingTalk sends, ZERO real DingTalk input writes, ZERO paid cloud API calls!
"""

import json
import synthetic_examples as samples
import os
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

V4_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(V4_DIR))

import ai_assistant as AA
import ai_context as AI
import auto_sync


# 逻辑增量 4062/4063: deterministic AX bottom probe stub scoped strictly inside main() (NEVER mutates on import!).
def _test_independent_bottom_probe(expected_room_title=None):
    return {'ok': True, 'independent_bottom_evidence': True, 'reason': 'test_ax_content_bottom_geometry',
            'jump_hint': False, 'has_content_geometry': True, 'at_bottom_geometry': True,
            'room': expected_room_title or ''}

import background_sync as BGS
import contacts as CT
import decision_engine as DE
import memory_engine as ME
import reply_execution as RE
import reply_policy as RP
import room_identity as RI
import send_guard as SG
import send_simulator as SS
import sync as S

RESULTS = []


def record(gid, title, ok, detail=''):
    RESULTS.append((gid, title, bool(ok), str(detail)))
    tag = 'PASS' if ok else 'FAIL'
    print(f"[{tag}] {gid} [{title}]: {detail}")


def _make_db(td, name):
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
    if db.in_transaction:
        db.commit()
    with db:
        db.execute("INSERT INTO conversations(id, source_key, title, kind, platform, account_id, identity_status) VALUES (1, 'dm_r5_1', '测试同事甲', 'direct', 'dingtalk', 'default', 'confirmed')")
        db.execute("INSERT OR REPLACE INTO people(id, name, display_name, identity_status) VALUES (1, '我', '我', 'confirmed'), (2, '测试同事甲', '测试同事甲', 'confirmed')")
        db.execute("INSERT INTO identities(id, room, label, sender_type, person) VALUES (10, 1, '我', 'self', 1), (11, 1, '测试同事甲', 'human', 2)")
        db.execute("INSERT INTO identity_links(identity_id, person_id, level, link_source, confidence, evidence) VALUES (10, 1, 'A_manual', 'system', 1.0, '{}'), (11, 2, 'A_manual', 'manual', 1.0, '{}')")
    DE.save_global_policy(db, {'burst_wait_sec': 0, 'auto_reply_ttl_sec': 300, 'enable_draft_suggestion': True, 'enable_analysis': True, 'record_only': False})
    RP.save_global_execution_policy(db, {
        'global_mode': 'scoped_auto_reply', 'auto_reply_ttl_sec': 300, 'countdown_sec': 10, 'burst_wait_sec': 0,
        'rate_limits': {'room_min_interval_sec': 5, 'room_10m_max': 20, 'group_10m_max': 10, 'global_hour_max': 100, 'global_day_max': 500},
    })
    RP.set_room_execution_policy(db, 1, mode='allow_low_risk_auto_reply', room_kind='direct', paused_until=None)
    RP.set_contact_execution_policy(db, 2, role='同事', allow_auto_reply=True, require_manual_review=False, forbid_auto_reply=False)
    DE.init_decision_baseline(db, baseline_event_id=0)
    return db, p


def _add_ev(db, eid, room, author, direction, body, pos, *, sent_at='__NOW__', source='live', eligible=1):
    if sent_at == '__NOW__':
        sa = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        ts_src = 'explicit_sent_at'
    else:
        sa = sent_at
        ts_src = 'explicit_sent_at' if sa else 'unknown'
    cap = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    eff_elig = 0 if direction != 'other' else eligible
    with db:
        db.execute(
            """INSERT INTO events(id, room, author, direction, body, sent_at, captured_at, position, source, message_key, eligible, time_source)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (eid, room, author, direction, body, sa, cap, pos, source, f'mkey_{room}_{eid}', eff_elig, ts_src),
        )


def _sim_send_count(db, tid):
    return int(db.execute("SELECT count(*) FROM reply_execution_attempts WHERE task_id=? AND action_kind='simulate_send'", (tid,)).fetchone()[0])


def _verified_health(rid=1, now_ts=None, **overrides):
    ts = float(now_ts if now_ts is not None else time.time())
    h = {
        'heartbeat': ts, 'storage_ok': True, 'db_identity': 'ok', 'error': None,
        'state': 'waiting_for_new_page', 'window_state': 'background',
        'compatibility_state': 'ok', 'compatibility_caps': {'chat_body': 'ok', 'input_box': 'ok', 'session_list': 'ok'},
        'account_id': 'default', 'account_verified': True, 'account_evidence_source': 'user_confirmed_binding',
        'account_verified_at': '2026-12-22T23:00:00', 'account_confidence': 0.95,
        'session_verified': True, 'active_room_id': rid, 'window_bound': True, 'chat_window_count': 1,
        'window_input_box': 1, 'input_box_verified': True, 'input_box_empty': True, 'input_state': 'empty_verified',
        'ime_composing': False, 'user_typing': False,
        'bottom_evidence_trusted': True, 'in_history_browse_mode': False,
        'visible_tail_event_id': 1, 'latest_db_event_id': 1, 'bottom_verified_at': '2026-12-22T23:00:00',
    }
    h.update(overrides)
    return h


def _run_race_scenario(td, fname, mutate_conn2_fn):
    """Run real 2-connection SQLite file race right in `before_submit_hook` (after preflight, before submit lock)."""
    db1, db_path = _make_db(td, fname)
    try:
        _add_ev(db1, 1, 1, 11, 'other', '请问一下测试排期确认了吗？', 1, sent_at='__NOW__')
        t0 = time.time()
        DE.decide_for_room(db1, 1, target_event_ids=[1], now_ts=t0, enforce_wait_window=False, persist=True)
        r_cd = RE.run_simulated_execution(db1, room_id=1, trigger_event_ids=[1], defer_countdown=True, now_ts=t0)
        assert r_cd['state'] == 'COUNTDOWN', f"Expected COUNTDOWN, got {r_cd}"
        tid = r_cd['task']['task_id']

        def _hook(_db1, task_obj, _ad):
            c2 = sqlite3.connect(str(db_path), timeout=10.0)
            c2.execute("PRAGMA busy_timeout=10000")
            try:
                mutate_conn2_fn(c2, task_obj)
            finally:
                c2.close()

        ad = SS.SimulatorAdapter()
        res = RE._finalize_from_countdown(
            db1, tid, draft_body=r_cd['task'].get('pending_draft_text') or r_cd['task']['draft_text_safe'],
            adapter=ad, before_submit_hook=_hook, reval_ts=t0 + 11.0,
        )
        fin = RE.get_task(db1, tid)
        sim_n = _sim_send_count(db1, tid)
        return res, fin, sim_n, ad
    finally:
        db1.close()


def run_all(td):
    # ── G01: Final pre-submit concurrent trigger recall/delete + contact downgrade + manual review switch ──
    r_del, f_del, n_del, ad_del = _run_race_scenario(
        td, 'g01_del.sqlite3',
        lambda c2, _t: c2.execute("DELETE FROM events WHERE id=1") and c2.commit(),
    )
    r_ct, f_ct, n_ct, ad_ct = _run_race_scenario(
        td, 'g01_ct.sqlite3',
        lambda c2, _t: RP.set_contact_execution_policy(c2, 2, role='客户', allow_auto_reply=False, require_manual_review=True, forbid_auto_reply=True),
    )
    r_mr, f_mr, n_mr, ad_mr = _run_race_scenario(
        td, 'g01_mr.sqlite3',
        lambda c2, _t: RP.save_global_execution_policy(c2, {'global_mode': 'manual_review_send'}),
    )
    ok_g01 = (
        f_del['state'] == 'CANCELLED' and f_del['attempt_count'] == 0 and n_del == 0 and ad_del.submit_calls == 0
        and f_ct['state'] in ('REVIEW_REQUIRED', 'BLOCKED', 'CANCELLED') and f_ct['attempt_count'] == 0 and n_ct == 0 and ad_ct.submit_calls == 0
        and f_mr['state'] in ('REVIEW_REQUIRED', 'BLOCKED', 'CANCELLED') and f_mr['attempt_count'] == 0 and n_mr == 0 and ad_mr.submit_calls == 0
    )
    record('G01', '最终提交前并发消息撤回/联系人撤权/切人工审核全部在事务内阻断(0提交)', ok_g01,
           f"del={f_del['state']}/{n_del}, ct={f_ct['state']}/{n_ct}, mr={f_mr['state']}/{n_mr}({f_mr['block_reason'][:32]})")

    # ── G02: Last-millisecond self reply via 2nd independent DB connection ──
    r_self, f_self, n_self, ad_self = _run_race_scenario(
        td, 'g02_self.sqlite3',
        lambda c2, _t: _add_ev(c2, 2, 1, 10, 'self', '已经确认好了，按计划推进。', 2, sent_at='__NOW__'),
    )
    ok_g02 = (
        (not r_self['ok']) and r_self.get('preempt_code') == 'user_already_replied'
        and f_self['state'] == 'CANCELLED' and f_self['attempt_count'] == 0 and n_self == 0 and ad_self.submit_calls == 0
    )
    record('G02', '提交前最后瞬间本人回复(双独立连接)原子取消且0提交', ok_g02,
           f"state={f_self['state']}, code={r_self.get('preempt_code')}, att={f_self['attempt_count']}, sim={n_self}")

    # ── G03: Last-millisecond peer follow-up message via 2nd independent DB connection ──
    r_peer, f_peer, n_peer, ad_peer = _run_race_scenario(
        td, 'g03_peer.sqlite3',
        lambda c2, _t: _add_ev(c2, 2, 1, 11, 'other', '补充一下排期顺延两天', 2, sent_at='__NOW__'),
    )
    ok_g03 = (
        (not r_peer['ok']) and r_peer.get('preempt_code') == 'new_peer_message_arrived'
        and f_peer['state'] == 'CANCELLED' and f_peer['draft_invalidated'] and f_peer['attempt_count'] == 0 and n_peer == 0 and ad_peer.submit_calls == 0
    )
    record('G03', '提交前最后瞬间对方追加消息(双独立连接)旧任务作废且0提交', ok_g03,
           f"state={f_peer['state']}, inv={f_peer['draft_invalidated']}, code={r_peer.get('preempt_code')}, sim={n_peer}")

    # ── G04: Last-millisecond draft modification via 2nd independent DB connection ──
    def _mut_draft(c2, t_obj):
        with c2:
            c2.execute("UPDATE reply_execution_tasks SET pending_draft_text='已篡改的新草稿正文', draft_text_safe='已篡改的新草稿正文' WHERE task_id=?", (t_obj['task_id'],))
    r_dr, f_dr, n_dr, ad_dr = _run_race_scenario(td, 'g04_draft.sqlite3', _mut_draft)
    ok_g04 = (
        (not r_dr['ok']) and f_dr['state'] == 'CANCELLED' and f_dr['draft_invalidated']
        and f_dr['attempt_count'] == 0 and n_dr == 0 and ad_dr.submit_calls == 0
    )
    record('G04', '提交前最后瞬间修改草稿(双独立连接)自动失效且0提交', ok_g04,
           f"state={f_dr['state']}, inv={f_dr['draft_invalidated']}, code={r_dr.get('preempt_code')}, sim={n_dr}")

    # ── G05: Last-millisecond context revision via 2nd independent DB connection ──
    def _mut_ctx(c2, _t):
        with c2:
            c2.execute("UPDATE events SET body='请问一下测试排期改到下周了吗？' WHERE id=1")
    r_cx, f_cx, n_cx, ad_cx = _run_race_scenario(td, 'g05_ctx.sqlite3', _mut_ctx)
    ok_g05 = (
        (not r_cx['ok']) and f_cx['state'] == 'CANCELLED' and f_cx['draft_invalidated']
        and f_cx['attempt_count'] == 0 and n_cx == 0 and ad_cx.submit_calls == 0
    )
    record('G05', '提交前最后瞬间上下文修订(双独立连接)自动失效且0提交', ok_g05,
           f"state={f_cx['state']}, inv={f_cx['draft_invalidated']}, code={r_cx.get('preempt_code')}, sim={n_cx}")

    # ── G06: Global draft disabled (enable_draft_suggestion=False) across ALL entry points + offline cloud interceptor ──
    # (a) Last-ms disable before submit
    r_gd_race, f_gd_race, n_gd_race, ad_gd_race = _run_race_scenario(
        td, 'g06_race.sqlite3',
        lambda c2, _t: DE.save_global_policy(c2, {'enable_draft_suggestion': False}),
    )
    # (b) Global disable before background tick & before manual cloud-authorized analyze_and_draft
    db6, _ = _make_db(td, 'g06_global.sqlite3')
    try:
        DE.save_global_policy(db6, {'enable_draft_suggestion': False})
        _add_ev(db6, 1, 1, 11, 'other', '请问一下进展顺利吗？', 1, sent_at='__NOW__')
        t6 = time.time()
        d6 = DE.decide_for_room(db6, 1, target_event_ids=[1], now_ts=t6, enforce_wait_window=False, persist=True)
        bt6 = RE.run_background_execution_tick(db6, now_ts=t6 + 1.0)
        ex6 = RE.run_simulated_execution(db6, room_id=1, trigger_event_ids=[1], defer_countdown=False, now_ts=t6 + 2.0)
        ai_gen_n = int(db6.execute("SELECT count(*) FROM reply_execution_attempts WHERE action_kind='ai_generate'").fetchone()[0])
        sim_n6 = int(db6.execute("SELECT count(*) FROM reply_execution_attempts WHERE action_kind='simulate_send'").fetchone()[0])
        cloud_hits = {'n': 0}
        def _fake_transport(*args, **kwargs):
            cloud_hits['n'] += 1
            return {'ok': True}
        aa6 = AA.analyze_and_draft(
            db6, room_id=1, selected_event_ids=[1],
            cloud_authorized={'approved': True, 'model': 'gpt-6.3-astra', 'base_url': 'https://api.wandapi.com/v1'},
            transport_fn=_fake_transport, use_mock=False, now_ts=t6 + 3.0,
        )
        ok_g06 = (
            (not r_gd_race['ok']) and f_gd_race['state'] == 'BLOCKED' and n_gd_race == 0 and ad_gd_race.submit_calls == 0
            and (not d6['allow_draft']) and (not d6['auto_reply_candidate'])
            and bt6['created_this_tick'] == 0 and bt6['simulated_this_tick'] == 0
            and (not ex6['ok']) and ex6['state'] == 'BLOCKED' and ai_gen_n == 0 and sim_n6 == 0
            and (not aa6['ok']) and cloud_hits['n'] == 0
        )
        record('G06', '全局关闭草稿(enable_draft_suggestion=False)后台/直调/临提交/手动上云全部0草稿0请求0提交', ok_g06,
               f"race={f_gd_race['state']}/{n_gd_race}, bg_new={bt6['created_this_tick']}, ex={ex6['state']}, gen={ai_gen_n}, cloud={cloud_hits['n']}")
    finally:
        db6.close()

    # ── G07: Decision vs execution permission conflicts & 8-permission monotonicity ──
    db7, _ = _make_db(td, 'g07_perm.sqlite3')
    try:
        checks_g07 = []
        # Account forbid draft beats room allow_low_risk_auto_reply
        RP.set_account_execution_policy(db7, {'allow_draft': False, 'allow_sim_auto_reply': True})
        p_a = RP.resolve_unified_permissions(db7, room_id=1, person_id=2, room_kind='direct', risk_level='R1', eligibility_status='LIVE_CONFIRMED')
        checks_g07.append((not p_a['allow_draft']) and (not p_a['allow_auto_candidate']) and (not p_a['allow_simulated_execute']) and (not p_a['allow_real_send']))
        RP.set_account_execution_policy(db7, {'allow_draft': True, 'allow_sim_auto_reply': True})
        # Room forbid_ai beats contact allow_auto_reply
        RP.set_room_execution_policy(db7, 1, mode='forbid_ai', room_kind='direct')
        p_r = RP.resolve_unified_permissions(db7, room_id=1, person_id=2, room_kind='direct', risk_level='R1', eligibility_status='LIVE_CONFIRMED')
        checks_g07.append((not p_r['allow_analysis']) and (not p_r['allow_cloud_analysis']) and (not p_r['allow_draft']) and (not p_r['allow_simulated_execute']))
        RP.set_room_execution_policy(db7, 1, mode='allow_low_risk_auto_reply', room_kind='direct')
        # Contact forbid beats low risk
        RP.set_contact_execution_policy(db7, 2, role='同事', allow_auto_reply=False, require_manual_review=True, forbid_auto_reply=True)
        p_c = RP.resolve_unified_permissions(db7, room_id=1, person_id=2, room_kind='direct', risk_level='R1', eligibility_status='LIVE_CONFIRMED')
        checks_g07.append((not p_c['allow_simulated_execute']) and p_c['require_manual_review'])
        RP.set_contact_execution_policy(db7, 2, role='同事', allow_auto_reply=True, require_manual_review=False, forbid_auto_reply=False)
        # Decision record_only / listen_only / R4 / PREVIEW_ONLY
        DE.save_global_policy(db7, {'record_only': True})
        p_rec = RP.resolve_unified_permissions(db7, room_id=1, person_id=2, room_kind='direct', risk_level='R1', eligibility_status='LIVE_CONFIRMED')
        checks_g07.append((not p_rec['allow_draft']) and (not p_rec['allow_simulated_execute']))
        DE.save_global_policy(db7, {'record_only': False})
        p_prev = RP.resolve_unified_permissions(db7, room_id=1, person_id=2, room_kind='direct', risk_level='R1', eligibility_status='PREVIEW_ONLY')
        checks_g07.append((not p_prev['allow_draft']) and (not p_prev['allow_simulated_execute']))
        p_r4 = RP.resolve_unified_permissions(db7, room_id=1, person_id=2, room_kind='direct', risk_level='R4', eligibility_status='LIVE_CONFIRMED')
        checks_g07.append((not p_r4['allow_cloud_analysis']) and (not p_r4['allow_draft']) and (not p_r4['allow_simulated_execute']))
        has_all8 = all(k in p_r4 for k in ('allow_read', 'allow_analysis', 'allow_cloud_analysis', 'allow_draft', 'allow_auto_candidate', 'allow_simulated_execute', 'allow_real_send', 'require_manual_review'))
        record('G07', '决策与执行8项规范权限最严优先且跨层冲突零绕过', all(checks_g07) and has_all8,
               f"subchecks={sum(checks_g07)}/{len(checks_g07)}, all8={has_all8}")
    finally:
        db7.close()

    # ── G08: Auto-execution candidate invalidation/supersession & background filter excludes non-candidates ──
    db8, _ = _make_db(td, 'g08_cand.sqlite3')
    try:
        _add_ev(db8, 1, 1, 11, 'other', '能给供应商转5000元吗？', 1, sent_at='__NOW__')
        _add_ev(db8, 2, 1, 11, 'other', '明天下班前务必给我最终报价单', 2, sent_at='__NOW__')
        t8 = time.time()
        DE.decide_for_room(db8, 1, target_event_ids=[1], now_ts=t8, enforce_wait_window=False, persist=True)
        DE.decide_for_room(db8, 1, target_event_ids=[2], now_ts=t8 + 1, enforce_wait_window=False, persist=True)
        bt8 = RE.run_background_execution_tick(db8, now_ts=t8 + 2)
        bg_states_8 = [r[0] for r in db8.execute("SELECT state FROM reply_execution_tasks").fetchall()]
        bg_gen_8 = int(db8.execute("SELECT count(*) FROM reply_execution_attempts WHERE action_kind='ai_generate'").fetchone()[0])
        bg_sim_8 = int(db8.execute("SELECT count(*) FROM reply_execution_attempts WHERE action_kind='simulate_send'").fetchone()[0])
        # Now test superseded/invalidated decision blocked right before submit
        r_sup, f_sup, n_sup, ad_sup = _run_race_scenario(
            td, 'g08_sup.sqlite3',
            lambda c2, t_obj: c2.execute("UPDATE message_decisions SET validity_state='superseded' WHERE id=?", (t_obj['decision_id'],)) and c2.commit(),
        )
        r_nc, f_nc, n_nc, ad_nc = _run_race_scenario(
            td, 'g08_nc.sqlite3',
            lambda c2, t_obj: c2.execute("UPDATE message_decisions SET auto_reply_candidate=0, require_manual_review=1 WHERE id=?", (t_obj['decision_id'],)) and c2.commit(),
        )
        ok_g08 = (
            all(s in ('BLOCKED', 'REVIEW_REQUIRED') for s in bg_states_8)
            and bg_gen_8 == 0 and bg_sim_8 == 0 and bt8['countdown_started_this_tick'] == 0 and bt8['simulated_this_tick'] == 0
            and f_sup['state'] == 'CANCELLED' and n_sup == 0 and ad_sup.submit_calls == 0
            and f_nc['state'] == 'REVIEW_REQUIRED' and n_nc == 0 and ad_nc.submit_calls == 0
        )
        record('G08', '后台对高风险/需人工决策严禁自动生成草稿/倒计时/提交，且决策失效/替代/取消候选均阻止执行', ok_g08,
               f"bg_states={bg_states_8}, gen={bg_gen_8}, sim={bg_sim_8}, sup={f_sup['state']}/{n_sup}, nc={f_nc['state']}/{n_nc}")
    finally:
        db8.close()

    # ── G09: Missing / bare-'default' / changed real account evidence -> strictly blocked! ──
    db9, _ = _make_db(td, 'g09_acct.sqlite3')
    try:
        _add_ev(db9, 1, 1, 11, 'other', '请问一下排期确认了吗？', 1, sent_at='__NOW__')
        t9 = time.time()
        # 1) Unbound DB -> resolve_real_account_evidence MUST return account_verified=False
        ev_unb = BGS.resolve_real_account_evidence(db9)
        # 2) Health dict with bare account_id='default' (NO account_verified) -> MUST fail closed!
        h_bare = _verified_health(1, now_ts=t9)
        h_bare.pop('account_verified', None)
        h_bare.pop('account_evidence_source', None)
        st_bare = SS.DingTalkAdapter(db=db9, health_dict=h_bare).collect_readonly_window_state(db=db9, health_dict=h_bare, now_ts=t9)
        # 3) Explicit user binding -> account_verified=True; then observed self label changes -> account_changed_reconfirm_required!
        BGS.confirm_account_binding(db9, account_id='default', self_label='本人A', source='user_confirmed_binding')
        ev_ok = BGS.resolve_real_account_evidence(db9, observed_self_label='本人A')
        ev_chg = BGS.resolve_real_account_evidence(db9, observed_self_label='另一账号B')
        # 4) Execution with bare/unverified account -> BLOCKED, 0 submits!
        r9 = RE.run_simulated_execution(db9, room_id=1, trigger_event_ids=[1], defer_countdown=False, live_health=h_bare, now_ts=t9)
        ok_g09 = (
            (not ev_unb['account_verified']) and ev_unb['account_evidence_source'] == 'unverified_default_only'
            and (not st_bare['account_verified'])
            and ev_ok['account_verified'] and (not ev_chg['account_verified']) and ev_chg['account_evidence_source'] == 'account_changed_reconfirm_required'
            and r9['state'] == 'BLOCKED' and _sim_send_count(db9, r9['task']['task_id']) == 0
        )
        record('G09', '真实账号未绑定/裸default/账号切换均严格阻断，仅显式绑定且无冲突时确认通过', ok_g09,
               f"unb={ev_unb['account_verified']}, bare={st_bare['account_verified']}, ok={ev_ok['account_verified']}, chg={ev_chg['account_evidence_source']}, exec={r9['state']}")
    finally:
        db9.close()

    # ── G10: Missing explicit chat bottom evidence (DB max pos MUST NOT fake bottom trust!) ──
    db10, _ = _make_db(td, 'g10_bot.sqlite3')
    try:
        _add_ev(db10, 1, 1, 11, 'other', '请问一下排期确认了吗？', 1, sent_at='__NOW__')
        t10 = time.time()
        h_nobot = _verified_health(1, now_ts=t10)
        h_nobot.pop('bottom_evidence_trusted', None)
        h_nobot['last_trusted_position'] = 1
        h_nobot['last_verified_event'] = 1
        st_nb = SS.DingTalkAdapter(db=db10, health_dict=h_nobot).collect_readonly_window_state(db=db10, health_dict=h_nobot, now_ts=t10)
        r10 = RE.run_simulated_execution(db10, room_id=1, trigger_event_ids=[1], defer_countdown=False, live_health=h_nobot, now_ts=t10)
        ok_g10 = (not st_nb['bottom_evidence_trusted']) and r10['state'] == 'CANCELLED' and _sim_send_count(db10, r10['task']['task_id']) == 0
        record('G10', '缺少显式聊天底部证据时绝不凭数据库最新位置放行(0提交)', ok_g10,
               f"bottom_ok={st_nb['bottom_evidence_trusted']}, exec={r10['state']}")
    finally:
        db10.close()

    # ── G11: History browsing protection & recovery upon returning to bottom ──
    db11, _ = _make_db(td, 'g11_hist.sqlite3')
    try:
        _add_ev(db11, 1, 1, 11, 'other', '较早的历史消息一', 1, sent_at='__NOW__')
        _add_ev(db11, 2, 1, 11, 'other', '请问最新进展顺利吗？', 2, sent_at='__NOW__')
        # User scrolled up: visible last row is event 1 (behind latest event 2) + scroll_cursor=0.45
        b_up = BGS.verify_visible_chat_bottom(db11, 1, [['mkey_1_1', 'other', '测试同事甲', '较早的历史消息一', None]], scroll_cursor=0.45)
        # User returns to bottom: visible last row is event 2 + scroll_cursor=0.99
        b_dn = BGS.verify_visible_chat_bottom(db11, 1, [['mkey_1_2', 'other', '测试同事甲', '请问最新进展顺利吗？', None]], scroll_cursor=0.99)
        t11 = time.time()
        h_up = _verified_health(1, now_ts=t11, **b_up)
        r11_up = RE.run_simulated_execution(db11, room_id=1, trigger_event_ids=[2], defer_countdown=False, live_health=h_up, now_ts=t11)
        ok_g11 = (
            b_up['in_history_browse_mode'] and (not b_up['bottom_evidence_trusted'])
            and (not b_dn['in_history_browse_mode']) and b_dn['bottom_evidence_trusted'] and b_dn['visible_tail_event_id'] == 2
            and r11_up['state'] == 'CANCELLED' and _sim_send_count(db11, r11_up['task']['task_id']) == 0
        )
        record('G11', '向上浏览历史禁止自动执行且返回底部后准确恢复底部可信证据', ok_g11,
               f"up=({b_up['in_history_browse_mode']},{b_up['bottom_evidence_trusted']},{b_up['bottom_evidence_reason']}), dn=({b_dn['bottom_evidence_trusted']}), exec_up={r11_up['state']}")
    finally:
        db11.close()

    # ── G12: Multi-window composer binding protection ──
    db12, _ = _make_db(td, 'g12_mw.sqlite3')
    try:
        _add_ev(db12, 1, 1, 11, 'other', '请问一下资料收到了吗？', 1, sent_at='__NOW__')
        t12 = time.time()
        h_mw = _verified_health(1, now_ts=t12, chat_window_count=2, window_bound=False)
        r12 = RE.run_simulated_execution(db12, room_id=1, trigger_event_ids=[1], defer_countdown=False, live_health=h_mw, now_ts=t12)
        ok_g12 = (r12['state'] == 'CANCELLED') and (_sim_send_count(db12, r12['task']['task_id']) == 0)
        record('G12', '多聊天窗口未唯一绑定目标窗口时严格禁止执行(0提交)', ok_g12,
               f"state={r12['state']}, submits={_sim_send_count(db12, r12['task']['task_id'])}")
    finally:
        db12.close()

    # ── G13: Unknown input box / unsent text / IME composing protection ──
    db13a, _ = _make_db(td, 'g13_unk.sqlite3')
    db13b, _ = _make_db(td, 'g13_ime.sqlite3')
    db13c, _ = _make_db(td, 'g13_uns.sqlite3')
    try:
        t13 = time.time()
        _add_ev(db13a, 1, 1, 11, 'other', '请问一下方案确认了吗？', 1, sent_at='__NOW__')
        _add_ev(db13b, 1, 1, 11, 'other', '请问一下目录发了吗？', 1, sent_at='__NOW__')
        _add_ev(db13c, 1, 1, 11, 'other', '请问一下排期确认了吗？', 1, sent_at='__NOW__')
        h_unk = _verified_health(1, now_ts=t13, input_box_verified=False, input_state='unreadable_unknown')
        h_unk.pop('input_box_empty', None)
        h_ime = _verified_health(1, now_ts=t13, ime_composing=True, input_state='ime_composing')
        h_uns = _verified_health(1, now_ts=t13, input_box_empty=False, input_state='has_unsent_text')
        r_unk = RE.run_simulated_execution(db13a, room_id=1, trigger_event_ids=[1], defer_countdown=False, live_health=h_unk, now_ts=t13)
        r_ime = RE.run_simulated_execution(db13b, room_id=1, trigger_event_ids=[1], defer_countdown=False, live_health=h_ime, now_ts=t13)
        r_uns = RE.run_simulated_execution(db13c, room_id=1, trigger_event_ids=[1], defer_countdown=False, live_health=h_uns, now_ts=t13)
        ok_g13 = (
            r_unk['state'] == 'CANCELLED' and _sim_send_count(db13a, r_unk['task']['task_id']) == 0
            and r_ime['state'] == 'CANCELLED' and _sim_send_count(db13b, r_ime['task']['task_id']) == 0
            and r_uns['state'] == 'CANCELLED' and _sim_send_count(db13c, r_uns['task']['task_id']) == 0
        )
        record('G13', '输入框未知/输入法编辑中/存在未发送内容均严格禁止执行(0提交)', ok_g13,
               f"unk={r_unk['state']}, ime={r_ime['state']}, unsent={r_uns['state']}")
    finally:
        db13a.close(); db13b.close(); db13c.close()

    # ── G14: Formal execution task remaining TTL under shared divider & restart non-reset ──
    db14, _ = _make_db(td, 'g14_ttl.sqlite3')
    try:
        t14 = time.time()
        with db14:
            u15 = datetime.fromtimestamp(t14 - 900, timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
            u25 = datetime.fromtimestamp(t14 - 25, timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
            u4 = datetime.fromtimestamp(t14 - 4, timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
            l15 = datetime.fromtimestamp(t14 - 900).strftime('%Y-%m-%dT%H:%M:%S')
            db14.execute("INSERT INTO snapshots(id, room, digest, batch, captured_at) VALUES (1, 1, 'd1', 'b1', ?), (2, 1, 'd2', 'b2', ?), (3, 1, 'd3', 'b3', ?)", (u15, u25, u4))
            db14.execute("INSERT INTO time_anchors(id, room, page_digest, position_in_page, raw_label, label_hash, resolved_at, time_source, time_precision, detail, created_at) VALUES (1, 1, 'd3', 0, '15分钟前', 'h15', ?, 'relative_label', 'relative_range', '15分钟前', ?)", (l15, u4))
            db14.execute("INSERT INTO events(id, room, position, direction, author, body, sent_at, time_source, time_precision, time_anchor, captured_at, source, eligible) VALUES (1, 1, 1, 'other', 11, '第一条', NULL, 'relative_labelrange', 'range', 1, ?, 'snapshot', 0)", (u15,))
            db14.execute("INSERT INTO events(id, room, position, direction, author, body, sent_at, time_source, time_precision, time_anchor, captured_at, source, eligible) VALUES (2, 1, 2, 'other', 11, '示例任务进展如何？', NULL, 'relative_labelrange', 'range', 1, ?, 'snapshot', 0)", (u4,))
            db14.execute("INSERT INTO capture_links(snapshot_id, event_id, row_index, method) VALUES (1, 1, 1, 'created'), (3, 2, 2, 'created')")
        # Persist decision first so create_or_get hits cached decision path!
        DE.decide_for_room(db14, 1, target_event_ids=[2], now_ts=t14, enforce_wait_window=False, persist=True)
        h14 = _verified_health(1, now_ts=t14, visible_tail_event_id=2, latest_db_event_id=2)
        r14 = RE.run_simulated_execution(db14, room_id=1, trigger_event_ids=[2], defer_countdown=True, live_health=h14, now_ts=t14)
        rem_ttl = round(r14['task']['expires_at_ts'] - t14, 1)
        # 400s later -> expires properly (does NOT reset TTL!)
        RE.run_background_execution_tick(db14, now_ts=t14 + 400.0, live_health=_verified_health(1, now_ts=t14 + 400.0, visible_tail_event_id=2, latest_db_event_id=2))
        fin14 = RE.get_task(db14, r14['task']['task_id'])
        ok_g14 = (r14['state'] == 'COUNTDOWN' and 250.0 <= rem_ttl <= 305.0 and fin14['state'] == 'EXPIRED')
        record('G14', '共享旧分隔线增量新来信剩余有效期正确锚定且超时准确转EXPIRED', ok_g14,
               f"init={r14['state']}, rem_ttl={rem_ttl}s, after_400s={fin14['state']}")
    finally:
        db14.close()

    # ── G15: Dual concurrent executors competing for the SAME COUNTDOWN task (2 separate SQLite connections & threads) ──
    db15, p15 = _make_db(td, 'g15_dual.sqlite3')
    try:
        _add_ev(db15, 1, 1, 11, 'other', '请问一下排期表发了吗？', 1, sent_at='__NOW__')
        t15 = time.time()
        r15 = RE.run_simulated_execution(db15, room_id=1, trigger_event_ids=[1], defer_countdown=True, now_ts=t15)
        tid15 = r15['task']['task_id']
        barrier = threading.Barrier(2)
        outs = [None, None]
        def _worker(idx):
            con = sqlite3.connect(str(p15), timeout=10.0)
            con.execute("PRAGMA busy_timeout=10000")
            try:
                barrier.wait(timeout=5.0)
                outs[idx] = RE.advance_countdown_tasks(con, now_ts=t15 + 11.0, actor=f'bg_worker_{idx}')
            finally:
                con.close()
        th0 = threading.Thread(target=_worker, args=(0,))
        th1 = threading.Thread(target=_worker, args=(1,))
        th0.start(); th1.start(); th0.join(); th1.join()
        fin15 = RE.get_task(db15, tid15)
        sim15 = _sim_send_count(db15, tid15)
        tot_fin = int((outs[0] or {}).get('finalized', 0)) + int((outs[1] or {}).get('finalized', 0))
        ok_g15 = (fin15['state'] == 'SIMULATED' and fin15['attempt_count'] == 1 and sim15 == 1 and tot_fin == 1)
        record('G15', '同一COUNTDOWN任务被双后台执行器并发领取严格仅模拟提交1次', ok_g15,
               f"state={fin15['state']}, attempt_count={fin15['attempt_count']}, sim_attempts={sim15}, finalized_sum={tot_fin}")
    finally:
        db15.close()

    # ── G16: Post-execution restart & duplicate read anti-repeat ──
    db16, _ = _make_db(td, 'g16_restart.sqlite3')
    try:
        _add_ev(db16, 1, 1, 11, 'other', '示例任务进展如何？', 1, sent_at='__NOW__')
        t16 = time.time()
        DE.decide_for_room(db16, 1, target_event_ids=[1], now_ts=t16, enforce_wait_window=False, persist=True)
        RE.run_background_execution_tick(db16, now_ts=t16)
        RE.run_background_execution_tick(db16, now_ts=t16 + 11.0)
        tid16 = db16.execute("SELECT task_id FROM reply_execution_tasks LIMIT 1").fetchone()[0]
        # Simulate worker restart + repeated decision & execution ticks + direct duplicate call
        RE.recover_tasks_after_restart(db16, now_ts=t16 + 15.0)
        DE.decide_for_room(db16, 1, target_event_ids=[1], now_ts=t16 + 16.0, enforce_wait_window=False, persist=True)
        RE.run_background_execution_tick(db16, now_ts=t16 + 17.0)
        RE.run_simulated_execution(db16, room_id=1, trigger_event_ids=[1], defer_countdown=False, now_ts=t16 + 18.0)
        sim16 = _sim_send_count(db16, tid16)
        cnt16 = db16.execute("SELECT count(*) FROM reply_execution_tasks").fetchone()[0]
        ok_g16 = (cnt16 == 1 and sim16 == 1 and RE.get_task(db16, tid16)['state'] == 'SIMULATED')
        record('G16', '任务模拟完成后重启与重复读取严格防重(仅1任务1次模拟提交)', ok_g16,
               f"tasks={cnt16}, sim_attempts={sim16}")
    finally:
        db16.close()

    # ── G17: Pending batch isolation & historical vs current tail sync_gap distinction ──
    db17, _ = _make_db(td, 'g17_pg.sqlite3')
    try:
        t17 = time.time()
        for i in range(1, 9):
            _add_ev(db17, i, 1, 11, 'other', f'普通同步消息{i}', i, sent_at='__NOW__')
        _add_ev(db17, 9, 1, 11, 'other', '请问一下整体进展顺利吗？', 9, sent_at='__NOW__')
        # Add an old historical gap at pos=2 (2 hours ago) -> should NOT block pos=9 as R2!
        with db17:
            db17.execute("CREATE TABLE IF NOT EXISTS sync_gaps(id INTEGER PRIMARY KEY, room INTEGER, room_hash TEXT, started_at REAL NOT NULL, last_trusted_position INTEGER, last_trusted_event_id INTEGER, last_trusted_key TEXT, state TEXT NOT NULL DEFAULT 'open', reason TEXT, evidence TEXT, resolved_at REAL, updated_at REAL)")
            db17.execute("INSERT INTO sync_gaps(id, room, started_at, last_trusted_position, state, reason) VALUES (1, 1, ?, 2, 'needs_recheck', 'old_history_gap')", (t17 - 7200.0,))
        pg_hist = RE.classify_pending_and_gaps(db17, now_ts=t17)
        d_hist = DE.decide_for_room(db17, 1, target_event_ids=[9], now_ts=t17, enforce_wait_window=False, persist=False)
        # Now add a current tail gap at pos=8 -> MUST raise R2 sync_incomplete_or_gap!
        with db17:
            db17.execute("INSERT INTO sync_gaps(id, room, started_at, last_trusted_position, state, reason) VALUES (2, 1, ?, 8, 'open', 'live_tail_gap')", (t17 - 30.0,))
        pg_tail = RE.classify_pending_and_gaps(db17, now_ts=t17)
        d_tail = DE.decide_for_room(db17, 1, target_event_ids=[9], now_ts=t17, enforce_wait_window=False, persist=False)
        tail_codes = [x['risk_code'] for x in (d_tail.get('risks') or [])]
        ok_g17 = (
            pg_hist['historical_gap_count'] == 1 and pg_hist['current_tail_gap_count'] == 0
            and d_hist['risk_level'] == 'R1'
            and pg_tail['current_tail_gap_count'] == 1 and d_tail['risk_level'] == 'R2' and 'sync_incomplete_or_gap' in tail_codes
        )
        record('G17', '远期历史同步缺口不永久阻塞新消息，实时尾部缺口严格升阶R2人工复核', ok_g17,
               f"hist_risk={d_hist['risk_level']}, tail_risk={d_tail['risk_level']}, tail_codes={tail_codes}")
    finally:
        db17.close()

    # ── G18: Diagnostic file (.sync-health & export) privacy / zero-PII verification ──
    dirty = {
        'active_room_id': 11,
        'current_room_title': '机密客户群名称',
        'contact_name': '张三丰',
        'body': '绝密报价正文',
        'api_key': f'{samples.mock_key(18)}',
        'nested': {'draft_text': '绝密草稿', 'ok': True},
    }
    cleaned = BGS.sanitize_health_payload(dirty)
    c_str = json.dumps(cleaned, ensure_ascii=False)
    db18, _ = _make_db(td, 'g18_diag.sqlite3')
    try:
        diag = RE.export_desensitized_diagnostics(db18)
        d_str = json.dumps(diag, ensure_ascii=False)
        ok_g18 = (
            '机密客户群名称' not in c_str and '张三丰' not in c_str and '绝密报价正文' not in c_str
            and f'{samples.mock_key(18)}' not in c_str and '绝密草稿' not in c_str
            and cleaned.get('active_room_id') == 11 and cleaned.get('nested', {}).get('ok') is True
            and diag.get('desensitized') is True and '测试同事甲' not in d_str
        )
        record('G18', '诊断文件与脱敏导出严格零真实群名/零姓名/零正文/零草稿/零密钥', ok_g18,
               f"cleaned_keys={sorted(cleaned.keys())}, diag_desens={diag.get('desensitized')}")
    finally:
        db18.close()

    # ── G19: Formal workbench Chinese execution status consistency & normal single-submit path ──
    db19, _ = _make_db(td, 'g19_ui.sqlite3')
    try:
        _add_ev(db19, 1, 1, 11, 'other', '请问一下排期表确认了吗？', 1, sent_at='__NOW__')
        t19 = time.time()
        h19 = _verified_health(1, now_ts=t19)
        r19 = RE.run_simulated_execution(db19, room_id=1, trigger_event_ids=[1], defer_countdown=False, live_health=h19, now_ts=t19)
        st19 = RE.get_control_center_status(db19, now_ts=t19)
        req_zh_fields = (
            'build_version', 'compat_rule_version', 'listener_status_zh', 'account_status_zh',
            'session_status_zh', 'bottom_status_zh', 'input_status_zh', 'draft_status_zh',
            'auto_exec_status_zh', 'simulation_mode_zh',
        )
        has_zh = all(bool(str(st19.get(k) or '').strip()) for k in req_zh_fields)
        ok_g19 = (
            r19['state'] == 'SIMULATED' and _sim_send_count(db19, r19['task']['task_id']) == 1
            and st19['build_version'] == RP.EXECUTION_BUILD_VERSION and st19['simulated_task_count'] == 1
            and (not st19['real_auto_send_enabled']) and has_zh
        )
        record('G19', f'正式工作台控制中心全套中文状态与Build {RP.EXECUTION_BUILD_VERSION}一致且正常路径仅模拟提交1次', ok_g19,
               f"ver={st19['build_version']}, sim_cnt={st19['simulated_task_count']}, zh_ok={has_zh}")
    finally:
        db19.close()

    # ── G20: Real unaccelerated wall-clock countdown -> SIMULATED (0 real sends, 0 input writes) ──
    db20, _ = _make_db(td, 'g20_realclock.sqlite3')
    try:
        RP.save_global_execution_policy(db20, {'global_mode': 'scoped_auto_reply', 'countdown_sec': 3, 'auto_reply_ttl_sec': 300})
        _add_ev(db20, 1, 1, 11, 'other', '请问一下整体进度顺利吗？', 1, sent_at='__NOW__')
        t20_start = time.time()
        DE.decide_for_room(db20, 1, target_event_ids=[1], now_ts=t20_start, enforce_wait_window=False, persist=True)
        h20_0 = _verified_health(1, now_ts=t20_start)
        RE.run_background_execution_tick(db20, live_health=h20_0)
        tid20 = db20.execute("SELECT task_id FROM reply_execution_tasks LIMIT 1").fetchone()[0]
        s0 = RE.get_task(db20, tid20)['state']
        time.sleep(1.2)
        RE.run_background_execution_tick(db20, live_health=_verified_health(1, now_ts=time.time()))
        s1 = RE.get_task(db20, tid20)['state']
        att_mid = _sim_send_count(db20, tid20)
        time.sleep(2.1)
        rep20 = RE.run_background_execution_tick(db20, live_health=_verified_health(1, now_ts=time.time()))
        elapsed20 = round(time.time() - t20_start, 2)
        s2 = RE.get_task(db20, tid20)['state']
        att_end = _sim_send_count(db20, tid20)
        ok_g20 = (
            s0 == 'COUNTDOWN' and s1 == 'COUNTDOWN' and att_mid == 0
            and elapsed20 >= 3.0 and s2 == 'SIMULATED' and att_end == 1
            and rep20['real_messages_sent'] == 0 and rep20['cloud_calls'] == 0
        )
        record('G20', '真实墙钟倒计时(未加速)完整走完→SIMULATED且仅1次模拟提交(0真实发送)', ok_g20,
               f"0s={s0}, 1.2s={s1}(att={att_mid}), {elapsed20}s={s2}(att={att_end})")
    finally:
        db20.close()

    # ── G21 (Build 4030 S0-01): Last-ms bot profile / unsafe reply / concurrent room SUBMITTING / overlapping trigger inside BEGIN IMMEDIATE ──
    def _mut_bot(c2, _t):
        with c2:
            c2.execute("UPDATE people SET display_name='自动回复机器人' WHERE id=2")
    r_bot, f_bot, n_bot, ad_bot = _run_race_scenario(td, 'g21_bot.sqlite3', _mut_bot)

    def _mut_inflight(c2, _t):
        with c2:
            c2.execute(
                """INSERT INTO reply_execution_tasks(task_id, idempotency_key, platform, account_id, room_id, room_kind,
                   person_id, trigger_event_ids_json, created_at_ts, expires_at_ts, state, is_simulated)
                   VALUES ('RT-1-99-inflight', 'idem_inflight_1', 'dingtalk', 'default', 1, 'direct', 2, '[99]', ?, ?, 'SUBMITTING', 1)""",
                (time.time(), time.time() + 300.0),
            )
    r_inf, f_inf, n_inf, ad_inf = _run_race_scenario(td, 'g21_inf.sqlite3', _mut_inflight)

    def _mut_overlap(c2, _t):
        with c2:
            c2.execute(
                """INSERT INTO reply_execution_tasks(task_id, idempotency_key, platform, account_id, room_id, room_kind,
                   person_id, trigger_event_ids_json, created_at_ts, expires_at_ts, state, is_simulated)
                   VALUES ('RT-1-1-overlap', 'idem_overlap_1', 'dingtalk', 'default', 1, 'direct', 2, '[1, 88]', ?, ?, 'OUTCOME_UNKNOWN', 1)""",
                (time.time(), time.time() + 300.0),
            )
    r_ovl, f_ovl, n_ovl, ad_ovl = _run_race_scenario(td, 'g21_ovl.sqlite3', _mut_overlap)
    ok_g21 = (
        f_bot['state'] == 'BLOCKED' and n_bot == 0 and ad_bot.submit_calls == 0
        and f_inf['state'] == 'BLOCKED' and r_inf.get('preempt_code') == 'room_concurrent_submit_in_flight' and n_inf == 0 and ad_inf.submit_calls == 0
        and f_ovl['state'] == 'BLOCKED' and r_ovl.get('preempt_code') == 'overlapping_trigger_already_executed' and n_ovl == 0 and ad_ovl.submit_calls == 0
    )
    record('G21', 'Build 4030 S0-01: 提交前原子事务拦截机器人变更、同会话并发SUBMITTING及重叠触发事件(0提交)', ok_g21,
           f"bot={f_bot['state']}/{n_bot}, inf={r_inf.get('preempt_code')}/{n_inf}, ovl={r_ovl.get('preempt_code')}/{n_ovl}")

    # ── G22 (Build 4030 S0-01): OUTCOME_UNKNOWN & DELIVERY_UNVERIFIED count toward persistent rate limits ──
    db22, _ = _make_db(td, 'g22_rl.sqlite3')
    try:
        RP.save_global_execution_policy(db22, {'rate_limits': {'room_min_interval_sec': 60, 'room_10m_max': 2, 'group_10m_max': 2, 'global_hour_max': 20, 'global_day_max': 100}})
        t22 = time.time()
        with db22:
            db22.execute(
                """INSERT INTO reply_execution_attempts(task_id, platform, account_id, room_id, attempt_no, action_kind, is_simulated, outcome, created_at_ts)
                   VALUES ('RT-u1', 'dingtalk', 'default', 1, 1, 'simulate_send', 1, 'outcome_unknown', ?)""",
                (t22 - 15.0,),
            )
        rl_u = SG.check_persistent_rate_limits(db22, room_id=1, room_kind='direct', now_ts=t22)
        with db22:
            db22.execute(
                """INSERT INTO reply_execution_attempts(task_id, platform, account_id, room_id, attempt_no, action_kind, is_simulated, outcome, created_at_ts)
                   VALUES ('RT-d1', 'dingtalk', 'default', 1, 1, 'simulate_send', 1, 'delivery_unverified', ?)""",
                (t22 - 120.0,),
            )
        rl_10m = SG.check_persistent_rate_limits(db22, room_id=1, room_kind='direct', now_ts=t22 + 90.0)
        ok_g22 = (rl_u['limited'] and rl_u['code'] == 'rate_limit_room_min_interval'
                  and not rl_10m['limited'] and rl_10m['counts']['global_hour']==2 and rl_10m['counts']['global_day']==2)
        record('G22', 'Build 4030 S0-01: OUTCOME_UNKNOWN与DELIVERY_UNVERIFIED均计入持久限频防止盲目连发', ok_g22,
               f"min_int={rl_u['code']}, 10m={rl_10m['code']}")
    finally:
        db22.close()

    # ── G23 (Build 4030 S0-02): Mid-countdown immediate interruption for IME composing, window minimized & room auth revoked ──
    db23a, _ = _make_db(td, 'g23_ime.sqlite3')
    db23b, _ = _make_db(td, 'g23_min.sqlite3')
    db23c, _ = _make_db(td, 'g23_rev.sqlite3')
    try:
        t23 = time.time()
        for dbx in (db23a, db23b, db23c):
            _add_ev(dbx, 1, 1, 11, 'other', '请问一下排期表确认了吗？', 1, sent_at='__NOW__')
            DE.decide_for_room(dbx, 1, target_event_ids=[1], now_ts=t23, enforce_wait_window=False, persist=True)
            r0 = RE.run_simulated_execution(dbx, room_id=1, trigger_event_ids=[1], defer_countdown=True, now_ts=t23)
            assert r0['state'] == 'COUNTDOWN'
        # Mid-countdown at t23 + 3s (< countdown_until = t23 + 10s!)
        RE.advance_countdown_tasks(db23a, now_ts=t23 + 3.0, live_health=_verified_health(1, now_ts=t23 + 3.0, ime_composing=True, input_state='ime_composing'))
        RE.advance_countdown_tasks(db23b, now_ts=t23 + 3.0, live_health=_verified_health(1, now_ts=t23 + 3.0, window_state='minimized', window_minimized=True))
        RP.set_room_execution_policy(db23c, 1, mode='never_auto_reply', room_kind='direct')
        RE.advance_countdown_tasks(db23c, now_ts=t23 + 3.0, live_health=_verified_health(1, now_ts=t23 + 3.0))
        st_a = db23a.execute("SELECT state FROM reply_execution_tasks LIMIT 1").fetchone()[0]
        st_b = db23b.execute("SELECT state FROM reply_execution_tasks LIMIT 1").fetchone()[0]
        st_c = db23c.execute("SELECT state FROM reply_execution_tasks LIMIT 1").fetchone()[0]
        ok_g23 = (st_a == 'CANCELLED' and st_b == 'CANCELLED' and st_c in ('REVIEW_REQUIRED', 'BLOCKED', 'CANCELLED'))
        record('G23', 'Build 4030 S0-02: 倒计时中途输入法编辑/窗口最小化/撤销授权立即中断无需等待倒计时结束', ok_g23,
               f"ime={st_a}, min={st_b}, revoke={st_c}")
    finally:
        db23a.close(); db23b.close(); db23c.close()

    # ── G24 (Build 4030 S0-03): Strict <=10s execution freshness & stale window_probe_ts fail-closed ──
    db24, _ = _make_db(td, 'g24_fresh.sqlite3')
    try:
        _add_ev(db24, 1, 1, 11, 'other', '请问一下进展顺利吗？', 1, sent_at='__NOW__')
        t24 = time.time()
        # 15s old heartbeat: passive UI (for_execution=False) still fresh (<30s), execution (for_execution=True) MUST fail closed (>10s)!
        h_15s = _verified_health(1, now_ts=t24 - 15.0)
        st_ui = SS.DingTalkAdapter(db=db24, health_dict=h_15s).collect_readonly_window_state(db=db24, health_dict=h_15s, now_ts=t24, for_execution=False)
        st_ex = SS.DingTalkAdapter(db=db24, health_dict=h_15s).collect_readonly_window_state(db=db24, health_dict=h_15s, now_ts=t24, for_execution=True)
        # Fresh heartbeat but stale window_probe_ts (14s old) -> execution MUST fail closed!
        h_wp_stale = _verified_health(1, now_ts=t24, window_probe_ts=t24 - 14.0)
        st_wp = SS.DingTalkAdapter(db=db24, health_dict=h_wp_stale).collect_readonly_window_state(db=db24, health_dict=h_wp_stale, now_ts=t24, for_execution=True)
        r24 = RE.run_simulated_execution(db24, room_id=1, trigger_event_ids=[1], defer_countdown=False, live_health=h_wp_stale, now_ts=t24)
        ok_g24 = (
            st_ui['health_fresh'] and (not st_ex['health_fresh']) and (not st_ex['bottom_evidence_trusted'])
            and (not st_wp['health_fresh']) and (not r24['ok']) and _sim_send_count(db24, r24['task']['task_id']) == 0
        )
        record('G24', 'Build 4030 S0-03: 执行前强制<=10s心跳与window_probe新鲜度校验，陈旧遥测严格拒发', ok_g24,
               f"ui_fresh={st_ui['health_fresh']}, ex_fresh={st_ex['health_fresh']}, wp_stale_fresh={st_wp['health_fresh']}, exec={r24['state']}")
    finally:
        db24.close()

    # ── G25 (Build 4030 S0-02): Read-only DB protection on set_room_takeover_execution ──
    db25, p25 = _make_db(td, 'g25_ro.sqlite3')
    db25.close()
    con_ro = sqlite3.connect(f'file:{p25}?mode=ro', uri=True)
    con_ro.execute('PRAGMA query_only=ON')
    try:
        r_tk_ro = RE.set_room_takeover_execution(con_ro, 1, mode='15m')
        ok_g25 = (not r_tk_ro['ok']) and r_tk_ro.get('error_code') == 'db_read_only'
        record('G25', 'Build 4030 S0-02: 只读数据库下会话接管接口明确返回db_read_only不抛异常不误报成功', ok_g25,
               f"ok={r_tk_ro['ok']}, code={r_tk_ro.get('error_code')}")
    finally:
        con_ro.close()

    # ── G26 (Build 4030 S0-04): evaluate_phase5_readiness 10-gate audit (pass vs fail-closed) ──
    db26, _ = _make_db(td, 'g26_p5.sqlite3')
    try:
        import plistlib
        _add_ev(db26, 1, 1, 11, 'other', '请问一下测试目录发了吗？', 1, sent_at='__NOW__')
        t26 = time.time()
        BGS.confirm_account_binding(db26, account_id='default', self_label='本人测试', source='user_confirmed_binding')
        h26 = _verified_health(1, now_ts=t26, code_build_version=RP.EXECUTION_BUILD_VERSION)
        # First complete 1 SIMULATED task
        r26 = RE.run_simulated_execution(db26, room_id=1, trigger_event_ids=[1], defer_countdown=False, live_health=h26, now_ts=t26)
        assert r26['state'] == 'SIMULATED'
        # Create matching mock Info.plist
        pl_p = Path(td) / 'Info4031.plist'
        pl_p.write_bytes(plistlib.dumps({'CFBundleVersion': RP.EXECUTION_BUILD_VERSION, 'CFBundleIdentifier': 'app.replypilot.desktop'}))
        # While room 1 is still authorized -> zero_stale_room_auth MUST fail!
        rd_before = RE.evaluate_phase5_readiness(db26, health_dict=h26, app_plist_path=pl_p, now_ts=t26)
        # Revoke room 1 temporary auth -> ALL 10/10 gates MUST pass!
        RP.set_room_execution_policy(db26, 1, mode='inherit_global', room_kind='direct')
        rd_after = RE.evaluate_phase5_readiness(db26, health_dict=h26, app_plist_path=pl_p, now_ts=t26)
        # Inject PII key -> diagnostic_zero_pii MUST fail!
        h26_pii = dict(h26, current_room_title='泄露群名')
        rd_pii = RE.evaluate_phase5_readiness(db26, health_dict=h26_pii, app_plist_path=pl_p, now_ts=t26)
        ok_g26 = (
            (not rd_before['ready_for_phase5_entry']) and rd_before['passed'] == 9
            and rd_after['ready_for_phase5_entry'] and rd_after['passed'] == 10 and rd_after['total'] == 10
            and (not rd_after['real_auto_send_enabled'])
            and (not rd_pii['ready_for_phase5_entry'])
        )
        record('G26', 'Build 4030 S0-04: 第五阶段受控真实发送10项准入审计精准拦截残留授权/PII泄露并在就绪时10/10通过', ok_g26,
               f"before={rd_before['passed']}/10, after={rd_after['passed']}/10, pii={rd_pii['passed']}/10")
    finally:
        db26.close()

    # ── G27 (Build 4030 P0-01): Last-ms pending_work VIEW (first_seen), live sync_gaps, incomplete session_sync_batches & real DB pending classification ──
    def _mut_pending(c2, _t):
        with c2:
            c2.execute("INSERT INTO pending(room, batch) VALUES (1, ?)", (json.dumps([[None, 'other', '测试同事甲', '新增待定位消息', None]], ensure_ascii=False),))
            c2.execute("INSERT INTO pending_meta(room, batch, status, reason) VALUES (1, ?, 'waiting_anchor', 'no_unique_historical_overlap')", (json.dumps([[None, 'other', '测试同事甲', '新增待定位消息', None]], ensure_ascii=False),))
    r_pw, f_pw, n_pw, ad_pw = _run_race_scenario(td, 'g27_pw.sqlite3', _mut_pending)

    def _mut_gap(c2, _t):
        with c2:
            c2.execute("CREATE TABLE IF NOT EXISTS sync_gaps(id INTEGER PRIMARY KEY, room INTEGER, room_hash TEXT, started_at REAL NOT NULL, last_trusted_position INTEGER, last_trusted_event_id INTEGER, last_trusted_key TEXT, state TEXT NOT NULL DEFAULT 'open', reason TEXT, evidence TEXT, resolved_at REAL, updated_at REAL)")
            c2.execute("INSERT INTO sync_gaps(id, room, started_at, last_trusted_position, state, reason) VALUES (1, 1, ?, 1, 'open', 'live_gap_before_submit')", (time.time(),))
    r_gp, f_gp, n_gp, ad_gp = _run_race_scenario(td, 'g27_gap.sqlite3', _mut_gap)

    def _mut_sb(c2, _t):
        with c2:
            c2.execute("CREATE TABLE IF NOT EXISTS session_sync_batches(id INTEGER PRIMARY KEY, room_id INTEGER, room_hash TEXT, title TEXT, batch_state TEXT)")
            c2.execute("INSERT INTO session_sync_batches(id, room_id, room_hash, title, batch_state) VALUES (1, 1, 'h1', 't1', 'open')")
    r_sb, f_sb, n_sb, ad_sb = _run_race_scenario(td, 'g27_sb.sqlite3', _mut_sb)

    # Also verify pending_meta real status classification (ambiguous/partial/waiting_anchor/time_anchor)
    db27c, _ = _make_db(td, 'g27_cls.sqlite3')
    try:
        with db27c:
            for idx, (st_v, rsn_v) in enumerate([
                ('ambiguous', 'single_row_position_ambiguous'),
                ('ambiguous', 'single_row_position_ambiguous'),
                ('partial', 'edge_or_split_fragment'),
                ('waiting_anchor', 'no_unique_historical_overlap'),
                ('waiting_anchor', 'ui_toolbar_and_mention_fragments'),
                ('waiting_anchor', 'possible_split_of_event_35'),
                ('waiting_anchor', 'no_unique_historical_overlap'),
                ('time_anchor', 'all_rows_time_labels'),
            ], start=1):
                b = json.dumps([[None, 'other', '', f'p{idx}', None]])
                db27c.execute("INSERT INTO pending(room, batch) VALUES (1, ?)", (b,))
                db27c.execute("INSERT INTO pending_meta(room, batch, status, reason) VALUES (1, ?, ?, ?)", (b, st_v, rsn_v))
        cls27 = RE.classify_pending_and_gaps(db27c)
        sc27 = cls27.get('pending_status_counts') or {}
    finally:
        db27c.close()

    ok_g27 = (
        f_pw['state'] == 'REVIEW_REQUIRED' and r_pw.get('preempt_code') == 'new_pending_messages_affecting_tail' and n_pw == 0 and ad_pw.submit_calls == 0
        and f_gp['state'] == 'REVIEW_REQUIRED' and r_gp.get('preempt_code') == 'live_sync_gap_open' and n_gp == 0 and ad_gp.submit_calls == 0
        and f_sb['state'] == 'REVIEW_REQUIRED' and r_sb.get('preempt_code') == 'incomplete_sync_batch_active' and n_sb == 0 and ad_sb.submit_calls == 0
        and sc27.get('ambiguous') == 2 and sc27.get('partial') == 1 and sc27.get('waiting_anchor') == 4 and sc27.get('time_anchor') == 1
    )
    record('G27', 'Build 4030 P0-01: 提交前事务拦截pending_work视图(first_seen)/实时sync_gaps/未完成同步批次且准确分类8批pending', ok_g27,
           f"pw={r_pw.get('preempt_code')}/{n_pw}, gap={r_gp.get('preempt_code')}/{n_gp}, sb={r_sb.get('preempt_code')}/{n_sb}, sc={sc27}")

    # ── G28 (Build 4030 P0-02): Global disable draft CANNOT be overridden by room OR contact local allow across ALL entry points ──
    db28, _ = _make_db(td, 'g28_glob.sqlite3')
    try:
        DE.save_global_policy(db28, {'enable_draft_suggestion': False})
        DE.save_room_policy(db28, 1, {'enable_draft_suggestion': True, 'auto_reply_candidate_allowed': True})
        DE.save_person_or_category_policy(db28, 'person', '2', {'enable_draft_suggestion': True, 'auto_reply_candidate_allowed': True})
        _add_ev(db28, 1, 1, 11, 'other', '请问一下测试排期确认了吗？', 1, sent_at='__NOW__')
        t28 = time.time()
        eff28 = DE.resolve_effective_policy(db28, room_id=1, person_id=2, room_kind='direct')
        auth28 = RP.evaluate_authorization(db28, room_id=1, person_id=2, room_kind='direct', risk_level='R1', eligibility_status='LIVE_CONFIRMED')
        ex28 = RE.run_simulated_execution(db28, room_id=1, trigger_event_ids=[1], defer_countdown=False, now_ts=t28)
        hits28 = {'n': 0}
        def _tr28(*a, **kw):
            hits28['n'] += 1
            return {'ok': True}
        aa28 = AA.analyze_and_draft(
            db28, room_id=1, selected_event_ids=[1],
            cloud_authorized={'approved': True, 'model': 'gpt-6.3-astra', 'base_url': 'https://api.wandapi.com/v1'},
            transport_fn=_tr28, use_mock=False, now_ts=t28,
        )
        ok_g28 = (
            (eff28['enable_draft_suggestion'] is False)
            and (not auth28['allow_draft']) and (not auth28['allow_simulated_execute'])
            and (not ex28['ok']) and ex28['state'] == 'BLOCKED' and _sim_send_count(db28, ex28['task']['task_id']) == 0
            and (not aa28['ok']) and hits28['n'] == 0
        )
        record('G28', 'Build 4030 P0-02: 全局禁止草稿绝不被会话或联系人局部允许覆盖(手工/模拟/上云全部0提交0网络)', ok_g28,
               f"eff_draft={eff28['enable_draft_suggestion']}, auth_draft={auth28['allow_draft']}, ex={ex28['state']}, aa_ok={aa28['ok']}, cloud={hits28['n']}")
    finally:
        db28.close()

    # ── G29 (Build 4030 P0-03a): Account re-verification detects DingTalk PID restart & binding expiry ──
    db29, _ = _make_db(td, 'g29_acct2.sqlite3')
    try:
        t29 = time.time()
        BGS.confirm_account_binding(db29, account_id='default', self_label='本人A', dingtalk_pid=12345, expires_after_sec=60.0)
        ev_same = BGS.resolve_real_account_evidence(db29, observed_self_label='本人A', observed_dingtalk_pid=12345, now_ts=t29 + 5.0)
        ev_pid = BGS.resolve_real_account_evidence(db29, observed_self_label='本人A', observed_dingtalk_pid=99999, now_ts=t29 + 5.0)
        ev_exp = BGS.resolve_real_account_evidence(db29, observed_self_label='本人A', observed_dingtalk_pid=12345, now_ts=t29 + 120.0)
        ok_g29 = (
            ev_same['account_verified']
            and (not ev_pid['account_verified']) and ev_pid['account_evidence_source'] == 'account_reconfirm_required_after_app_restart'
            and (not ev_exp['account_verified']) and ev_exp['account_evidence_source'] == 'account_binding_expired'
        )
        record('G29', 'Build 4030 P0-03: 钉钉重启(PID变更)或绑定过期自动失效要求重新确认账号', ok_g29,
               f"same={ev_same['account_verified']}, pid={ev_pid['account_evidence_source']}, exp={ev_exp['account_evidence_source']}")
    finally:
        db29.close()

    # ── G30 (Build 4030 P0-03b): Same-body historical Event 193 without message_key & scroll_cursor=None MUST NOT match Event 194! ──
    db30, _ = _make_db(td, 'g30_samebody.sqlite3')
    try:
        _add_ev(db30, 192, 1, 11, 'other', '前置普通消息', 23, sent_at='__NOW__')
        _add_ev(db30, 193, 1, 11, 'other', '好的收到', 24, sent_at='__NOW__')
        _add_ev(db30, 194, 1, 11, 'other', '好的收到', 25, sent_at='__NOW__')
        # Replay historical 193 with message_key stripped and scroll_cursor=None
        b_amb = BGS.verify_visible_chat_bottom(db30, 1, [[None, 'other', '测试同事甲', '好的收到', None]], scroll_cursor=None)
        # Multi-row sequence ending at 193 (192 -> 193) without key -> identifies 193 (behind 194) -> NOT trusted!
        b_193 = BGS.verify_visible_chat_bottom(db30, 1, [[None, 'other', '测试同事甲', '前置普通消息', None], [None, 'other', '测试同事甲', '好的收到', None]], scroll_cursor=0.98)
        # Stable message_key of 194 -> trusted!
        b_194 = BGS.verify_visible_chat_bottom(db30, 1, [['mkey_1_194', 'other', '测试同事甲', '好的收到', None]], scroll_cursor=None)
        ok_g30 = (
            (not b_amb['bottom_evidence_trusted']) and b_amb['visible_tail_event_id'] is None and b_amb['bottom_evidence_reason'] == 'ambiguous_same_body_tail'
            and (not b_193['bottom_evidence_trusted']) and b_193['visible_tail_event_id'] == 193
            and b_194['bottom_evidence_trusted'] and b_194['visible_tail_event_id'] == 194
        )
        record('G30', 'Build 4030 P0-03: 历史同文消息去key且无滚动条绝不误判为最新尾部(歧义阻断)，有稳定key精准匹配', ok_g30,
               f"amb=({b_amb['bottom_evidence_trusted']},{b_amb['visible_tail_event_id']},{b_amb['bottom_evidence_reason']}), 193={b_193['visible_tail_event_id']}/{b_193['bottom_evidence_trusted']}, 194={b_194['visible_tail_event_id']}/{b_194['bottom_evidence_trusted']}")
    finally:
        db30.close()

    # ── G31 (Build 4030 P0-04a): Missing decision_id (NULL) right before submit -> BLOCKED (0 submits)! ──
    r_nd, f_nd, n_nd, ad_nd = _run_race_scenario(
        td, 'g31_nodec.sqlite3',
        lambda c2, t_obj: c2.execute("UPDATE reply_execution_tasks SET decision_id=NULL WHERE task_id=?", (t_obj['task_id'],)) and c2.commit(),
    )
    ok_g31 = (not r_nd['ok']) and r_nd.get('preempt_code') == 'decision_id_missing' and f_nd['state'] == 'BLOCKED' and f_nd['attempt_count'] == 0 and n_nd == 0 and ad_nd.submit_calls == 0
    record('G31', 'Build 4030 P0-04: 提交前关联决策编号变为NULL严格阻断BLOCKED(0提交)', ok_g31,
           f"state={f_nd['state']}, code={r_nd.get('preempt_code')}, att={f_nd['attempt_count']}, sim={n_nd}")

    # ── G32 (Build 4030 P0-04b): input_state='unknown' (even with empty input_box_text) & ime_composing=None MUST block! ──
    db32a, _ = _make_db(td, 'g32_unk.sqlite3')
    db32b, _ = _make_db(td, 'g32_ime.sqlite3')
    try:
        t32 = time.time()
        _add_ev(db32a, 1, 1, 11, 'other', '请问排期表发了吗？', 1, sent_at='__NOW__')
        _add_ev(db32b, 1, 1, 11, 'other', '请问排期表发了吗？', 1, sent_at='__NOW__')
        h_unk32 = _verified_health(1, now_ts=t32, input_state='unknown', input_box_text='')
        h_unk32.pop('input_box_verified', None)
        h_unk32.pop('input_box_empty', None)
        st_unk32 = SS.DingTalkAdapter(db=db32a, health_dict=h_unk32).collect_readonly_window_state(db=db32a, health_dict=h_unk32, now_ts=t32, for_execution=True)
        r32a = RE.run_simulated_execution(db32a, room_id=1, trigger_event_ids=[1], defer_countdown=False, live_health=h_unk32, now_ts=t32)

        h_ime32 = _verified_health(1, now_ts=t32, ime_composing=None)
        r32b = RE.run_simulated_execution(db32b, room_id=1, trigger_event_ids=[1], defer_countdown=False, live_health=h_ime32, now_ts=t32)
        ok_g32 = (
            (not st_unk32['input_box_verified']) and (not st_unk32['input_box_empty'])
            and r32a['state'] == 'CANCELLED' and _sim_send_count(db32a, r32a['task']['task_id']) == 0
            and r32b['state'] == 'CANCELLED' and _sim_send_count(db32b, r32b['task']['task_id']) == 0
        )
        record('G32', 'Build 4030 P0-04: input_state=unknown与输入法组合状态未知(None)严格保守拒发(0提交)', ok_g32,
               f"unk_ver={st_unk32['input_box_verified']}, unk_exec={r32a['state']}, ime_none_exec={r32b['state']}")
    finally:
        db32a.close(); db32b.close()


def main():
    with tempfile.TemporaryDirectory(prefix='xinjian_p4r5_') as td:
        run_all(td)
    passed = sum(1 for r in RESULTS if r[2])
    failed = [r for r in RESULTS if not r[2]]
    print(f"\n=== Phase 4 Round 5 Verification Summary: {passed}/{len(RESULTS)} PASS, {len(failed)} FAIL ===")
    for r in failed:
        print(f"  FAILED: {r[0]} [{r[1]}] -> {r[3]}")
    sys.exit(0 if not failed else 1)


if __name__ == '__main__':
    main()

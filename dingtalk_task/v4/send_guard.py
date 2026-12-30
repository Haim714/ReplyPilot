#!/usr/bin/env python3
"""
Phase 4 Round 4 (P0-10, P0-11, P0-14): Pre-Send Final Revalidation, Secondary AI Output Risk Audit,
Anti-Bot-Loop Guard, and Persistent Restart-Safe Rate Limiter.
"""

import hashlib
import json
import re
import sqlite3
import time

import ai_context as AI
import amount_risk as AR
import decision_engine as DE
import reply_policy as RP


def _sg_acct(db, explicit=None):
    import account_guard as _ag
    return _ag.resolve_db_account_id(db, explicit, allow_legacy_default=False)


def compute_live_context_digest(db, room_id, trigger_event_ids, *, room_kind='', platform='dingtalk', account_id=None):
    """P0-04 (Build 4028): Deterministic fingerprint over the ACTUAL live included context messages
    (event_id, room, position, direction, author, person, body_hash), revisions count, and resolved
    context scope (`context_mode`, `allow_cross_room`). Any edit, deletion, exclusion, or backfill
    altering the context immediately produces a different `cv2:...` digest!"""
    account_id = _sg_acct(db, account_id)
    rid = int(room_id)
    eids = sorted({int(x) for x in (trigger_event_ids or [])})
    if not eids:
        return ''
    ctx_pol = RP.resolve_context_policy(db, room_id=rid, room_kind=room_kind, platform=platform, account_id=account_id)
    bundle = AI.assemble_ai_context(
        db, room_id=rid, target_event_id=eids[-1],
        mode=ctx_pol['ai_mode'], depth=ctx_pol['depth'],
        cross_room=ctx_pol['allow_cross_room'], desensitize=True,
    )
    inc_sig = []
    for x in (bundle.get('included') or []):
        bh = hashlib.sha256(str(x.get('desensitized_body') or x.get('body') or '').encode('utf-8')).hexdigest()[:12]
        inc_sig.append([
            int(x.get('event_id') or 0),
            int(x.get('room_id') or rid),
            x.get('position'),
            str(x.get('direction') or ''),
            x.get('author_id'),
            x.get('person_id'),
            bh,
        ])
    rev_cnt = 0
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='revisions'").fetchone():
            rev_cnt = int(db.execute("SELECT count(*) FROM revisions WHERE room=?", (rid,)).fetchone()[0] or 0)
    except sqlite3.Error:
        pass
    mat = {
        'room': rid,
        'eids': eids,
        'mode': ctx_pol['context_mode'],
        'cross': bool(ctx_pol['allow_cross_room']),
        'rev': rev_cnt,
        'inc': inc_sig,
    }
    return 'cv2:' + hashlib.sha256(json.dumps(mat, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()[:20]

# ── P0-14: Bot / System / Auto-Responder Hard Block Patterns ──

BOT_OR_SYSTEM_LABEL_RE = re.compile(
    r'(?:机器人|群助手|审批通知|考勤打卡|打卡提醒|系统通知|钉钉小蜜|钉钉助手|自动回复|自动应答|通知助手|日程助手|日志助手|公告助手|bot\b)',
    re.I,
)
BOT_OR_SYSTEM_BODY_RE = re.compile(
    r'(?:撤回了一条消息|已读|群公告|审批已通过|审批待处理|打卡成功|打卡提醒|系统维护通知|自动回复[:：]|\[自动回复\]|我正在休假|本人目前不在电脑旁)',
)


def check_bot_and_loop_guard(db, *, room_id, person_id=None, speaker_label='', sender_type='', trigger_events=None):
    """P0-14: Strictly block bots, system notices, group assistants, approval/attendance notices,
    recall/read indicators, announcements, other auto-responders, self messages & self-echoes."""
    evs = list(trigger_events or [])
    if sender_type in ('bot', 'system', 'self'):
        return {'blocked': True, 'code': f'sender_type_{sender_type}', 'reason_zh': f'发言人类型为 {sender_type}，禁止自动回复'}
    if BOT_OR_SYSTEM_LABEL_RE.search(str(speaker_label or '')):
        return {'blocked': True, 'code': 'bot_or_assistant_label', 'reason_zh': '对方为机器人、群助手或系统通知账号，禁止自动回复'}
    if person_id is not None:
        if int(person_id) == 1:
            return {'blocked': True, 'code': 'self_person_echo', 'reason_zh': '本人消息或回显消息，禁止自我循环回复'}
        try:
            r = db.execute(
                "SELECT coalesce(cp.relation_type,''), coalesce(p.display_name, p.name, '') FROM people p LEFT JOIN contact_profiles cp ON cp.person_id=p.id WHERE p.id=?",
                (int(person_id),),
            ).fetchone()
            if r and (r[0] == '机器人' or BOT_OR_SYSTEM_LABEL_RE.search(str(r[1] or ''))):
                return {'blocked': True, 'code': 'bot_person_profile', 'reason_zh': '联系人档案标记为机器人，严禁自动回复'}
        except sqlite3.Error:
            pass

    for e in evs:
        if e.get('direction') != 'other':
            return {'blocked': True, 'code': 'non_peer_direction', 'reason_zh': '触发消息非对方真人来信（本人或系统方向），禁止自动回复'}
        body = str(e.get('body') or '').strip()
        if BOT_OR_SYSTEM_BODY_RE.search(body):
            return {'blocked': True, 'code': 'system_or_autoresponder_body', 'reason_zh': '消息属于撤回/已读/审批/打卡/公告或其他自动应答内容，禁止自动回复'}

    # Check consecutive auto-replies without genuine new human content (loop protection)
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_execution_tasks'").fetchone():
            last_exec = db.execute(
                """SELECT trigger_event_ids_json, draft_text_safe FROM reply_execution_tasks
                   WHERE room_id=? AND state IN ('SIMULATED','SUBMITTED','ECHO_CONFIRMED')
                   ORDER BY id DESC LIMIT 1""",
                (int(room_id),),
            ).fetchone()
            if last_exec:
                prev_eids = set(json.loads(last_exec[0] or '[]'))
                cur_eids = {int(e['event_id']) for e in evs if e.get('event_id') is not None}
                if cur_eids and cur_eids.issubset(prev_eids):
                    return {'blocked': True, 'code': 'no_new_human_content', 'reason_zh': '缺少新的有效真人来信内容，禁止连续自动回复'}
                # Detect echo of our own previous simulated/sent reply body
                prev_reply = str(last_exec[1] or '').strip()
                if prev_reply and any(str(e.get('body') or '').strip() == prev_reply for e in evs):
                    return {'blocked': True, 'code': 'self_reply_echo_loop', 'reason_zh': '检测到与上一次回复完全相同的回显/循环内容，已阻断防循环'}
    except (sqlite3.Error, ValueError):
        pass

    return {'blocked': False, 'code': None, 'reason_zh': ''}


def check_persistent_rate_limits(db, *, room_id, room_kind='direct', platform='dingtalk', account_id=None, now_ts=None):
    """P0-14: Persistent DB-backed rate limits surviving restarts (NEVER reset by restart!).
    Checks:
      - Same room min interval (default 60s)
      - No rolling count cap for direct conversations
      - Single group 10m max (default 2)
      - Global hourly max (default 20)
      - Global daily max (default 100)"""
    account_id = _sg_acct(db, account_id)
    ts = float(now_ts if now_ts is not None else time.time())
    gpol = RP.get_global_execution_policy(db, platform=platform, account_id=account_id)
    rl = gpol.get('rate_limits') or {}
    min_int = float(rl.get('room_min_interval_sec', 60))
    group_10m_max = int(rl.get('group_10m_max', 2))
    hour_max = int(rl.get('global_hour_max', 20))
    day_max = int(rl.get('global_day_max', 100))

    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_execution_attempts'").fetchone():
            return {'limited': False, 'code': None, 'reason_zh': '', 'counts': {}}
        rid = int(room_id)
        last_room = db.execute(
            """SELECT max(created_at_ts) FROM reply_execution_attempts
               WHERE platform=? AND account_id=? AND room_id=?
                 AND outcome IN ('simulated_ok','submitted','echo_confirmed','outcome_unknown','delivery_unverified')""",
            (platform, account_id, rid),
        ).fetchone()[0]
        if last_room is not None and (ts - float(last_room)) < min_int:
            return {
                'limited': True, 'code': 'rate_limit_room_min_interval',
                'reason_zh': f'同一会话距上次自动回复仅 {int(ts - float(last_room))} 秒（最短间隔 {int(min_int)} 秒），已转为人工待办',
                'counts': {'since_last_sec': round(ts - float(last_room), 1)},
            }

        cnt_room_10m = int(db.execute(
            """SELECT count(*) FROM reply_execution_attempts
               WHERE platform=? AND account_id=? AND room_id=?
                 AND outcome IN ('simulated_ok','submitted','echo_confirmed','outcome_unknown','delivery_unverified')
                 AND created_at_ts >= ?""",
            (platform, account_id, rid, ts - 600.0),
        ).fetchone()[0] or 0)
        if room_kind != 'direct' and cnt_room_10m >= group_10m_max:
            return {
                'limited': True, 'code': 'rate_limit_group_10m',
                'reason_zh': f"该群聊 10 分钟内自动回复已达上限（{cnt_room_10m}/{group_10m_max} 次），转为人工待办",
                'counts': {'room_10m': cnt_room_10m, 'cap': group_10m_max},
            }

        cnt_hour = int(db.execute(
            """SELECT count(*) FROM reply_execution_attempts
               WHERE platform=? AND account_id=?
                 AND outcome IN ('simulated_ok','submitted','echo_confirmed','outcome_unknown','delivery_unverified')
                 AND created_at_ts >= ?""",
            (platform, account_id, ts - 3600.0),
        ).fetchone()[0] or 0)
        if cnt_hour >= hour_max:
            return {
                'limited': True, 'code': 'rate_limit_global_hour',
                'reason_zh': f'全局每小时自动回复已达上限（{cnt_hour}/{hour_max} 次），转为人工待办',
                'counts': {'global_hour': cnt_hour, 'cap': hour_max},
            }

        cnt_day = int(db.execute(
            """SELECT count(*) FROM reply_execution_attempts
               WHERE platform=? AND account_id=?
                 AND outcome IN ('simulated_ok','submitted','echo_confirmed','outcome_unknown','delivery_unverified')
                 AND created_at_ts >= ?""",
            (platform, account_id, ts - 86400.0),
        ).fetchone()[0] or 0)
        if cnt_day >= day_max:
            return {
                'limited': True, 'code': 'rate_limit_global_day',
                'reason_zh': f'全局每日自动回复已达上限（{cnt_day}/{day_max} 次），转为人工待办',
                'counts': {'global_day': cnt_day, 'cap': day_max},
            }

        return {'limited': False, 'code': None, 'reason_zh': '', 'counts': {'room_10m': cnt_room_10m, 'global_hour': cnt_hour, 'global_day': cnt_day}}
    except sqlite3.Error as e:
        return {'limited': True, 'code': 'rate_limit_db_error', 'reason_zh': f'限频状态读取异常（{type(e).__name__}），安全暂停自动执行', 'counts': {}}


def audit_reply_content(reply_text, *, source_risk_level='R1', confirmed_facts=None, other_room_markers=None):
    """P0-11: Wrapper around unified `amount_risk.audit_ai_reply_output()`."""
    return AR.audit_ai_reply_output(
        reply_text,
        source_risk_level=source_risk_level,
        confirmed_facts=confirmed_facts,
        other_room_markers=other_room_markers,
    )


def run_preflight_revalidation(
    db, task, *, adapter_state=None, now_ts=None, other_room_markers=None,
):
    """P0-10: Comprehensive 4-Pillar Final Pre-Send Revalidation right before execution.
    Checks ALL 4 pillars:
      1. Identity (platform, account, room_id, room_kind, speaker, authorization target, no homonymous conflict)
      2. Message (trigger events still exist, not recalled/modified, not expired, no new peer messages,
                  user hasn't replied, not in history browse mode, trusted bottom evidence present)
      3. User State (not typing, input box empty, no takeover, no emergency stop, policy still allows,
                     user did not switch room, not paused, within work-hours / not DND)
      4. AI Content (draft valid, context & draft version match, secondary output risk audit passed,
                     no cross-room leak, no unauthorized business promises)

    Returns:
      {
        'ok': bool,
        'next_state': 'READY_TO_EXECUTE' | 'CANCELLED' | 'EXPIRED' | 'BLOCKED' | 'REVIEW_REQUIRED' | 'MANUAL_TAKEOVER',
        'failed_checks': list[dict],
        'reason_zh': str,
        'output_audit': dict | None,
      }
    """
    ts = float(now_ts if now_ts is not None else time.time())
    st = dict(adapter_state or {})
    failed = []

    def _fail(pillar, code, next_st, why):
        failed.append({'pillar': pillar, 'code': code, 'next_state': next_st, 'reason_zh': why})

    rid = int(task['room_id'])
    pid = task.get('person_id')
    sp_aid = task.get('speaker_identity_id')
    plat = str(task.get('platform') or 'dingtalk')
    acct = _sg_acct(db, task.get('account_id'))
    trig_ids = [int(x) for x in (task.get('trigger_event_ids') or [])]

    # ── Pillar 3a: Global Emergency Stop & Manual Takeover (checked FIRST!) ──
    gpol = RP.get_global_execution_policy(db, platform=plat, account_id=acct)
    if gpol.get('emergency_stop_active'):
        _fail('user_state', 'emergency_stop_active', 'CANCELLED', f"全局紧急停止已触发（{gpol.get('emergency_stop_reason') or '用户停止'}），取消执行")

    tk = DE.get_active_takeover(db, room_id=rid, person_id=pid, now_ts=ts)
    if tk:
        _fail('user_state', 'manual_takeover_active', 'MANUAL_TAKEOVER', f"当前会话或联系人处于本人接管中（{tk.get('mode')}），停止自动执行")

    # ── Pillar 1: Identity Verification (P0-03 Build 4028: Fail-CLOSED when real DingTalk evidence is missing!) ──
    if st.get('platform') and str(st['platform']) != plat:
        _fail('identity', 'platform_mismatch', 'CANCELLED', '当前平台与原任务平台不一致，禁止发送')
    if st.get('readonly_checked'):
        if str(st.get('account_evidence_source') or '') in ('account_changed_reconfirm_required', 'account_reconfirm_required_after_app_restart', 'account_binding_expired'):
            _fail('identity', 'account_changed', 'BLOCKED', '检测到当前登录账号可能已切换、钉钉重启或绑定过期，需重新确认账号后方可继续')
        elif (not st.get('account_verified')) or (not str(st.get('account_id') or '').strip()):
            _fail('identity', 'real_account_unverified', 'BLOCKED', '需要人工确认：无法核实当前登录账号，禁止自动执行')
        if st.get('window_bound') is False:
            _fail('identity', 'multi_window_unbound', 'CANCELLED', '检测到多个聊天窗口且未绑定唯一目标窗口，禁止自动执行')
        if (not st.get('session_evidence_verified')) or st.get('active_room_id') is None:
            _fail('identity', 'real_session_unverified', 'CANCELLED', '缺少可信真实钉钉当前会话证据，禁止盲目执行')
        if st.get('ime_composing') is True:
            _fail('user_state', 'ime_composing', 'CANCELLED', '检测到用户正在使用输入法编辑，禁止打断或自动执行')
        if not st.get('input_box_verified'):
            _fail('user_state', 'real_input_box_unverified', 'CANCELLED', '未能只读核实真实钉钉输入框状态，禁止覆盖或执行')
        if not st.get('bottom_evidence_trusted'):
            _fail('message', 'bottom_evidence_missing', 'CANCELLED', '已暂停自动执行：缺少真实钉钉聊天底部证据或正在浏览历史消息')
    if st.get('account_id') and str(st['account_id']) != acct:
        _fail('identity', 'account_changed', 'CANCELLED', '当前登录账号已发生变化，禁止跨账号发送')
    if st.get('dingtalk_running') is False:
        _fail('identity', 'dingtalk_exited', 'CANCELLED', '钉钉已退出，无法核实会话，已取消执行')
    if st.get('accessibility_trusted') is False:
        _fail('identity', 'accessibility_unavailable', 'BLOCKED', '辅助功能权限不可用，禁止盲目发送')
    if st.get('external_disk_ok') is False:
        _fail('identity', 'external_disk_disconnected', 'BLOCKED', '外接磁盘不可访问，禁止无记录执行')
    if st.get('network_ok') is False:
        _fail('identity', 'network_disconnected', 'FAILED', '网络已断开，无法安全执行')

    c_row = db.execute(
        "SELECT id, title, kind, platform, account_id, coalesce(identity_status,'confirmed') FROM conversations WHERE id=?",
        (rid,),
    ).fetchone()
    if not c_row:
        _fail('identity', 'room_missing', 'CANCELLED', '目标会话在数据库中不存在')
        rk = 'unknown'
    else:
        rk = str(c_row[2] or 'unknown')
        if str(c_row[3] or 'dingtalk') != plat or str(c_row[4] or '') != acct:
            _fail('identity', 'room_platform_account_mismatch', 'CANCELLED', '会话归属平台或账号已变化')
        if str(c_row[5] or '') in ('conflict', 'unconfirmed'):
            _fail('identity', 'room_homonymous_conflict', 'BLOCKED', '会话存在同名冲突或未核实身份，禁止自动发送')
        if task.get('room_kind') and rk != str(task['room_kind']):
            _fail('identity', 'room_kind_changed', 'REVIEW_REQUIRED', f"会话类型已从 {task['room_kind']} 变为 {rk}，转为人工审核")

    if st.get('active_room_id') is not None and int(st['active_room_id']) != rid:
        _fail('user_state', 'user_switched_room', 'CANCELLED', '用户已切换到其他会话，严禁强行切回或错发会话')
    if st.get('window_minimized') is True:
        _fail('user_state', 'window_minimized', 'CANCELLED', '钉钉窗口已最小化，无法核实当前会话，已取消执行')

    # Verify speaker identity still matches original decision
    if trig_ids:
        ph = ','.join('?' for _ in trig_ids)
        ev_rows = db.execute(
            f"""SELECT e.id, e.direction, e.body, e.position, e.author, coalesce(l.person_id, i.person), coalesce(e.source,'live'), coalesce(e.eligible,1)
                FROM events e
                LEFT JOIN identities i ON i.id=e.author
                LEFT JOIN identity_links l ON l.identity_id=e.author
                WHERE e.room=? AND e.id IN ({ph})""",
            [rid] + trig_ids,
        ).fetchall()
        ctx_ids = {
            int(r[0]) for r in db.execute(f"SELECT id FROM context_events WHERE room=? AND id IN ({ph})", [rid] + trig_ids).fetchall()
        }
        if len(ev_rows) != len(trig_ids) or len(ctx_ids) != len(trig_ids):
            _fail('message', 'trigger_event_recalled_or_deleted', 'CANCELLED', '原始触发消息已被撤回、删除或失效，取消执行')
        else:
            # Check message content modification (message_version_digest)
            cur_mat = [(int(r[0]), str(r[1]), str(r[2] or ''), r[4], r[5], r[3]) for r in sorted(ev_rows, key=lambda x: x[0])]
            import hashlib
            cur_mdig = hashlib.sha256(json.dumps(cur_mat, ensure_ascii=False).encode('utf-8')).hexdigest()[:20]
            if task.get('message_version_digest') and cur_mdig != task['message_version_digest']:
                _fail('message', 'trigger_event_modified', 'CANCELLED', '原始触发消息正文或归属已被修改，原任务失效')
            if pid is not None and any(r[5] is not None and int(r[5]) != int(pid) for r in ev_rows):
                _fail('identity', 'speaker_person_changed', 'REVIEW_REQUIRED', '发言人身份已发生重新归属，转为人工审核')

    # ── Pillar 2: Message Freshness, New Incoming, Self Reply, History Browse & Bottom Evidence ──
    exp_ts = task.get('expires_at_ts')
    if exp_ts is not None and ts > float(exp_ts):
        _fail('message', 'task_expired', 'EXPIRED', '任务已超过自动回复最晚有效时间，不得继续执行')

    if st.get('in_history_browse_mode') is True:
        _fail('message', 'history_browse_mode', 'CANCELLED', '当前会话处于历史翻阅状态，禁止自动执行')
    if st.get('bottom_evidence_trusted') is False:
        _fail('message', 'bottom_evidence_missing', 'CANCELLED', '当前窗口缺少可信聊天底部证据，禁止自动执行')

    # Check if newer peer messages arrived for the SAME speaker OR if self replied to this task!
    if trig_ids:
        max_tid = max(trig_ids)
        room_evs = DE._fetch_room_context_events(db, rid, limit=30)
        trig_max_pos = max((e['position'] for e in room_evs if e['event_id'] in set(trig_ids) and e['position'] is not None), default=None)
        for e in room_evs:
            ep = e.get('position')
            is_newer = (ep is not None and trig_max_pos is not None and int(ep) > int(trig_max_pos)) or (int(e['event_id']) > max_tid and (ep is None or trig_max_pos is None or int(ep) > int(trig_max_pos)))
            if not is_newer:
                continue
            if e['direction'] == 'other':
                same_sp = (
                    (pid is not None and e.get('person_id') is not None and int(e['person_id']) == int(pid))
                    or (sp_aid is not None and e.get('author_id') is not None and int(e['author_id']) == int(sp_aid))
                )
                if same_sp:
                    # Only interrupt if it's NOT a distinct unrelated matter (same matter continuation/follow-up!)
                    trig_evs = [x for x in room_evs if x['event_id'] in set(trig_ids)]
                    if not (trig_evs and DE._are_distinct_matters(trig_evs, [e])):
                        _fail('message', 'new_peer_message_arrived', 'CANCELLED', '等待或倒计时期间对方发送了新的相关消息，原执行计划已取消')
                        break
            elif e['direction'] == 'self':
                tgt = DE._resolve_self_reply_target_persons(db, rid, rk, e, room_evs)
                if not tgt.get('ambiguous'):
                    t_dids = tgt.get('target_decision_ids') or set()
                    t_pids = tgt.get('target_person_ids') or set()
                    t_aids = tgt.get('target_author_ids') or set()
                    dec_id = task.get('decision_id')
                    if (dec_id is not None and int(dec_id) in t_dids) or (not t_dids and ((pid is not None and int(pid) in t_pids) or (sp_aid is not None and int(sp_aid) in t_aids))):
                        _fail('message', 'user_already_replied', 'CANCELLED', '检测到用户本人已回复该事项，立即取消自动执行')
                        break

    # ── Pillar 3b: User Typing, Input Box, Authorization & Work Hours ──
    if st.get('user_typing') is True:
        _fail('user_state', 'user_is_typing', 'CANCELLED', '检测到用户正在输入，严禁打断或自动发送')
    if st.get('input_box_empty') is False or bool(str(st.get('input_box_text') or '').strip()):
        _fail('user_state', 'input_box_not_empty', 'CANCELLED', '钉钉输入框已有用户编辑内容，严禁覆盖或自动发送')

    # Re-check authorization policy (catches policy changes, pauses, DND!)
    auth = RP.evaluate_authorization(
        db, room_id=rid, person_id=pid, room_kind=rk,
        risk_level=str(task.get('risk_level') or 'R1'),
        eligibility_status=str(task.get('eligibility_status') or 'LIVE_CONFIRMED'),
        platform=plat, account_id=acct, now_ts=ts,
    )
    if not auth['allow_sim_auto_execute']:
        nxt = 'BLOCKED' if auth['blocked'] else 'REVIEW_REQUIRED'
        _fail('user_state', f"policy_denied:{auth.get('blocking_layer') or 'policy'}", nxt, auth['reason_zh'])
    if task.get('policy_version') and auth['policy_version'] != task['policy_version']:
        # If policy changed in a way that still permits, that's fine; if not, caught above; record check only if downgraded
        pass

    # Work-hours / DND re-check via decision_engine
    de_pol = DE.resolve_effective_policy(db, room_id=rid, person_id=pid, room_kind=rk, platform=plat, account_id=acct)
    wh = DE.evaluate_work_hours_state(de_pol, now_ts=ts)
    if not wh.get('in_work_hours', True):
        _fail('user_state', f"off_hours_dnd:{wh.get('mode')}", 'REVIEW_REQUIRED', wh.get('reason') or '当前处于非工作/免打扰时段，暂停自动执行')

    # ── Pillar 4: AI Content Validity, Version Consistency & Secondary Output Risk Audit ──
    draft_text = str(task.get('draft_text') or task.get('draft_text_safe') or '').strip()
    if not draft_text:
        _fail('ai_content', 'empty_draft', 'REVIEW_REQUIRED', '回复草稿为空，禁止执行')

    if task.get('draft_invalidated'):
        _fail('ai_content', 'draft_invalidated', 'CANCELLED', '回复草稿已失效，严禁继续执行')

    if st.get('expected_context_version') and task.get('context_version') and str(st['expected_context_version']) != str(task['context_version']):
        _fail('ai_content', 'context_version_mismatch', 'CANCELLED', '上下文版本已变化，原草稿已失效')
    if st.get('expected_draft_version') and task.get('draft_version_digest') and str(st['expected_draft_version']) != str(task['draft_version_digest']):
        _fail('ai_content', 'draft_version_mismatch', 'CANCELLED', '草稿版本已变化，取消执行')

    # P0-04 (Build 4028): ALWAYS recompute actual LIVE context content digest & actual draft body hash!
    t_ctx_ver = str(task.get('context_version') or '')
    if t_ctx_ver.startswith('cv2:') and trig_ids:
        try:
            live_cv = compute_live_context_digest(db, rid, trig_ids, room_kind=rk, platform=plat, account_id=acct)
            if live_cv and live_cv != t_ctx_ver:
                _fail('ai_content', 'context_content_changed', 'CANCELLED', '上下文实际内容已发生变化，原草稿自动失效并取消执行')
        except Exception:
            _fail('ai_content', 'context_reverify_error', 'CANCELLED', '无法复核上下文内容一致性，原草稿作废')

    t_draft_hash = str(task.get('draft_body_hash') or '')
    if t_draft_hash and draft_text:
        actual_d_hash = hashlib.sha256(draft_text.encode('utf-8')).hexdigest()[:16]
        if actual_d_hash != t_draft_hash:
            _fail('ai_content', 'draft_content_changed', 'CANCELLED', '草稿实际内容与已审核版本不一致，自动失效并取消执行')
    t_did = str(task.get('draft_id') or '').strip()
    if t_did.isdigit():
        try:
            drow = db.execute(
                "SELECT validity_state, coalesce(edited_text, original_text, '') FROM ai_reply_drafts WHERE id=?",
                (int(t_did),),
            ).fetchone()
            if not drow or str(drow[0] or '') != 'valid':
                _fail('ai_content', 'bound_draft_invalidated', 'CANCELLED', '关联草稿已失效或被放弃，取消执行')
            elif t_draft_hash and hashlib.sha256(str(drow[1] or '').encode('utf-8')).hexdigest()[:16] != t_draft_hash:
                _fail('ai_content', 'bound_draft_content_changed', 'CANCELLED', '关联草稿内容已被修改，原待执行任务自动失效')
        except sqlite3.Error:
            pass

    out_audit = audit_reply_content(
        draft_text,
        source_risk_level=str(task.get('risk_level') or 'R1'),
        confirmed_facts=st.get('confirmed_facts'),
        other_room_markers=other_room_markers,
    )
    if not out_audit['ok_for_auto_send']:
        nxt = 'BLOCKED' if out_audit['decision'] == 'block' else 'REVIEW_REQUIRED'
        _fail('ai_content', f"output_risk_{out_audit['final_risk_level'].lower()}", nxt, out_audit['reason_zh'])

    # Bot/loop & persistent rate limit re-check
    trig_evs_cur = [e for e in DE._fetch_room_context_events(db, rid, limit=30) if e['event_id'] in set(trig_ids)]
    bot_chk = check_bot_and_loop_guard(
        db, room_id=rid, person_id=pid,
        speaker_label=(trig_evs_cur[-1].get('speaker_label') if trig_evs_cur else ''),
        sender_type=(trig_evs_cur[-1].get('sender_type') if trig_evs_cur else ''),
        trigger_events=trig_evs_cur,
    )
    if bot_chk['blocked']:
        _fail('identity', bot_chk['code'], 'BLOCKED', bot_chk['reason_zh'])

    rl_chk = check_persistent_rate_limits(db, room_id=rid, room_kind=rk, platform=plat, account_id=acct, now_ts=ts)
    if rl_chk['limited']:
        _fail('user_state', rl_chk['code'], 'REVIEW_REQUIRED', rl_chk['reason_zh'])

    if failed:
        # Highest-severity transition priority: MANUAL_TAKEOVER > BLOCKED > EXPIRED > CANCELLED > FAILED > REVIEW_REQUIRED
        prio = {'MANUAL_TAKEOVER': 0, 'BLOCKED': 1, 'EXPIRED': 2, 'CANCELLED': 3, 'FAILED': 4, 'REVIEW_REQUIRED': 5}
        failed.sort(key=lambda x: prio.get(x['next_state'], 9))
        return {
            'ok': False,
            'next_state': failed[0]['next_state'],
            'failed_checks': failed,
            'reason_zh': '；'.join(x['reason_zh'] for x in failed),
            'output_audit': out_audit,
        }

    return {
        'ok': True,
        'next_state': 'READY_TO_EXECUTE',
        'failed_checks': [],
        'reason_zh': '身份、消息、用户状态、AI内容与限频全部复核通过',
        'output_audit': out_audit,
    }


def run_db_transactional_revalidation(
    db, task, *, draft_body='', expected_draft_hash='', expected_draft_safe='',
    expected_draft_version='', platform='dingtalk', account_id=None, now_ts=None,
):
    """P0-01 (Build 4029): Complete, strictly database-resident re-verification designed to run
    INSIDE `_atomic_claim_for_submit()`'s SINGLE `BEGIN IMMEDIATE` write lock (ZERO network calls,
    ZERO subprocess calls, ZERO external I/O!).

    Eliminates the race window between preflight checks and acquiring submit ownership by atomically
    re-checking:
      1. Emergency stop, global mode, and active manual takeover;
      2. Task expiry and room identity/platform/account/kind;
      3. Trigger events presence/context validity/content digest/speaker, newer self replies,
         newer same-speaker peer follow-ups, and new unanchored pending batches;
      4. Live AI context content digest (`cv2:...`) & scope policy consistency;
      5. Draft invalidation flag, pending_draft_text/draft_text_safe/draft_body_hash/draft_version_digest,
         and bound `ai_reply_drafts` integrity;
      6. Latest `message_decisions` validity/supersession/candidate/allow_draft/risk,
         `DE.resolve_effective_policy()` (`enable_draft_suggestion`, `record_only`, `enable_analysis`, work-hours),
         7-layer `RP.evaluate_authorization()`, bot/loop guard, and persistent rate limits.
    """
    ts = float(now_ts if now_ts is not None else time.time())
    failed = []
    invalidate_draft = False

    def _fail(pillar, code, next_st, why, inv=False):
        nonlocal invalidate_draft
        if inv:
            invalidate_draft = True
        failed.append({'pillar': pillar, 'code': code, 'next_state': next_st, 'reason_zh': why})

    rid = int(task['room_id'])
    pid = task.get('person_id')
    sp_aid = task.get('speaker_identity_id')
    plat = str(platform or task.get('platform') or 'dingtalk')
    acct = _sg_acct(db, account_id or task.get('account_id'))
    trig_ids = [int(x) for x in (task.get('trigger_event_ids') or [])]

    # 1) Global emergency stop & manual takeover (inside write lock)
    gpol = RP.get_global_execution_policy(db, platform=plat, account_id=acct)
    if gpol.get('emergency_stop_active'):
        _fail('user_state', 'emergency_stop_active', 'CANCELLED',
              f"提交前事务复核发现全局紧急停止已激活（{gpol.get('emergency_stop_reason') or '用户停止'}），立即中止提交")
    elif gpol.get('global_mode') in ('paused_all', 'listen_only'):
        _fail('user_state', f"global_mode:{gpol.get('global_mode')}", 'BLOCKED',
              f"提交前事务复核发现全局模式已切换为 {gpol.get('global_mode')}，禁止提交")

    tk = DE.get_active_takeover(db, room_id=rid, person_id=pid, now_ts=ts)
    if tk:
        _fail('user_state', 'manual_takeover_active', 'MANUAL_TAKEOVER',
              f"提交前事务复核发现人工接管已开启（{tk.get('mode')}），立即中止提交")

    # 2) Task expiry & room identity
    exp_ts = task.get('expires_at_ts')
    if exp_ts is not None and ts > float(exp_ts):
        _fail('message', 'task_expired', 'EXPIRED', '提交前事务复核发现任务已超过有效期，禁止提交')

    c_row = db.execute(
        "SELECT id, title, kind, platform, account_id, coalesce(identity_status,'confirmed') FROM conversations WHERE id=?",
        (rid,),
    ).fetchone()
    if not c_row:
        _fail('identity', 'room_missing', 'BLOCKED', '目标会话在数据库中不存在')
        rk = str(task.get('room_kind') or 'unknown')
    else:
        rk = str(c_row[2] or 'unknown')
        if str(c_row[3] or 'dingtalk') != plat or str(c_row[4] or '') != acct:
            _fail('identity', 'room_platform_account_mismatch', 'BLOCKED', '会话归属平台或账号已变化，禁止提交')
        if str(c_row[5] or '') in ('conflict', 'unconfirmed'):
            _fail('identity', 'room_homonymous_conflict', 'BLOCKED', '会话存在同名冲突或未核实身份，禁止提交')
        if task.get('room_kind') and rk != str(task['room_kind']):
            _fail('identity', 'room_kind_changed', 'REVIEW_REQUIRED', f"会话类型已从 {task['room_kind']} 变为 {rk}，转为人工审核")

    # 3) Message state: triggers, edits/recalls, speaker reassignment, self reply, peer follow-up, pending tail
    if trig_ids:
        ph = ','.join('?' for _ in trig_ids)
        ev_rows = db.execute(
            f"""SELECT e.id, e.direction, e.body, e.position, e.author, coalesce(l.person_id, i.person)
                FROM events e
                LEFT JOIN identities i ON i.id=e.author
                LEFT JOIN identity_links l ON l.identity_id=e.author
                WHERE e.room=? AND e.id IN ({ph})""",
            [rid] + trig_ids,
        ).fetchall()
        ctx_ids = {
            int(r[0]) for r in db.execute(f"SELECT id FROM context_events WHERE room=? AND id IN ({ph})", [rid] + trig_ids).fetchall()
        }
        if len(ev_rows) != len(trig_ids) or len(ctx_ids) != len(trig_ids):
            _fail('message', 'trigger_event_recalled_or_deleted', 'CANCELLED',
                  '提交前事务复核发现原始触发消息已被撤回、删除或失效，立即取消执行', inv=True)
        else:
            cur_mat = [(int(r[0]), str(r[1]), str(r[2] or ''), r[4], r[5], r[3]) for r in sorted(ev_rows, key=lambda x: x[0])]
            cur_mdig = hashlib.sha256(json.dumps(cur_mat, ensure_ascii=False).encode('utf-8')).hexdigest()[:20]
            if task.get('message_version_digest') and cur_mdig != task['message_version_digest']:
                _fail('message', 'trigger_event_modified', 'CANCELLED',
                      '提交前事务复核发现原始触发消息正文、位置或归属已发生变化，原任务失效', inv=True)
            if pid is not None and any(r[5] is not None and int(r[5]) != int(pid) for r in ev_rows):
                _fail('identity', 'speaker_person_changed', 'REVIEW_REQUIRED', '提交前事务复核发现发言人身份已变更，转为人工审核', inv=True)

        max_tid = max(trig_ids)
        room_evs = DE._fetch_room_context_events(db, rid, limit=30)
        trig_max_pos = max((e['position'] for e in room_evs if e['event_id'] in set(trig_ids) and e['position'] is not None), default=None)
        for e in room_evs:
            ep = e.get('position')
            is_newer = (
                (ep is not None and trig_max_pos is not None and int(ep) > int(trig_max_pos))
                or (int(e['event_id']) > max_tid and (ep is None or trig_max_pos is None or int(ep) > int(trig_max_pos)))
            )
            if not is_newer:
                continue
            if e['direction'] == 'self':
                tgt = DE._resolve_self_reply_target_persons(db, rid, rk, e, room_evs)
                if not tgt.get('ambiguous'):
                    t_dids = tgt.get('target_decision_ids') or set()
                    t_pids = tgt.get('target_person_ids') or set()
                    t_aids = tgt.get('target_author_ids') or set()
                    dec_id = task.get('decision_id')
                    if (
                        (dec_id is not None and int(dec_id) in t_dids)
                        or (not t_dids and ((pid is not None and int(pid) in t_pids) or (sp_aid is not None and int(sp_aid) in t_aids) or rk == 'direct'))
                    ):
                        _fail('message', 'user_already_replied', 'CANCELLED',
                              '已取消本次回复：提交前最后瞬间检测到本人已经回复。')
                        break
            elif e['direction'] == 'other':
                same_sp = (
                    (pid is not None and e.get('person_id') is not None and int(e['person_id']) == int(pid))
                    or (sp_aid is not None and e.get('author_id') is not None and int(e['author_id']) == int(sp_aid))
                    or (rk == 'direct')
                )
                if same_sp:
                    trig_evs = [x for x in room_evs if x['event_id'] in set(trig_ids)]
                    if not (trig_evs and DE._are_distinct_matters(trig_evs, [e])):
                        _fail('message', 'new_peer_message_arrived', 'CANCELLED',
                              '等待重新分析：提交前最后瞬间对方追加了新的消息，旧任务已失效。', inv=True)
                        break

        # P0-01 (Build 4030): Check new/active pending batches (pending_work is a VIEW with `first_seen`, plus raw `pending`),
        # live open `sync_gaps` (distinguishing historical vs current tail), and incomplete `session_sync_batches`!
        # NEVER swallow sqlite3.Error as allow — fail closed to REVIEW_REQUIRED!
        c_ts = float(task.get('created_at_ts') or 0.0)
        try:
            has_pw = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name='pending_work'").fetchone())
            has_p = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending'").fetchone())
            has_pm = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_meta'").fetchone())
            pw_hit = False
            if has_pw:
                pw_cols = {r[1] for r in db.execute("PRAGMA table_info(pending_work)").fetchall()}
                time_col = 'first_seen' if 'first_seen' in pw_cols else ('captured_at' if 'captured_at' in pw_cols else None)
                if 'room' in pw_cols:
                    if time_col:
                        p_rows = db.execute(f"SELECT {time_col} FROM pending_work WHERE room=?", (rid,)).fetchall()
                        for (pt_raw,) in p_rows:
                            if pt_raw is None or not str(pt_raw).strip():
                                pw_hit = True
                                break
                            pep = DE._parse_captured_epoch(pt_raw)
                            if pep is None or (c_ts > 0 and pep >= c_ts - 2.0):
                                pw_hit = True
                                break
                    else:
                        if db.execute("SELECT 1 FROM pending_work WHERE room=? LIMIT 1", (rid,)).fetchone():
                            pw_hit = True
            elif has_p:
                if has_pm:
                    p_rows = db.execute(
                        """SELECT coalesce(m.status,'pending'), m.first_seen FROM pending p
                           LEFT JOIN pending_meta m ON m.room=p.room AND m.batch=p.batch
                           WHERE p.room=? AND coalesce(m.status,'pending') NOT IN ('merged','duplicate','system_element','time_anchor')""",
                        (rid,),
                    ).fetchall()
                    for (_pst, pfs) in p_rows:
                        if pfs is None or not str(pfs).strip():
                            pw_hit = True
                            break
                        pep = DE._parse_captured_epoch(pfs)
                        if pep is None or (c_ts > 0 and pep >= c_ts - 2.0):
                            pw_hit = True
                            break
                elif db.execute("SELECT 1 FROM pending WHERE room=? LIMIT 1", (rid,)).fetchone():
                    pw_hit = True
            if pw_hit:
                _fail('message', 'new_pending_messages_affecting_tail', 'REVIEW_REQUIRED',
                      '提交前事务复核发现当前会话存在新增待定位消息，暂缓自动执行')
        except sqlite3.Error:
            _fail('message', 'pending_check_db_error', 'REVIEW_REQUIRED',
                  '提交前事务无法核实待定位消息状态，安全降级人工审核')

        # P0-01 (Build 4030): Live open sync_gaps check inside BEGIN IMMEDIATE (historical old gaps separated from current tail gaps!)
        try:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_gaps'").fetchone():
                mx_r = db.execute("SELECT max(position) FROM context_events WHERE room=?", (rid,)).fetchone()
                mx_p = int(mx_r[0]) if (mx_r and mx_r[0] is not None) else None
                for gst, st_at, lt_pos in db.execute(
                    "SELECT state, started_at, last_trusted_position FROM sync_gaps WHERE room=? AND state NOT IN ('resolved')",
                    (rid,),
                ).fetchall():
                    age_g = (ts - float(st_at)) if st_at else 0.0
                    is_old_hist = bool(
                        gst in ('needs_recheck', 'unverified')
                        and age_g > 3600.0
                        and lt_pos is not None and mx_p is not None and int(lt_pos) < int(mx_p) - 3
                    )
                    if not is_old_hist:
                        _fail('message', 'live_sync_gap_open', 'REVIEW_REQUIRED',
                              '提交前事务复核发现当前会话存在未关闭的实时同步缺口，禁止盲目提交')
                        break
        except sqlite3.Error:
            _fail('message', 'sync_gap_check_db_error', 'REVIEW_REQUIRED',
                  '提交前事务无法核实同步缺口状态，安全降级人工审核')

        # P0-01 (Build 4030): Incomplete session_sync_batches check inside BEGIN IMMEDIATE
        try:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_sync_batches'").fetchone():
                sb_cols = {r[1] for r in db.execute("PRAGMA table_info(session_sync_batches)").fetchall()}
                st_col = 'batch_state' if 'batch_state' in sb_cols else ('status' if 'status' in sb_cols else None)
                if st_col and 'room_id' in sb_cols:
                    inc_b = DE.blocking_sync_batch(db,rid,sb_cols,st_col)
                    if inc_b:
                        _fail('message', 'incomplete_sync_batch_active', 'REVIEW_REQUIRED',
                              f'提交前事务复核发现会话存在未完成增量同步批次（#{inc_b[0]}/{inc_b[1]}），暂缓自动执行')
        except sqlite3.Error:
            _fail('message', 'sync_batch_check_db_error', 'REVIEW_REQUIRED',
                  '提交前事务无法核实增量同步批次完整性，安全降级人工审核')

    # 4) AI Context content digest & scope policy consistency
    t_ctx_ver = str(task.get('context_version') or '')
    if t_ctx_ver.startswith('cv2:') and trig_ids:
        try:
            live_cv = compute_live_context_digest(db, rid, trig_ids, room_kind=rk, platform=plat, account_id=acct)
            if live_cv and live_cv != t_ctx_ver:
                _fail('ai_content', 'context_content_changed', 'CANCELLED',
                      '提交前事务复核发现上下文内容、修订记录或范围策略已变更，原草稿自动失效', inv=True)
        except Exception:
            _fail('ai_content', 'context_reverify_error', 'REVIEW_REQUIRED', '无法在事务内复核上下文一致性，禁止盲目提交', inv=True)

    # 5) Draft state, hash & DB mutation consistency
    eff_draft = str(draft_body or task.get('pending_draft_text') or task.get('draft_text') or task.get('draft_text_safe') or '').strip()
    if not eff_draft:
        _fail('ai_content', 'empty_draft', 'REVIEW_REQUIRED', '待提交草稿为空，禁止执行', inv=True)
    if task.get('draft_invalidated'):
        _fail('ai_content', 'draft_invalidated', 'CANCELLED', '提交前事务复核发现草稿已被标记失效，禁止提交', inv=True)

    db_pending_draft = str(task.get('pending_draft_text') or '').strip()
    db_draft_hash = str(task.get('draft_body_hash') or '').strip()
    db_draft_ver = str(task.get('draft_version_digest') or '').strip()
    db_draft_safe = str(task.get('draft_text_safe') or '').strip()
    if draft_body and db_pending_draft and db_pending_draft != str(draft_body).strip():
        _fail('ai_content', 'draft_modified_before_submit', 'CANCELLED',
              '提交前最后瞬间待发送草稿正文已发生变化，需重新审核', inv=True)
    if expected_draft_hash and db_draft_hash and db_draft_hash != expected_draft_hash:
        _fail('ai_content', 'draft_hash_changed_before_submit', 'CANCELLED',
              '提交前最后瞬间草稿摘要已变化，需重新审核', inv=True)
    if expected_draft_version and db_draft_ver and db_draft_ver != expected_draft_version:
        _fail('ai_content', 'draft_version_changed_before_submit', 'CANCELLED',
              '提交前最后瞬间草稿版本已变化，需重新审核', inv=True)
    if expected_draft_safe and db_draft_safe and db_draft_safe != expected_draft_safe:
        _fail('ai_content', 'draft_safe_text_changed_before_submit', 'CANCELLED',
              '提交前最后瞬间草稿展示正文已变化，需重新审核', inv=True)
    if eff_draft and db_draft_hash:
        if hashlib.sha256(eff_draft.encode('utf-8')).hexdigest()[:16] != db_draft_hash:
            _fail('ai_content', 'draft_content_changed', 'CANCELLED',
                  '待提交草稿正文与已核验版本不一致，自动失效并取消执行', inv=True)
    t_did = str(task.get('draft_id') or '').strip()
    if t_did.isdigit():
        try:
            drow = db.execute(
                "SELECT validity_state, coalesce(edited_text, original_text, ''), room_id FROM ai_reply_drafts WHERE id=?",
                (int(t_did),),
            ).fetchone()
            if not drow or str(drow[0] or '') != 'valid' or int(drow[2]) != rid:
                _fail('ai_content', 'bound_draft_invalidated', 'CANCELLED', '关联草稿已失效或会话归属变化，取消执行', inv=True)
            elif db_draft_hash and hashlib.sha256(str(drow[1] or '').encode('utf-8')).hexdigest()[:16] != db_draft_hash:
                _fail('ai_content', 'bound_draft_content_changed', 'CANCELLED', '提交前最后瞬间关联草稿已被修改，需重新审核', inv=True)
        except sqlite3.Error:
            pass

    # 6) Latest decision validity + unified policy (P0-04 Build 4030: missing decision_id MUST block!)
    dec_row_dict = None
    dec_id = task.get('decision_id')
    if dec_id is None or str(dec_id).strip() == '':
        _fail('policy', 'decision_id_missing', 'BLOCKED', '提交前事务复核发现任务缺少有效关联决策编号，禁止跳过决策检查执行')
    else:
        try:
            dr = db.execute(
                """SELECT id, room_id, person_id, decision_status, risk_level, allow_draft,
                          require_manual_review, auto_reply_candidate, validity_state, allow_cloud_analysis,
                          trigger_event_ids_json
                   FROM message_decisions WHERE id=?""",
                (int(dec_id),),
            ).fetchone()
            if not dr:
                _fail('policy', 'decision_missing', 'BLOCKED', '关联决策记录不存在，禁止提交')
            else:
                try:
                    d_trigs = sorted({int(x) for x in json.loads(dr[10] or '[]')})
                except (ValueError, TypeError):
                    d_trigs = []
                dec_row_dict = {
                    'decision_id': int(dr[0]), 'room_id': int(dr[1]), 'person_id': dr[2],
                    'decision_status': str(dr[3] or ''), 'risk_level': str(dr[4] or 'R2'),
                    'allow_draft': bool(dr[5]), 'require_manual_review': bool(dr[6]),
                    'auto_reply_candidate': bool(dr[7]), 'validity_state': str(dr[8] or ''),
                    'allow_cloud_analysis': bool(dr[9]), 'trigger_event_ids': d_trigs,
                }
                if dec_row_dict['room_id'] != rid:
                    _fail('policy', 'decision_room_mismatch', 'BLOCKED', '关联决策归属会话与当前执行任务不一致，禁止提交')
                if pid is not None and dec_row_dict['person_id'] is not None and int(dec_row_dict['person_id']) != int(pid):
                    _fail('policy', 'decision_person_mismatch', 'BLOCKED', '关联决策归属联系人与当前执行任务不一致，禁止提交')
                if trig_ids and d_trigs and (not (set(trig_ids) & set(d_trigs))):
                    _fail('policy', 'decision_trigger_mismatch', 'BLOCKED', '关联决策绑定的触发消息与当前任务不一致，禁止提交')
                if dec_row_dict['validity_state'] != 'valid':
                    _fail('policy', 'decision_invalidated_or_superseded', 'CANCELLED',
                          f"关联决策已失效或被替代（{dec_row_dict['validity_state']}），取消旧任务提交")
                if dec_row_dict['risk_level'] == 'R4' or dec_row_dict['decision_status'] == 'BLOCKED_HIGH_RISK':
                    _fail('policy', 'decision_risk_r4', 'BLOCKED', '最新决策风险等级为 R4 严重风险，禁止提交')
                elif not dec_row_dict['allow_draft']:
                    _fail('policy', 'decision_draft_disabled', 'BLOCKED', '决策权限禁止草稿生成与执行，停止提交')
                elif (not dec_row_dict['auto_reply_candidate']) or dec_row_dict['require_manual_review'] or dec_row_dict['risk_level'] in ('R2', 'R3'):
                    _fail('policy', 'decision_not_auto_eligible', 'REVIEW_REQUIRED', '最新决策不具备自动执行候选资格或需人工审核，停止提交')
        except sqlite3.Error:
            _fail('policy', 'decision_read_error', 'REVIEW_REQUIRED', '无法核实最新决策状态，禁止提交')

    de_pol = DE.resolve_effective_policy(db, room_id=rid, person_id=pid, room_kind=rk, platform=plat, account_id=acct)
    if not de_pol.get('enable_analysis', True) or de_pol.get('record_only'):
        _fail('policy', 'decision_policy_record_only', 'BLOCKED', '当前策略处于仅记录或关闭分析状态，停止提交')
    if not de_pol.get('enable_draft_suggestion', True):
        _fail('policy', 'global_draft_disabled_before_submit', 'BLOCKED',
              '提交前事务复核发现全局或策略已关闭草稿功能，立即中止提交')
    wh = DE.evaluate_work_hours_state(de_pol, now_ts=ts)
    if not wh.get('in_work_hours', True):
        _fail('policy', f"off_hours_dnd:{wh.get('mode')}", 'REVIEW_REQUIRED',
              wh.get('reason') or '当前处于非工作/免打扰时段，暂停自动执行')

    eff_risk = str((dec_row_dict or {}).get('risk_level') or task.get('risk_level') or 'R1')
    auth_now = RP.evaluate_authorization(
        db, room_id=rid, person_id=pid, room_kind=rk,
        risk_level=eff_risk,
        eligibility_status=str(task.get('eligibility_status') or 'LIVE_CONFIRMED'),
        decision=dec_row_dict,
        platform=plat, account_id=acct, now_ts=ts,
    )
    if auth_now.get('blocked') or (not auth_now.get('allow_ai_analysis')) or (not auth_now.get('allow_draft')) or (not auth_now.get('allow_sim_auto_execute')):
        b_layer = str(auth_now.get('blocking_layer') or 'policy')
        nxt_st = 'CANCELLED' if b_layer in ('global_emergency_stop', 'decision_validity') else ('BLOCKED' if auth_now.get('blocked') else 'REVIEW_REQUIRED')
        _fail('policy', f'policy_denied:{b_layer}', nxt_st,
              f"提交前事务复核完整授权未通过：{auth_now.get('reason_zh') or b_layer}")

    rl_chk = check_persistent_rate_limits(db, room_id=rid, room_kind=rk, platform=plat, account_id=acct, now_ts=ts)
    if rl_chk['limited']:
        _fail('policy', rl_chk['code'], 'REVIEW_REQUIRED', rl_chk['reason_zh'])

    # 7) S0-01 (Build 4030): Re-run secondary AI output risk audit, bot/loop guard, same-room concurrent
    #    SUBMITTING exclusion, and overlapping trigger anti-double-submit INSIDE the BEGIN IMMEDIATE lock!
    if eff_draft:
        tx_out_audit = audit_reply_content(eff_draft, source_risk_level=eff_risk)
        if not tx_out_audit['ok_for_auto_send']:
            nxt_oa = 'BLOCKED' if tx_out_audit['decision'] == 'block' else 'REVIEW_REQUIRED'
            _fail('ai_content', f"tx_output_risk_{tx_out_audit['final_risk_level'].lower()}", nxt_oa,
                  f"提交前事务二次内容审核未通过：{tx_out_audit['reason_zh']}", inv=True)

    if trig_ids:
        trig_evs_tx = [e for e in DE._fetch_room_context_events(db, rid, limit=30) if e['event_id'] in set(trig_ids)]
        bot_tx = check_bot_and_loop_guard(
            db, room_id=rid, person_id=pid,
            speaker_label=(trig_evs_tx[-1].get('speaker_label') if trig_evs_tx else ''),
            sender_type=(trig_evs_tx[-1].get('sender_type') if trig_evs_tx else ''),
            trigger_events=trig_evs_tx,
        )
        if bot_tx['blocked']:
            _fail('identity', f"tx_{bot_tx['code']}", 'BLOCKED', f"提交前事务防循环/机器人复核拦截：{bot_tx['reason_zh']}")

    cur_tid = str(task.get('task_id') or '')
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_execution_tasks'").fetchone():
            in_flight = db.execute(
                "SELECT task_id FROM reply_execution_tasks WHERE room_id=? AND state='SUBMITTING' AND task_id!=? LIMIT 1",
                (rid, cur_tid),
            ).fetchone()
            if in_flight:
                _fail('policy', 'room_concurrent_submit_in_flight', 'BLOCKED',
                      f"同一会话已有正在提交的任务（{in_flight[0]}），严格禁止并发双发")
            if trig_ids:
                trig_set = set(trig_ids)
                done_rows = db.execute(
                    """SELECT task_id, state, trigger_event_ids_json FROM reply_execution_tasks
                       WHERE room_id=? AND task_id!=?
                         AND state IN ('SUBMITTING','SUBMITTED','ECHO_CONFIRMED','DELIVERY_UNVERIFIED','OUTCOME_UNKNOWN','SIMULATED')""",
                    (rid, cur_tid),
                ).fetchall()
                for d_tid, d_st, d_eids_j in done_rows:
                    try:
                        d_set = {int(x) for x in json.loads(d_eids_j or '[]')}
                    except (ValueError, TypeError):
                        d_set = set()
                    if trig_set & d_set:
                        _fail('policy', 'overlapping_trigger_already_executed', 'BLOCKED',
                              f"触发消息与已执行/结果未知任务 {d_tid}（{d_st}）存在重叠，严禁重复发送")
                        break
    except sqlite3.Error:
        _fail('policy', 'room_inflight_check_error', 'BLOCKED', '提交前事务无法核实会话并发提交状态，安全阻断')

    if failed:
        prio = {'MANUAL_TAKEOVER': 0, 'BLOCKED': 1, 'EXPIRED': 2, 'CANCELLED': 3, 'FAILED': 4, 'REVIEW_REQUIRED': 5}
        failed.sort(key=lambda x: prio.get(x['next_state'], 9))
        return {
            'ok': False,
            'next_state': failed[0]['next_state'],
            'primary_code': failed[0]['code'],
            'failed_checks': failed,
            'reason_zh': '；'.join(x['reason_zh'] for x in failed),
            'invalidate_draft': invalidate_draft,
        }
    return {
        'ok': True,
        'next_state': 'SUBMITTING',
        'primary_code': 'ok',
        'failed_checks': [],
        'reason_zh': '提交前原子事务全量复核通过',
        'invalidate_draft': False,
    }

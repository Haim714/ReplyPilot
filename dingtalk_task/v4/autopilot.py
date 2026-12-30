"""Zero-touch autopilot lifecycle, pending review cards, and user-confirmed review reply dispatch."""
import config as rp_config
import json
import os
from pathlib import Path
import subprocess
import time

import auto_sync
import dingtalk_send_adapter as DSA
import dm_modes
import draft_session
import inbox_pipeline as inbox
import listener_service as svc
import personal_rules as dm
import real_send_executor as RSE
import reply_policy as rp
import review_handoff as rh

HERE = Path(__file__).resolve().parent
POPUP_HELPER = HERE / 'review_popup'

REASON_ZH = {
    'review_draft': '该联系人设为「人工审核」',
    'finance': '涉及金额、报价或付款，需您确认',
    'legal': '涉及合同或法律条款，需您确认',
    'promise': '涉及时间安排或工作承诺，需您确认',
    'complaint': '涉及投诉或敏感反馈，需您确认',
    'confidential': '涉及隐私或敏感凭证，请本人亲自处理',
    'custom_high': '命中您的自定义高风险词库，请您确认后发送',
    'policy': '联系人策略要求人工确认',
    'decision': '助手判断需由您亲自确认',
    'output': '回复内容触发安全复核，请您确认',
    'identity': '联系人或会话身份待核实',
    'changed': '联系人授权或身份发生变化',
    'scope': '超出低风险自动回复范围',
    'prior': '该会话有前一事项待处理',
    'unverified': '消息完整性尚未核实',
    'interrupted': '上次生成中断，请人工核对',
    'ai_failed': 'AI 暂时未能生成回复，请您直接确认或手动回复',
    'keychain_blocked': '需要解锁一次电脑钥匙串后才能自动生成回复',
    'timeout_unknown': '模型响应超时，为防重复已转由您亲自确认',
    'send_uncertain': '发送结果暂未确认，请先在钉钉检查是否已发出，切勿盲目重发',
}


def _infer_base_root_from_db(db, explicit_base_root=None):
    """P1-01: Resolve the account data root even when `ensure_runtime_ready(db)` is called with
    default arguments (as in `desk_rules.py:198` from Workbench):
      1. Explicit `base_root` if provided.
      2. Active `account_context.current_context().base_root` if bound.
      3. Infer `<root>` from an isolated DB path `<root>/账号数据/<storage_uuid>/unified.sqlite3`
         when `<root>/账号管理/accounts.sqlite3` exists.
      4. Default `account_registry.resolve_base_root(None)` (respecting `XINJIAN_DATA_ROOT`)."""
    import account_context as _actx
    import account_registry as _reg
    if explicit_base_root is not None:
        return Path(explicit_base_root)
    ctx = _actx.current_context()
    if ctx is not None and ctx.base_root is not None:
        return Path(ctx.base_root)
    if db is not None:
        try:
            for row in db.execute('PRAGMA database_list').fetchall():
                if row[1] == 'main' and row[2]:
                    p = Path(row[2]).resolve()
                    # Pattern: <root>/账号数据/<storage_uuid>/unified.sqlite3
                    if p.parent.parent.name == _reg.ACCOUNTS_DATA_DIR_NAME:
                        cand_root = p.parent.parent.parent
                        if _reg.registry_exists(cand_root):
                            return cand_root
        except Exception:
            pass
    return None


def bootstrap_workbench_startup(*, base_root=None, boot_session_key=None, hold_session_lease=False):
    """P1-01: Formal Workbench startup recovery entrypoint executed BEFORE any business operation
    or background listener launch. Shares the cross-process lock & kernel app run-cycle lease with
    `background_sync.bootstrap_background_startup` to avoid duplicate revocation or races."""
    import account_switch as _asw
    try:
        rec = _asw.ensure_startup_recovery_completed(
            boot_owner='workbench',
            boot_session_key=boot_session_key,
            revoke_business_authorizations=True,
            hold_session_lease=hold_session_lease,
            base_root=base_root,
        )
    except Exception as exc:
        return {
            'ok': False,
            'ready_for_business': False,
            'partial_failure': True,
            'pending_cleanup_count': 0,
            'error_code': type(exc).__name__,
            'error': str(exc),
        }
    return {
        'ok': bool(rec.get('ok')),
        'ready_for_business': bool(rec.get('ok') and rec.get('ready_for_business', True)),
        'already_completed': bool(rec.get('already_completed')),
        'reused_boot_session': bool(rec.get('reused_boot_session')),
        'reused_run_session': bool(rec.get('reused_run_session')),
        'app_run_cycle_alive': bool(rec.get('app_run_cycle_alive')),
        'partial_failure': bool(rec.get('partial_failure')),
        'pending_cleanup_count': int(rec.get('pending_cleanup_count') or 0),
        'interrupted_switch_recovered': bool(rec.get('interrupted_switch_recovered')),
        'paused_accounts': list(rec.get('paused_accounts') or []),
        'revoked_accounts': list(rec.get('revoked_accounts') or []),
        'boot_session_key': rec.get('boot_session_key', ''),
        'run_session_id': rec.get('run_session_id', ''),
        'recovery': rec,
    }


def ensure_runtime_ready(db, *, allow_start_listener=False, base_root=None, boot_session_key=None, hold_session_lease=False):
    """Silently ensure background listener is running and return plain-Chinese status.
    P1-01: UNCONDITIONALLY runs coordinated startup recovery even on default workbench calls
    (e.g. `desk_rules.py:198` `ensure_runtime_ready(db, allow_start_listener=True)`), BEFORE
    any business check or listener launch!
    P0-03: Strictly enforces unified account lifecycle guard BEFORE starting background listener!
    P0-05: NEVER silently re-enables a user-disabled GPT master consent on startup!
    Never modifies TCC permissions, never re-signs binaries, never sends messages.
    """
    import account_switch as _asw
    actions = []
    eff_root = _infer_base_root_from_db(db, base_root)
    boot_rec = bootstrap_workbench_startup(
        base_root=eff_root,
        boot_session_key=boot_session_key,
        hold_session_lease=hold_session_lease,
    )
    if not boot_rec.get('ready_for_business'):
        return {
            'ok': False,
            'account_guard_blocked': True,
            'startup_recovery_blocked': True,
            'partial_failure': bool(boot_rec.get('partial_failure', True)),
            'pending_cleanup_count': int(boot_rec.get('pending_cleanup_count') or 0),
            'error_code': boot_rec.get('error_code') or 'startup_recovery_incomplete',
            'error': boot_rec.get('error') or '启动恢复存在未完成清理，禁止进入正常业务状态',
            'startup_recovery': boot_rec,
            'actions': actions,
        }
    try:
        _asw.guard_business_lifecycle(
            db,
            op_name='autopilot.ensure_runtime_ready',
            require_verified=True,
        )
    except Exception as _exc:
        return {
            'ok': False,
            'account_guard_blocked': True,
            'error_code': type(_exc).__name__,
            'error': str(_exc),
            'startup_recovery': boot_rec,
            'actions': actions,
        }
    if allow_start_listener and not svc.STOP.exists():
        try:
            if not (svc.loaded() and svc.busy()):
                svc.start()
                actions.append('listener_started')
        except (SystemExit, Exception):
            pass

    out = autopilot_summary(db, svc.read_health(), actions=actions)
    if isinstance(out, dict):
        out['startup_recovery'] = boot_rec
    return out


def pause_autopilot(db, *, minutes=15, reason=''):
    """P1-04: Pause automatic replies for `minutes` (0 = indefinite until manual resume)."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_state'").fetchone():
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS sync_state(key TEXT PRIMARY KEY, value TEXT)")
    now = time.time()
    until_ts = (now + float(minutes) * 60.0) if float(minutes or 0) > 0 else 9999999999.0
    label = reason or (f'手动暂停 {int(minutes)} 分钟' if float(minutes or 0) > 0 else '手动暂停全部自动回复')
    with db:
        db.execute("INSERT OR REPLACE INTO sync_state(key,value) VALUES('autopilot_pause_until',?)", (str(until_ts),))
        db.execute("INSERT OR REPLACE INTO sync_state(key,value) VALUES('autopilot_pause_reason',?)", (label,))
    try:
        auto_sync.set_global_pause(db, True, reason=label)
    except Exception:
        pass
    return {'ok': True, 'paused': True, 'pause_until': until_ts, 'reason': label, 'message': f'已暂停自动回复（{label}）'}


def resume_autopilot(db):
    """P1-04 & P0-03: Resume automatic replies cleanly ONLY when account lifecycle guard passes."""
    import account_switch as _asw
    _asw.guard_business_lifecycle(
        db,
        op_name='autopilot.resume_autopilot',
        require_verified=True,
    )
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_state'").fetchone():
        with db:
            db.execute("DELETE FROM sync_state WHERE key IN ('autopilot_pause_until','autopilot_pause_reason')")
    try:
        auto_sync.set_global_pause(db, False, reason='')
    except Exception:
        pass
    return {'ok': True, 'paused': False, 'message': '已恢复自动回复运行'}


def is_autopilot_paused(db, *, now_ts=None):
    """Check timed pause state; auto-clears expired timed pauses cleanly."""
    ts = float(now_ts if now_ts is not None else time.time())
    if not dm_modes.exists(db, 'sync_state'):
        return False, 0.0, ''
    r_u = db.execute("SELECT value FROM sync_state WHERE key='autopilot_pause_until'").fetchone()
    if not r_u:
        return False, 0.0, ''
    try:
        until_ts = float(r_u[0])
    except (ValueError, TypeError):
        return False, 0.0, ''
    if ts >= until_ts:
        if not db.in_transaction:
            try:
                resume_autopilot(db)
            except Exception:
                pass
        return False, 0.0, ''
    r_r = db.execute("SELECT value FROM sync_state WHERE key='autopilot_pause_reason'").fetchone()
    return True, until_ts, (str(r_r[0]) if r_r else '已暂停')


LOGIN_LAUNCH_AGENT_LABEL = 'app.replypilot.desktop.workbench'
LOGIN_LAUNCH_AGENT_PLIST = Path.home() / 'Library' / 'LaunchAgents' / f'{LOGIN_LAUNCH_AGENT_LABEL}.plist'


def get_login_autostart_status():
    """P0-07: Check whether macOS login auto-start (hidden to menu bar) is enabled."""
    return bool(LOGIN_LAUNCH_AGENT_PLIST.is_file())


def set_login_autostart(enabled):
    """P0-07: Enable or disable standard macOS LaunchAgent launching 信笺助手.app --start-hidden on login."""
    import plistlib
    if not enabled:
        try:
            LOGIN_LAUNCH_AGENT_PLIST.unlink(missing_ok=True)
        except OSError:
            pass
        return {'ok': True, 'enabled': False, 'message': '已关闭登录后自动启动'}
    try:
        LOGIN_LAUNCH_AGENT_PLIST.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            'Label': LOGIN_LAUNCH_AGENT_LABEL,
            'ProgramArguments': [str(rp_config.APP_EXEC), '--start-hidden'],
            'RunAtLoad': True,
            'KeepAlive': False,
        }
        with LOGIN_LAUNCH_AGENT_PLIST.open('wb') as f:
            plistlib.dump(payload, f)
        return {'ok': True, 'enabled': True, 'path': str(LOGIN_LAUNCH_AGENT_PLIST), 'message': '已开启登录后自动启动（启动后静默常驻菜单栏）'}
    except OSError as exc:
        return {'ok': False, 'enabled': False, 'message': f'设置登录自启失败：{exc}'}


def autopilot_summary(db, health=None, *, actions=None):
    """P0-02/P0-07/P0-08/P1-04/P1-05: Return a single calm, plain-Chinese status object for workbench & macOS menu bar."""
    import ai_assistant as ai
    import deploy_formal_app as dfa
    import message_ledger as ml
    h = health if isinstance(health, dict) else svc.read_health()
    ov = dm_modes.compute_runtime_overview(db, h)
    sm = ov.get('summary') or {}
    listener_ok = bool(sm.get('listener_ok'))
    gpt_ready = bool(ov.get('gpt_ready'))
    gpt_restoring = bool(ov.get('gpt_restoring'))
    needs_keychain = bool(ov.get('gpt_needs_keychain'))
    auto_cfg = int(sm.get('configured_auto_count') or 0)
    auto_auth = int(sm.get('authorized_auto_count') or 0)
    auto_live = int(sm.get('actual_auto_count') or 0)
    auth_err_cnt = int(sm.get('auth_error_contacts') or 0)
    sync_err_cnt = int(sm.get('sync_error_rooms') or 0)
    pending_reviews = int(sm.get('pending_review_count') or 0)

    rpol = RSE.get_real_send_policy(db)
    gpol = rp.get_global_execution_policy(db)
    emergency = bool(rpol.get('real_send_emergency_stop') or gpol.get('emergency_stop_active'))
    paused, pause_until, pause_reason = is_autopilot_paused(db)
    pause_rem_min = max(0, int((pause_until - time.time() + 59) // 60)) if (paused and pause_until < 9e9) else 0

    ai_detail = h.get('draft_access_detail') if isinstance(h.get('draft_access_detail'), dict) else draft_session.status_detail(db)
    today_stats = ml.query_today_summary(db)
    try:
        cost_sum = ai.get_cost_summary(db)
        today_cost = cost_sum.get('daily_cost_display') or '¥0.0000'
    except Exception:
        today_cost = '¥0.0000'

    try:
        ver_details = dfa.collect_version_details(h)
    except Exception:
        ver_details = {'all_consistent': True, 'needs_restart': False, 'summary_zh': 'v4.0'}

    needs_action = False
    action_type = ''
    action_label = ''
    status_color = 'green'
    if emergency:
        dot, status_color = '🔴', 'red'
        text = '已紧急暂停 · 所有自动回复均已停止'
        needs_action = True
        action_type = 'resume_emergency'
        action_label = '恢复运行'
    elif paused:
        dot, status_color = '⚪', 'gray'
        rem_txt = f'（剩余约 {pause_rem_min} 分钟）' if pause_rem_min > 0 else ''
        text = f'已暂停自动回复{rem_txt} · 仅记录消息'
        needs_action = True
        action_type = 'resume_autopilot'
        action_label = '恢复运行'
    elif h.get('storage_ok') is False:
        dot, status_color = '🔴', 'red'
        text = '外接盘暂未连接 · 已暂停写入，重连后自动恢复'
        needs_action = True
    elif not listener_ok:
        dot, status_color = '🔴', 'red'
        text = '后台监听正在恢复…（请确认钉钉已打开且外接盘已连接）'
        needs_action = True
        action_type = 'start_listener'
        action_label = '立即恢复监听'
    elif needs_keychain and (auto_cfg > 0 or any(v in ('natural', 'draft') for v in (ov.get('modes') or {}).values())):
        dot, status_color = '🟡', 'yellow'
        text = '需要点一次钥匙串「始终允许」以启用后台 GPT'
        needs_action = True
        action_type = 'unlock_keychain'
        action_label = '解锁钥匙串'
    elif gpt_restoring:
        dot, status_color = '🟡', 'yellow'
        text = f'正在自动恢复 GPT 连接…（自动回复已开 {auto_cfg} 人）'
    elif pending_reviews > 0:
        dot, status_color = '🔵', 'blue'
        text = f'待您确认 {pending_reviews} 条特殊消息 · 自动回复 {auto_live}/{auto_cfg} 人'
    elif auto_cfg > 0 and auto_live == 0:
        dot, status_color = '🟡', 'yellow'
        text = f'自动回复暂停中（0/{auto_cfg} 人运行 · 授权异常 {auth_err_cnt} 人）'
    else:
        dot, status_color = '🟢', 'green'
        extra = f' · 授权异常 {auth_err_cnt} 人' if auth_err_cnt > 0 else ' · 一切安静运行'
        text = f'后台自动托管中 · 自动回复 {auto_live}/{auto_cfg} 人{extra}'

    today_line = (
        f"今日：来信 {today_stats['received_rounds']} 轮({today_stats['received_messages']}条) · "
        f"自动回 {today_stats['auto_replied_rounds']} · 待确认 {pending_reviews} · 失败 {today_stats['failed_rounds']} · {today_cost}"
    )

    home_status = {
        'overall_label': '正常运行' if (listener_ok and gpt_ready and not emergency and not paused) else ('已暂停' if (paused or emergency) else '需关注'),
        'listener': '正常' if listener_ok else ('已停止' if svc.STOP.exists() else '异常'),
        'gpt_service': sm.get('gpt_service') or ('已就绪' if gpt_ready else '未就绪'),
        'auto_reply_text': f'{auto_live}/{auto_cfg} 人运行（已授权 {auto_auth} 人）',
        'manual_review_text': f'{pending_reviews} 条待处理',
        'sync_error_text': f'{sync_err_cnt} 个会话',
        'auth_error_text': f'{auth_err_cnt} 位联系人',
        'configured_auto': auto_cfg,
        'authorized_auto': auto_auth,
        'actual_auto': auto_live,
        'pending_reviews': pending_reviews,
        'sync_errors': sync_err_cnt,
        'auth_errors': auth_err_cnt,
    }

    return {
        'ok': True,
        'dot': dot,
        'status_color': status_color,
        'status_text': f'{dot} {text}',
        'today_line': today_line,
        'today': today_stats,
        'today_cost_display': today_cost,
        'home_status': home_status,
        'version_details': ver_details,
        'login_autostart': get_login_autostart_status(),
        'ai_service_state': ai_detail.get('ai_service_state', 'configured'),
        'ai_plain_status': ai_detail.get('plain_status_zh', ''),
        'listener_ok': listener_ok,
        'gpt_ready': gpt_ready,
        'gpt_restoring': gpt_restoring,
        'gpt_needs_keychain': needs_keychain,
        'emergency_stop': emergency,
        'paused': paused,
        'pause_until': pause_until if paused else 0.0,
        'pause_reason': pause_reason,
        'pause_remaining_min': pause_rem_min,
        'configured_auto_count': auto_cfg,
        'authorized_auto_count': auto_auth,
        'actual_auto_count': auto_live,
        'auth_error_contacts': auth_err_cnt,
        'sync_error_rooms': sync_err_cnt,
        'pending_review_count': pending_reviews,
        'failed_count': today_stats['failed_rounds'],
        'unclassified_count': int(ov.get('unclassified_count') or 0),
        'needs_action': needs_action,
        'action_type': action_type,
        'action_label': action_label,
        'actions_taken': actions or [],
    }


def pending_review_cards(db, health=None):
    """Build complete, human-friendly review cards for both the floating popup and the workbench."""
    import desk_rules
    h = health if isinstance(health, dict) else svc.read_health()
    groups = desk_rules.review_groups(db)
    cards = []
    active_room_id = h.get('active_room_id') if h.get('session_verified') else None

    for g in groups:
        room = int(g['room'])
        ids = [int(x) for x in g['ids']]
        tail = int(ids[-1])
        reason = str(g.get('reason') or 'review_draft')
        title = str(g.get('title') or f'会话 #{room}')
        stamp = float(g.get('stamp') or time.time())

        # Resolve peer person_id + style + trigger message bodies
        rule = dm.get(db, room) or {}
        person_id = rule.get('person')
        style = rule.get('style') or 'natural'
        if person_id is None:
            prow = db.execute(
                """SELECT coalesce(l.person_id, i.person) FROM context_events e
                   LEFT JOIN identities i ON i.id=e.author
                   LEFT JOIN identity_links l ON l.identity_id=e.author
                   WHERE e.id=?""",
                (tail,),
            ).fetchone()
            if prow and prow[0] is not None:
                person_id = int(prow[0])

        # Load event_ids from inbox_draft_jobs if available (captures merged burst!)
        job_ids = list(ids)
        draft_id = None
        if dm_modes.exists(db, 'inbox_draft_jobs'):
            jrow = db.execute(
                "SELECT event_ids, draft_id FROM inbox_draft_jobs WHERE tail=? AND room=? LIMIT 1",
                (tail, room),
            ).fetchone()
            if jrow:
                try:
                    parsed = [int(x) for x in json.loads(jrow[0] or '[]') if int(x) > 0]
                    if parsed:
                        job_ids = parsed
                except Exception:
                    pass
                draft_id = jrow[1]

        parts = dm.bodies(db, room, job_ids)
        if not parts:
            parts = dm.bodies(db, room, [tail])
        incoming_text = '\n'.join(p for p in parts if p).strip() or '（对方发来一条消息，请在钉钉核对）'

        # Suggested reply: prefer valid non-empty AI draft; when user enabled draft_all_risks, show AI draft for ALL risk levels!
        all_risks = inbox.draft_all_risks_enabled(db)
        suggested = ''
        risk = dm.risk(parts, db=db)
        if (all_risks or risk != 'confidential') and draft_id and dm_modes.exists(db, 'ai_reply_drafts'):
            drow = db.execute(
                "SELECT coalesce(edited_text, original_text, ''), coalesce(risk_level,'') FROM ai_reply_drafts WHERE id=? AND validity_state='valid' LIMIT 1",
                (draft_id,),
            ).fetchone()
            if drow and str(drow[0]).strip() and (all_risks or (drow[1] != 'critical' and not dm.risk([str(drow[0])]))):
                suggested = str(drow[0]).strip()
        if not suggested:
            if risk == 'confidential' and not all_risks:
                suggested = '涉及敏感或隐私信息，建议您打开钉钉核实后亲自回复。'
            else:
                suggested = rh.compose_safe_review_draft(
                    db, room, person_id or 0, reason, risk, parts, style=style
                )

        handoff_state = ''
        if dm_modes.exists(db, 'review_handoffs'):
            hr = db.execute("SELECT state FROM review_handoffs WHERE tail=? LIMIT 1", (tail,)).fetchone()
            if hr:
                handoff_state = str(hr[0] or '')

        cards.append({
            'selection': g['selection'],
            'tail': tail,
            'room': room,
            'person': person_id,
            'title': title,
            'reason': reason,
            'reason_zh': REASON_ZH.get(reason, dm.REASONS.get(reason, '需要您人工确认')),
            'risk': risk or '',
            'is_confidential': (risk == 'confidential' and not all_risks),
            'event_ids': job_ids,
            'incoming_text': incoming_text,
            'suggested_reply': suggested,
            'stamp': stamp,
            'stamp_str': time.strftime('%m/%d %H:%M', time.localtime(stamp)),
            'is_active_room': bool(active_room_id == room),
            'handoff_state': handoff_state,
            'filled_in_dingtalk': bool(handoff_state == 'filled'),
        })
    return cards


def fill_review_draft(db, selection, body, *, health=None, native_fn=None):
    """Fill the reviewed reply text into DingTalk's input box WITHOUT sending!
    User inspects/edits in DingTalk and presses Enter themselves; NEVER submits or overwrites user text."""
    import review_handoff as rh
    norm_body = DSA.normalize_message_text(body or '')
    if not norm_body:
        return {'ok': False, 'filled': False, 'message': '回复内容不能为空。'}

    cards = pending_review_cards(db, health)
    card = next((c for c in cards if str(c['selection']) == str(selection)), None)
    if not card:
        return {'ok': False, 'filled': False, 'message': '该待处理消息已被处理或已更新，请刷新。'}
    if card.get('is_confidential'):
        return {'ok': False, 'filled': False, 'need_switch_chat': True, 'title': card['title'],
                'body': '', 'message': '涉及敏感/隐私信息，已为您打开钉钉，请亲自核对回复。'}

    room = int(card['room'])
    tail = int(card['tail'])
    title = card['title']
    h = health if isinstance(health, dict) else svc.read_health()
    if not h.get('dingtalk_pid') or not h.get('window_number') or h.get('active_room_id') != room or not h.get('session_verified'):
        return {
            'ok': False, 'filled': False, 'need_switch_chat': True,
            'room': room, 'title': title, 'body': norm_body,
            'message': f'钉钉当前不在「{title}」聊天页；已为您复制回复并打开钉钉，切到该聊天后粘贴即可（不会自动发送）。',
        }

    # If already filled with this exact text, simply bring DingTalk forward for user confirmation!
    rh._ensure_handoff_table(db)
    prev = db.execute("SELECT state, coalesce(filled_body,'') FROM review_handoffs WHERE tail=?", (tail,)).fetchone()
    if prev and prev[0] == 'filled' and prev[1] == norm_body:
        return {
            'ok': True, 'filled': True, 'already_filled': True, 'title': title,
            'message': f'已填入「{title}」的钉钉输入框（未发送），请切到钉钉核对后按回车发送。',
        }

    call_native = native_fn if native_fn is not None else rh.native
    data = dict(win=int(h['window_number']), pid=int(h['dingtalk_pid']), title=title)
    st = call_native('probe', data)
    if st == 'occupied':
        return {
            'ok': False, 'filled': False, 'occupied': True, 'title': title, 'body': norm_body,
            'message': f'「{title}」的钉钉输入框已有文字，为防覆盖未写入；已切到钉钉，请亲自核对处理。',
        }
    if st != 'ready':
        return {
            'ok': False, 'filled': False, 'need_switch_chat': True, 'title': title, 'body': norm_body,
            'message': f'暂未检测到「{title}」空闲输入框；已复制回复并打开钉钉，请切到该聊天后粘贴（不会自动发送）。',
        }
    res = call_native('fill', dict(data, body=norm_body))
    if res == 'filled':
        with db:
            db.execute(
                """INSERT INTO review_handoffs(tail, room, created, state, filled_body)
                   VALUES(?,?,?,'filled',?)
                   ON CONFLICT(tail) DO UPDATE SET state='filled', filled_body=excluded.filled_body""",
                (tail, room, time.time(), norm_body),
            )
        try:
            _write_popup_cards_cache(pending_review_cards(db, h), redact_locked=is_macos_screen_locked())
        except Exception:
            pass
        return {
            'ok': True, 'filled': True, 'title': title,
            'message': f'已填入「{title}」的钉钉输入框（未发送），请核对无误后在钉钉按回车发送。',
        }
    return {
        'ok': False, 'filled': False, 'need_switch_chat': True, 'title': title, 'body': norm_body,
        'message': f'未能自动写入输入框（{res}）；已复制回复并打开钉钉，请手动粘贴确认。',
    }


def send_review_reply(db, selection, body, *, adapter=None, now_ts=None):
    """Way A: User explicitly reviewed & clicked「确认发送」on a pending review card.
    Strictly verifies target window/chat/identity through real_send_executor before sending.
    Never sends to a wrong chat; if DingTalk is on another chat, returns need_switch_chat=True.
    """
    import account_switch as _asw
    import desk_rules
    _lc = _asw.guard_business_lifecycle(
        db,
        op_name='autopilot.send_review_reply',
        require_verified=True,
    )
    send_fence = _asw.capture_task_fence(require_verified=True)
    ts = float(now_ts if now_ts is not None else time.time())
    norm_body = DSA.normalize_message_text(body or '')
    if not norm_body:
        return {'ok': False, 'sent': False, 'message': '回复内容不能为空。'}

    rpol = RSE.get_real_send_policy(db)
    gpol = rp.get_global_execution_policy(db)
    if rpol.get('real_send_emergency_stop') or gpol.get('emergency_stop_active'):
        return {'ok': False, 'sent': False, 'message': '当前处于紧急暂停状态，未发送。'}

    cards = pending_review_cards(db)
    card = next((c for c in cards if str(c['selection']) == str(selection)), None)
    if not card:
        return {'ok': False, 'sent': False, 'message': '该待处理消息已被处理或已更新，请刷新。'}

    room = int(card['room'])
    person_id = card.get('person')
    title = card['title']
    event_ids = list(card['event_ids'])

    # Homonymous ambiguity & live window verification (ZERO writes yet!)
    hom = RSE._check_homonymous_ambiguity(db, room, person_id)
    if not hom.get('ok'):
        return {'ok': False, 'sent': False, 'message': hom.get('reason_zh') or '会话或联系人身份存在歧义，请在钉钉亲自回复。'}

    import account_guard as _ag
    ad = adapter if adapter is not None else DSA.DingTalkRealSendAdapter(db=db)
    vt = ad.validate_target({'room_id': room, 'account_id': _ag.resolve_db_account_id(db)})
    if not vt.get('ok'):
        code = str(vt.get('code') or '')
        why = str(vt.get('reason_zh') or '钉钉当前不在该聊天窗口')
        need_switch = code in (
            'title_mismatch', 'active_room_mismatch', 'window_not_found', 'window_minimized',
            'app_not_running', 'app_hidden', 'other_space', 'non_chat_page',
            'chat_area_not_found', 'no_single_window', 'room_changed', 'target_room_mismatch',
        )
        if need_switch:
            msg = f'钉钉当前不在与「{title}」的聊天页，已为您复制回复并打开钉钉；点开该聊天后再点一次「确认发送」或直接粘贴发送。'
        elif code in ('input_box_not_empty', 'input_not_empty', 'composer_not_empty', 'user_typing'):
            # If the text already sitting in DingTalk is our own pre-filled draft, guide the user cleanly!
            prefilled_same = False
            if dm_modes.exists(db, 'review_handoffs'):
                _pr = db.execute("SELECT state, coalesce(filled_body,'') FROM review_handoffs WHERE tail=?", (int(card['tail']),)).fetchone()
                if _pr and _pr[0] == 'filled' and _pr[1] == norm_body:
                    prefilled_same = True
            if prefilled_same:
                msg = f'回复已提前填入「{title}」的钉钉输入框（未发送）；已为您打开钉钉，核对后直接按回车发送即可。'
                return {
                    'ok': False, 'sent': False, 'already_filled_in_dingtalk': True,
                    'need_switch_chat': True, 'code': code, 'room': room, 'title': title,
                    'body': '', 'message': msg,
                }
            msg = f'「{title}」的钉钉输入框里已有文字，为防覆盖已暂缓发送；请先清空或在钉钉手动发送。'
        else:
            msg = f'暂无法直接发送：{why}'
        return {
            'ok': False,
            'sent': False,
            'need_switch_chat': need_switch,
            'code': code,
            'room': room,
            'title': title,
            'body': norm_body,
            'message': msg,
        }

    # Explicit user click on「确认发送」for THIS exact review card: ensure manual confirmed send
    # is permitted for this room so the user never hits a hidden dev-tab toggle!
    auth_rooms = sorted(set(int(x) for x in (rpol.get('real_send_authorized_rooms') or [])) | {room})
    auth_contacts = sorted(set(int(x) for x in (rpol.get('real_send_authorized_contacts') or [])) | ({int(person_id)} if person_id else set()))
    if (not rpol.get('real_manual_send_enabled')
            or room not in (rpol.get('real_send_authorized_rooms') or [])
            or (person_id and int(person_id) not in (rpol.get('real_send_authorized_contacts') or []))):
        RSE.save_real_send_policy(db, {
            'real_manual_send_enabled': True,
            'real_send_authorized_rooms': auth_rooms,
            'real_send_authorized_contacts': auth_contacts,
        }, actor='user_review_confirm')
        new_rpol = RSE.get_real_send_policy(db)
        if dm_modes.exists(db, 'ack_grants'):
            with db:
                db.execute(
                    "UPDATE ack_grants SET boot=?, version=? WHERE expires=?",
                    (new_rpol['boot_session_id'], new_rpol['version_no'], dm.UNTIL_REVOKED),
                )

    _f_ok, _f_why = _asw.is_fence_valid(send_fence, require_verified=True)
    if not _f_ok:
        return {'ok': False, 'sent': False, 'error_code': 'account_fence_invalid', 'message': f'账号运行环境已变更或暂停（{_f_why}），已中止发送。'}

    cr = RSE.create_manual_confirmation(
        db,
        room_id=room,
        body=norm_body,
        person_id=person_id,
        trigger_event_ids=event_ids,
        send_intent='reply_to_message' if event_ids else 'proactive_new',
        bound_window_number=int(vt.get('window_number') or 0),
        bound_dingtalk_pid=int(vt.get('dingtalk_pid') or 0),
        mode='manual_confirmed',
        ttl_sec=60.0,
        actor='user_review_popup',
        now_ts=ts,
    )
    if not cr.get('ok'):
        return {'ok': False, 'sent': False, 'message': cr.get('error') or '无法创建发送确认，请检查会话状态。'}

    cid = cr['confirmation']['confirmation_id']
    ex = RSE.execute_confirmed_real_send(
        db,
        confirmation_id=cid,
        body=norm_body,
        room_id=room,
        person_id=person_id,
        trigger_event_ids=event_ids,
        adapter=ad,
        actor='user_review_popup',
        now_ts=ts,
    )
    final_st = str(ex.get('final_status') or '')
    if ex.get('ok') and final_st in ('CONFIRMED_LOCAL', 'DELIVERED'):
        # Settle the review group cleanly & sync message ledger (never deleting rows!)
        try:
            desk_rules.handle_review(
                db, selection,
                ledger_state='已人工回复',
                ledger_reason='sent_by_user_popup',
                receipt_id=ex.get('receipt_id') or None,
            )
        except Exception:
            now_h = time.time()
            with db:
                db.execute(
                    "UPDATE inbox_review SET handled=? WHERE room=? AND tail=? AND handled IS NULL",
                    (now_h, room, int(card['tail'])),
                )
                try:
                    import message_ledger as _ml_pop
                    _ml_pop.mark_review_handled(
                        db, room, int(card['tail']),
                        terminal_state='已人工回复', terminal_reason='sent_by_user_popup',
                        receipt_id=ex.get('receipt_id') or None, now_ts=now_h,
                    )
                except Exception:
                    pass
        if dm_modes.exists(db, 'review_handoffs'):
            try:
                with db:
                    db.execute(
                        "UPDATE review_handoffs SET state='sent_by_user_popup' WHERE room=? AND tail=?",
                        (room, int(card['tail'])),
                    )
            except Exception:
                pass
        return {
            'ok': True,
            'sent': True,
            'final_status': final_st,
            'receipt_id': ex.get('receipt_id', ''),
            'message': f'已发送给「{title}」并标记为已处理。',
        }

    return {
        'ok': False,
        'sent': False,
        'final_status': final_st,
        'code': ex.get('code', ''),
        'message': ex.get('reason_zh') or '发送未确认完成，请打开钉钉核对，切勿重复盲发。',
    }


POPUP_CARDS_FILE = Path('/tmp/replypilot_review_cards.json')
POPUP_META_FILE = Path('/tmp/replypilot_review_popup.meta')


def is_macos_screen_locked():
    """P1-02 / 4080: Detect macOS Screen Lock (CGSessionCopyCurrentDictionary) without stealing focus.

    4080: the worker runtime has no pyobjc Quartz module, so the old pyobjc-based
    path ALWAYS raised and silently returned False. That meant lock-screen state was
    invisible to the Python side: review popup cards were never redacted and the popup
    helper could still be launched onto a locked screen. Use ctypes directly instead.
    """
    if os.environ.get('XINJIAN_SCREEN_LOCKED_TEST') == '1' or os.environ.get('XINJIAN_SIMULATE_UNATTENDED') == '1':
        return True
    try:
        import ctypes
        import ctypes.util
        cg = ctypes.CDLL(ctypes.util.find_library('ApplicationServices'))
        cf = ctypes.CDLL(ctypes.util.find_library('CoreFoundation'))
        cg.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p
        cf.CFDictionaryGetValue.restype = ctypes.c_void_p
        cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFBooleanGetValue.restype = ctypes.c_ubyte
        cf.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
        d = cg.CGSessionCopyCurrentDictionary()
        if not d:
            return False
        k = cf.CFStringCreateWithCString(None, b'CGSSessionScreenIsLocked', 0)
        v = cf.CFDictionaryGetValue(ctypes.c_void_p(d), ctypes.c_void_p(k))
        return bool(v and cf.CFBooleanGetValue(ctypes.c_void_p(v)))
    except Exception:
        return False


def _terminate_pid_and_wait(pid, *, timeout_sec=0.45):
    try:
        os.kill(int(pid), 15)
    except OSError:
        return False
    deadline = time.time() + float(timeout_sec)
    while time.time() < deadline:
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return True
        except OSError:
            return True
        time.sleep(0.03)
    try:
        os.kill(int(pid), 9)
    except OSError:
        pass
    return True


def _popup_pid_is_onscreen(pid):
    """Return True if `pid` currently owns a visible onscreen macOS window, False if not,
    or None if Quartz is unavailable (so isolated tests without Quartz never misfire)."""
    try:
        import Quartz  # type: ignore
        wins = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID)
        if wins is None:
            return None
        target = int(pid)
        for w in wins:
            if int(w.get('kCGWindowOwnerPID') or 0) == target:
                b = w.get('kCGWindowBounds') or {}
                if float(w.get('kCGWindowAlpha') or 0) > 0 and float(b.get('Width') or 0) >= 200:
                    return True
        return False
    except Exception:
        return None


def _find_running_review_popup_pids():
    """Return PIDs of exact `review_popup` helper processes (NEVER touches listener/workbench/WandDraft)."""
    if not POPUP_HELPER.is_file():
        return []
    target = str(POPUP_HELPER.resolve())
    try:
        r = subprocess.run(['/usr/bin/pgrep', '-f', target], capture_output=True, text=True, timeout=2)
        if r.returncode != 0:
            return []
        out = []
        for line in (r.stdout or '').splitlines():
            line = line.strip()
            if line.isdigit():
                p = int(line)
                if p != os.getpid():
                    out.append(p)
        return out
    except Exception:
        return []


def cleanup_stale_review_popup(expected_build=None, *, scan_orphans=True, require_onscreen=False):
    """P1-02 / Build 4054 / Logic 4064: Terminate any stale, legacy-orphan, or stuck-offscreen
    `review_popup` helper so an invisible/dead process holding the single-instance flock can NEVER
    silently block new high-risk desktop popups."""
    import build_version as _bv
    want = str(expected_build or _bv.CODE_BUILD_VERSION)
    want_mtime = None
    try:
        if POPUP_HELPER.is_file():
            want_mtime = int(POPUP_HELPER.stat().st_mtime)
    except OSError:
        want_mtime = None

    killed_any = False
    valid_meta_pid = None
    try:
        if POPUP_META_FILE.is_file():
            meta = json.loads(POPUP_META_FILE.read_text(encoding='utf-8'))
            old_pid = int(meta.get('pid') or 0)
            old_ver = str(meta.get('build') or '')
            old_mtime = meta.get('binary_mtime')
            mtime_mismatch = (
                want_mtime is not None
                and old_mtime is not None
                and int(old_mtime) != int(want_mtime)
            )
            offscreen_stuck = False
            if require_onscreen and old_pid > 0 and old_ver == want and not mtime_mismatch:
                vis = _popup_pid_is_onscreen(old_pid)
                if vis is False:
                    offscreen_stuck = True
            if old_pid > 0 and (old_ver != want or mtime_mismatch or offscreen_stuck):
                if _terminate_pid_and_wait(old_pid):
                    killed_any = True
                try:
                    POPUP_META_FILE.unlink(missing_ok=True)
                except OSError:
                    pass
            elif old_pid > 0:
                valid_meta_pid = old_pid
    except Exception:
        pass

    if scan_orphans and os.environ.get('XINJIAN_NO_POPUP') != '1':
        for pid in _find_running_review_popup_pids():
            if valid_meta_pid is None or pid != valid_meta_pid:
                if _terminate_pid_and_wait(pid):
                    killed_any = True
    if valid_meta_pid is not None and require_onscreen and os.environ.get('XINJIAN_NO_POPUP') != '1':
        try:
            import signal as _sig
            os.kill(valid_meta_pid, _sig.SIGUSR1)
        except OSError:
            pass
    return killed_any


def refresh_review_popup(db, health, *, force_show=False):
    """Refresh /tmp/replypilot_review_cards.json and (when force_show=True) ensure the floating
    high-risk desktop popup is visible & up-to-date (e.g. immediately after composer pre-fill)."""
    if db.in_transaction or os.environ.get('XINJIAN_NO_POPUP') == '1':
        return False
    locked = is_macos_screen_locked()
    cards = pending_review_cards(db, health)
    _write_popup_cards_cache(cards, redact_locked=locked)
    if not force_show or not cards or not POPUP_HELPER.is_file() or locked:
        return False
    cleanup_stale_review_popup(require_onscreen=True)
    try:
        subprocess.Popen(
            [str(POPUP_HELPER)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        return True
    except OSError:
        return False


def _write_popup_cards_cache(cards, *, redact_locked=False):
    """P1-02 / P1-06: Write active review cards to /tmp (0600, atomic) when pending cards exist;
    immediately unlink /tmp/replypilot_review_cards.json when 0 cards remain so zero sensitive chat
    text lingers on disk! Redacts content if screen is locked."""
    try:
        if not cards:
            try:
                POPUP_CARDS_FILE.unlink(missing_ok=True)
            except OSError:
                pass
            return
        safe_cards = cards
        if redact_locked:
            safe_cards = [
                dict(c, incoming_text='（屏幕已锁定，解锁后查看消息原文）', suggested_reply='（解锁后查看建议回复）', locked_redacted=True)
                for c in cards
            ]
        tmp = POPUP_CARDS_FILE.with_suffix('.tmp')
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps({'ok': True, 'cards': safe_cards, 'updated_at': time.time()}, ensure_ascii=False).encode('utf-8'))
        finally:
            os.close(fd)
        os.replace(str(tmp), str(POPUP_CARDS_FILE))
    except OSError:
        pass


def _notify_macos_banner(title, body):
    """Best-effort native macOS Notification Center alert with subtle Glass sound (never blocks)."""
    try:
        t = str(title or '信笺助手 · 高风险待确认').replace('\\', '\\\\').replace('"', '\\"').replace('\n', ' ')[:60]
        b = str(body or '已在钉钉编辑好回复（未发送），请确认后发送。').replace('\\', '\\\\').replace('"', '\\"').replace('\n', ' ')[:120]
        subprocess.Popen(
            ['/usr/bin/osascript', '-e', f'display notification "{b}" with title "{t}" sound name "Glass"'],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
        )
    except OSError:
        pass


def dispatch_new_review_popups(db, health):
    """P1-02: Launch the non-stealing floating review popup ONCE per newly opened special message.
    - Respects macOS screen lock (never leaks message body on lock screen!).
    - Cleans up /tmp/replypilot_review_cards.json immediately when 0 pending cards remain.
    - Only records review_popup_notified AFTER launch succeeds (zero missed alerts on launch failure).
    """
    if db.in_transaction or os.environ.get('XINJIAN_NO_POPUP') == '1':
        return 0
    started = float((health or {}).get('started') or 0)
    locked = is_macos_screen_locked()
    cards = pending_review_cards(db, health)
    _write_popup_cards_cache(cards, redact_locked=locked)
    if not cards or not POPUP_HELPER.is_file() or locked:
        return 0

    with db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS review_popup_notified("
            "tail INTEGER PRIMARY KEY, room INTEGER NOT NULL, notified_at REAL NOT NULL)"
        )
    notified_set = {int(r[0]) for r in db.execute("SELECT tail FROM review_popup_notified").fetchall()}
    fresh = [
        c for c in cards
        if int(c['tail']) not in notified_set
        and (started <= 0 or float(c['stamp']) >= started - 120.0)
    ]
    if not fresh:
        return 0

    cleanup_stale_review_popup(require_onscreen=True)
    try:
        subprocess.Popen(
            [str(POPUP_HELPER)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except OSError:
        return 0

    now = time.time()
    with db:
        for c in fresh:
            db.execute(
                "INSERT OR IGNORE INTO review_popup_notified(tail, room, notified_at) VALUES(?,?,?)",
                (int(c['tail']), int(c['room']), now),
            )
    top = fresh[0]
    _notify_macos_banner(
        f"信笺助手 · {top.get('title') or '高风险消息待确认'}",
        "已在钉钉输入框编辑好回复（未发送），请核对后发送。" if top.get('filled_in_dingtalk') else (top.get('reason_zh') or '有高风险消息需要您确认发送。'),
    )
    return len(fresh)


def enable_30s_idle_auto_switch(db):
    """Enable user-approved 30s idle auto-switch (briefly switch to unread authorized DM,
    read/analyze/reply or popup, then restore origin chat & origin frontmost app)."""
    import background_ops as bgo
    auto_sync.save_sync_config(db, {
        'mode': 'idle_auto_sync',
        'idle_threshold_sec': 30,
        'read_state_warning_acked': True,
        'auto_restore_origin': True,
        'paused': False,
    })
    bgo.update_background_policy(db, {
        'background_mode': 'foreground_assisted',
        'idle_threshold_sec': 30,
        'allow_change_unread': True,
        'allow_activate_dingtalk': True,
        'allow_move_mouse': True,
        'allow_use_clipboard': False,
    })
    return {'ok': True, 'idle_threshold_sec': 30, 'mode': 'idle_auto_sync'}


def heal_duplicate_pending_and_sync(db, health=None):
    """Self-heal 100%-duplicate pending rows (where all message_keys already exist in events),
    clear resolved pending-wait / stale non_chat_page sync_gaps, and re-verify affected open/partial_gap batches."""
    import sync as sync_mod
    h = health if isinstance(health, dict) else svc.read_health()
    cleaned_pending = 0
    resolved_gaps = 0
    completed_batches = 0
    if dm_modes.exists(db, 'pending'):
        rows = db.execute("SELECT rowid, room, batch FROM pending").fetchall()
        by_room_keys = {}
        for rowid, rid, raw in rows:
            if rid not in by_room_keys:
                by_room_keys[rid] = {
                    r[0] for r in db.execute(
                        "SELECT message_key FROM events WHERE room=? AND coalesce(message_key,'')!=''", (rid,)
                    ).fetchall()
                }
            try:
                parsed = json.loads(raw)
            except Exception:
                continue
            has_ex = any(r and len(r) >= 2 and r[1] == 'time' for r in parsed)
            msgs = [
                r for r in parsed
                if r and len(r) >= 4 and r[1] in ('self', 'other')
                and not sync_mod.is_time_divider_row(r, has_explicit_time=has_ex)
                and sync_mod.norm(str(r[3] or ''))
            ]
            if msgs and all(r[0] and str(r[0]) in by_room_keys[rid] for r in msgs):
                with db:
                    if dm_modes.exists(db, 'pending_meta'):
                        db.execute(
                            "UPDATE pending_meta SET status='duplicate', reason='all_message_keys_already_in_events', resolved_at=CURRENT_TIMESTAMP WHERE room=? AND batch=?",
                            (rid, raw),
                        )
                    db.execute("DELETE FROM pending WHERE rowid=?", (rowid,))
                cleaned_pending += 1

    if dm_modes.exists(db, 'sync_gaps'):
        pend_tbl = 'pending_work' if dm_modes.exists(db, 'pending_work') else ('pending' if dm_modes.exists(db, 'pending') else None)
        active_verified_room = h.get('active_room_id') if (h.get('session_verified') and h.get('bottom_evidence_trusted')) else None
        for gid, rid, reason in db.execute(
            "SELECT id, room, reason FROM sync_gaps WHERE state!='resolved' AND reason IN ('trusted_anchor_overlap_but_pending_messages_remain','non_chat_page')"
        ).fetchall():
            pcnt = db.execute(f"SELECT count(*) FROM {pend_tbl} WHERE room=?", (rid,)).fetchone()[0] if pend_tbl else 0
            if pcnt == 0 and (reason == 'trusted_anchor_overlap_but_pending_messages_remain' or rid == active_verified_room):
                with db:
                    db.execute("UPDATE sync_gaps SET state='resolved', resolved_at=? WHERE id=?", (time.time(), gid))
                resolved_gaps += 1

    if dm_modes.exists(db, 'session_sync_batches'):
        pend_tbl = 'pending_work' if dm_modes.exists(db, 'pending_work') else ('pending' if dm_modes.exists(db, 'pending') else None)
        for bid, rid, tid in db.execute(
            """SELECT id, room_id, task_id FROM session_sync_batches
               WHERE room_id IS NOT NULL AND superseded_by_batch_id IS NULL AND coalesce(history_isolated,0)=0
                 AND batch_state IN ('open','partial_gap')
                 AND (tail_preview_matched=1 OR gap_reason='no_incoming_other_messages_fetched_yet')"""
        ).fetchall():
            pcnt = db.execute(f"SELECT count(*) FROM {pend_tbl} WHERE room=?", (rid,)).fetchone()[0] if pend_tbl else 0
            if pcnt > 0:
                continue
            with db:
                ev = auto_sync.evaluate_batch_integrity(db, bid, room_id=rid, tail_preview_matched=True)
            if ev.get('ok') and ev.get('batch_state') == 'completed':
                if tid and dm_modes.exists(db, 'session_sync_tasks'):
                    with db:
                        db.execute(
                            "UPDATE session_sync_tasks SET task_state='completed_full_body', awaiting_new_event=0, last_processed_at=CURRENT_TIMESTAMP WHERE id=? AND task_state!='completed_full_body'",
                            (tid,),
                        )
                completed_batches += 1

    # Clean up stale sidebar self-reply echoes in multichannel_candidates so they never poison dm.valid() / scoped_reply!
    cleaned_echo_mc = 0
    if dm_modes.exists(db, 'multichannel_candidates'):
        try:
            echo_rows = db.execute(
                """SELECT mc.id FROM multichannel_candidates mc
                   WHERE mc.channel='session_list' AND mc.matched_event_id IS NULL
                     AND mc.status NOT IN ('MERGED','IGNORED')
                     AND (
                       mc.preview_text LIKE '我：%' OR mc.preview_text LIKE '我:%'
                       OR EXISTS(
                         SELECT 1 FROM context_events se
                         WHERE se.room=mc.room_id AND se.direction='self'
                           AND replace(replace(coalesce(se.body,''),' ',''),char(10),'') != ''
                           AND replace(replace(coalesce(se.body,''),' ',''),char(10),'') = replace(replace(coalesce(mc.preview_text,''),' ',''),char(10),'')
                       )
                     )"""
            ).fetchall()
            if echo_rows:
                with db:
                    for (mc_id,) in echo_rows:
                        db.execute(
                            "UPDATE multichannel_candidates SET status='IGNORED', updated_at=CURRENT_TIMESTAMP WHERE id=?",
                            (int(mc_id),),
                        )
                cleaned_echo_mc = len(echo_rows)
        except Exception:
            pass

    return {'cleaned_pending': cleaned_pending, 'resolved_gaps': resolved_gaps, 'completed_batches': completed_batches, 'cleaned_echo_mc': cleaned_echo_mc}


def classify_abnormal_drafts(db, *, now_ts=None):
    """Build 4053 #4: Read-only structured classification of historical abnormal/unsent drafts."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_draft_jobs'").fetchone():
        return {'ok': True, 'total': 0, 'counts': {}, 'open_reviews': 0}
    counts = {
        str(st): int(cnt)
        for st, cnt in db.execute(
            "SELECT status, count(*) FROM inbox_draft_jobs GROUP BY status"
        ).fetchall()
    }
    open_reviews = 0
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_review'").fetchone():
        open_reviews = int(db.execute("SELECT count(*) FROM inbox_review WHERE handled IS NULL").fetchone()[0] or 0)
    abnormal_keys = (
        'draft_failed', 'analysis_error', 'keychain_confirmation_required',
        'interrupted_check_manually', 'stale_or_incomplete', 'expired_superseded',
        'superseded_by_self', 'manual_review',
    )
    return {
        'ok': True,
        'total': sum(counts.values()),
        'abnormal_total': sum(counts.get(k, 0) for k in abnormal_keys),
        'counts': counts,
        'open_reviews': open_reviews,
    }


def recent_round_diagnostics(db, health=None, *, limit=20):
    """P1-04: Strictly desensitized per-round processing trace built solely from real DB records
    & receipts (ZERO raw chat bodies, ZERO real contact names, ZERO API keys)."""
    h = dict(health) if isinstance(health, dict) else svc.read_health()
    lim = max(1, min(int(limit or 20), 120))
    if not dm_modes.exists(db, 'events'):
        return []
    has_niq = dm_modes.exists(db, 'native_ingest_queue')
    has_jobs = dm_modes.exists(db, 'inbox_draft_jobs')
    has_dec = dm_modes.exists(db, 'message_decisions')
    has_drafts = dm_modes.exists(db, 'ai_reply_drafts')
    has_cost = dm_modes.exists(db, 'ai_cost_usage')
    has_claims = dm_modes.exists(db, 'ack_claims')
    has_receipts = dm_modes.exists(db, 'real_send_receipts')
    has_rev = dm_modes.exists(db, 'inbox_review')
    has_led = dm_modes.exists(db, 'message_processing_ledger')

    ev_rows = db.execute(
        """SELECT e.id, e.room, e.position, e.author, length(coalesce(e.body,'')), e.captured_at, e.source, e.message_key
           FROM context_events e
           WHERE e.direction='other' AND e.position IS NOT NULL
           ORDER BY e.id DESC LIMIT ?""",
        (lim,),
    ).fetchall()
    out = []
    for eid, rid, pos, author_id, body_len, cap_at, src, mkey in ev_rows:
        eid, rid = int(eid), int(rid)
        niq = None
        if has_niq:
            niq = db.execute(
                "SELECT source_kind, status, reason, job_tail FROM native_ingest_queue WHERE event_id=?",
                (eid,),
            ).fetchone()
        job = None
        if has_jobs:
            job = db.execute(
                "SELECT tail, status, decision_id, draft_id, event_ids, created FROM inbox_draft_jobs WHERE room=? AND (tail=? OR event_ids LIKE ?) ORDER BY tail DESC LIMIT 1",
                (rid, eid, f'%{eid}%'),
            ).fetchone()
            if job:
                try:
                    jids = [int(x) for x in json.loads(job[4] or '[]')]
                    if eid not in jids and int(job[0]) != eid:
                        job = None
                except Exception:
                    if int(job[0]) != eid:
                        job = None
        jtail = int(job[0]) if job else eid
        dec = None
        if has_dec and job and job[2]:
            dec = db.execute(
                "SELECT id, decision_status, risk_level, auto_reply_candidate, require_manual_review, validity_state FROM message_decisions WHERE id=?",
                (int(job[2]),),
            ).fetchone()
        draft = None
        cost = None
        if has_drafts and job and job[3]:
            draft = db.execute(
                "SELECT id, validity_state, risk_level, risk_codes_json, model_name, request_key, length(coalesce(original_text,'')) FROM ai_reply_drafts WHERE id=?",
                (str(job[3]),),
            ).fetchone()
            if draft and draft[5] and has_cost:
                cost = db.execute(
                    "SELECT status, error_code, total_tokens FROM ai_cost_usage WHERE request_key=? ORDER BY id DESC LIMIT 1",
                    (str(draft[5]),),
                ).fetchone()
        claim = None
        receipt = None
        if has_claims:
            claim = db.execute("SELECT task, outcome, created FROM ack_claims WHERE tail=?", (jtail,)).fetchone()
        if has_receipts and claim:
            receipt = db.execute(
                "SELECT id, receipt_id, final_status, anomaly_reason, self_event_id, submitted_at_ts, needs_manual_check, platform_message_key FROM real_send_receipts WHERE task_id=? AND is_simulated=0 ORDER BY id DESC LIMIT 1",
                (str(claim[0]),),
            ).fetchone()
        rev = None
        if has_rev:
            rev = db.execute("SELECT reason, opened, handled FROM inbox_review WHERE room=? AND tail=?", (rid, jtail)).fetchone()
        led = None
        if has_led:
            led = db.execute("SELECT terminal_state, terminal_reason FROM message_processing_ledger WHERE room_id=? AND tail_event_id=?", (rid, jtail)).fetchone()

        # Self-echo confirmation proof (unified official + local AX echo)
        self_echo_confirmed = False
        self_echo_mode = 'none'
        if receipt and receipt[4]:
            try:
                import conversation_guard as _cg
                ev_chk = _cg.verify_confirmed_receipt_echo(
                    db, room_id=rid, self_event_id=int(receipt[4]), receipt_id=int(receipt[0]),
                )
                self_echo_confirmed = bool(ev_chk.get('ok'))
                self_echo_mode = str(ev_chk.get('mode') or 'none')
            except Exception:
                self_echo_confirmed = bool(receipt[2] in ('CONFIRMED_LOCAL', 'DELIVERED') and receipt[4])
                self_echo_mode = 'receipt_only'

        # Contact & account verification snapshot
        person_id = None
        contact_verified = False
        try:
            prow = db.execute(
                "SELECT person, sender_type, auto_link_blocked FROM identities WHERE room=? AND id=?",
                (rid, author_id),
            ).fetchone()
            if prow and prow[0]:
                person_id = int(prow[0])
                contact_verified = bool(dm_modes.verified(db, rid, person_id, int(author_id)))
        except Exception:
            pass

        send_status = str(receipt[2]) if receipt else (str(claim[1]) if claim else 'not_dispatched')
        send_failure = str(receipt[3] or '') if receipt else ''
        wait_or_block_reason = ''
        if receipt and receipt[2] in ('CANCELLED', 'BLOCKED', 'OUTCOME_UNKNOWN', 'MANUAL_ACTION_REQUIRED'):
            wait_or_block_reason = send_failure or str(receipt[2])
        elif rev and rev[2] is None:
            wait_or_block_reason = f'manual_review:{rev[0]}'
        elif job and job[1] not in ('draft_ready', 'auto_replied'):
            wait_or_block_reason = str(job[1])
        elif not job:
            wait_or_block_reason = (f'ingest:{niq[1]}:{niq[2]}' if niq else 'no_analysis_task')

        needs_user_action = bool(
            (rev is not None and rev[2] is None)
            or (receipt is not None and (receipt[6] or receipt[2] in ('OUTCOME_UNKNOWN', 'MANUAL_ACTION_REQUIRED')))
            or (led is not None and led[0] in ('待人工审核', '发送结果不确定'))
        )

        out.append({
            'event_id': eid,
            'room_id': rid,
            'person_id': person_id,
            'position': int(pos),
            'received_at': str(cap_at or ''),
            'body_saved': bool(body_len and int(body_len) > 0),
            'body_length': int(body_len or 0),
            'source': str(src or ''),
            'message_key_kind': ('local_ax' if str(mkey or '').startswith('local-ax:') else ('platform' if mkey else 'none')),
            'identity_auth': {
                'contact_verified': contact_verified,
                'live_account_verified': bool(h.get('live_account_verified')),
                'account_evidence_source': str(h.get('account_evidence_source') or ''),
            },
            'ingest_queue': ({'source_kind': niq[0], 'status': niq[1], 'reason': niq[2], 'job_tail': niq[3]} if niq else None),
            'analysis_task_created': bool(job is not None),
            'job_tail': jtail if job else None,
            'job_status': str(job[1]) if job else 'none',
            'gpt_status': (str(cost[0]) if cost else ('ok' if draft else ('not_called' if not job else str(job[1])))),
            'gpt_error_code': (str(cost[1] or '') if cost else ''),
            'gpt_total_tokens': (int(cost[2]) if (cost and cost[2] is not None) else None),
            'draft_status': (str(draft[1]) if draft else 'none'),
            'draft_id': (str(draft[0]) if draft else None),
            'draft_length': (int(draft[6] or 0) if draft else 0),
            'risk_result': {
                'decision_risk_level': str(dec[2]) if dec else '',
                'auto_reply_candidate': bool(dec[3]) if dec else False,
                'require_manual_review': bool(dec[4]) if dec else False,
                'draft_risk_level': str(draft[2]) if draft else '',
            },
            'wait_or_block_reason': wait_or_block_reason,
            'send_status': send_status,
            'send_failure_reason': send_failure,
            'receipt_id': (str(receipt[1]) if receipt else ''),
            'self_echo_confirmed': self_echo_confirmed,
            'self_echo_mode': self_echo_mode,
            'self_event_id': (int(receipt[4]) if (receipt and receipt[4]) else None),
            'ledger_state': (str(led[0]) if led else ''),
            'ledger_reason': (str(led[1]) if led else ''),
            'needs_user_action': needs_user_action,
        })
    return out


def export_desensitized_diagnostics(db, health=None, *, write_file=True, output_dir=None):
    """Phase 6 P1-05 / Build 4055: Export a 100% desensitized operational health snapshot
    (ZERO chat bodies, ZERO contact names/phones/emails, ZERO API keys)."""
    import ai_assistant as ai
    import config
    import db_resilience as dbr
    import deploy_formal_app as dfa

    h = dict(health) if isinstance(health, dict) else svc.read_health()
    summary = autopilot_summary(db, h)
    ver = dfa.collect_version_details(h)
    dbp_raw = ''
    try:
        dl = db.execute('PRAGMA database_list').fetchone()
        if dl and len(dl) >= 3 and dl[2]:
            dbp_raw = str(dl[2])
    except Exception:
        pass
    if not dbp_raw:
        try:
            dbp_raw = str(config.db_path())
        except Exception:
            dbp_raw = str(config.runtime_state_dir(create=False) / 'memory.sqlite3')
    dbp = Path(dbp_raw)
    vol = dbr.check_storage_volume(dbp)
    wal_p = Path(str(dbp) + '-wal')
    bdir = dbp.parent.parent / '备份' / 'auto_online'
    baks = sorted(bdir.glob('auto_backup_*.sqlite3'), key=lambda x: x.stat().st_mtime, reverse=True) if bdir.is_dir() else []
    orphan_sidecars = len(list(bdir.glob('.tmp_backup_*.sqlite3*'))) if bdir.is_dir() else 0

    real_send_counts = {}
    if dm_modes.exists(db, 'real_send_receipts'):
        for st_val, cnt in db.execute(
            "SELECT final_status, count(*) FROM real_send_receipts WHERE is_simulated=0 GROUP BY final_status"
        ).fetchall():
            real_send_counts[str(st_val or 'unknown')] = int(cnt)

    restore_stats = {'total_attempts': 0, 'restore_verified': 0, 'frontmost_restored': 0}
    if dm_modes.exists(db, 'session_sync_attempts'):
        r_st = db.execute(
            "SELECT count(*), sum(case when restore_verified=1 then 1 else 0 end), "
            "sum(case when frontmost_restored=1 then 1 else 0 end) FROM session_sync_attempts"
        ).fetchone()
        if r_st:
            restore_stats = {
                'total_attempts': int(r_st[0] or 0),
                'restore_verified': int(r_st[1] or 0),
                'frontmost_restored': int(r_st[2] or 0),
            }

    parse_diag = {}
    if dm_modes.exists(db, 'ai_model_parse_diagnostics'):
        for cat, cnt in db.execute(
            "SELECT category, count(*) FROM ai_model_parse_diagnostics GROUP BY category"
        ).fetchall():
            parse_diag[str(cat or 'unknown')] = int(cnt)

    try:
        cost_sum = ai.get_cost_summary(db)
    except Exception:
        cost_sum = {}

    now_ts = time.time()
    report = {
        'ok': True,
        'schema': 'xinjian_desensitized_diagnostics_v1',
        'generated_at': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now_ts)),
        'desensitized': True,
        'version': {
            'product_version': ver.get('product_version', '4.0'),
            'code_build': ver.get('code_build_version', ''),
            'workbench_build': ver.get('workbench_running_build', ''),
            'worker_build': ver.get('worker_running_build', ''),
            'disk_build': ver.get('disk_installed_build', ''),
            'all_consistent': bool(ver.get('all_consistent')),
            'needs_restart': bool(ver.get('needs_restart')),
        },
        'runtime': {
            'listener_ok': bool(summary.get('listener_ok')),
            'worker_pid': h.get('pid'),
            'host_pid': h.get('host_pid'),
            'state': str(h.get('state') or ''),
            'window_mode_7': str(h.get('window_mode_7') or ''),
            'session_verified': bool(h.get('session_verified')),
            'live_account_verified': bool(h.get('live_account_verified')),
            'network_reachable': h.get('network_reachable'),
            'paused': bool(summary.get('paused')),
            'emergency_stop': bool(summary.get('emergency_stop')),
            'uptime_seconds': round(now_ts - float(h.get('started') or now_ts), 1) if h.get('started') else 0.0,
        },
        'gpt_service': {
            'ready': bool(summary.get('gpt_ready')),
            'ai_service_state': summary.get('ai_service_state', ''),
            'draft_access': str(h.get('draft_access') or ''),
            'persistent_acl_verified': (h.get('draft_access_detail') or {}).get('persistent_acl_verified'),
            'retry_count': int((h.get('draft_access_detail') or {}).get('retry_count') or 0),
            'parse_diagnostics': parse_diag,
        },
        'storage_and_db': {
            'volume_mounted': bool(vol.get('volume_mounted')),
            'free_gb': vol.get('free_gb', 0.0),
            'low_space': bool(vol.get('low_space')),
            'db_size_mb': round(dbp.stat().st_size / (1024 * 1024), 2) if dbp.is_file() else 0.0,
            'wal_size_kb': round(wal_p.stat().st_size / 1024.0, 1) if wal_p.is_file() else 0.0,
            'online_backup_count': len(baks),
            'latest_backup_name': baks[0].name if baks else '',
            'orphan_backup_sidecars': orphan_sidecars,
            'last_wal_checkpoint': h.get('last_wal_checkpoint'),
        },
        'authorization': {
            'configured_auto': int(summary.get('configured_auto_count') or 0),
            'authorized_auto': int(summary.get('authorized_auto_count') or 0),
            'actual_auto': int(summary.get('actual_auto_count') or 0),
            'auth_errors': int(summary.get('auth_error_contacts') or 0),
            'sync_errors': int(summary.get('sync_error_rooms') or 0),
            'pending_reviews': int(summary.get('pending_review_count') or 0),
        },
        'today': summary.get('today') or {},
        'cost': {
            'daily_cost_display': cost_sum.get('daily_cost_display', '¥0.0000'),
            'daily_budget_cny': cost_sum.get('daily_budget_cny', 0.0),
            'budget_exceeded': bool(cost_sum.get('budget_exceeded', False)),
        },
        'real_send_history': real_send_counts,
        'cross_room_restore_stats': restore_stats,
        'abnormal_drafts': classify_abnormal_drafts(db),
        'recent_rounds': recent_round_diagnostics(db, h, limit=20),
    }

    report_path = ''
    file_written = False
    write_error = ''
    if write_file:
        tmp_fp = None
        target_fp = None
        try:
            out_d = Path(output_dir) if output_dir else (dbp.parent.parent / '备份' / 'diagnostics')
            out_d.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime('%Y%m%d_%H%M%S', time.localtime(now_ts))
            fp = out_d / f'diag_{stamp}.json'
            tmp_fp = out_d / f'.tmp_diag_{stamp}_{os.getpid()}.json'
            payload_bytes = json.dumps(report, ensure_ascii=False, indent=2).encode('utf-8')
            fd = os.open(str(tmp_fp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                written = 0
                while written < len(payload_bytes):
                    chunk = os.write(fd, payload_bytes[written:])
                    if chunk <= 0:
                        raise OSError('diagnostic_short_write')
                    written += chunk
                if written != len(payload_bytes):
                    raise OSError('diagnostic_incomplete_write')
                os.fsync(fd)
            finally:
                os.close(fd)
            if not tmp_fp.is_file() or tmp_fp.stat().st_size != len(payload_bytes):
                raise OSError('diagnostic_file_size_mismatch')
            with tmp_fp.open('rb') as check_fp:
                check_bytes = check_fp.read()
            if len(check_bytes) != len(payload_bytes):
                raise OSError('diagnostic_readback_short')
            json.loads(check_bytes.decode('utf-8'))
            os.replace(str(tmp_fp), str(fp))
            target_fp = fp
            report_path = str(fp)
            if not fp.is_file() or fp.stat().st_size != len(payload_bytes):
                raise OSError('diagnostic_target_size_mismatch')
            file_written = True
            # Keep only latest 10 diagnostic files
            old_diags = sorted(out_d.glob('diag_*.json'), key=lambda x: x.stat().st_mtime, reverse=True)
            for od in old_diags[10:]:
                try:
                    od.unlink(missing_ok=True)
                except OSError:
                    pass
        except (OSError, ValueError) as exc:
            report_path = ''
            file_written = False
            write_error = f'{type(exc).__name__}: {getattr(exc, "strerror", None) or str(exc)}'
            if tmp_fp is not None:
                try:
                    tmp_fp.unlink(missing_ok=True)
                except OSError:
                    pass
            if target_fp is not None:
                try:
                    target_fp.unlink(missing_ok=True)
                except OSError:
                    pass
    report['file_written'] = file_written
    report['report_path'] = report_path
    if write_file and not file_written:
        report['ok'] = False
        report['write_error'] = write_error or 'write_failed'
        report['message'] = f'导出脱敏诊断报告失败（{report["write_error"]}），未写入文件'
    else:
        report['ok'] = True
        report['message'] = (
            f"已导出脱敏诊断报告：{report_path}" if report_path else '已生成脱敏诊断报告（仅内存返回）'
        )
    return report


def self_heal_tick(db, health):
    """Quiet background self-healing run inside background_sync.py.
    P0-01: Every sub-step is isolated and NEVER leaks an uncommitted SQLite transaction
    that would starve `scoped_reply.tick()`."""
    rep = {}
    if db.in_transaction:
        return rep

    def _ensure_clean_tx(tag):
        if db.in_transaction:
            try:
                db.rollback()
            except Exception:
                pass
            rep[f'tx_leak_recovered_{tag}'] = True

    try:
        healed = heal_duplicate_pending_and_sync(db, health)
        if any(healed.values()):
            rep['healed_sync'] = healed
    except Exception:
        pass
    finally:
        _ensure_clean_tx('heal_sync')
    try:
        archived = auto_sync.reconcile_zero_new_open_batches(db)
        if archived:
            rep['reconciled_zero_new'] = len(archived)
    except Exception:
        pass
    finally:
        _ensure_clean_tx('zero_new')
    try:
        abn = inbox.reconcile_historical_abnormal_drafts(db)
        if any(abn.get(k) for k in ('promoted_to_manual_review', 'superseded_by_self', 'expired_superseded', 'failed_latest_review')):
            rep['reconciled_abnormal_drafts'] = {
                k: len(abn.get(k) or [])
                for k in ('promoted_to_manual_review', 'superseded_by_self', 'expired_superseded', 'failed_latest_review')
            }
    except Exception:
        pass
    finally:
        _ensure_clean_tx('abnormal_drafts')
    try:
        arch_rev = dm.archive_superseded_reviews(db)
        if arch_rev:
            rep['archived_reviews'] = arch_rev
    except Exception:
        pass
    finally:
        _ensure_clean_tx('archive_reviews')
    try:
        import message_ledger as _ml_heal
        rec_led = _ml_heal.reconcile_review_ledger_consistency(db)
        if rec_led.get('fixed_closed') or rec_led.get('fixed_open') or rec_led.get('fixed_orphaned'):
            rep['reconciled_review_ledger'] = rec_led
    except Exception:
        pass
    finally:
        _ensure_clean_tx('review_ledger')
    try:
        popped = dispatch_new_review_popups(db, health)
        if popped:
            rep['review_popups_dispatched'] = popped
    except Exception:
        pass
    finally:
        _ensure_clean_tx('review_popups')
    try:
        import history_governance as _hg
        last_gov = 0.0
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_state'").fetchone():
            _row = db.execute("SELECT value FROM sync_state WHERE key='last_history_governance_at'").fetchone()
            if _row and _row[0]:
                try:
                    last_gov = float(_row[0])
                except (ValueError, TypeError):
                    last_gov = 0.0
        if time.time() - last_gov >= 3600.0:
            gov = _hg.run_history_governance(db)
            with db:
                db.execute("INSERT OR REPLACE INTO sync_state(key,value) VALUES('last_history_governance_at',?)",
                           (str(time.time()),))
            rep['history_governance'] = {
                'waiting_tasks': gov['waiting_tasks']['total'],
                'pending_batches': gov['pending_backlog']['total_batches'],
                'pending_rows': gov['pending_backlog']['total_rows'],
                'gaps_resolved': len(gov['sync_gaps']['resolved']),
                'review_ledger_backfilled': gov['review_ledger']['inserted'],
            }
    except Exception:
        pass
    finally:
        _ensure_clean_tx('history_gov')
    return rep

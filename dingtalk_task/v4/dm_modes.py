"""Four workbench modes. Persisted selections never stand in for a sending grant."""
import hashlib
import json
import time

import dm_rename
import personal_rules as dm
import reply_policy as rp
import role_rules as rr
import scoped_reply as sr

NAMES={'off':'不回复','listen':'仅记录','draft':'人工审核','natural':'自动回复'}
ALLOWED_TEMP_MINUTE_PRESETS=(10,30,60,120,240)
MIN_TEMP_MINUTES=5
MAX_TEMP_MINUTES=1440


def _normalize_temp_minutes(val, default=60):
    if val is None or val == '':
        return int(default)
    if isinstance(val, bool):
        raise ValueError('无效临时授权时长')
    try:
        mins = int(val)
    except Exception:
        raise ValueError('无效临时授权时长')
    if not (MIN_TEMP_MINUTES <= mins <= MAX_TEMP_MINUTES):
        raise ValueError(f'临时授权时长需在 {MIN_TEMP_MINUTES} 至 {MAX_TEMP_MINUTES} 分钟之间')
    return mins
CATEGORY_ROLES=('同事','普通联系人','客户','领导','供应商','合作伙伴','特别关注')
# P0-05 (Build 4050): Extended category taxonomy supporting all recommended user groups
EXTENDED_CATEGORY_ROLES=('同事','普通联系人','客户','领导','重要联系人','供应商','合作伙伴','特别关注','陌生人','机器人','禁止回复')
RECOMMENDED_CATEGORY_DEFAULTS={
    '同事': 'natural',
    '普通联系人': 'natural',
    '客户': 'draft',
    '领导': 'draft',
    '重要联系人': 'draft',
    '供应商': 'draft',
    '合作伙伴': 'draft',
    '特别关注': 'draft',
    '陌生人': 'listen',
    '机器人': 'listen',
    '禁止回复': 'off',
}

# P0-03 (Build 4047): Base 15 live runtime states (preserved for backward compatibility)
LIVE_STATES={
    'auto_running': '🟢 自动回复运行中',
    'review_running': '🟢 人工审核运行中',
    'listen_only': '🔵 仅监听',
    'off': '⚪ 已关闭',
    'waiting_new_message': '🟡 等待新消息',
    'merging_burst': '🟡 正在合并连续消息',
    'restoring_gpt': '🟡 正在恢复 GPT',
    'verifying_integrity': '🟡 正在核验消息完整性',
    'waiting_identity': '🟡 等待联系人身份确认',
    'input_occupied': '🟠 输入框已有内容',
    'waiting_human_review': '🔵 存在待审核草稿',
    'gpt_unavailable': '🔴 GPT 授权不可用',
    'sync_error': '🔴 消息同步不完整',
    'listener_error': '🔴 后台监听异常',
    'send_unconfirmed': '🔴 发送结果未确认',
}

# P0-03 (Build 4050): Strictly separate grant revoked/expired, GPT unconfigured, and user paused
# from `waiting_human_review` so inactive grants are NEVER confused with pending review messages!
ALL_LIVE_STATES=dict(LIVE_STATES, **{
    'grant_revoked': '🟠 自动发送授权已撤销',
    'grant_expired': '🟠 自动发送授权已过期',
    'gpt_unconfigured': '🔴 GPT 尚未授权',
    'user_paused': '⚪ 用户主动暂停',
})


def exists(db,table):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone())


def defaults(db, *, include_extended=False):
    old=rr.enabled(db)
    role_list = EXTENDED_CATEGORY_ROLES if include_extended else CATEGORY_ROLES
    modes={r:('natural' if r in old else ('off' if r == '禁止回复' else 'listen')) for r in role_list}
    if exists(db,'dm_category_modes'):
        for role, mode in db.execute('SELECT role,mode FROM dm_category_modes'):
            if role in modes and mode in NAMES:
                modes[role]=mode
    return modes


def source(db,rule):
    if not rule:return None
    if exists(db,'dm_mode_source'):
        row=db.execute('SELECT origin FROM dm_mode_source WHERE room=? AND revision=?',
                       (rule['room'],rule['revision'])).fetchone()
        if row:return row[0]
    if rr.installed(db) and db.execute('SELECT 1 FROM dm_role_members WHERE room=? AND grant_id=?',
                                      (rule['room'],rule['grant_id'])).fetchone():return 'category'
    return 'personal'


def _install(db):
    db.execute('CREATE TABLE IF NOT EXISTS dm_category_modes(role TEXT PRIMARY KEY,mode TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS dm_mode_source(room INTEGER PRIMARY KEY, revision TEXT NOT NULL, origin TEXT NOT NULL, epoch REAL)')
    db.execute('CREATE TABLE IF NOT EXISTS dm_role_rules(role TEXT PRIMARY KEY,enabled INTEGER NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS dm_role_members(room INTEGER PRIMARY KEY,person INTEGER NOT NULL,author INTEGER NOT NULL,role TEXT NOT NULL,grant_id TEXT UNIQUE NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS dm_role_access(source TEXT,target TEXT PRIMARY KEY,epoch REAL,boot TEXT)')


def remember_source(db,room,origin):
    if not db.in_transaction:raise ValueError('需要在保存规则时确认来源')
    _install(db)
    rule=dm.get(db,room)
    db.execute('''INSERT OR REPLACE INTO dm_mode_source VALUES(?,?,?,
        (SELECT epoch FROM inbox_draft_consent WHERE enabled=1 AND id=1))''',(room,rule['revision'],origin))


def verified(db,room,person,author):
    import account_guard as _ag
    acct = _ag.resolve_db_account_id(db)
    return (not dm_rename.pending(db,room,person,author) and sr.executor._check_homonymous_ambiguity(db,room,person)['ok']
            and db.execute('''SELECT count(*) FROM conversations WHERE platform='dingtalk' AND account_id=?
                AND title=(SELECT title FROM conversations WHERE id=?)''',(acct,room)).fetchone()[0]==1)


def _fmt_ts(ts):
    if not ts:
        return ''
    try:
        return time.strftime('%m-%d %H:%M:%S', time.localtime(float(ts)))
    except Exception:
        return str(ts)


def compute_runtime_overview(db, h=None):
    """P0-03 (Build 4047): Single authoritative runtime truth engine separating:
      1) configured_mode (已设置模式)
      2) grant_status (已授予权限)
      3) live_exec_state (当前执行状态, one of 15 explicit states)
    plus exact 7-metric top summary and per-blocker diagnostics."""
    import auto_sync
    import inbox_pipeline as inbox
    import listener_service as svc
    h = dict(h or {})
    now = time.time()
    hb = float(h.get('heartbeat') or 0.0)
    listener_fresh = (0 <= now - hb < 20)
    stop_exists = svc.STOP.exists()
    listener_ok = bool(listener_fresh and not stop_exists and h.get('storage_ok', True) and h.get('state') not in ('permission_missing', 'storage_unavailable', 'write_failed'))
    listener_err_reason = ''
    if stop_exists:
        listener_err_reason = '后台监听已由用户手动停止'
    elif not listener_fresh:
        listener_err_reason = '后台监听心跳已过期或未启动'
    elif h.get('state') == 'permission_missing':
        listener_err_reason = '辅助功能权限未授权'
    elif h.get('state') == 'storage_unavailable' or h.get('storage_ok') is False:
        listener_err_reason = '外置磁盘或统一数据库暂不可访问'

    scope = rr.ds.model_binding(db)
    send_scope = rr.ds.binding(db)
    all_model_scopes = model_scopes(db)
    all_scope_pairs = {x[:2] for x in all_model_scopes}
    if send_scope:
        all_scope_pairs.add(send_scope[:2])
    if scope:
        all_scope_pairs.add(scope[:2])
    remembered = bool(scope and rr.ds._saved(db, rr.ds._identity(db, scope)))
    draft_access = str(h.get('draft_access') or 'idle')
    draft_detail = h.get('draft_access_detail') if isinstance(h.get('draft_access_detail'), dict) else {}
    gpt_ready = bool(scope and draft_access == 'ready' and listener_fresh)
    last_attempt = float(draft_detail.get('last_attempt_at') or 0.0)
    restoring_timed_out = bool(draft_access == 'restoring' and last_attempt > 0 and (now - last_attempt) > 12.0)
    has_unavail_err = str(draft_detail.get('last_error') or '').startswith('unavailable:')
    gpt_unavailable = bool(
        draft_access.startswith('unavailable:')
        or draft_access == 'cancelled'
        or bool(draft_detail.get('needs_user_action'))
        or bool(draft_detail.get('retries_exhausted'))
        or restoring_timed_out
        or (draft_access == 'restoring' and has_unavail_err)
    )
    gpt_restoring = bool(
        scope and not gpt_ready and not gpt_unavailable
        and draft_access in ('restoring', 'opening', 'panel_visible', 'system_request', 'panel_unverified')
        and listener_fresh
    )

    pol = sr.executor.get_real_send_policy(db)
    gpol = rp.get_global_execution_policy(db)
    emergency_stop = bool(pol.get('real_send_emergency_stop') or gpol.get('emergency_stop_active'))
    user_paused = False
    try:
        import autopilot as _ap
        user_paused = bool(_ap.is_autopilot_paused(db)[0])
    except Exception:
        user_paused = False
    gpt_consent_enabled = bool(inbox.consent(db)[0]) if exists(db, 'inbox_draft_consent') else False
    modes = defaults(db)
    ext_modes = defaults(db, include_extended=True)

    # Count active pending reviews vs archived historical reviews
    pending_review_count = 0
    archived_review_count = 0
    if exists(db, 'inbox_review'):
        for r_tail, r_room, r_reason, r_opened in db.execute(
            "SELECT tail, room, reason, opened FROM inbox_review WHERE handled IS NULL"
        ).fetchall():
            if dm.is_superseded_historical_review(db, r_room, r_tail, r_reason, r_opened):
                archived_review_count += 1
            else:
                pending_review_count += 1

    # Count ONLY enabled auto-reply/review rooms with genuine sync errors
    # (never alarm the user about untouched historical rooms or normal unread-waiting batches!)
    enabled_rooms_set = set()
    if exists(db, 'dm_preferences'):
        for (rid,) in db.execute("SELECT room FROM dm_preferences WHERE mode IN ('natural','draft')").fetchall():
            enabled_rooms_set.add(int(rid))
    if exists(db, 'group_auto_rules'):
        for (rid,) in db.execute("SELECT room FROM group_auto_rules WHERE mode IN ('at_auto','all_auto','draft')").fetchall():
            enabled_rooms_set.add(int(rid))
    _TRANSIENT_GAP_REASONS = (
        'non_chat_page', 'window_minimized', 'dingtalk_hidden',
        'window_occluded', 'dingtalk_not_running', 'window_not_visible',
    )
    _WAITING_UNREAD_REASONS = (
        'no_incoming_other_messages_fetched_yet', 'waiting_evidence',
        'no_new_messages_and_no_tail_match_evidence',
    )
    sync_error_rooms_set = set()
    for _erid in enabled_rooms_set:
        _has_inc, _inc_info = auto_sync.has_incomplete_batch(db, _erid)
        if _has_inc:
            _gr_why = str((_inc_info or {}).get('gap_reason') or '')
            if _gr_why not in _WAITING_UNREAD_REASONS:
                sync_error_rooms_set.add(int(_erid))
    if exists(db, 'sync_gaps'):
        import group_rules as _gr_mod
        for (rid, started_at, g_reason) in db.execute(
            "SELECT room, started_at, coalesce(reason,'') FROM sync_gaps WHERE room IS NOT NULL AND state!='resolved'"
        ).fetchall():
            if int(rid) not in enabled_rooms_set:
                continue
            if g_reason in _TRANSIENT_GAP_REASONS:
                continue
            r_rule = dm.get(db, int(rid)) or _gr_mod.get(db, int(rid))
            if r_rule and r_rule.get('changed') and started_at is not None and float(started_at) < float(r_rule['changed']) - 5.0:
                continue
            sync_error_rooms_set.add(int(rid))

    # Build room lookup per person
    peers = {}
    for room, person, author, title in dm.contacts(db):
        peers.setdefault(person, []).append((room, author, title))

    contact_details = {}
    labels = {}
    overrides = {}
    blockers = []
    configured_auto_count = 0
    authorized_auto_count = 0
    actual_auto_count = 0
    paused_auto_count = 0
    auth_error_contacts = 0

    import account_guard as _ag
    _acct_m = _ag.resolve_db_account_id(db)
    for person, name in db.execute(
        """SELECT p.id, coalesce(cp.remark_name, p.display_name, p.name, '未命名')
           FROM people p LEFT JOIN contact_profiles cp ON cp.person_id=p.id
           WHERE p.id!=1 AND p.platform='dingtalk' AND p.account_id=? ORDER BY p.id""",
        (_acct_m,),
    ).fetchall():
        cp = rp.get_contact_execution_policy(db, person)
        prooms = peers.get(person, [])
        if len(prooms) != 1:
            skip_lbl = '仅在群聊出现（无单独私聊）' if len(prooms) == 0 else '存在多个同名私聊（待核实）'
            labels[str(person)] = skip_lbl
            contact_details[str(person)] = {
                'person_id': person, 'room_id': None, 'role': cp['role'], 'explicit': bool(cp['explicit']),
                'configured_mode': 'none', 'configured_mode_label': '未设置',
                'grant_status': 'none', 'grant_status_label': '无发送权限',
                'live_exec_code': 'waiting_identity' if len(prooms) > 1 else 'off',
                'live_exec_label': skip_lbl,
                'plain_setting': '无单独私聊',
                'plain_status': '⚪ ' + skip_lbl,
                'actual_auto_ready': False,
                'blocker': None,
            }
            continue
        room, author, title = prooms[0]
        rule = dm.get(db, room)
        roompol = rp.get_room_execution_policy(db, room)
        origin = source(db, rule) if rule else None
        personal = (origin == 'personal')
        if personal and rule:
            overrides[str(person)] = rule['mode']

        if not rule:
            # Plain-Chinese diagnosis so user immediately knows what to click next
            if not cp['explicit']:
                skip_lbl = '未分组（选分组点保存即可开启）'
                p_set = '未开启'
                p_st = '⚪ 未分组（下方选分组保存）'
            elif roompol['mode'] not in ('inherit_global', 'allow_low_risk_auto_reply'):
                skip_lbl = '右侧会话限制已禁止'
                p_set = '被会话限制'
                p_st = '🟠 暂停：会话单独限制'
            elif cp['forbid_auto_reply'] or cp['role'] in ('仅人工处理', '禁止自动回复', '禁止回复'):
                skip_lbl = '个人设置禁止自动回复'
                p_set = '禁止自动回复'
                p_st = '⚪ 已关闭（禁止回复）' if cp['role'] == '禁止回复' else '🔵 仅人工处理'
            elif not verified(db, room, person, author):
                skip_lbl = '身份待核实（改名或重名）'
                p_set = '待核实身份'
                p_st = '🟡 身份待核实'
            elif ext_modes.get(cp['role']) in ('natural', 'draft'):
                want_m = NAMES.get(ext_modes.get(cp['role']), '自动回复')
                skip_lbl = f'已分组 · 点「保存分组」立即开启{want_m}'
                p_set = f'{want_m}（待应用）'
                p_st = f'🟡 点上方「保存分组」生效'
            else:
                skip_lbl = f'随「{cp["role"]}」默认：{NAMES.get(ext_modes.get(cp["role"], "listen"), "仅监听")}'
                p_set = f'{NAMES.get(ext_modes.get(cp["role"], "listen"), "仅监听")}（跟分组）'
                p_st = '⚪ 已关闭（不回复）' if ext_modes.get(cp['role']) == 'off' else '🔵 仅记录不回复'
            labels[str(person)] = skip_lbl
            contact_details[str(person)] = {
                'person_id': person, 'room_id': room, 'role': cp['role'], 'explicit': bool(cp['explicit']),
                'configured_mode': 'none', 'configured_mode_label': '未设置',
                'grant_status': 'none', 'grant_status_label': '无发送权限',
                'live_exec_code': 'waiting_identity' if '待核实' in skip_lbl else 'listen_only',
                'live_exec_label': skip_lbl,
                'plain_setting': p_set,
                'plain_status': p_st,
                'actual_auto_ready': False,
                'blocker': None,
            }
            continue

        cfg_mode = rule['mode']
        cfg_label = ('个人·' if personal else '分类·') + NAMES.get(cfg_mode, '旧规则·本地人工')
        live_g = dm.live_grant(db, room, person, now)
        plan_row = dm.plan(db, room)
        if cfg_mode == 'natural':
            configured_auto_count += 1
            if live_g:
                authorized_auto_count += 1
                grant_status = 'persistent' if (plan_row and plan_row[0] == live_g[0] and plan_row[1]) else 'timed'
                grant_label = '持续有效' if grant_status == 'persistent' else '限时至 ' + time.strftime('%H:%M:%S', time.localtime(live_g[1]))
            else:
                has_expired_grant = bool(
                    exists(db, 'ack_grants') and db.execute(
                        "SELECT 1 FROM ack_grants WHERE room=? AND person=? AND expires<=? LIMIT 1",
                        (room, person, now),
                    ).fetchone()
                )
                grant_status = 'expired' if has_expired_grant else 'revoked'
                grant_label = '已过期' if has_expired_grant else '已撤销'
        elif cfg_mode == 'draft':
            has_draft_scope = any(x[:2] == (room, person) for x in model_scopes(db))
            grant_status = 'draft_only' if has_draft_scope else 'none'
            grant_label = '仅草稿授权（不代发）' if has_draft_scope else '待开启后台草稿授权'
        else:
            grant_status = 'none'
            grant_label = '无需发送权限'

        # Compute live execution state (15 exact states) + blocker diagnostics
        live_code = 'listen_only'
        blocker = None
        actual_ready = False

        # Check unconfirmed send receipt for this room
        has_unconfirmed = False
        unconf_ts = None
        if exists(db, 'real_send_receipts'):
            ur = db.execute(
                """SELECT updated_at FROM real_send_receipts WHERE room_id=? AND is_simulated=0
                   AND (needs_manual_check=1 OR final_status IN ('OUTCOME_UNKNOWN','MANUAL_ACTION_REQUIRED'))
                   ORDER BY id DESC LIMIT 1""",
                (room,),
            ).fetchone()
            if ur:
                has_unconfirmed = True
                unconf_ts = ur[0]

        has_incomplete_b, inc_b_info = auto_sync.has_incomplete_batch(db, room)
        room_complete = inbox.complete(db, room)
        has_prior_rev = dm.prior_review(db, room, -1)
        id_verified = verified(db, room, person, author)
        is_active_room = (h.get('active_room_id') == room and h.get('session_verified'))

        # Check merging burst in inbox_draft_jobs
        merging_burst = False
        if exists(db, 'inbox_draft_jobs'):
            if db.execute(
                "SELECT 1 FROM inbox_draft_jobs WHERE room=? AND status IN ('pending_analysis','waiting_batch') AND created>? LIMIT 1",
                (room, now - 120),
            ).fetchone():
                merging_burst = True

        def _blk(code, reason, occurred=None, last_rec=None, needs_user=False, hint=''):
            return {
                'person_id': person, 'room_id': room, 'code': code, 'reason': reason,
                'occurred_at': _fmt_ts(occurred) if isinstance(occurred, (int, float)) else str(occurred or ''),
                'last_recovery_at': _fmt_ts(last_rec) if isinstance(last_rec, (int, float)) else str(last_rec or ''),
                'user_action_required': bool(needs_user), 'action_hint': hint,
            }

        if cfg_mode == 'off':
            live_code = 'off'
        elif cfg_mode == 'listen':
            live_code = 'listen_only'
        elif not listener_ok:
            live_code = 'listener_error'
            blocker = _blk('listener_error', listener_err_reason or '后台监听服务未就绪',
                           occurred=hb or None, last_rec=h.get('last_recovery_at'),
                           needs_user=True, hint='请在控制中心点击「开启监听与登录启动」或检查外置盘/权限')
        elif cfg_mode == 'draft':
            if emergency_stop or user_paused or roompol['mode'] in ('temp_paused', 'forbid_ai', 'listen_only', 'never_auto_reply'):
                live_code = 'user_paused'
                blocker = _blk('user_paused', '会话或全局已暂停/限制 AI 人工审核', needs_user=True, hint='需要恢复时请取消暂停或调整会话策略')
            elif not id_verified:
                live_code = 'waiting_identity'
                blocker = _blk('waiting_identity', '联系人改名或存在同名会话，身份待核实', needs_user=True, hint='请在联系人管理核实身份')
            elif has_incomplete_b or not room_complete:
                live_code = 'sync_error' if (inc_b_info and inc_b_info.get('batch_state') in ('partial_gap', 'failed')) else 'verifying_integrity'
                blocker = _blk('sync_incomplete', f"存在未完成同步批次（{(inc_b_info or {}).get('gap_reason') or 'waiting_evidence'}）",
                               occurred=(inc_b_info or {}).get('last_incoming_at'), last_rec=h.get('last_badge_recheck'),
                               needs_user=False, hint='打开该会话停留底部后后台自动核验')
            elif has_prior_rev:
                live_code = 'waiting_human_review'
                blocker = _blk('waiting_human_review', '存在待本人处理的人工审核草稿', needs_user=True, hint='请在钉钉核对并发送或标记已处理')
            elif gpt_unavailable:
                live_code = 'gpt_unavailable'
                blocker = _blk('gpt_unavailable', draft_detail.get('reason_zh') or f'GPT 授权不可用（{draft_access}）',
                               occurred=draft_detail.get('last_attempt_at'), last_rec=draft_detail.get('last_attempt_at'),
                               needs_user=True, hint='请点右上角「解锁钥匙串」并在 macOS 钥匙串窗口选择「始终允许」')
            elif gpt_restoring:
                live_code = 'restoring_gpt'
                blocker = _blk('restoring_gpt', '正在恢复 GPT 授权连接', occurred=draft_detail.get('last_attempt_at'),
                               last_rec=draft_detail.get('last_attempt_at'), needs_user=False, hint='无需重复点击，等待恢复完成')
            elif not gpt_ready:
                live_code = 'gpt_unavailable'
                blocker = _blk('gpt_not_ready', 'GPT 尚未授权就绪', last_rec=draft_detail.get('last_attempt_at'),
                               needs_user=True, hint='请点右上角「解锁钥匙串」或重新保存规则启用草稿能力')
            elif is_active_room and h.get('input_box_not_empty'):
                live_code = 'input_occupied'
                blocker = _blk('input_occupied', '钉钉输入框已有内容，不自动覆盖', needs_user=True, hint='清空或发送输入框文字后继续')
            elif merging_burst:
                live_code = 'merging_burst'
            else:
                live_code = 'review_running'
        elif cfg_mode == 'natural':
            # Strict truthful live execution evaluation for auto-reply (supports multi-contact nl-* & test-nl-*)!
            pin_ok = True
            if live_g and live_g[0].startswith('test-'):
                pin = sr._pin(db, room, person, live_g[0], pol)
                pin_ok = bool(pin and pin[6] is not None)
            contact_scope_ok = bool((room, person) in all_scope_pairs and scope)
            room_paused = (roompol['mode'] == 'temp_paused')
            room_restricted = roompol['mode'] not in ('inherit_global', 'allow_low_risk_auto_reply')
            contact_forbidden = bool(cp['forbid_auto_reply'] or cp['role'] in ('仅人工处理', '禁止自动回复', '禁止回复', '机器人'))
            if emergency_stop or user_paused or room_paused:
                live_code = 'user_paused'
                blocker = _blk('user_paused', '用户已主动暂停本会话或触发紧急停止，暂停自动回复' if room_paused else '用户已主动暂停或触发紧急停止，暂停自动回复',
                               needs_user=True, hint='需要恢复时请点击「恢复运行」或取消会话暂停')
            elif room_restricted or contact_forbidden:
                live_code = 'user_paused'
                blocker = _blk('policy_restricted', '会话或联系人独立策略限制自动回复（不自动发送）',
                               needs_user=True, hint='如需恢复请先解除会话或联系人限制')
            elif has_unconfirmed:
                live_code = 'send_unconfirmed'
                blocker = _blk('send_unconfirmed', '上次真实发送结果未确认，已暂停本会话自动发送',
                               occurred=unconf_ts, needs_user=True, hint='请在钉钉核对发送记录并在发送管理确认')
            elif not live_g:
                if grant_status == 'expired':
                    live_code = 'grant_expired'
                    blocker = _blk('grant_expired', '自动发送授权已过期（不计入待审核消息）', needs_user=True, hint='如需恢复请在联系人权限重新确认授权')
                else:
                    live_code = 'grant_revoked'
                    blocker = _blk('grant_revoked', '自动发送授权已撤销（不计入待审核消息）', needs_user=True, hint='已主动撤销，不会自动复活；如需重新开启请手动确认')
            elif not id_verified:
                live_code = 'waiting_identity'
                blocker = _blk('waiting_identity', '联系人改名或存在同名歧义，暂停自动回复', needs_user=True, hint='请核实联系人及会话身份')
            elif not gpt_consent_enabled:
                live_code = 'gpt_unconfigured'
                blocker = _blk('gpt_unconfigured', 'GPT 云端处理尚未授权或已关闭', needs_user=True, hint='请在联系人权限确认开启 GPT 处理')
            elif has_incomplete_b or not room_complete:
                gap_why = str((inc_b_info or {}).get('gap_reason') or '')
                is_waiting_unread = gap_why in _WAITING_UNREAD_REASONS
                is_transient_window_gap = False
                if not has_incomplete_b and exists(db, 'sync_gaps'):
                    _open_g = [
                        str(x[0] or '') for x in db.execute(
                            "SELECT reason FROM sync_gaps WHERE room=? AND state!='resolved' AND (started_at IS NULL OR started_at>=?)",
                            (room, float((rule or {}).get('changed') or 0.0) - 5.0),
                        ).fetchall()
                    ]
                    if _open_g and all(x in _TRANSIENT_GAP_REASONS for x in _open_g):
                        is_transient_window_gap = True
                if is_transient_window_gap:
                    live_code = 'waiting_new_message'
                    blocker = _blk(
                        'window_limited',
                        '钉钉当前不在当前桌面，切回桌面后自动恢复',
                        last_rec=h.get('last_recovery_at'),
                        needs_user=False,
                        hint='无需重新设置，钉钉留在当前桌面即可（可被其他软件窗口盖住）',
                    )
                else:
                    is_err = bool(inc_b_info and inc_b_info.get('batch_state') in ('partial_gap', 'failed') and not is_waiting_unread)
                    live_code = 'sync_error' if is_err else 'verifying_integrity'
                    b_tag = f"同步批次 #{inc_b_info['batch_id']} " if (inc_b_info and inc_b_info.get('batch_id')) else ''
                    blocker = _blk(
                        'waiting_unread_sync' if is_waiting_unread else 'sync_incomplete',
                        '有未读新消息，空闲 30 秒后后台自动读取回复' if is_waiting_unread else f"{b_tag}正在核验消息完整性（{gap_why or 'waiting_evidence'}）",
                        occurred=(inc_b_info or {}).get('last_incoming_at'),
                        last_rec=h.get('last_badge_recheck') or h.get('last_zero_new_reconcile'),
                        needs_user=is_err,
                        hint='无需手动操作，电脑空闲 30 秒后自动读取（或打开该聊天立即读取）' if is_waiting_unread else ('打开该会话停留在聊天底部可自动复核' if is_err else '后台正在自动核验消息完整性'),
                    )
            elif not pin_ok or not contact_scope_ok:
                live_code = 'waiting_identity'
                blocker = _blk('baseline_unverified', '联系人授权基准或会话绑定尚未就绪，等待核验',
                               last_rec=h.get('last_recovery_at'), needs_user=False,
                               hint='确认后台 GPT 草稿已开启并保持监听正常')
            elif has_prior_rev:
                live_code = 'waiting_human_review'
                blocker = _blk('waiting_human_review', '当前会话有未处理的人工审核事项，暂停自动回复', needs_user=True, hint='请在钉钉处理并回复，或点击标为已处理')
            elif gpt_unavailable:
                live_code = 'gpt_unavailable'
                blocker = _blk('gpt_unavailable', draft_detail.get('reason_zh') or f'GPT 授权不可用（{draft_access}）',
                               occurred=draft_detail.get('last_attempt_at'), last_rec=draft_detail.get('last_attempt_at'),
                               needs_user=True, hint='请点右上角「解锁钥匙串」并在 macOS 钥匙串弹窗选择「始终允许」')
            elif gpt_restoring:
                live_code = 'restoring_gpt'
                blocker = _blk('restoring_gpt', '正在后台恢复 GPT 授权', occurred=draft_detail.get('last_attempt_at'),
                               last_rec=draft_detail.get('last_attempt_at'), needs_user=False, hint='等待后台自动恢复')
            elif not gpt_ready:
                live_code = 'gpt_unavailable'
                blocker = _blk('gpt_not_ready', 'GPT 服务未就绪（等待用户确认或恢复授权）',
                               last_rec=draft_detail.get('last_attempt_at'), needs_user=True, hint='请点右上角「解锁钥匙串」完成确认')
            elif not dm.in_hours(db, room, now):
                live_code = 'waiting_new_message'
                blocker = _blk('outside_hours', '当前不在设定的自动回复时段内', needs_user=False, hint='到达设定时段后自动恢复')
            elif is_active_room and (h.get('input_box_not_empty') or h.get('user_typing') or h.get('ime_composing')):
                live_code = 'input_occupied'
                blocker = _blk('input_occupied', '检测到输入框有文字或用户正在输入，暂停发送', needs_user=False, hint='输入结束后自动恢复')
            elif merging_burst:
                live_code = 'merging_burst'
                actual_ready = True
            elif h.get('window_mode_7') in ('window_minimized', 'app_hidden', 'other_space'):
                live_code = 'waiting_new_message'
                blocker = _blk('window_limited', f"钉钉窗口当前状态受限（{h.get('window_mode_7')}），无法后台自动发送",
                               needs_user=True, hint='取消最小化并让钉钉在当前桌面运行（可被其他窗口覆盖）')
            else:
                live_code = 'auto_running'
                actual_ready = True

            if actual_ready:
                actual_auto_count += 1
            else:
                paused_auto_count += 1
        else:
            live_code = 'waiting_human_review'

        if live_code in ('grant_revoked', 'grant_expired', 'gpt_unconfigured', 'gpt_unavailable', 'waiting_identity'):
            auth_error_contacts += 1

        live_label = ALL_LIVE_STATES.get(live_code, live_code)
        if blocker:
            blockers.append(blocker)
        src_tag = '单独' if personal else '跟分组'
        mode_zh = NAMES.get(cfg_mode, '旧规则')
        if cfg_mode == 'natural':
            plain_setting = f"{mode_zh}（{src_tag} · {'长期' if grant_status == 'persistent' else ('限时' if grant_status == 'timed' else ('已过期' if grant_status == 'expired' else '已撤销'))}）"
        elif cfg_mode == 'draft':
            plain_setting = f"{mode_zh}（{src_tag} · 不代发）"
        else:
            plain_setting = f"{mode_zh}（{src_tag}）"
        plain_status_map = {
            'auto_running': '🟢 正常自动回复',
            'review_running': '🟢 正常人工审核',
            'listen_only': '🔵 仅记录不回复',
            'off': '⚪ 已关闭（不回复）',
            'user_paused': '⚪ 用户主动暂停',
            'grant_revoked': '🟠 自动发送授权已撤销（非待审核消息）',
            'grant_expired': '🟠 自动发送授权已过期（非待审核消息）',
            'gpt_unconfigured': '🔴 GPT 尚未授权',
            'waiting_new_message': '🟡 钉钉不在当前桌面（切回即恢复）' if (blocker and blocker.get('code') == 'window_limited') else '🟡 等待新消息（当前时段外）',
            'merging_burst': '🟡 正在合并对方连续来信',
            'restoring_gpt': '🟡 正在自动连接 GPT…',
            'verifying_integrity': '🟡 收到新消息，空闲后自动读取回复' if (blocker and blocker.get('code') == 'waiting_unread_sync') else '🟡 后台核验消息中…',
            'waiting_identity': '🟡 等待身份确认',
            'input_occupied': '🟠 暂停：钉钉输入框已有文字',
            'waiting_human_review': '🔵 存在待审核草稿',
            'gpt_unavailable': '🔴 GPT 连接异常（请点「解锁钥匙串」）',
            'sync_error': '🔴 消息同步不完整（打开会话可核对）',
            'listener_error': '🔴 后台监听异常',
            'send_unconfirmed': '🔴 发送结果待核对',
        }
        plain_status = plain_status_map.get(live_code, live_label)
        labels[str(person)] = live_label
        grant_rem_min = None
        if grant_status == 'timed' and live_g:
            grant_rem_min = max(0, int(round((float(live_g[1]) - now) / 60.0)))
        contact_details[str(person)] = {
            'person_id': person, 'room_id': room, 'title': title, 'role': cp['role'], 'explicit': bool(cp['explicit']),
            'origin': 'personal' if personal else 'category',
            'origin_label': '单独设置' if personal else '分类继承',
            'configured_mode': cfg_mode, 'configured_mode_label': cfg_label,
            'grant_status': grant_status, 'grant_status_label': grant_label,
            'grant_remaining_min': grant_rem_min,
            'live_exec_code': live_code, 'live_exec_label': live_label,
            'plain_setting': plain_setting, 'plain_status': plain_status,
            'actual_auto_ready': actual_ready,
            'blocker': blocker,
        }

    gpt_service_zh = '已就绪' if gpt_ready else ('恢复中' if gpt_restoring else ('未授权' if not gpt_consent_enabled else ('连接异常（需确认钥匙串）' if gpt_unavailable else '未就绪')))
    listener_service_zh = '运行中' if listener_ok else ('已停止' if stop_exists else '异常')
    summary = {
        'listener_service': listener_service_zh,
        'listener_ok': listener_ok,
        'gpt_service': gpt_service_zh,
        'gpt_ready': gpt_ready,
        'gpt_remembered': remembered,
        'configured_auto_count': configured_auto_count,
        'authorized_auto_count': authorized_auto_count,
        'actual_auto_count': actual_auto_count,
        'paused_auto_count': paused_auto_count,
        'auth_error_contacts': auth_error_contacts,
        'pending_review_count': pending_review_count,
        'archived_historical_review_count': archived_review_count,
        'sync_error_rooms': len(sync_error_rooms_set),
        'sync_error_room_ids': sorted(sync_error_rooms_set),
        'header_text': (
            f"监听：{listener_service_zh}  ·  GPT：{gpt_service_zh}"
            f"  ·  自动回复：{actual_auto_count}/{configured_auto_count} 人运行"
            + (f"  ·  授权异常：{auth_error_contacts} 人" if auth_error_contacts else '')
            + f"  ·  待人工审核：{pending_review_count} 条"
            + (f"  ·  同步异常：{len(sync_error_rooms_set)} 个" if sync_error_rooms_set else '')
        ),
    }
    unclassified_count = sum(
        1 for d in contact_details.values()
        if d.get('room_id') is not None and not d.get('explicit') and d.get('configured_mode') == 'none'
    )
    return {
        'ok': True,
        'summary': summary,
        'labels': labels,
        'overrides': overrides,
        'contact_details': contact_details,
        'unclassified_count': unclassified_count,
        'blockers': blockers,
        'modes': modes,
        'extended_modes': ext_modes,
        'category_roles': list(CATEGORY_ROLES),
        'extended_category_roles': list(EXTENDED_CATEGORY_ROLES),
        'configured': rr.installed(db),
        'count': actual_auto_count,
        'configured_auto_count': configured_auto_count,
        'actual_auto_count': actual_auto_count,
        'paused_auto_count': paused_auto_count,
        'pending_review_count': pending_review_count,
        'sync_error_rooms': len(sync_error_rooms_set),
        'model': 'GPT 已就绪' if gpt_ready else ('GPT 正在自动连接' if gpt_restoring else ('钥匙串待解锁' if gpt_unavailable else ('GPT 自动准备中' if scope else '等待启用自动回复/审核'))),
        'gpt_ready': gpt_ready,
        'gpt_restoring': gpt_restoring,
        'gpt_needs_keychain': gpt_unavailable,
        'remembered': remembered,
    }


def status(db,h):
    return compute_runtime_overview(db, h)


def plan(db,q):
    raw_modes=q['modes'];edit=q.get('edit'); rows=[];policy=sr.executor.get_real_send_policy(db)
    grant_dur = q.get('grant_duration')
    if grant_dur is not None and grant_dur not in ('persistent', 'once'):
        raise ValueError('无效授权有效期选项')
    req_minutes = _normalize_temp_minutes(q.get('minutes'), default=60) if (grant_dur == 'once' or q.get('minutes') is not None) else None
    raw_targets = q.get('target_person_ids')
    target_set = None
    if raw_targets is not None:
        target_set = {int(x) for x in raw_targets if int(x) > 1}
    base_modes=defaults(db, include_extended=True)
    if (not isinstance(raw_modes, dict)
            or not set(raw_modes).issubset(set(EXTENDED_CATEGORY_ROLES))
            or not set(rr.ROLES).issubset(set(raw_modes))
            or any(m not in NAMES for m in raw_modes.values())):
        raise ValueError('请选择有效的分类模式')
    modes=dict(base_modes)
    modes.update(raw_modes)
    if edit and (edit.get('role') not in rp.CONTACT_ROLES or edit.get('mode') not in (*NAMES,'inherit')
                 or type(edit.get('person'))!=int or edit['person']<=1):raise ValueError('请核对联系人设置')
    peers={}
    for room,p,a,t in dm.contacts(db):peers.setdefault(p,[]).append((room,a,t))
    import account_guard as _ag
    _acct_p = _ag.resolve_db_account_id(db)
    seen=False
    for p,name in db.execute('''SELECT p.id,coalesce(cp.remark_name,p.display_name,p.name,'未命名') FROM people p
          LEFT JOIN contact_profiles cp ON cp.person_id=p.id WHERE p.id!=1 AND p.platform='dingtalk' AND p.account_id=? ORDER BY p.id''', (_acct_p,)):
        if target_set is not None and p not in target_set:
            continue
        cp=rp.get_contact_execution_policy(db,p);selected=bool(edit and edit['person']==p)
        if selected:
            seen=True
            if name!=edit.get('name'):raise ValueError('联系人已变化，请刷新')
        role=edit['role'] if selected else cp['role']
        if not selected and (edit or not cp['explicit'] or role not in modes):continue
        personal=selected and edit['mode']!='inherit'
        mode=edit['mode'] if personal else modes.get(role,'draft' if role=='仅人工处理' else ('off' if role=='禁止回复' else 'listen'))
        rec=dict(person=p,role=role,mode=mode,origin='personal' if personal else 'category',title=name,
                 action='skip',label='无唯一私聊，仅保存分类',version=cp['version_no'])
        rows.append(rec)
        if len(peers.get(p,[]))!=1:continue
        room,author,title=peers[p][0];rule=dm.get(db,room);roompol=rp.get_room_execution_policy(db,room)
        grant=dm.live_grant(db,room,p,time.time()) if rule else None
        rec.update(room=room,author=author,title=title,revision=rule and rule['revision'],room_version=roompol['version_no'],grant=grant and grant[0])
        if rule and (rule['person'],rule['author'])!=(p,author):rec['label']='身份已变，未应用';continue
        if not selected and rule and source(db,rule)=='personal':rec['label']='保留个人设置';continue
        if mode in ('off','listen','draft'):
            rec.update(action='set',label=NAMES[mode]+(' · 撤销自动发送' if grant else ''))
            if mode=='draft' and not verified(db,room,p,author):rec['label']+=' · 待核实身份'
            continue
        # Precedence: 紧急停止与系统安全限制 > 会话独立禁止及授权边界 > 联系人单独设置 > 联系人分类设置 > 默认规则
        if policy.get('real_send_emergency_stop') or rp.get_global_execution_policy(db).get('emergency_stop_active'):
            rec['label']='紧急停止中，未开启';continue
        explicit_forbid = cp['explicit'] and cp['forbid_auto_reply']
        # For the extended roles (客户/领导/重要联系人/供应商/合作伙伴/特别关注/陌生人), default allow_auto=False
        # in rp.CONTACT_ROLES must NOT block an explicit category or personal natural rule, unless contact is explicitly forbidden!
        restricted = explicit_forbid or (
            role in rr.ROLES and cp['explicit'] and (cp['require_manual_review'] or not cp['allow_auto_reply']) and role == cp['role']
        )
        if (role in ('仅人工处理','禁止自动回复','禁止回复','机器人') or restricted
            or roompol['mode'] not in ('inherit_global','allow_low_risk_auto_reply')):
            rec['label']='会话或个人限制，未开启';continue
        if not verified(db,room,p,author):rec['label']='身份待核实，未开启';continue
        if rule and rule['mode']=='natural' and grant and grant[0]==rule['grant_id']:
            valid=sr._pin(db,room,p,grant[0],policy) if grant[0].startswith('test-') else sr._authorized(db,room,p,policy)
            if valid:
                plan_row = dm.plan(db, room)
                cur_persistent = bool(plan_row and plan_row[0] == grant[0] and plan_row[1])
                want_persistent = cur_persistent if grant_dur is None else (grant_dur != 'once')
                eff_mins = req_minutes or 60
                if grant_dur is not None and want_persistent != cur_persistent:
                    lbl = '切换为长期自动回复授权（含 GPT 持久恢复）' if want_persistent else f'切换为仅本次自动回复授权（限时 {eff_mins} 分钟，重启不自动恢复）'
                    rec.update(action='enable', label=lbl, target_persistent=want_persistent, target_minutes=(None if want_persistent else eff_mins))
                elif grant_dur == 'once' and not cur_persistent and req_minutes is not None and abs((float(grant[1]) - time.time()) - req_minutes * 60.0) > 60.0:
                    lbl = f'调整仅本次自动回复时长为 {req_minutes} 分钟（重启不自动恢复）'
                    rec.update(action='enable', label=lbl, target_persistent=False, target_minutes=req_minutes)
                else:
                    rec.update(action='keep',label='保留原自动回复授权及时段')
            else:rec['label']='授权待核实'
            continue
        if rule and rule['mode']=='natural' and not selected:
            rec['label']='已撤销或过期，须单独确认';continue
        # One-step humanized authorization in 「会话权限」:
        # Confirming 自动回复 here automatically includes GPT + send permissions (no separate GPT button needed).
        if policy.get('boot_session_id') in ('', 'boot-default', None):
            rec['label']='请先启动后台监听服务';continue
        want_p = (grant_dur != 'once')
        eff_mins = req_minutes or 60
        lbl = '开启自动回复（含 GPT 与发送授权 · 持续有效）' if want_p else f'开启自动回复（含 GPT 与发送授权 · 仅本次限时 {eff_mins} 分钟）'
        rec.update(action='enable',label=lbl,target_persistent=want_p,target_minutes=(None if want_p else eff_mins))
    if edit and not seen:raise ValueError('联系人已变化，请刷新')
    consent=db.execute('SELECT enabled,epoch,model,endpoint FROM inbox_draft_consent WHERE id=1').fetchone()
    data=[modes,base_modes,edit,rows,policy['version_no'],policy['boot_session_id'],list(consent or ()),grant_dur,req_minutes,sorted(target_set) if target_set is not None else None]
    return rows,hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()


def preview(db,q):
    rows,token=plan(db,q)
    lines=[f"{r['title']} · {r['role']} · {r['label']}" for r in rows]
    return dict(ok=True,token=token,detail='\n'.join(lines) or '暂无明确分类的私聊。只保存分类默认值。')


def _operation_requires_gpt(db, q, rows):
    """Build 4054/4055: Strictly determine whether THIS specific operation actually needs GPT.
    Listen-only, off, category downgrades, or unrelated saves when OTHER contacts already have
    `mode='draft'` (人工审核) MUST NEVER unexpectedly re-enable GPT!"""
    def _row_activates_ai(r):
        act = r.get('action')
        mode = r.get('mode')
        if act == 'skip' or mode not in ('natural', 'draft'):
            return False
        if act == 'enable':
            return True
        room = r.get('room')
        old_mode = (dm.get(db, room) or {}).get('mode') if room is not None else None
        return old_mode not in ('natural', 'draft')

    edit = q.get('edit')
    if edit is not None:
        if not rows or rows[0].get('action') == 'skip':
            return False
        if _row_activates_ai(rows[0]):
            return True
        if edit.get('mode') in ('natural', 'draft'):
            room = rows[0].get('room')
            old_mode = (dm.get(db, room) or {}).get('mode') if room is not None else None
            return old_mode != edit.get('mode')
        return False

    if q.get('target_person_ids') is not None:
        return any(_row_activates_ai(r) for r in rows)

    if any(_row_activates_ai(r) for r in rows):
        return True
    base_modes = defaults(db, include_extended=True)
    raw_modes = q.get('modes') or {}
    for role, new_m in raw_modes.items():
        if new_m in ('natural', 'draft') and base_modes.get(role) not in ('natural', 'draft'):
            return True
    return False


def _ensure_gpt_consent_locked(db, q, rows):
    """Build 4054 #1 & #2: Activate GPT consent strictly INSIDE the active BEGIN IMMEDIATE transaction
    and ONLY when `_operation_requires_gpt(db, q, rows)` is True!
    If ANY subsequent write in the transaction fails, SQLite atomically rolls back GPT consent too!"""
    if not db.in_transaction:
        raise RuntimeError('missing transaction')
    if not _operation_requires_gpt(db, q, rows):
        return False
    import inbox_pipeline as _ip
    consent_ok = bool(db.execute(
        "SELECT 1 FROM inbox_draft_consent c JOIN inbox_draft_grants g ON g.epoch=c.epoch "
        "WHERE c.id=1 AND c.enabled=1 AND g.revoked_at IS NULL"
    ).fetchone()) if exists(db, 'inbox_draft_consent') else False
    if consent_ok:
        return False
    explicitly_off = _ip.is_gpt_master_explicitly_disabled(db)
    if explicitly_off and q.get('enable_gpt_confirmed') is not True:
        return False
    c_res = _ip.set_consent(db, True, _locked=True)
    if not c_res.get('ok'):
        raise ValueError(c_res.get('error') or '请先在 AI 服务设置中确认模型与地址')
    return True


def _apply_locked(db, q, *, verify_token=True):
    """Core atomic apply logic executing strictly inside an active BEGIN IMMEDIATE transaction."""
    if not db.in_transaction:
        raise RuntimeError('missing transaction')
    rows, token = plan(db, q)
    if verify_token and token != q.get('token'):
        raise ValueError('权限或联系人已变化，请重新预览')
    if not exists(db, 'dm_category_modes'):
        _install(db)
    edit = q.get('edit')
    base_ext = defaults(db, include_extended=True)
    modes = dict(base_ext)
    modes.update(q['modes'])
    if edit:
        if modes != base_ext:
            raise ValueError('请先应用上方分类规则，再单独保存联系人')
        if rows[0]['action'] == 'skip' and (rows[0].get('room') or edit['mode'] != 'inherit'):
            raise ValueError(rows[0]['label'])
    # Build 4054 #1 & #2: Activate GPT consent INSIDE this transaction ONLY after validation passes
    # and ONLY if this exact operation actually enables/sets natural or draft mode!
    _ensure_gpt_consent_locked(db, q, rows)
    if edit:
        cp = rp.get_contact_execution_policy(db, edit['person'])
        want_auto = (rows[0]['mode'] == 'natural' and rows[0]['action'] in ('enable', 'keep'))
        if not cp['explicit'] or cp['role'] != edit['role'] or (want_auto and (not cp['allow_auto_reply'] or cp['require_manual_review']) and not cp['forbid_auto_reply']):
            kw = {'role': edit['role'], '_locked': True}
            if want_auto and not cp['forbid_auto_reply'] and edit['role'] not in ('仅人工处理', '禁止自动回复', '禁止回复'):
                kw.update(allow_auto_reply=True, require_manual_review=False)
            if not rp.set_contact_execution_policy(db, edit['person'], **kw)['ok']:
                raise ValueError('分类保存失败')
    target_role_only = q.get('target_role_only')
    if target_role_only and target_role_only in modes:
        db.execute('INSERT OR REPLACE INTO dm_category_modes VALUES(?,?)', (target_role_only, modes[target_role_only]))
        db.execute('INSERT OR REPLACE INTO dm_role_rules VALUES(?,?)', (target_role_only, int(modes[target_role_only] == 'natural')))
    elif q.get('target_person_ids') is None:
        db.executemany('INSERT OR REPLACE INTO dm_category_modes VALUES(?,?)', modes.items())
        db.executemany('INSERT OR REPLACE INTO dm_role_rules VALUES(?,?)', [(k, int(v == 'natural')) for k, v in modes.items()])
    enable_rows = [r for r in rows if r['action'] == 'enable']
    if enable_rows:
        cur_pol = sr.executor.get_real_send_policy(db)
        old_ver = cur_pol['version_no']
        cur_boot = cur_pol['boot_session_id']
        new_rooms = sorted(set(cur_pol['real_send_authorized_rooms']) | {int(r['room']) for r in enable_rows})
        new_contacts = sorted(set(cur_pol['real_send_authorized_contacts']) | {int(r['person']) for r in enable_rows})
        need_pol_update = (
            not cur_pol['real_manual_send_enabled']
            or new_rooms != cur_pol['real_send_authorized_rooms']
            or new_contacts != cur_pol['real_send_authorized_contacts']
        )
        if need_pol_update:
            res_pol = sr.executor.save_real_send_policy(
                db,
                {
                    'real_manual_send_enabled': True,
                    'real_send_authorized_rooms': new_rooms,
                    'real_send_authorized_contacts': new_contacts,
                },
                actor='dm_modes_session_auth',
                _locked=True,
            )
            if not res_pol.get('ok'):
                raise ValueError(res_pol.get('error') or '真实发送权限分配失败')
            new_ver = res_pol['policy']['version_no']
            if exists(db, 'ack_grants'):
                db.execute(
                    "UPDATE ack_grants SET version=? WHERE boot=? AND version=? AND expires>?",
                    (new_ver, cur_boot, old_ver, time.time()),
                )
    changed = 0
    for r in rows:
        if r['action'] == 'skip':
            continue
        room, p, a, mode = r['room'], r['person'], r['author'], r['mode']
        old = dm.get(db, room) or {}
        if old.get('style'):
            style = old['style']
        else:
            try:
                import reply_style_engine as _rse
                style = _rse.default_style_for_role(r.get('role'))
            except Exception:
                style = 'natural'
        gap = old.get('gap', 5)
        if mode != 'natural':
            if old.get('mode') != mode or r['grant']:
                dm.write_locked(db, room, p, a, mode, style, gap)
            db.execute('DELETE FROM ack_grants WHERE room=?', (room,))
            if mode in ('off', 'listen') or (old.get('mode') == 'natural' and mode == 'draft'):
                dm.invalidate_pending_tasks_locked(db, room, mode)
            if mode in ('off', 'listen'):
                rr.ds.mark_room_revoked(db, room)
        else:
            cp_r = rp.get_contact_execution_policy(db, p)
            if cp_r['explicit'] and not cp_r['forbid_auto_reply'] and (not cp_r['allow_auto_reply'] or cp_r['require_manual_review']):
                rp.set_contact_execution_policy(db, p, role=r['role'], allow_auto_reply=True, require_manual_review=False, _locked=True)
            if rp.get_room_execution_policy(db, room)['mode'] == 'inherit_global':
                if not rp.set_room_execution_policy(db, room, room_kind='direct', mode='allow_low_risk_auto_reply', _locked=True)['ok']:
                    raise ValueError('会话授权未保存')
            if r['action'] == 'enable':
                db.execute(
                    "UPDATE conversations SET identity_status='confirmed' WHERE id=? AND kind='direct' AND identity_status='inferred'",
                    (room,),
                )
                db.execute(
                    "UPDATE people SET identity_status='confirmed', updated_at=CURRENT_TIMESTAMP "
                    "WHERE id=? AND kind NOT IN ('self','bot','system') AND identity_status IN ('unverified','system_linked','suspected')",
                    (p,),
                )
                grant_dur = str(q.get('grant_duration') or 'persistent')
                is_persistent = (grant_dur != 'once')
                mins = 60 if is_persistent else _normalize_temp_minutes(q.get('minutes'), default=60)
                result = sr.configure(
                    db, room, person=p, minutes=mins, confirmed=True, natural_author=a, confirm_natural=True,
                    persistent=is_persistent, style=style, gap=gap, _locked=True,
                )
                if result != 'enabled_future_only':
                    raise ValueError('请核对后台 GPT 同意状态和发送权限，未保存')
                dm.expand_current(db, room, p, a, dm.get(db, room)['grant_id'], confirmed=True)
                if not is_persistent:
                    if exists(db, 'draft_resume_consent'):
                        db.execute('DELETE FROM draft_resume_consent WHERE room=?', (room,))
                    rr.ds._set_room_pref_locked(db, room, 'once')
                else:
                    rr.ds._set_room_pref_locked(db, room, 'remember')
        db.execute('DELETE FROM dm_role_members WHERE room=?', (room,))
        remember_source(db, room, r['origin'])
        if mode == 'natural' and r['origin'] == 'category':
            db.execute('INSERT INTO dm_role_members VALUES(?,?,?,?,?)', (room, p, a, r['role'], dm.get(db, room)['grant_id']))
        changed += 1
    if not db.in_transaction:
        raise RuntimeError('lost transaction')
    return changed


def _post_apply_remember_and_wake(db, q):
    """After atomic commit, save persistent GPT resume consent (never for 'once') and wake worker if needed."""
    try:
        sc = rr.ds.model_binding(db)
        if sc and str(q.get('grant_duration') or 'persistent') != 'once':
            if rr.ds._room_pref(db, sc[0]) != 'once':
                ident = rr.ds._identity(db, sc)
                if ident and not rr.ds._saved(db, ident):
                    rr.ds._remember(db, sc, ident)
            import config as _cfg
            import listener_service as _svc
            from pathlib import Path as _P
            db_file = db.execute('PRAGMA database_list').fetchone()[2]
            if db_file and _P(db_file).resolve() == _cfg.db_path().resolve():
                h_now = _svc.read_health()
                if h_now.get('draft_access') != 'ready' and 0 <= time.time() - float(h_now.get('heartbeat') or 0) < 20:
                    rr.ds.REQUEST.write_text(sc[2])
    except Exception:
        pass


def apply(db,q):
    if db.in_transaction or q.get('confirm') is not True:raise ValueError('请核对并确认规则')
    import inbox_pipeline as _ip
    _ip.install(db)
    rp.install_policy_table(db)
    _install(db)
    with db:
        db.execute('BEGIN IMMEDIATE')
        changed = _apply_locked(db, q, verify_token=True)
    _post_apply_remember_and_wake(db, q)
    return f'已保存 {changed} 个私聊（自动包含 GPT 授权，无需重复点击）。只对新消息生效。'


def unified_auth_preview(db, q, *, health=None):
    """P0-04 / P0-05 (Build 4050/4051): Single unified preflight across ALL authorization layers
    (identity, background_read, gpt_cloud, real_send, precedence) with zero false-positive green states."""
    import inbox_pipeline as _ip
    import listener_service as _svc
    h = dict(health) if isinstance(health, dict) else _svc.read_health()
    rows, token = plan(db, q)
    now = time.time()
    listener_fresh = (0 <= now - float(h.get('heartbeat') or 0) < 25)
    stop_exists = _svc.STOP.exists()
    storage_ok = bool(h.get('storage_ok', True))
    ax_missing = (
        str(h.get('state') or '') == 'permission_missing'
        or str(h.get('error') or '') == 'accessibility_not_trusted'
    )
    listener_ok = bool(
        listener_fresh and not stop_exists and storage_ok and not ax_missing
        and str(h.get('state') or '') not in ('storage_unavailable', 'write_failed')
    )
    consent_on = bool(_ip.consent(db)[0]) if exists(db, 'inbox_draft_consent') else False
    draft_access = str(h.get('draft_access') or 'idle')
    draft_detail = h.get('draft_access_detail') if isinstance(h.get('draft_access_detail'), dict) else {}
    gpt_ready = bool(draft_access == 'ready' and listener_ok)
    gpt_keychain_blocked = bool(
        draft_access.startswith('unavailable:')
        or draft_access == 'cancelled'
        or bool(draft_detail.get('needs_user_action'))
    )
    pol = sr.executor.get_real_send_policy(db)
    em_stop = bool(pol.get('real_send_emergency_stop') or rp.get_global_execution_policy(db).get('emergency_stop_active'))

    enable_rows = [r for r in rows if r['action'] == 'enable']
    keep_rows = [r for r in rows if r['action'] == 'keep']
    set_rows = [r for r in rows if r['action'] == 'set']
    skip_rows = [r for r in rows if r['action'] == 'skip']
    wants_ai = _operation_requires_gpt(db, q, rows) or bool(
        q.get('edit') and q['edit'].get('mode') == 'natural' and rows and rows[0].get('action') == 'skip'
    )

    id_issue_labels = ('身份待核实，未开启', '身份已变，未应用', '无唯一私聊，仅保存分类')
    identity_issues = [r for r in rows if r.get('label') in id_issue_labels]
    if not wants_ai:
        gpt_ok = True
        gpt_lbl = '当前模式无需 GPT'
    elif gpt_keychain_blocked:
        gpt_ok = False
        gpt_lbl = f'GPT 钥匙串受阻（{draft_access}），保存后需在钥匙串点「始终允许」或在 AI 设置授权后台读取'
    elif consent_on:
        gpt_ok = True
        gpt_lbl = 'GPT 云端处理已授权且已就绪' if gpt_ready else 'GPT 云端处理已授权（后台待连接）'
    else:
        gpt_ok = False
        gpt_lbl = '本次确认将一并开启 GPT 云端处理授权'

    checks = [
        {
            'layer': 'identity',
            'ok': len(identity_issues) == 0,
            'label': (
                f'身份核验：可生效 {len(enable_rows) + len(keep_rows) + len(set_rows)} 位，跳过未核实/受限 {len(skip_rows)} 位'
                if not identity_issues
                else f'身份核验存在 {len(identity_issues)} 位待核实或无唯一私聊（将跳过自动发送）'
            ),
        },
        {
            'layer': 'background_read',
            'ok': listener_ok,
            'accessibility_ok': not ax_missing,
            'label': (
                '后台读取与辅助功能正常（由信笺监听服务独立持有，工作台无需单独授权）' if listener_ok else (
                    '独立监听服务缺少辅助功能权限（请在系统设置授予「信笺监听服务」，非工作台）' if ax_missing else (
                        '后台监听已停止（请先开启监听服务）' if stop_exists else '后台监听未就绪（保存后需保持监听运行）'
                    )
                )
            ),
        },
        {
            'layer': 'gpt_cloud',
            'ok': gpt_ok,
            'label': gpt_lbl,
            'keychain_ready': gpt_ready,
            'keychain_blocked': gpt_keychain_blocked,
        },
        {
            'layer': 'real_send',
            'ok': not em_stop,
            'label': '紧急停止中，真实发送受阻' if em_stop else (
                f'本次确认将一并完成 {len(enable_rows)} 位联系人的真实发送授权（仅低风险自动发，高风险转人工）'
                if enable_rows else '无需新增真实发送授权'
            ),
        },
    ]
    lines = [f"{r['title']} · {r['role']} · {'单独设置' if r['origin']=='personal' else '分类继承'} · {r['label']}" for r in rows]
    inherit_note = '未来新增并归入上述分类且身份明确的联系人，将自动继承对应分类规则（已主动撤销或禁止的联系人不受影响）。'
    return {
        'ok': True,
        'token': token,
        'checks': checks,
        'rows': rows,
        'enable_count': len(enable_rows),
        'keep_count': len(keep_rows),
        'skip_count': len(skip_rows),
        'needs_gpt_confirm': bool(wants_ai and not consent_on),
        'grant_duration': str(q.get('grant_duration') or 'persistent'),
        'grant_minutes': (_normalize_temp_minutes(q.get('minutes'), default=60) if str(q.get('grant_duration') or 'persistent') == 'once' else None),
        'allowed_temp_minutes': list(ALLOWED_TEMP_MINUTE_PRESETS),
        'inheritance_note': inherit_note,
        'detail': ('\n'.join(lines) or '只保存分类默认规则。') + '\n\n' + inherit_note,
    }


def unified_auth_apply(db, q, *, health=None):
    """P0-04: Atomically commit unified contact/category authorization in ONE user confirmation,
    then immediately verify and return live effective state (ZERO partial success!)."""
    if db.in_transaction or q.get('confirm') is not True:
        raise ValueError('请核对授权范围并确认')
    msg = apply(db, q)
    ov = compute_runtime_overview(db, health)
    sm = ov.get('summary') or {}
    return {
        'ok': True,
        'message': msg,
        'configured_auto_count': sm.get('configured_auto_count', 0),
        'authorized_auto_count': sm.get('authorized_auto_count', 0),
        'actual_auto_count': sm.get('actual_auto_count', 0),
        'auth_error_contacts': sm.get('auth_error_contacts', 0),
        'pending_review_count': sm.get('pending_review_count', 0),
        'blockers': ov.get('blockers', []),
    }


def batch_assign_contacts(db, person_ids, target_role, *, modes_override=None, confirm=False, enable_gpt_confirmed=False, grant_duration=None, minutes=None):
    """P0-05 #7 / Build 4051 #5 & #6 / Build 4052 #7 & #8: Batch-assign specific contacts to ANY extended category in ONE single
    atomic transaction (ZERO partial commits on error!) preserving explicitly revoked/forbidden contacts."""
    if db.in_transaction or confirm is not True:
        raise ValueError('请确认批量修改联系人分类')
    if target_role not in EXTENDED_CATEGORY_ROLES:
        raise ValueError('无效目标分类')
    pids = sorted({int(x) for x in (person_ids or []) if int(x) > 1})
    if not pids:
        return {'ok': True, 'updated': 0, 'skipped': 0, 'message': '未选择联系人'}
    modes = dict(defaults(db, include_extended=True))
    if isinstance(modes_override, dict):
        for k, v in modes_override.items():
            if k in EXTENDED_CATEGORY_ROLES and v in NAMES:
                modes[k] = v
    inner_q = {'modes': modes, 'confirm': True, 'enable_gpt_confirmed': bool(enable_gpt_confirmed)}
    if isinstance(modes_override, dict) and target_role in modes_override:
        inner_q['target_role_only'] = target_role
    if grant_duration is not None:
        inner_q['grant_duration'] = grant_duration
    if minutes is not None:
        inner_q['minutes'] = _normalize_temp_minutes(minutes, default=60)
    import inbox_pipeline as _ip
    _ip.install(db)
    rp.install_policy_table(db)
    _install(db)
    updated_pids = []
    skipped = 0
    changed = 0
    with db:
        db.execute('BEGIN IMMEDIATE')
        for pid in pids:
            cp = rp.get_contact_execution_policy(db, pid)
            if cp.get('forbid_auto_reply') or cp.get('role') in ('禁止自动回复', '禁止回复'):
                skipped += 1
                continue
            kw = {'role': target_role, '_locked': True}
            if target_role == '禁止回复':
                kw.update(forbid_auto_reply=True, allow_auto_reply=False)
            res = rp.set_contact_execution_policy(db, pid, **kw)
            if res.get('ok'):
                updated_pids.append(pid)
            else:
                skipped += 1
        # Build 4053 #1 + Build 4054 #1/#2: STRICTLY scope batch apply to selected contacts inside ONE
        # transaction so GPT consent is only enabled when selected contacts need AI, and rolls back on failure!
        if updated_pids:
            inner_q['target_person_ids'] = updated_pids
            changed = _apply_locked(db, inner_q, verify_token=False)
    if updated_pids:
        _post_apply_remember_and_wake(db, inner_q)
    updated = len(updated_pids)
    apply_msg = f'已保存 {changed} 个私聊（自动包含 GPT 授权，无需重复点击）。只对新消息生效。'
    return {'ok': True, 'updated': updated, 'skipped': skipped, 'changed': changed,
            'target_person_ids': updated_pids,
            'message': f'已批量更新 {updated} 位选中联系人至「{target_role}」（跳过受限 {skipped} 位，未选联系人不受影响）。{apply_msg}'}


def batch_pause_contacts(db, person_ids, *, paused=True):
    """P0-05 #8 / Build 4051 #7: Batch pause or resume specific contacts via room execution policy,
    strictly preserving each contact's category and NEVER reviving forbidden/never_auto_reply contacts."""
    pids = sorted({int(x) for x in (person_ids or []) if int(x) > 1})
    peers = {}
    for room, p, a, t in dm.contacts(db):
        peers.setdefault(p, []).append((room, a, t))
    changed = 0
    skipped = 0
    with db:
        db.execute('BEGIN IMMEDIATE')
        for pid in pids:
            prooms = peers.get(pid, [])
            if len(prooms) != 1:
                skipped += 1
                continue
            room = prooms[0][0]
            cp = rp.get_contact_execution_policy(db, pid)
            cur_rp = rp.get_room_execution_policy(db, room)
            if not paused and (cp.get('forbid_auto_reply') or cur_rp.get('mode') in ('never_auto_reply', 'forbid_ai')):
                skipped += 1
                continue
            new_mode = 'temp_paused' if paused else 'inherit_global'
            res = rp.set_room_execution_policy(db, room, room_kind='direct', mode=new_mode, _locked=True)
            if res.get('ok'):
                if paused:
                    dm.invalidate_pending_tasks_locked(db, room, 'listen')
                changed += 1
    return {'ok': True, 'changed': changed, 'skipped': skipped, 'paused': bool(paused),
            'message': f'已批量{"暂停" if paused else "恢复"} {changed} 位联系人。'}


def batch_classify_plan(db, target_role='普通联系人', modes_override=None):
    """Explicitly list all unclassified unique-DM contacts eligible to be assigned `target_role`."""
    if target_role not in EXTENDED_CATEGORY_ROLES:
        raise ValueError('无效目标分组')
    modes = dict(defaults(db, include_extended=True))
    if isinstance(modes_override, dict):
        for k, v in modes_override.items():
            if k in EXTENDED_CATEGORY_ROLES and v in NAMES:
                modes[k] = v
    target_mode = modes.get(target_role, 'off' if target_role == '禁止回复' else 'listen')
    peers = {}
    for room, p, a, t in dm.contacts(db):
        peers.setdefault(p, []).append((room, a, t))
    items = []
    import account_guard as _ag
    _acct_b = _ag.resolve_db_account_id(db)
    for p, name in db.execute(
        """SELECT p.id, coalesce(cp.remark_name, p.display_name, p.name, '未命名')
           FROM people p LEFT JOIN contact_profiles cp ON cp.person_id=p.id
           WHERE p.id!=1 AND p.platform='dingtalk' AND p.account_id=? ORDER BY p.id""",
        (_acct_b,),
    ).fetchall():
        cp = rp.get_contact_execution_policy(db, p)
        if cp['explicit']:
            continue
        prooms = peers.get(p, [])
        if len(prooms) != 1:
            continue
        room, author, title = prooms[0]
        rule = dm.get(db, room)
        # Never override a contact the user already manually configured (e.g. 关闭 / 仅监听)
        if rule and source(db, rule) == 'personal':
            continue
        if not verified(db, room, p, author):
            continue
        items.append({'person': p, 'room': room, 'author': author, 'name': name, 'title': title,
                      'role': target_role, 'mode': target_mode})
    token = hashlib.sha256(json.dumps([target_role, target_mode, items], sort_keys=True).encode()).hexdigest()
    return items, modes, token


def batch_classify_preview(db, q):
    role = q.get('role') or '普通联系人'
    items, modes, token = batch_classify_plan(db, role, q.get('modes'))
    if not items:
        return dict(ok=True, token=token, count=0, detail='当前没有尚未分组的私聊联系人。')
    m_zh = NAMES.get(modes.get(role, 'listen'), '仅监听')
    lines = [f"• {x['name']}  →  归入「{role}」（{m_zh}）" for x in items]
    return dict(ok=True, token=token, count=len(items), detail='\n'.join(lines))


def batch_classify_apply(db, q):
    if db.in_transaction or q.get('confirm') is not True:
        raise ValueError('请先核对并确认联系人名单')
    role = q.get('role') or '普通联系人'
    items, modes, token = batch_classify_plan(db, role, q.get('modes'))
    if token != q.get('token'):
        raise ValueError('联系人列表已变化，请重新预览')
    if not items:
        return '当前没有需要归类的未分组私聊。'
    inner_q = {
        'modes': modes, 'confirm': True, 'enable_gpt_confirmed': bool(q.get('enable_gpt_confirmed')),
        'target_person_ids': [int(x['person']) for x in items],
        'target_role_only': role,
    }
    if q.get('grant_duration') is not None:
        inner_q['grant_duration'] = q.get('grant_duration')
    import inbox_pipeline as _ip
    _ip.install(db)
    rp.install_policy_table(db)
    _install(db)
    with db:
        db.execute('BEGIN IMMEDIATE')
        for x in items:
            kw = {'role': role, '_locked': True}
            if role == '禁止回复':
                kw.update(forbid_auto_reply=True, allow_auto_reply=False)
            res = rp.set_contact_execution_policy(db, x['person'], **kw)
            if not res.get('ok'):
                raise ValueError('保存联系人分组失败')
        changed = _apply_locked(db, inner_q, verify_token=False)
    _post_apply_remember_and_wake(db, inner_q)
    msg = f'已保存 {changed} 个私聊（自动包含 GPT 授权，无需重复点击）。只对新消息生效。'
    return f'已将 {len(items)} 位未分组私聊归入「{role}」。{msg}'


def model_scopes(db):
    """Only explicitly confirmed, current rules may share this consent epoch."""
    if not exists(db,'dm_mode_source'):return []
    result=[]
    for room,person,author,rev,mode,epoch,grant in db.execute('''SELECT p.room,p.person,p.author,p.revision,p.mode,s.epoch,p.grant_id
          FROM dm_mode_source s JOIN dm_preferences p ON p.room=s.room AND p.revision=s.revision
          JOIN inbox_draft_consent c ON c.epoch=s.epoch AND c.enabled=1
          JOIN inbox_draft_grants g ON g.epoch=c.epoch AND g.revoked_at IS NULL
          WHERE p.mode IN ('draft','natural') AND c.model=? AND c.endpoint=? ORDER BY p.changed,p.room''',
          (rr.ds.cfg.DEFAULT_MODEL,rr.ds.cfg.DEFAULT_BASE_URL)):
        peers=[tuple(r[:3]) for r in dm.contacts(db) if r[1]==person]
        if peers!=[(room,person,author)] or not verified(db,room,person,author):continue
        gate=rp.evaluate_authorization(db,room_id=room,person_id=person,room_kind='direct')
        if gate['blocked'] or not gate['allow_draft'] or not gate['allow_cloud_analysis']:continue
        if mode=='draft':result.append((room,person,'draft-'+rev,epoch,dm.UNTIL_REVOKED))
        elif grant and grant.startswith('nl-'):
            live=dm.live_grant(db,room,person,time.time(),grant)
            if (live and rr.valid(db,room,person,grant) and sr._authorized(db,room,person,sr.executor.get_real_send_policy(db))):
                result.append((room,person,grant,epoch,live[1]))
    return result

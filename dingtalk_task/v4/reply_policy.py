#!/usr/bin/env python3
"""
Phase 4 Round 4 (P0-06, P1-06): 3-Tier Auto-Reply Authorization & Policy Engine.

Strictest-Wins Hierarchy:
  System Safety Rules (R4 / bot / system / real_send_hard_lock)
  > Global Prohibition (emergency_stop / paused_all / listen_only)
  > Account Policy
  > Room Policy (strictly isolated per platform + account + room_id; DM vs Group separate;
                 same person in Group A NEVER inherits authorization in Group B!)
  > Contact Policy (cannot bypass room restriction!)
  > Current Message Risk (R2 / R3 / R4)
  > AI Suggestion

Hard Invariant:
  REAL_AUTO_SEND_ENABLED is ALWAYS False in Phase 4 Round 4.
  Auto-reply modes execute strictly in simulation mode only.
"""

import hashlib
import json
import sqlite3
import time

import build_version as BV

EXECUTION_BUILD_VERSION = BV.CODE_BUILD_VERSION
REAL_AUTO_SEND_ENABLED = False

GLOBAL_MODES = {
    'listen_only': '仅监听',
    'smart_suggest': '智能建议',
    'auto_draft': '自动生成草稿',
    'manual_review_send': '人工审核发送',
    'scoped_auto_reply': '指定范围自动回复（模拟运行）',
    'paused_all': '暂停全部处理',
}

ROOM_MODES = {
    'inherit_global': '继承全局设置',
    'listen_only': '仅监听',
    'forbid_ai': '禁止AI分析',
    'allow_draft': '允许生成草稿',
    'require_manual_review': '必须人工审核',
    'allow_low_risk_auto_reply': '允许低风险自动回复（模拟）',
    'never_auto_reply': '永不自动回复',
    'temp_paused': '临时暂停',
}

CONTACT_ROLES = {
    '普通联系人': {'require_manual': False, 'allow_auto': True, 'tone': '礼貌清晰'},
    '同事': {'require_manual': False, 'allow_auto': True, 'tone': '自然干练'},
    '领导': {'require_manual': True, 'allow_auto': False, 'tone': '尊重简明'},
    '直属上级': {'require_manual': True, 'allow_auto': False, 'tone': '尊重简明'},
    '客户': {'require_manual': True, 'allow_auto': False, 'tone': '专业稳重'},
    '重要联系人': {'require_manual': True, 'allow_auto': False, 'tone': '细致稳重'},
    '供应商': {'require_manual': True, 'allow_auto': False, 'tone': '规范严谨'},
    '合作伙伴': {'require_manual': True, 'allow_auto': False, 'tone': '友好专业'},
    '特别关注': {'require_manual': True, 'allow_auto': False, 'tone': '细致周到'},
    '陌生人': {'require_manual': True, 'allow_auto': False, 'tone': '礼貌谨慎'},
    '机器人': {'require_manual': True, 'allow_auto': False, 'tone': '仅记录'},
    '仅人工处理': {'require_manual': True, 'allow_auto': False, 'tone': '人工处理'},
    '禁止回复': {'require_manual': True, 'allow_auto': False, 'tone': '禁止回复'},
    '禁止自动回复': {'require_manual': True, 'allow_auto': False, 'tone': '禁止自动'},
}

ALLOWED_TTL_CHOICES = (60, 180, 300, 600, 900, 1800)

DEFAULT_GLOBAL_EXEC_POLICY = {
    'global_mode': 'scoped_auto_reply',     # simulation-only in Phase 4 R4!
    'real_auto_send_enabled': False,        # HARD LOCKED FALSE!
    'simulation_only': True,
    'emergency_stop_active': False,
    'emergency_stop_reason': '',
    'emergency_stop_at': None,
    'auto_reply_ttl_sec': 300,              # 5 minutes default (60/180/300/600/900/1800)
    'countdown_sec': 10,                    # Pre-execution countdown seconds
    'burst_wait_sec': 5,
    'context_mode': 'recent_10',
    'reply_tone': '自然稳重',
    'allow_group_processing': True,
    'group_only_when_at_self': True,
    'allow_cross_room_context': False,
    'rate_limits': {
        'room_min_interval_sec': 60,
        'group_10m_max': 2,
        'global_hour_max': 20,
        'global_day_max': 100,
    },
    'cost_limits': {
        'daily_max_calls': 100,
        'monthly_max_calls': 2000,
        'daily_budget_usd': 5.0,
        'monthly_budget_usd': 50.0,
        'model_price_known': False,
        'price_per_1k_tokens_usd': None,
    },
}


def install_policy_table(db):
    if _is_ro(db):
        return
    with db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS reply_execution_policies(
                id INTEGER PRIMARY KEY,
                scope_type TEXT NOT NULL,
                scope_key TEXT NOT NULL,
                platform TEXT NOT NULL DEFAULT 'dingtalk',
                account_id TEXT NOT NULL DEFAULT 'default',
                room_id INTEGER,
                room_kind TEXT NOT NULL DEFAULT '',
                person_id INTEGER,
                policy_json TEXT NOT NULL DEFAULT '{}',
                version_no INTEGER NOT NULL DEFAULT 1,
                policy_digest TEXT NOT NULL DEFAULT '',
                updated_by TEXT NOT NULL DEFAULT 'user',
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(scope_type, scope_key, platform, account_id)
            )"""
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_rep_pol_scope ON reply_execution_policies(scope_type, platform, account_id, room_id, person_id)"
        )


def _is_ro(db):
    try:
        r = db.execute("PRAGMA query_only").fetchone()
        return bool(r and int(r[0]) == 1)
    except sqlite3.Error:
        return True


def _digest_dict(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()[:16]


def _deep_merge(base, patch):
    out = dict(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _storage_limits(db, limits):
    """Revision 2 defaults a missing cap to 3. Keep it unreachable until worker upgrade."""
    import listener_service as svc
    h = svc.read_health()
    limits = dict(limits)
    limits.pop('room_10m_max', None)
    if h.get('conversation_rule_revision') == 2:
        import config
        from pathlib import Path
        path = db.execute('PRAGMA database_list').fetchone()[2]
        if path and Path(path).resolve() == config.db_path().resolve():
            limits['room_10m_max'] = max(int(limits['global_day_max']), int(limits['global_hour_max'])) + 1
    return limits


def _resolve_acct(db, account_id=None):
    import account_guard as _ag
    return _ag.resolve_db_account_id(db, account_id)


def _registry_global_stop(db):
    try:
        import account_context as _actx
        import account_registry as _areg
        import account_storage as _astor
        eff_root = None
        if db is not None:
            row = db.execute('PRAGMA database_list').fetchone()
            if row and row[2]:
                eff_root = _astor._infer_base_root_for_db(Path(row[2]))
        if eff_root is None:
            cur = _actx.current_context()
            if cur is not None:
                eff_root = cur.base_root
        if eff_root is not None and _areg.registry_exists(eff_root):
            return _areg.get_global_emergency_stop(base_root=eff_root)
    except Exception:
        pass
    return {'active': False, 'reason': '', 'at': ''}


def get_global_execution_policy(db, platform='dingtalk', account_id=None):
    account_id = _resolve_acct(db, account_id)
    # Schema setup uses `with db`, which would commit a caller's send lock.
    if not db.in_transaction and not _is_ro(db):
        install_policy_table(db)
    out = json.loads(json.dumps(DEFAULT_GLOBAL_EXEC_POLICY))
    ver = 1
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_execution_policies'").fetchone():
            row = db.execute(
                "SELECT policy_json, version_no FROM reply_execution_policies WHERE scope_type='global' AND scope_key='global' AND platform=? AND account_id=?",
                (platform, account_id),
            ).fetchone()
            if row and row[0]:
                out = _deep_merge(out, json.loads(row[0]))
                ver = int(row[1] or 1)
    except (sqlite3.Error, ValueError):
        pass
    gstop = _registry_global_stop(db)
    if gstop.get('active'):
        out['emergency_stop_active'] = True
        out['emergency_stop_reason'] = gstop.get('reason') or out.get('emergency_stop_reason') or '全局紧急停止生效中'
    # Hard safety locks
    out['rate_limits'].pop('room_10m_max', None)
    out['real_auto_send_enabled'] = False
    out['simulation_only'] = True
    out['version_no'] = ver
    out['policy_digest'] = _digest_dict(out)
    return out


def save_global_execution_policy(db, patch, *, platform='dingtalk', account_id=None, actor='user', _locked=False):
    account_id = _resolve_acct(db, account_id)
    from contextlib import nullcontext
    if not _locked:
        install_policy_table(db)
    if (patch or {}).get('real_auto_send_enabled') is True:
        return {
            'ok': False,
            'error_code': 'real_auto_send_locked_in_phase4_r4',
            'error': '第四阶段第四轮严禁开启真实自动发送，仅允许模拟运行，请等待第五阶段受控审批',
            'real_auto_send_enabled': False,
        }
    cur = get_global_execution_policy(db, platform=platform, account_id=account_id)
    clean_patch = dict(patch or {})
    clean_patch['real_auto_send_enabled'] = False
    clean_patch['simulation_only'] = True
    if 'global_mode' in clean_patch and clean_patch['global_mode'] not in GLOBAL_MODES:
        return {'ok': False, 'error_code': 'invalid_global_mode', 'error': f"无效全局运行模式：{clean_patch['global_mode']}"}
    if 'auto_reply_ttl_sec' in clean_patch:
        try:
            ttl_v = int(clean_patch['auto_reply_ttl_sec'])
        except (ValueError, TypeError):
            ttl_v = 300
        clean_patch['auto_reply_ttl_sec'] = max(60, min(1800, ttl_v))

    merged = _deep_merge(cur, clean_patch)
    # Ignore obsolete UI values, even when an older workbench saves the strategy.
    merged['rate_limits'] = _storage_limits(db, merged['rate_limits'])
    merged.pop('version_no', None)
    merged.pop('policy_digest', None)
    merged['real_auto_send_enabled'] = False
    merged['simulation_only'] = True
    dig = _digest_dict(merged)
    nv = int(cur.get('version_no', 1)) + 1

    with nullcontext() if _locked else db:
        db.execute(
            """INSERT INTO reply_execution_policies(scope_type, scope_key, platform, account_id, policy_json, version_no, policy_digest, updated_by, updated_at)
               VALUES ('global','global',?,?,?,?,?,?,CURRENT_TIMESTAMP)
               ON CONFLICT(scope_type, scope_key, platform, account_id) DO UPDATE SET
                   policy_json=excluded.policy_json, version_no=excluded.version_no,
                   policy_digest=excluded.policy_digest, updated_by=excluded.updated_by, updated_at=CURRENT_TIMESTAMP""",
            (platform, account_id, json.dumps(merged, ensure_ascii=False), nv, dig, actor),
        )
    # Keep decision_engine global TTL in sync if table exists (only when not inside caller's write lock)
    if not _locked:
        try:
            import decision_engine as DE
            DE.save_global_policy(db, {'auto_reply_ttl_sec': merged['auto_reply_ttl_sec'], 'burst_wait_sec': merged.get('burst_wait_sec', 5)})
        except Exception:
            pass
    out = get_global_execution_policy(db, platform=platform, account_id=account_id)
    return {'ok': True, 'policy': out}


def set_account_execution_policy(db, patch, *, platform='dingtalk', account_id=None, actor='user'):
    account_id = _resolve_acct(db, account_id)
    install_policy_table(db)
    cur = get_account_execution_policy(db, platform=platform, account_id=account_id)
    merged = _deep_merge(cur, patch or {})
    merged['real_auto_send_enabled'] = False
    dig = _digest_dict(merged)
    with db:
        db.execute(
            """INSERT INTO reply_execution_policies(scope_type, scope_key, platform, account_id, policy_json, version_no, policy_digest, updated_by, updated_at)
               VALUES ('account',?,?,?,?,1,?,?,CURRENT_TIMESTAMP)
               ON CONFLICT(scope_type, scope_key, platform, account_id) DO UPDATE SET
                   policy_json=excluded.policy_json, version_no=reply_execution_policies.version_no+1,
                   policy_digest=excluded.policy_digest, updated_by=excluded.updated_by, updated_at=CURRENT_TIMESTAMP""",
            (str(account_id), platform, account_id, json.dumps(merged, ensure_ascii=False), dig, actor),
        )
    return {'ok': True, 'policy': get_account_execution_policy(db, platform=platform, account_id=account_id)}


def get_account_execution_policy(db, *, platform='dingtalk', account_id=None):
    account_id = _resolve_acct(db, account_id)
    base = {'enabled': True, 'allow_ai_analysis': True, 'allow_draft': True, 'allow_sim_auto_reply': True, 'real_auto_send_enabled': False}
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_execution_policies'").fetchone():
            r = db.execute(
                "SELECT policy_json FROM reply_execution_policies WHERE scope_type='account' AND scope_key=? AND platform=? AND account_id=?",
                (str(account_id), platform, account_id),
            ).fetchone()
            if r and r[0]:
                base = _deep_merge(base, json.loads(r[0]))
    except (sqlite3.Error, ValueError):
        pass
    base['real_auto_send_enabled'] = False
    return base


def set_room_execution_policy(
    db, room_id, *, mode='inherit_global', room_kind='', paused_until=None,
    active_window=None, allow_cross_room_context=None, note='',
    platform='dingtalk', account_id=None, actor='user', _locked=False,
):
    account_id = _resolve_acct(db, account_id)
    """Persist per-room policy strictly isolated by (platform, account_id, room_id).
    DM and Group permissions are stored independently and NEVER inherited across rooms!"""
    from contextlib import nullcontext
    if _locked and not db.in_transaction:raise ValueError('missing transaction')
    if not _locked:install_policy_table(db)
    if mode not in ROOM_MODES:
        return {'ok': False, 'error_code': 'invalid_room_mode', 'error': f'无效会话权限模式：{mode}'}
    rid = int(room_id)
    rk = str(room_kind or '')
    if not rk:
        try:
            cr = db.execute("SELECT kind FROM conversations WHERE id=?", (rid,)).fetchone()
            if cr:
                rk = str(cr[0] or 'unknown')
        except sqlite3.Error:
            rk = 'unknown'
    payload = {
        'mode': mode,
        'room_kind': rk,
        'paused_until': paused_until,
        'active_window': active_window,  # e.g. {'start': '09:00', 'end': '18:00'} or None
        'allow_cross_room_context': allow_cross_room_context,
        'note': str(note or ''),
    }
    dig = _digest_dict(payload)
    with nullcontext() if _locked else db:
        db.execute(
            """INSERT INTO reply_execution_policies(scope_type, scope_key, platform, account_id, room_id, room_kind, policy_json, version_no, policy_digest, updated_by, updated_at)
               VALUES ('room',?,?,?,?,?,?,1,?,?,CURRENT_TIMESTAMP)
               ON CONFLICT(scope_type, scope_key, platform, account_id) DO UPDATE SET
                   room_kind=excluded.room_kind, policy_json=excluded.policy_json,
                   version_no=reply_execution_policies.version_no+1,
                   policy_digest=excluded.policy_digest, updated_by=excluded.updated_by, updated_at=CURRENT_TIMESTAMP""",
            (f'room:{rid}', platform, account_id, rid, rk, json.dumps(payload, ensure_ascii=False), dig, actor),
        )
    return {'ok': True, 'room_id': rid, 'policy': get_room_execution_policy(db, rid, platform=platform, account_id=account_id)}


def get_room_execution_policy(db, room_id, *, platform='dingtalk', account_id=None):
    account_id = _resolve_acct(db, account_id)
    rid = int(room_id)
    out = {'room_id': rid, 'mode': 'inherit_global', 'room_kind': '', 'paused_until': None, 'active_window': None, 'allow_cross_room_context': None, 'note': '', 'version_no': 0}
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_execution_policies'").fetchone():
            r = db.execute(
                "SELECT policy_json, room_kind, version_no FROM reply_execution_policies WHERE scope_type='room' AND scope_key=? AND platform=? AND account_id=?",
                (f'room:{rid}', platform, account_id),
            ).fetchone()
            if r and r[0]:
                out.update(json.loads(r[0]))
                out['room_kind'] = str(r[1] or out.get('room_kind') or '')
                out['version_no'] = int(r[2] or 1)
    except (sqlite3.Error, ValueError):
        pass
    out['policy_digest'] = _digest_dict(out)
    return out


def set_contact_execution_policy(
    db, person_id, *, role='普通联系人', allow_auto_reply=None, require_manual_review=None,
    forbid_auto_reply=False, tone='', note='', platform='dingtalk', account_id=None, actor='user', _locked=False,
):
    account_id = _resolve_acct(db, account_id)
    from contextlib import nullcontext
    if _locked and not db.in_transaction:raise ValueError('missing transaction')
    if not _locked:install_policy_table(db)
    pid = int(person_id)
    if role not in CONTACT_ROLES:
        return {'ok': False, 'error_code': 'invalid_contact_role', 'error': f'无效联系人权限分类：{role}'}
    defaults = CONTACT_ROLES[role]
    eff_forbid = bool(forbid_auto_reply or role in ('仅人工处理', '禁止自动回复', '禁止回复'))
    eff_manual = bool(defaults['require_manual'] if require_manual_review is None else require_manual_review) or eff_forbid
    eff_auto = False if eff_forbid else bool(defaults['allow_auto'] if allow_auto_reply is None else allow_auto_reply)
    payload = {
        'role': role,
        'allow_auto_reply': eff_auto,
        'require_manual_review': eff_manual,
        'forbid_auto_reply': eff_forbid,
        'tone': str(tone or defaults['tone']),
        'note': str(note or ''),
    }
    dig = _digest_dict(payload)
    with nullcontext() if _locked else db:
        db.execute(
            """INSERT INTO reply_execution_policies(scope_type, scope_key, platform, account_id, person_id, policy_json, version_no, policy_digest, updated_by, updated_at)
               VALUES ('contact',?,?,?,?,?,1,?,?,CURRENT_TIMESTAMP)
               ON CONFLICT(scope_type, scope_key, platform, account_id) DO UPDATE SET
                   policy_json=excluded.policy_json, version_no=reply_execution_policies.version_no+1,
                   policy_digest=excluded.policy_digest, updated_by=excluded.updated_by, updated_at=CURRENT_TIMESTAMP""",
            (f'person:{pid}', platform, account_id, pid, json.dumps(payload, ensure_ascii=False), dig, actor),
        )
    return {'ok': True, 'person_id': pid, 'policy': get_contact_execution_policy(db, pid, platform=platform, account_id=account_id)}


def get_contact_execution_policy(db, person_id, *, platform='dingtalk', account_id=None):
    account_id = _resolve_acct(db, account_id)
    if person_id is None:
        return {'person_id': None, 'role': '未确认联系人', 'allow_auto_reply': False, 'require_manual_review': True, 'forbid_auto_reply': True, 'tone': '人工处理', 'version_no': 0, 'explicit': False}
    pid = int(person_id)
    out = {'person_id': pid, 'role': '普通联系人', 'allow_auto_reply': False, 'require_manual_review': True, 'forbid_auto_reply': False, 'tone': '礼貌清晰', 'version_no': 0, 'explicit': False}
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_execution_policies'").fetchone():
            r = db.execute(
                "SELECT policy_json, version_no FROM reply_execution_policies WHERE scope_type='contact' AND scope_key=? AND platform=? AND account_id=?",
                (f'person:{pid}', platform, account_id),
            ).fetchone()
            if r and r[0]:
                out.update(json.loads(r[0]))
                out['version_no'] = int(r[1] or 1)
                out['explicit'] = True
    except (sqlite3.Error, ValueError):
        pass
    out['policy_digest'] = _digest_dict(out)
    return out


def _in_hhmm_window(active_window, now_ts):
    if not active_window or not isinstance(active_window, dict):
        return True
    st = str(active_window.get('start') or '').strip()
    en = str(active_window.get('end') or '').strip()
    if not st or not en:
        return True
    try:
        from datetime import datetime
        cur = datetime.fromtimestamp(float(now_ts)).strftime('%H:%M')
        if st <= en:
            return st <= cur <= en
        return cur >= st or cur <= en
    except Exception:
        return True


def evaluate_authorization(
    db, *, room_id, person_id=None, room_kind='', risk_level='R1',
    eligibility_status='LIVE_CONFIRMED', is_bot=False, is_system=False,
    decision=None, check_decision_policy=True,
    platform='dingtalk', account_id=None, now_ts=None,
):
    account_id = _resolve_acct(db, account_id)
    """P0-06 & P0-02 (Build 4029): Unified Authoritative Strictest-Wins Permission Resolver.

    Exposes ALL 8 canonical permissions:
      allow_read, allow_analysis, allow_cloud_analysis, allow_draft,
      allow_auto_candidate, allow_simulated_execute, allow_real_send (ALWAYS False),
      require_manual_review
    (plus backward-compatible aliases allow_ai_analysis, allow_sim_auto_execute, allow_real_auto_send)."""
    ts = float(now_ts if now_ts is not None else time.time())
    gpol = get_global_execution_policy(db, platform=platform, account_id=account_id)
    apol = get_account_execution_policy(db, platform=platform, account_id=account_id)
    rpol = get_room_execution_policy(db, room_id, platform=platform, account_id=account_id)
    cpol = get_contact_execution_policy(db, person_id, platform=platform, account_id=account_id)
    eff_rk = str(room_kind or rpol.get('room_kind') or '')
    if not eff_rk:
        try:
            cr = db.execute("SELECT kind FROM conversations WHERE id=?", (int(room_id),)).fetchone()
            if cr:
                eff_rk = str(cr[0] or 'unknown')
        except sqlite3.Error:
            eff_rk = 'unknown'

    de_gpol = None
    de_pol = None
    de_wh = {'in_work_hours': True, 'mode': 'normal', 'reason': ''}
    if check_decision_policy:
        try:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_policies'").fetchone():
                import decision_engine as DE
                de_gpol = DE.get_global_policy(db, platform=platform, account_id=account_id)
                de_pol = DE.resolve_effective_policy(
                    db, room_id=int(room_id), person_id=person_id,
                    room_kind=eff_rk, platform=platform, account_id=account_id,
                )
                de_wh = DE.evaluate_work_hours_state(de_pol, now_ts=ts)
        except Exception:
            de_gpol = None
            de_pol = None

    pver = _digest_dict({
        'g': gpol['policy_digest'], 'a': apol, 'r': rpol['policy_digest'],
        'c': cpol.get('policy_digest', ''),
        'de_draft': (None if de_pol is None else bool(de_pol.get('enable_draft_suggestion', True))),
        'de_rec': (None if de_pol is None else bool(de_pol.get('record_only', False))),
        'de_an': (None if de_pol is None else bool(de_pol.get('enable_analysis', True))),
    })

    def _res(*, read=True, ai=True, cloud=None, draft=True, cand=None, sim_auto=False, manual=True, blocked=False, layer=None, why=''):
        eff_read = bool(read)
        eff_ai = bool(ai) if eff_read else False
        eff_cloud = (eff_ai if cloud is None else (bool(cloud) and eff_ai)) and (risk_level != 'R4')
        eff_draft = bool(draft) if eff_ai else False
        eff_cand = (eff_draft if cand is None else (bool(cand) and eff_draft)) and (not blocked)
        eff_sim = bool(sim_auto) if (eff_ai and eff_draft and eff_cand and not blocked) else False
        eff_manual = bool(manual) or (not eff_sim)
        return {
            'allow_read': eff_read,
            'allow_analysis': eff_ai,
            'allow_cloud_analysis': eff_cloud,
            'allow_draft': eff_draft,
            'allow_auto_candidate': eff_cand,
            'allow_simulated_execute': eff_sim,
            'allow_real_send': False,
            'require_manual_review': eff_manual,
            'allow_ai_analysis': eff_ai,
            'allow_sim_auto_execute': eff_sim,
            'allow_real_auto_send': False,
            'blocked': bool(blocked),
            'blocking_layer': layer,
            'reason_zh': why,
            'effective_mode': gpol['global_mode'],
            'room_kind': eff_rk,
            'policy_version': pver,
            'global_policy': gpol,
            'room_policy': rpol,
            'contact_policy': cpol,
            'work_hours_state': de_wh,
        }

    # Layer 1: System Safety Rules (NEVER overridable)
    if is_bot or is_system:
        return _res(ai=False, cloud=False, draft=False, cand=False, sim_auto=False, manual=False, blocked=True, layer='system_safety', why='系统消息或机器人消息，系统安全规则禁止自动回复')
    if risk_level == 'R4':
        return _res(ai=False, cloud=False, draft=False, cand=False, sim_auto=False, manual=True, blocked=True, layer='system_safety', why='消息命中 R4 严重风险规则，白名单永远无法解除，强制阻断自动处理')
    if eligibility_status in ('HISTORY_CONFIRMED', 'HISTORY_BACKFILL', 'FIRST_CAPTURE', 'POSITION_UNCERTAIN'):
        return _res(ai=False, cloud=False, draft=False, cand=False, sim_auto=False, manual=False, blocked=True, layer='system_safety', why=f'消息实时资格为 {eligibility_status}，禁止触发自动执行')
    if eligibility_status == 'PREVIEW_ONLY':
        return _res(ai=False, cloud=False, draft=False, cand=False, sim_auto=False, manual=True, blocked=True, layer='system_safety', why='仅有会话预览缺少完整正文，禁止生成和自动回复')

    # Layer 2: Global Execution Prohibition / Emergency Stop
    if gpol.get('emergency_stop_active'):
        return _res(ai=False, cloud=False, draft=False, cand=False, sim_auto=False, manual=True, blocked=True, layer='global_emergency_stop', why=f"全局紧急停止已激活（{gpol.get('emergency_stop_reason') or '用户手动停止'}），已停止全部自动执行")
    gmode = gpol.get('global_mode', 'manual_review_send')
    if gmode == 'paused_all':
        return _res(ai=False, cloud=False, draft=False, cand=False, sim_auto=False, manual=True, blocked=True, layer='global_mode', why='全局处于「暂停全部处理」模式，仅保留数据')
    if gmode == 'listen_only':
        return _res(ai=False, cloud=False, draft=False, cand=False, sim_auto=False, manual=False, blocked=True, layer='global_mode', why='全局处于「仅监听」模式，不进行 AI 生成与自动回复')

    # Layer 2b (P0-02 Build 4030): Global Decision Hard Prohibitions (NEVER overridable by room/contact settings!)
    if de_gpol is not None:
        if (de_gpol.get('enable_analysis') is False) or (de_gpol.get('record_only') is True):
            return _res(ai=False, cloud=False, draft=False, cand=False, sim_auto=False, manual=False, blocked=True, layer='global_decision_policy', why='全局决策策略已明确禁止分析或设为仅记录，任何会话或联系人局部设置均不得覆盖')
        if de_gpol.get('enable_draft_suggestion') is False:
            return _res(ai=True, cloud=False, draft=False, cand=False, sim_auto=False, manual=True, blocked=True, layer='global_decision_policy', why='全局策略已明确禁止生成草稿（enable_draft_suggestion=False），会话或联系人局部允许设置不得覆盖')
    if de_pol is not None:
        if (not de_pol.get('enable_analysis', True)) or de_pol.get('record_only'):
            return _res(ai=False, cloud=False, draft=False, cand=False, sim_auto=False, manual=False, blocked=True, layer='decision_policy', why='全局或决策策略已设为仅记录/关闭分析，禁止自动草稿与自动执行')
        if not de_pol.get('enable_draft_suggestion', True):
            return _res(ai=True, cloud=False, draft=False, cand=False, sim_auto=False, manual=True, blocked=True, layer='decision_policy', why='全局或决策策略已关闭草稿建议（enable_draft_suggestion=False），禁止生成草稿与自动执行')

    if platform=='dingtalk' and eff_rk=='direct':
        import personal_rules as dm
        rule=dm.get(db,room_id)
        if rule and rule['mode'] in ('listen','off'):
            return _res(read=not dm.disabled(db,room_id),ai=False,cloud=False,draft=False,cand=False,
                        blocked=True,layer='contact_mode',why=dm.MODES[rule['mode']])
    # Layer 3: Account Policy
    if not apol.get('enabled', True):
        return _res(ai=False, cloud=False, draft=False, cand=False, sim_auto=False, manual=True, blocked=True, layer='account_policy', why=f'账号 {account_id} 已禁用自动处理')
    if not apol.get('allow_ai_analysis', True):
        return _res(ai=False, cloud=False, draft=False, cand=False, sim_auto=False, manual=True, blocked=True, layer='account_policy', why=f'账号 {account_id} 已禁止 AI 分析')
    acct_allow_draft = bool(apol.get('allow_draft', True))
    acct_allow_sim = bool(apol.get('allow_sim_auto_reply', True))

    # Layer 4: Room Policy
    rmode = rpol.get('mode', 'inherit_global')
    if eff_rk == 'group' and not gpol.get('allow_group_processing', True):
        return _res(ai=False, cloud=False, draft=False, cand=False, sim_auto=False, manual=True, blocked=True, layer='room_policy', why='全局已关闭群聊自动处理')
    if rmode == 'listen_only':
        return _res(ai=False, cloud=False, draft=False, cand=False, sim_auto=False, manual=False, blocked=True, layer='room_policy', why='当前会话设置为「仅监听」')
    if rmode == 'forbid_ai':
        return _res(ai=False, cloud=False, draft=False, cand=False, sim_auto=False, manual=True, blocked=True, layer='room_policy', why='当前会话设置为「禁止 AI 分析」')
    if rmode == 'temp_paused':
        p_until = rpol.get('paused_until')
        if p_until is None or ts < float(p_until):
            return _res(ai=True, cloud=False, draft=False, cand=False, sim_auto=False, manual=True, blocked=True, layer='room_policy', why='当前会话处于临时暂停状态')
    if not acct_allow_draft:
        return _res(ai=True, cloud=False, draft=False, cand=False, sim_auto=False, manual=True, blocked=True, layer='account_policy', why=f'账号 {account_id} 已禁止草稿生成与自动执行，上游账号策略优先于会话及联系人授权')
    if rpol.get('active_window') and not _in_hhmm_window(rpol['active_window'], ts):
        return _res(ai=True, draft=True, cand=False, sim_auto=False, manual=True, blocked=False, layer='room_policy', why='当前不在该会话指定生效时间段内，仅允许人工审核')
    if not de_wh.get('in_work_hours', True):
        wh_m = str(de_wh.get('mode') or 'dnd')
        if wh_m == 'record_only':
            return _res(ai=True, cloud=False, draft=False, cand=False, sim_auto=False, manual=True, blocked=True, layer='work_hours', why=de_wh.get('reason') or '当前处于非工作仅记录时段，禁止生成草稿与自动执行')
        return _res(ai=True, draft=(wh_m not in ('no_draft', 'pause_draft')), cand=False, sim_auto=False, manual=True, blocked=False, layer='work_hours', why=de_wh.get('reason') or '当前处于非工作/免打扰时段，暂停自动执行')

    # Layer 4b (P0-02 Build 4029): Persisted Decision Prohibitions
    if isinstance(decision, dict):
        d_val = str(decision.get('validity_state') or 'valid')
        if d_val != 'valid':
            return _res(ai=True, cloud=False, draft=False, cand=False, sim_auto=False, manual=True, blocked=True, layer='decision_validity', why=f'关联决策状态已失效或被替代（{d_val}），禁止继续执行')
        if decision.get('allow_cloud_analysis') is False:
            return _res(ai=False, cloud=False, draft=False, cand=False, sim_auto=False, manual=True, blocked=True, layer='decision_risk', why='决策引擎禁止将该高风险消息上传云端或生成对外草稿')
        if decision.get('allow_draft') is False:
            return _res(ai=True, cloud=False, draft=False, cand=False, sim_auto=False, manual=True, blocked=True, layer='decision_policy', why='决策引擎明确禁止生成草稿（allow_draft=False），执行层不得自行重新允许')

    allow_draft = bool(
        acct_allow_draft
        and gmode in ('auto_draft', 'manual_review_send', 'scoped_auto_reply')
        and rmode not in ('listen_only', 'forbid_ai')
    )
    if gmode == 'smart_suggest':
        return _res(ai=True, draft=False, cand=False, sim_auto=False, manual=True, blocked=False, layer='global_mode', why='全局处于「智能建议」模式，仅分析建议不生成执行任务')
    if gmode == 'auto_draft':
        return _res(ai=True, draft=allow_draft, cand=False, sim_auto=False, manual=True, blocked=False, layer='global_mode', why='全局处于「自动生成草稿」模式，仅生成草稿不自动执行')
    if gmode == 'manual_review_send':
        return _res(ai=True, draft=allow_draft, cand=False, sim_auto=False, manual=True, blocked=False, layer='global_mode', why='全局处于「人工审核发送」模式，必须由用户确认后才允许执行')

    if not acct_allow_sim:
        return _res(ai=True, draft=allow_draft, cand=False, sim_auto=False, manual=True, blocked=True, layer='account_policy', why=f'账号 {account_id} 策略禁止模拟自动执行，上游禁止优先于会话及联系人授权')
    if rmode in ('never_auto_reply', 'require_manual_review', 'allow_draft'):
        return _res(ai=True, draft=allow_draft, cand=False, sim_auto=False, manual=True, blocked=False, layer='room_policy', why=f"会话权限为「{ROOM_MODES.get(rmode, rmode)}」，联系人授权无法绕过会话限制")
    if rmode != 'allow_low_risk_auto_reply':
        return _res(ai=True, draft=allow_draft, cand=False, sim_auto=False, manual=True, blocked=False, layer='room_policy', why='当前会话尚未明确授权「允许低风险自动回复」，默认需人工审核')

    # Layer 5: Contact Policy
    if person_id is None:
        return _res(ai=True, draft=allow_draft, cand=False, sim_auto=False, manual=True, blocked=False, layer='contact_policy', why='未确认联系人身份，禁止自动回复')
    grp_override_ok = False
    if eff_rk == 'group':
        import group_rules as gr
        grp_override_ok = bool(
            gr.is_active_auto(db, room_id)
            and not cpol.get('forbid_auto_reply')
            and not (cpol.get('explicit') and cpol.get('require_manual_review'))
        )
    if not grp_override_ok and (cpol.get('forbid_auto_reply') or cpol.get('require_manual_review') or (not cpol.get('allow_auto_reply'))):
        return _res(ai=True, draft=allow_draft, cand=False, sim_auto=False, manual=True, blocked=False, layer='contact_policy', why=f"联系人权限（{cpol.get('role')}）未开放自动回复，转为人工审核")

    # Layer 6: Live Eligibility, Decision Candidate & Current Message Risk
    if eligibility_status != 'LIVE_CONFIRMED':
        return _res(ai=True, draft=allow_draft, cand=False, sim_auto=False, manual=True, blocked=False, layer='message_eligibility', why=f'消息实时资格为 {eligibility_status}（非确认实时新消息），禁止自动执行')
    discussion=False
    if risk_level=='R2' and room_kind=='direct' and isinstance(decision,dict) and decision.get('dialogue_ids'):
        import personal_rules as dm
        discussion=dm.discussion_decision(db,room_id,person_id,decision['dialogue_ids'],decision.get('decision_id'))
    if risk_level in ('R2', 'R3') and not discussion:
        return _res(ai=True, draft=allow_draft, cand=False, sim_auto=False, manual=True, blocked=False, layer='message_risk', why=f'当前消息风险等级为 {risk_level}，必须人工审核')
    if isinstance(decision, dict):
        if decision.get('auto_reply_candidate') is False:
            return _res(ai=True, draft=allow_draft, cand=False, sim_auto=False, manual=True, blocked=False, layer='decision_candidate', why='决策引擎未授予自动回复候选资格（auto_reply_candidate=False），转为人工审核')
        if decision.get('require_manual_review') is True:
            return _res(ai=True, draft=allow_draft, cand=False, sim_auto=False, manual=True, blocked=False, layer='decision_manual_review', why='决策引擎要求人工审核（require_manual_review=True），禁止自动执行')

    return _res(
        ai=True, cloud=True, draft=True, cand=True, sim_auto=True, manual=False, blocked=False, layer=None,
        why='系统安全、全局、决策策略、账号、会话、联系人及低风险检查全部通过，满足模拟自动执行条件（真实发送锁定关闭）',
    )


def resolve_unified_permissions(db, **kwargs):
    """P0-02 (Build 4029): Authoritative 8-permission resolver shared by decision, AI draft & execution."""
    return evaluate_authorization(db, **kwargs)


def resolve_context_policy(db, *, room_id, room_kind='', platform='dingtalk', account_id=None):
    account_id = _resolve_acct(db, account_id)
    """P0-06 (Build 4027): Resolve effective context scope (mode & depth) and strictest-wins
    cross-room permission combining global policy, room policy, and group isolation."""
    gpol = get_global_execution_policy(db, platform=platform, account_id=account_id)
    rpol = get_room_execution_policy(db, room_id, platform=platform, account_id=account_id)
    eff_rk = str(room_kind or rpol.get('room_kind') or '')
    if not eff_rk:
        try:
            cr = db.execute("SELECT kind FROM conversations WHERE id=?", (int(room_id),)).fetchone()
            if cr:
                eff_rk = str(cr[0] or 'unknown')
        except sqlite3.Error:
            eff_rk = 'unknown'

    ctx_mode_raw = str(gpol.get('context_mode') or 'recent_10').strip()
    ctx_map = {
        'current_only': ('current_only', 1),
        'recent_10': ('reply_draft', 10),
        'recent_20': ('reply_draft', 20),
        'recent_50': ('reply_draft', 50),
    }
    ai_mode, depth = ctx_map.get(ctx_mode_raw, ('reply_draft', 10))

    global_cross = bool(gpol.get('allow_cross_room_context', False))
    room_cross = rpol.get('allow_cross_room_context')  # None | True | False
    # Strictest-wins:
    # 1) Global off OR room explicitly off -> ALWAYS False.
    # 2) Group chat: NEVER inherits global cross-room switch unless room policy ALSO explicitly allows True!
    if (not global_cross) or (room_cross is False):
        eff_cross = False
        cross_reason = 'global_or_room_disabled'
    elif eff_rk == 'group' and room_cross is not True:
        eff_cross = False
        cross_reason = 'group_requires_explicit_room_cross_room_opt_in'
    else:
        eff_cross = True
        cross_reason = 'allowed_by_global_and_room'

    return {
        'context_mode': ctx_mode_raw if ctx_mode_raw in ctx_map else 'recent_10',
        'ai_mode': ai_mode,
        'depth': int(depth),
        'allow_cross_room': bool(eff_cross),
        'cross_room_reason': cross_reason,
        'room_kind': eff_rk,
        'global_allow_cross_room': global_cross,
        'room_allow_cross_room': room_cross,
    }


def evaluate_action_permission(
    db, *, room_id, action='ai_analysis', person_id=None, room_kind='',
    risk_level='R1', eligibility_status='LIVE_CONFIRMED',
    is_bot=False, is_system=False, platform='dingtalk', account_id=None, now_ts=None,
):
    account_id = _resolve_acct(db, account_id)
    """P0-03 (Build 4027): Single unified permission check shared across AI analysis,
    draft generation, decision gate, and reply execution.
    `action` in {'ai_analysis', 'draft', 'sim_execute'}."""
    act = str(action or 'ai_analysis').strip().lower()
    auth = evaluate_authorization(
        db, room_id=room_id, person_id=person_id, room_kind=room_kind,
        risk_level=risk_level, eligibility_status=eligibility_status,
        is_bot=is_bot, is_system=is_system, platform=platform, account_id=account_id, now_ts=now_ts,
    )
    ctx_pol = resolve_context_policy(db, room_id=room_id, room_kind=auth.get('room_kind') or room_kind, platform=platform, account_id=account_id)
    if act == 'ai_analysis':
        allowed = bool(auth['allow_ai_analysis'])
        # Manual AI analysis can still proceed if only blocked by message-level emergency_stop? No:
        # paused_all / listen_only / forbid_ai / account disabled / R4 ALL set allow_ai_analysis=False!
        # For global_emergency_stop, keep manual AI analysis blocked during active emergency stop too unless cleared.
    elif act == 'draft':
        allowed = bool(auth['allow_ai_analysis'] and auth['allow_draft'])
    else:
        allowed = bool((not auth['blocked']) and auth['allow_ai_analysis'] and auth['allow_draft'] and auth['allow_sim_auto_execute'])
    return {
        'allowed': allowed,
        'action': act,
        'blocked': (not allowed),
        'blocking_layer': auth.get('blocking_layer') if not allowed else None,
        'reason_zh': auth.get('reason_zh') or ('' if allowed else '当前权限策略禁止该操作'),
        'allow_ai_analysis': bool(auth['allow_ai_analysis']),
        'allow_draft': bool(auth['allow_draft']),
        'allow_sim_auto_execute': bool(auth['allow_sim_auto_execute']),
        'allow_real_auto_send': False,
        'context_policy': ctx_pol,
        'policy_version': auth.get('policy_version', ''),
        'auth': auth,
    }


def list_all_policies(db, *, platform='dingtalk', account_id=None):
    account_id = _resolve_acct(db, account_id)
    if not _is_ro(db):
        install_policy_table(db)
    gpol = get_global_execution_policy(db, platform=platform, account_id=account_id)
    apol = get_account_execution_policy(db, platform=platform, account_id=account_id)
    rooms = []
    contacts = []
    try:
        for r in db.execute(
            "SELECT id, title, kind, coalesce(identity_status,'confirmed') FROM conversations WHERE platform=? AND account_id=? ORDER BY id ASC",
            (platform, account_id),
        ).fetchall():
            rp = get_room_execution_policy(db, r[0], platform=platform, account_id=account_id)
            rp['title'] = str(r[1] or '')
            rp['room_kind'] = str(r[2] or rp.get('room_kind') or 'unknown')
            rp['identity_status'] = str(r[3] or 'confirmed')
            rooms.append(rp)
    except sqlite3.Error:
        pass
    try:
        for r in db.execute(
            """SELECT p.id, coalesce(cp.remark_name, p.display_name, p.name, '未命名'),
                      coalesce(cp.organization, p.organization, ''), coalesce(cp.relation_type, '普通联系人')
               FROM people p LEFT JOIN contact_profiles cp ON cp.person_id=p.id
               WHERE coalesce(p.platform,'dingtalk')=? AND coalesce(p.account_id,'')=? AND p.id != 1
               ORDER BY p.id ASC""",
            (platform, account_id),
        ).fetchall():
            cp = get_contact_execution_policy(db, r[0], platform=platform, account_id=account_id)
            cp['name'] = str(r[1] or '')
            cp['organization'] = str(r[2] or '')
            cp['profile_relation'] = str(r[3] or '')
            contacts.append(cp)
    except sqlite3.Error:
        pass
    authorized_room_count = sum(1 for x in rooms if x.get('mode') == 'allow_low_risk_auto_reply')
    return {
        'ok': True,
        'global_policy': gpol,
        'account_policy': apol,
        'rooms': rooms,
        'contacts': contacts,
        'authorized_room_count': authorized_room_count,
        'real_auto_send_enabled': False,
    }

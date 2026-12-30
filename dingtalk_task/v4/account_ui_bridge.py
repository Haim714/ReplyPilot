"""Phase 8 Workbench Multi-Account UI Bridge for 信笺助手 4.1.

Strictly desensitized JSON bridge between the native Cocoa Workbench (`workbench4.m` +
`account_panel.inc`) and the isolated multi-account backend (`account_registry`,
`account_storage`, `account_context`, `account_guard`, `account_switch`, `account_migration`).

Invariants:
- NEVER returns raw message bodies, contact chat previews, passwords, cookies, tokens, or API keys.
- NEVER equates manual profile selection to verified platform identity.
- NEVER falls back to another account or legacy default DB when storage is unmounted or unbound.
- NEVER enables real sending or cloud AI on create or switch.
"""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

import account_context as actx
import account_guard as guard
import account_identity_evidence as ident
import account_migration as mig
import account_registry as reg
import account_storage as storage
import account_switch as asw

ACCOUNT_STATUS_ZH = {
    'UNBOUND': '未绑定',
    'UNVERIFIED': '身份待核实（只读）',
    'VERIFIED': '已核实',
    'SWITCHING': '正在切换',
    'PAUSED': '已暂停（只读）',
    'LOGGED_OUT': '已退出',
    'RESTRICTED': '账号受限（已冻结）',
    'STORAGE_ERROR': '存储异常',
    'ARCHIVED': '已归档（只读）',
}

IDENTITY_STATUS_ZH = {
    'unconfirmed': '身份待确认',
    'pending_verification': '等待平台核验',
    'verified': '已核实',
    'mismatch': '身份不匹配',
    'legacy_readonly': '历史档案（只读）',
}


def _safe_db_counts(auid, suid, *, base_root=None):
    """Read-only desensitized counts (events, conversations, people) for one account DB."""
    out = {'db_exists': False, 'events_count': 0, 'rooms_count': 0, 'people_count': 0, 'db_error': ''}
    try:
        dbp = storage.account_db_path(auid, storage_uuid=suid, base_root=base_root, allow_missing=True)
        if not dbp.is_file():
            return out
        out['db_exists'] = True
        con = storage.open_account_db(auid, storage_uuid=suid, readonly=True, base_root=base_root)
        try:
            tbls = {
                r[0]
                for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if 'events' in tbls:
                out['events_count'] = int(con.execute('SELECT count(*) FROM events').fetchone()[0] or 0)
            if 'conversations' in tbls:
                out['rooms_count'] = int(con.execute('SELECT count(*) FROM conversations').fetchone()[0] or 0)
            if 'people' in tbls:
                out['people_count'] = int(con.execute('SELECT count(*) FROM people').fetchone()[0] or 0)
        finally:
            con.close()
    except Exception as exc:
        out['db_error'] = type(exc).__name__
    return out


def _enrich_account(rec, *, active_auid=None, pending_ids=None, base_root=None, include_counts=True):
    auid = rec['account_uuid']
    suid = rec['storage_uuid']
    st = str(rec.get('account_status') or 'UNBOUND')
    ist = str(rec.get('identity_status') or 'unconfirmed')
    is_ro, ro_reason = guard.is_account_readonly(rec)
    db_path_str = ''
    try:
        p = storage.account_db_path(auid, storage_uuid=suid, base_root=base_root, allow_missing=True)
        if p.is_file():
            db_path_str = str(p)
    except Exception:
        db_path_str = ''
    counts = _safe_db_counts(auid, suid, base_root=base_root) if include_counts else {}
    return {
        'account_uuid': auid,
        'storage_uuid': suid,
        'platform': rec.get('platform', 'dingtalk'),
        'display_name': rec.get('display_name', ''),
        'account_status': st,
        'account_status_zh': ACCOUNT_STATUS_ZH.get(st, st),
        'identity_status': ist,
        'identity_status_zh': IDENTITY_STATUS_ZH.get(ist, ist),
        'is_legacy_readonly': bool(int(rec.get('is_legacy_readonly') or 0) == 1),
        'is_readonly': bool(is_ro),
        'readonly_reason': ro_reason,
        'is_active': (auid == active_auid),
        'has_pending_cleanup': bool(pending_ids and auid in pending_ids),
        'has_platform_ref': bool(str(rec.get('platform_identity_ref') or '').strip()),
        'platform_identity_ref_masked': ident.mask_ref(rec.get('platform_identity_ref')),
        'identity_binding_state': (
            'unbound' if not str(rec.get('platform_identity_ref') or '').strip()
            else ('verified' if st == 'VERIFIED' and ist == 'verified'
                  else ('mismatch' if ist == 'mismatch' else 'pending_verification'))
        ),
        'authorization_version': int(rec.get('authorization_version') or 1),
        'context_generation': int(rec.get('context_generation') or 1),
        'created_at': rec.get('created_at') or '',
        'last_verified_at': rec.get('last_verified_at') or '',
        'last_opened_at': rec.get('last_opened_at') or '',
        'archived_at': rec.get('archived_at') or '',
        'db_path': db_path_str,
        **counts,
    }


def get_workbench_account_status(*, include_archived=True, include_counts=True, base_root=None):
    """Return full desensitized multi-account status snapshot for the Workbench UI."""
    try:
        root = reg.require_external_storage(base_root)
    except reg.StorageUnavailableError as exc:
        return {
            'ok': True,
            'storage_available': False,
            'multi_account_initialized': False,
            'active_account': None,
            'active_db_path': '',
            'accounts': [],
            'global_emergency_stop': {'active': False, 'reason': '', 'at': ''},
            'pending_cleanup_count': 0,
            'pending_cleanups': [],
            'banner_level': 'danger',
            'banner_text': f'外接磁盘不可用，已暂停数据访问：{exc}',
            'pill_text': '⚠ 存储异常',
        }

    if not reg.registry_exists(root):
        return {
            'ok': True,
            'storage_available': True,
            'multi_account_initialized': False,
            'active_account': None,
            'active_db_path': '',
            'accounts': [],
            'global_emergency_stop': {'active': False, 'reason': '', 'at': ''},
            'pending_cleanup_count': 0,
            'pending_cleanups': [],
            'app_run_cycle_alive': False,
            'banner_level': 'info',
            'banner_text': '尚未启用多账号档案库（可在账号管理中新建或预览历史数据迁移）',
            'pill_text': '单库兼容模式',
        }

    gstop = reg.get_global_emergency_stop(base_root=root)
    pending = reg.list_pending_safety_cleanups(base_root=root)
    pending_ids = {p['account_uuid'] for p in pending}
    ctx = actx.current_context()
    active_auid = ctx.account_uuid if ctx is not None else reg.get_active_account_uuid(base_root=root)
    raw_accts = reg.list_accounts(include_archived=include_archived, base_root=root)
    accts = [
        _enrich_account(
            r,
            active_auid=active_auid,
            pending_ids=pending_ids,
            base_root=root,
            include_counts=include_counts,
        )
        for r in raw_accts
    ]
    active_obj = next((a for a in accts if a['account_uuid'] == active_auid), None)
    active_db_path = active_obj['db_path'] if (active_obj and active_obj.get('db_path')) else ''

    # Compute honest visual banner & header pill
    if gstop.get('active'):
        banner_level = 'danger'
        banner_text = f'全局紧急停止已激活（{gstop.get("reason") or "已暂停全部自动执行与AI"}）'
        pill_text = '🛑 全局急停'
    elif pending:
        banner_level = 'danger'
        banner_text = f'存在 {len(pending)} 个账号未完成安全清理补偿，核实完成前禁止恢复业务'
        pill_text = f'⚠ 待清理 ({len(pending)})'
    elif active_obj is None:
        banner_level = 'warn'
        banner_text = '当前未选择活动账号，请在「账号管理」中选择或核实账号'
        pill_text = '未选账号'
    elif active_obj['account_status'] == 'RESTRICTED':
        banner_level = 'danger'
        banner_text = f'当前账号「{active_obj["display_name"]}」处于受限状态，任务已冻结，仅允许离线只读查阅'
        pill_text = f'⛔ {active_obj["display_name"]} · 受限'
    elif active_obj['account_status'] == 'VERIFIED':
        banner_level = 'ok'
        banner_text = f'当前账号「{active_obj["display_name"]}」已核实（独立物理数据库）'
        pill_text = f'● {active_obj["display_name"]} · 已核实'
    else:
        banner_level = 'warn'
        banner_text = f'当前账号「{active_obj["display_name"]}」状态：{active_obj["account_status_zh"]}（仅只读查阅，自动回复与发送关闭）'
        pill_text = f'◐ {active_obj["display_name"]} · {active_obj["account_status_zh"]}'

    return {
        'ok': True,
        'storage_available': True,
        'multi_account_initialized': True,
        'base_root': str(root),
        'active_account': active_obj,
        'active_account_uuid': active_auid or '',
        'active_db_path': active_db_path,
        'accounts': accts,
        'account_count': len(accts),
        'global_emergency_stop': gstop,
        'pending_cleanup_count': len(pending),
        'pending_cleanups': pending,
        'app_run_cycle_alive': asw.is_app_run_session_alive(root),
        'banner_level': banner_level,
        'banner_text': banner_text,
        'pill_text': pill_text,
    }


def handle_action(req, *, base_root=None):
    """Execute one Workbench account management action cleanly and return a JSON-serializable dict."""
    if not isinstance(req, dict):
        return {'ok': False, 'error_code': 'invalid_request', 'error': '请求格式错误'}
    action = str(req.get('action') or 'status').strip()
    eff_root = Path(req['base_root']) if req.get('base_root') else base_root

    try:
        if action == 'status':
            return get_workbench_account_status(
                include_archived=bool(req.get('include_archived', True)),
                include_counts=bool(req.get('include_counts', True)),
                base_root=eff_root,
            )

        if action == 'create-account':
            name = str(req.get('display_name') or '').strip()
            if not name:
                return {'ok': False, 'error_code': 'empty_name', 'error': '账号显示名称不能为空'}
            platform = str(req.get('platform') or 'dingtalk').strip().lower()
            notes = str(req.get('notes') or '').strip()
            # Only accept an already-desensitized stable platform ref from a verified evidence flow.
            pref = str(req.get('platform_identity_ref') or '').strip() or None
            if pref and not ident._REF_RE.fullmatch(pref):
                return {'ok': False, 'error_code': 'invalid_platform_identity_ref',
                        'error': '平台身份引用必须为已脱敏摘要，请通过「采集/绑定平台身份」入口获取'}
            rec, _sinfo = storage.create_account_atomic(
                name,
                platform=platform,
                platform_identity_ref=pref,
                identity_status='unconfirmed',
                account_status='UNVERIFIED',
                notes=notes,
                base_root=eff_root,
            )
            st = get_workbench_account_status(base_root=eff_root)
            return {
                'ok': True,
                'created_account': _enrich_account(rec, base_root=eff_root),
                'real_send_enabled': False,
                'cloud_ai_enabled': False,
                'status': st,
            }

        if action == 'collect-identity-evidence':
            return ident.collect_evidence()

        if action == 'bind-platform-identity-ref':
            auid = str(req.get('account_uuid') or '').strip()
            ev = req.get('evidence')
            if not isinstance(ev, dict):
                return {'ok': False, 'error_code': 'platform_identity_unavailable',
                        'error': '缺少实时采集的平台身份证据，请先点击「采集/绑定平台身份」'}
            res = ident.bind_platform_identity_ref(
                auid,
                evidence=ev,
                expected_ref=req.get('expected_ref'),
                confirmed=bool(req.get('confirmed', False)),
                base_root=eff_root,
            )
            res['status'] = get_workbench_account_status(base_root=eff_root)
            return res

        if action == 'switch-account':
            auid = str(req.get('account_uuid') or '').strip()
            if not req.get('confirmed', False):
                return {'ok': False, 'error_code': 'confirmation_required', 'error': '切换账号必须经过用户明确二次确认'}
            ev = req.get('platform_evidence') if isinstance(req.get('platform_evidence'), dict) else None
            probe_info = {}
            if ev is None and not req.get('skip_identity_probe', False):
                probe = ident.collect_evidence()
                probe_info = {
                    'identity_probe_ok': bool(probe.get('ok')),
                    'identity_probe_code': probe.get('code', ''),
                    'identity_probe_ref_masked': probe.get('ref_masked', ''),
                    'identity_probe_error': probe.get('error', ''),
                }
                if probe.get('ok'):
                    ev = probe['evidence']
            if not isinstance(ev, dict):
                ev = {}
            res = asw.switch_account(
                auid,
                platform_evidence=ev,
                allow_unverified_readonly=bool(req.get('allow_unverified_readonly', True)),
                allow_restricted_readonly=bool(req.get('allow_restricted_readonly', True)),
                base_root=eff_root,
            )
            st = get_workbench_account_status(base_root=eff_root)
            out = dict(res)
            out.update(probe_info)
            out['clear_ui_caches'] = True
            out['active_db_path'] = st.get('active_db_path', '')
            out['status'] = st
            return out

        if action == 'pause-account':
            auid = str(req.get('account_uuid') or '').strip()
            rec = reg.get_account(auid, base_root=eff_root)
            if not rec:
                return {'ok': False, 'error_code': 'account_not_found', 'error': '账号档案不存在'}
            if rec['account_status'] in ('RESTRICTED', 'ARCHIVED'):
                return {'ok': False, 'error_code': 'status_preserved', 'error': f'账号当前为 {rec["account_status"]}，无法改为普通暂停'}
            asw.cancel_all_inflight(reason='user_pause_account')
            if actx.current_context() is not None and actx.current_context().account_uuid == auid:
                actx.invalidate_and_clear(reason='user_pause_account', raise_on_error=False)
            updated = reg.update_account_status(
                auid, 'PAUSED',
                bump_auth_version=True, bump_context_gen=True,
                reason=str(req.get('reason') or 'user_paused_in_workbench'),
                base_root=eff_root,
            )
            frep = asw._freeze_and_revoke_account_db(auid, storage_uuid=rec['storage_uuid'], reason='user_paused_in_workbench', base_root=eff_root)
            if not frep.get('cleanup_completed'):
                reg.record_pending_safety_cleanup(
                    auid, rec['storage_uuid'], 'user_paused_in_workbench',
                    frep.get('failure_code') or frep.get('reason') or 'freeze_failed',
                    frep.get('detail') or '', base_root=eff_root,
                )
            st = get_workbench_account_status(base_root=eff_root)
            return {
                'ok': bool(frep.get('cleanup_completed')),
                'partial_failure': not bool(frep.get('cleanup_completed')),
                'pending_cleanup_count': st.get('pending_cleanup_count', 0),
                'account': updated,
                'freeze': frep,
                'status': st,
            }

        if action == 'archive-account':
            auid = str(req.get('account_uuid') or '').strip()
            if not req.get('confirmed', False):
                return {'ok': False, 'error_code': 'confirmation_required', 'error': '归档账号必须经过用户确认'}
            rec = reg.get_account(auid, base_root=eff_root)
            if not rec:
                return {'ok': False, 'error_code': 'account_not_found', 'error': '账号档案不存在'}
            asw.cancel_all_inflight(reason='user_archive_account')
            if actx.current_context() is not None and actx.current_context().account_uuid == auid:
                actx.invalidate_and_clear(reason='user_archive_account', raise_on_error=False)
            if reg.get_active_account_uuid(base_root=eff_root) == auid:
                reg.set_active_account_uuid('', base_root=eff_root)
            frep = asw._freeze_and_revoke_account_db(
                auid, storage_uuid=rec['storage_uuid'], reason='user_archived', disable_cloud_consent=True, base_root=eff_root,
            )
            cleanup_ok = bool(frep.get('cleanup_completed'))
            pend_rec = None
            if not cleanup_ok:
                # P0 #5: Archive DB cleanup failure MUST persist a pending safety cleanup task!
                pend_rec = reg.record_pending_safety_cleanup(
                    auid,
                    rec['storage_uuid'],
                    'user_archived',
                    frep.get('failure_code') or frep.get('reason') or 'freeze_failed',
                    frep.get('detail') or '',
                    base_root=eff_root,
                )
            updated = reg.archive_account(auid, reason=str(req.get('reason') or 'user_archived_in_workbench'), base_root=eff_root)
            st = get_workbench_account_status(base_root=eff_root)
            out = {
                'ok': cleanup_ok,
                'partial_failure': not cleanup_ok,
                'cleanup_completed': cleanup_ok,
                'pending_cleanup_count': st.get('pending_cleanup_count', 0),
                'pending_cleanups': st.get('pending_cleanups', []),
                'pending_record': pend_rec,
                'account': updated,
                'freeze': frep,
                'clear_ui_caches': True,
                'status': st,
            }
            if not cleanup_ok:
                out['error_code'] = 'archive_cleanup_incomplete'
                out['error'] = f'账号已标记归档，但数据库授权清理未完成（{frep.get("failure_code") or frep.get("reason") or "db_error"}），已登记待清理补偿任务'
            return out

        if action == 'mark-restricted':
            auid = str(req.get('account_uuid') or '').strip()
            reason = str(req.get('reason') or 'user_marked_restricted').strip()
            res = asw.mark_account_restricted(auid, reason=reason, base_root=eff_root)
            res['status'] = get_workbench_account_status(base_root=eff_root)
            return res

        if action == 'global-stop':
            reason = str(req.get('reason') or '工作台触发全局紧急停止').strip()
            res = asw.trigger_global_safety_stop(reason=reason, base_root=eff_root)
            st = get_workbench_account_status(base_root=eff_root)
            persisted_active = bool(st.get('global_emergency_stop', {}).get('active'))
            res['global_stop_active'] = bool(res.get('global_stop_active') and persisted_active)
            if not res['global_stop_active']:
                res['ok'] = False
                res['error_code'] = res.get('error_code') or 'global_stop_not_confirmed'
                res['error'] = res.get('error') or '未能确认全局紧急停止标志生效'
            res['status'] = st
            return res

        if action == 'clear-global-stop':
            res = asw.clear_global_safety_stop(base_root=eff_root)
            res['status'] = get_workbench_account_status(base_root=eff_root)
            return res

        if action == 'reconcile-cleanups':
            res = asw.reconcile_pending_safety_cleanups(base_root=eff_root)
            res['status'] = get_workbench_account_status(base_root=eff_root)
            return res

        if action == 'backup-account':
            auid = str(req.get('account_uuid') or '').strip()
            label = str(req.get('label') or 'manual').strip()
            bak = storage.backup_account_db(auid, label=label, base_root=eff_root)
            return {'ok': True, 'backup': bak, 'status': get_workbench_account_status(base_root=eff_root)}

        if action == 'list-backups':
            auid = str(req.get('account_uuid') or '').strip()
            adir = storage.account_dir(auid, base_root=eff_root)
            bdir = adir / 'backups'
            guard.check_storage_isolation(bdir, adir, allow_missing=True)
            items = []
            if bdir.is_dir():
                for f in sorted(bdir.glob('*.sqlite3'), reverse=True):
                    items.append({
                        'filename': f.name,
                        'path': str(f),
                        'size_bytes': f.stat().st_size,
                    })
            return {'ok': True, 'account_uuid': auid, 'backups': items}

        if action == 'restore-account':
            auid = str(req.get('account_uuid') or '').strip()
            bpath = str(req.get('backup_path') or '').strip()
            if not req.get('confirmed', False):
                return {'ok': False, 'error_code': 'confirmation_required', 'error': '恢复备份必须经过用户明确确认'}
            actx.invalidate_and_clear(reason='before_account_restore', raise_on_error=False)
            res = storage.restore_account_db(auid, Path(bpath), base_root=eff_root)
            st = get_workbench_account_status(base_root=eff_root)
            if not isinstance(res, dict) or not res.get('ok'):
                return {
                    'ok': False,
                    'error_code': (res.get('error_code') if isinstance(res, dict) else None) or 'restore_failed',
                    'error': (res.get('error') if isinstance(res, dict) else None) or '数据库恢复校验失败，原数据库保持未修改',
                    'restore': res,
                    'clear_ui_caches': False,
                    'status': st,
                }
            return {'ok': True, 'restore': res, 'clear_ui_caches': True, 'status': st}

        if action == 'migration-preview':
            legacy_p = str(req.get('legacy_db_path') or '').strip()
            if not legacy_p:
                return {'ok': False, 'error_code': 'missing_legacy_path', 'error': '请指定待检查的历史数据库路径'}
            info = mig.inspect_legacy_db(Path(legacy_p))
            return {'ok': True, 'preview': info}

        return {'ok': False, 'error_code': 'unknown_action', 'error': f'不支持的账号操作：{action}'}
    except (reg.StorageUnavailableError, guard.AccountGuardError, asw.AccountSwitchError,
            actx.AccountContextError, ident.IdentityEvidenceError) as exc:
        return {
            'ok': False,
            'error_code': type(exc).__name__,
            'error': str(exc),
        }
    except Exception as exc:
        return {
            'ok': False,
            'error_code': type(exc).__name__,
            'error': str(exc),
        }


def main(argv=None):
    ap = argparse.ArgumentParser(description='信笺助手工作台多账号管理桥接器')
    ap.add_argument('--base-root', default='')
    ap.add_argument('--action', default='')
    args = ap.parse_args(argv)
    broot = Path(args.base_root) if args.base_root else None
    if args.action:
        req = {'action': args.action}
    else:
        raw = sys.stdin.read().strip()
        req = json.loads(raw) if raw else {'action': 'status'}
    out = handle_action(req, base_root=broot)
    print(json.dumps(out, ensure_ascii=False), flush=True)
    return 0 if out.get('ok') else 1


if __name__ == '__main__':
    raise SystemExit(main())

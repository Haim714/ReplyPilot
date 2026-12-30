"""Phase 5 & Phase 7: Safe multi-account switching, async late-result fencing,
interrupted-switch crash recovery, unified global emergency stop, and RESTRICTED account freeze.

Strict invariants:
1. Switching accounts executes the full 15-step transaction:
   SWITCHING -> block new claims -> freeze old pending tasks -> revoke unused grants &
   authorizations -> bump old auth_version & context_generation -> cancel in-flight async ops ->
   close ALL tracked DB connections (never swallowing errors!) -> clear caches ->
   verify target identity (or UNVERIFIED readonly) -> open & verify target DB ownership ->
   keep real sending OFF -> bind new monotonic context_generation -> clear switch txn.
2. Any mid-switch failure or hard crash enters safe PAUSED state (never auto-resumes old
   account business and never auto-binds an unverified new account).
3. Late async AI/background results from Account A arriving after switching to Account B
   are strictly fenced by `(account_uuid, storage_uuid, context_generation, authorization_version)`
   and discarded without writing to Account B's DB or UI or triggering real send (T07/T09).
4. Global emergency stop persists independently in `accounts.sqlite3` and survives account
   switches (T15).
5. `RESTRICTED` accounts freeze their tasks, keep all history/evidence, never auto-switch,
   never transfer tasks to other accounts, and never auto-clear restriction (T14).
"""
import argparse
import fcntl
import json
import os
import sqlite3
import subprocess
import threading
import time
import uuid
from pathlib import Path

import account_context as actx
import account_guard as guard
import account_migration as mig
import account_registry as reg
import account_storage as storage


class AccountSwitchError(RuntimeError):
    """Raised when an account switch fails safely into PAUSED state."""


_INFLIGHT_LOCK = threading.RLock()
_INFLIGHT_CANCELLERS = []
_LATE_DISCARD_LOG = []
_STARTUP_LOCK = threading.RLock()
_HELD_SESSION_LEASES = {}  # str(resolved_root) -> open file object holding LOCK_SH on .app-run-session.lock

APP_RUN_SESSION_LOCK_NAME = '.app-run-session.lock'
STARTUP_RECOVERY_LOCK_NAME = '.startup-recovery.lock'


def _new_app_run_session_id():
    """Allocate a globally unique 信笺助手 application run-cycle identifier (independent of macOS boot time or PPID)."""
    return f'app-run:{uuid.uuid4()}'


def release_app_run_session_lease(base_root=None):
    """Release this process's shared lease on `.app-run-session.lock` (called on clean exit or test teardown)."""
    with _STARTUP_LOCK:
        if base_root is None:
            keys = list(_HELD_SESSION_LEASES.keys())
        else:
            keys = [str(reg.resolve_base_root(base_root))]
        released = 0
        for k in keys:
            fh = _HELD_SESSION_LEASES.pop(k, None)
            if fh is not None:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                try:
                    fh.close()
                except Exception:
                    pass
                released += 1
        return released


def is_app_run_session_alive(base_root=None):
    """Return True iff at least one live 信笺助手 process (Workbench or Background Listener)
    currently holds a kernel-enforced LOCK_SH lease on `.app-run-session.lock`."""
    if not reg.registry_exists(base_root):
        return False
    rkey = str(reg.resolve_base_root(base_root))
    with _STARTUP_LOCK:
        if rkey in _HELD_SESSION_LEASES:
            return True
    slock = reg.registry_dir(base_root) / APP_RUN_SESSION_LOCK_NAME
    if not slock.exists():
        return False
    fh = open(slock, 'a+', encoding='utf-8')
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        fh.close()


def _cleanup_summary_fields(pending_cleanups, failed_cleanups=None):
    """P0-01: Unified partial-failure report schema shared by switch_account,
    mark_account_restricted, recover_on_restart, and trigger_global_safety_stop."""
    pend = list(pending_cleanups or [])
    fails = list(failed_cleanups or [])
    all_cleaned = (len(fails) == 0 and len(pend) == 0)
    return {
        'cleanup_completed': all_cleaned,
        'all_accounts_cleaned': all_cleaned,
        'partial_failure': not all_cleaned,
        'pending_cleanup_count': len(pend),
        'pending_cleanups': pend,
        'failed_cleanups': fails,
    }


def _now_iso():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


# ── Task 5.3: Async In-Flight Cancellation & Late-Result Fencing ──

def register_inflight_canceller(fn):
    """Register a callback invoked on account switch / global stop to cancel in-flight async ops."""
    with _INFLIGHT_LOCK:
        if callable(fn) and fn not in _INFLIGHT_CANCELLERS:
            _INFLIGHT_CANCELLERS.append(fn)


def unregister_inflight_canceller(fn):
    with _INFLIGHT_LOCK:
        _INFLIGHT_CANCELLERS[:] = [f for f in _INFLIGHT_CANCELLERS if f is not fn]


def cancel_all_inflight(reason='account_switch'):
    with _INFLIGHT_LOCK:
        fns = list(_INFLIGHT_CANCELLERS)
    cancelled = 0
    for fn in fns:
        try:
            fn(reason)
            cancelled += 1
        except TypeError:
            try:
                fn()
                cancelled += 1
            except Exception:
                pass
        except Exception:
            pass
    return cancelled


def capture_task_fence(
    *,
    require_verified=True,
    allow_readonly_browse=False,
    allow_during_global_stop=False,
    task_kind='business',
):
    """P0-02: Capture an immutable context fence token before starting any async AI/background work.

    - Business tasks (`task_kind='business'`, default) STRICTLY require `VERIFIED` identity & status.
    - Only explicit local read-only browsing (`task_kind='readonly_browse', require_verified=False,
      allow_readonly_browse=True`) may capture a fence while UNVERIFIED/PAUSED.
    - NEVER permits SWITCHING, STORAGE_ERROR, UNBOUND, or LOGGED_OUT.
    """
    is_ro_browse = (str(task_kind) == 'readonly_browse' and bool(allow_readonly_browse) and not bool(require_verified))
    eff_require_verified = not is_ro_browse
    ctx = actx.require_context(
        require_verified=eff_require_verified,
        allow_readonly_browse=is_ro_browse,
        allow_during_global_stop=allow_during_global_stop,
    )
    tok = ctx.token()
    tok['captured_at'] = time.time()
    tok['base_root'] = str(ctx.base_root) if ctx.base_root is not None else None
    tok['require_verified'] = eff_require_verified
    tok['task_kind'] = 'readonly_browse' if is_ro_browse else 'business'
    return tok


def is_fence_valid(
    fence,
    *,
    check_global_stop=True,
    require_verified=None,
    allow_readonly_browse=False,
    base_root=None,
):
    """P0-01 & P0-02: Verify an async task's fence STILL matches active context, mounted storage,
    live registry status, generation, authorization_version, pending cleanup, and global stop.

    Defaults to requiring `VERIFIED` status for all business tasks! Only explicit read-only browse
    (`allow_readonly_browse=True` on a `readonly_browse` fence with `require_verified=False`) may
    pass on UNVERIFIED/PAUSED accounts."""
    if not isinstance(fence, dict):
        return False, 'invalid_fence'
    ctx = actx.current_context()
    eff_root = base_root if base_root is not None else (ctx.base_root if ctx is not None else fence.get('base_root'))
    # P0-01: Probe external storage FIRST so disconnect immediately invalidates context & closes handles!
    try:
        reg.require_external_storage(eff_root)
    except reg.StorageUnavailableError:
        return False, 'storage_unavailable'
    if not actx.is_token_current(fence):
        return False, 'context_changed_or_stale_generation'
    ctx = actx.current_context()
    if ctx is None:
        return False, 'no_active_context'
    if require_verified is None:
        eff_req_ver = not (
            bool(allow_readonly_browse)
            and fence.get('task_kind') == 'readonly_browse'
            and fence.get('require_verified') is False
        )
    else:
        eff_req_ver = bool(require_verified)
    if check_global_stop:
        if reg.get_global_emergency_stop(base_root=eff_root).get('active'):
            return False, 'global_emergency_stop_active'
    rec = reg.get_account(ctx.account_uuid, base_root=eff_root)
    if not rec:
        return False, 'account_missing'
    st = str(rec.get('account_status') or '')
    if st in ('SWITCHING', 'RESTRICTED', 'STORAGE_ERROR', 'ARCHIVED', 'UNBOUND', 'LOGGED_OUT'):
        return False, f'account_status_{st.lower()}'
    if eff_req_ver:
        if st != 'VERIFIED' or str(rec.get('identity_status') or '') != 'verified':
            return False, f'account_not_verified:{st.lower()}'
        if int(rec.get('is_legacy_readonly') or 0) == 1:
            return False, 'account_readonly_archive'
        if reg.has_pending_safety_cleanup(ctx.account_uuid, base_root=eff_root):
            return False, 'pending_safety_cleanup_unresolved'
    elif not allow_readonly_browse and st in ('UNVERIFIED', 'PAUSED'):
        return False, f'account_status_{st.lower()}'
    if int(rec['context_generation']) != int(fence.get('context_generation') or -1):
        return False, 'registry_generation_mismatch'
    if int(rec['authorization_version']) != int(fence.get('authorization_version') or -1):
        return False, 'registry_auth_version_mismatch'
    return True, 'ok'


def commit_fenced_result(
    fence,
    on_valid,
    *,
    on_stale=None,
    check_global_stop=True,
    require_verified=None,
    allow_readonly_browse=False,
    base_root=None,
):
    """Atomically guard delivery/persistence of an async task result (e.g. AI draft) against
    mid-flight account switches, disk disconnects, unverified/paused states, or revocations.

    Defaults to strict `VERIFIED` business fencing (`require_verified=True`).
    If Account A's AI request finishes after switching to Account B or disk disconnect,
    `on_valid` is NEVER called!"""
    with actx._LOCK:
        ok, why = is_fence_valid(
            fence,
            check_global_stop=check_global_stop,
            require_verified=require_verified,
            allow_readonly_browse=allow_readonly_browse,
            base_root=base_root,
        )
        if not ok:
            entry = {
                'ts': round(time.time(), 3),
                'source_account_uuid': (fence or {}).get('account_uuid'),
                'source_generation': (fence or {}).get('context_generation'),
                'reason': why,
            }
            _LATE_DISCARD_LOG.append(entry)
            if len(_LATE_DISCARD_LOG) > 100:
                del _LATE_DISCARD_LOG[:-100]
            if callable(on_stale):
                on_stale(why)
            return {'ok': False, 'discarded': True, 'reason': why}
        res = on_valid()
        return {'ok': True, 'discarded': False, 'result': res}


def sync_runtime_context_with_registry(*, base_root=None, require_verified=True):
    """P0 #3: Cross-process synchronization between Workbench (accounts.sqlite3) and background worker.

    Detects external account switch, pause, restriction, archive, global emergency stop, pending
    safety cleanup, generation/auth_version bump, or disk disconnect:
    - Immediately cancels in-flight async work and closes ALL stale DB connections!
    - Re-binds in-memory `account_context` ONLY when the registry's active account is clean & operable.
    - Returns structured status dict so callers (background_sync / autopilot) stay 100% synced!
    """
    try:
        root = reg.require_external_storage(base_root)
    except reg.StorageUnavailableError as exc:
        cancel_all_inflight(reason='storage_unavailable')
        actx.invalidate_and_clear(reason='storage_unavailable', raise_on_error=False)
        return {
            'ok': False,
            'multi_account': True,
            'operable': False,
            'changed': True,
            'reason': 'storage_unavailable',
            'error': str(exc),
            'active_account_uuid': '',
            'account_status': 'STORAGE_ERROR',
        }

    if not reg.registry_exists(root):
        return {
            'ok': True,
            'multi_account': False,
            'operable': True,
            'changed': False,
            'reason': 'legacy_single_db_mode',
            'active_account_uuid': '',
            'account_status': '',
        }

    gstop = reg.get_global_emergency_stop(base_root=root)
    if gstop.get('active'):
        was_bound = actx.current_context() is not None
        if was_bound:
            cancel_all_inflight(reason='global_emergency_stop_active')
            actx.invalidate_and_clear(reason='global_emergency_stop_active', raise_on_error=False)
        return {
            'ok': True,
            'multi_account': True,
            'operable': False,
            'changed': was_bound,
            'reason': 'global_emergency_stop_active',
            'active_account_uuid': reg.get_active_account_uuid(base_root=root) or '',
            'account_status': 'PAUSED',
            'global_emergency_stop': gstop,
        }

    active_auid = reg.get_active_account_uuid(base_root=root) or ''
    cur = actx.current_context()
    if not active_auid:
        was_bound = cur is not None
        if was_bound:
            cancel_all_inflight(reason='active_account_cleared')
            actx.invalidate_and_clear(reason='active_account_cleared', raise_on_error=False)
        return {
            'ok': True,
            'multi_account': True,
            'operable': False,
            'changed': was_bound,
            'reason': 'no_active_account',
            'active_account_uuid': '',
            'account_status': 'UNBOUND',
        }

    rec = reg.get_account(active_auid, base_root=root)
    if not rec:
        cancel_all_inflight(reason='active_account_missing')
        actx.invalidate_and_clear(reason='active_account_missing', raise_on_error=False)
        return {
            'ok': False,
            'multi_account': True,
            'operable': False,
            'changed': cur is not None,
            'reason': 'active_account_missing',
            'active_account_uuid': active_auid,
            'account_status': 'UNBOUND',
        }

    st = str(rec.get('account_status') or 'UNBOUND')
    id_st = str(rec.get('identity_status') or 'unconfirmed')
    has_pend = reg.has_pending_safety_cleanup(active_auid, base_root=root)
    is_legacy_ro = int(rec.get('is_legacy_readonly') or 0) == 1

    operable = (
        not has_pend
        and not is_legacy_ro
        and (
            (st == 'VERIFIED' and id_st == 'verified')
            if require_verified
            else st in ('VERIFIED', 'UNVERIFIED', 'PAUSED')
        )
    )
    if not operable:
        was_bound = cur is not None
        if was_bound:
            cancel_all_inflight(reason=f'account_not_operable:{st}')
            actx.invalidate_and_clear(reason=f'account_not_operable:{st}', raise_on_error=False)
        return {
            'ok': True,
            'multi_account': True,
            'operable': False,
            'changed': was_bound,
            'reason': 'pending_safety_cleanup' if has_pend else (
                'legacy_readonly_archive' if is_legacy_ro else f'account_status_{st.lower()}'
            ),
            'active_account_uuid': active_auid,
            'account_status': st,
            'identity_status': id_st,
        }

    # Check whether in-memory context matches latest registry UUID, generation, and auth_version!
    needs_rebind = (
        cur is None
        or cur.account_uuid != active_auid
        or int(cur.context_generation) != int(rec['context_generation'])
        or int(cur.authorization_version) != int(rec['authorization_version'])
        or str(cur.account_status) != st
    )
    if needs_rebind:
        if cur is not None:
            cancel_all_inflight(reason='registry_context_changed')
            actx.invalidate_and_clear(reason='registry_context_changed', raise_on_error=False)
        try:
            # P0 #3: Attach to the registry's CURRENT context_generation (`advance_generation=False`)
            # so syncing Workbench / background_sync / CLI processes NEVER bump generation and
            # invalidate each other in a ping-pong loop!
            new_ctx = actx.bind_account(
                active_auid,
                base_root=root,
                require_verified=require_verified,
                allow_readonly_browse=(not require_verified),
                persist_active=False,
                advance_generation=False,
            )
            return {
                'ok': True,
                'multi_account': True,
                'operable': True,
                'changed': True,
                'reason': 'context_rebound_from_registry',
                'active_account_uuid': new_ctx.account_uuid,
                'storage_uuid': new_ctx.storage_uuid,
                'db_path': str(new_ctx.db_path),
                'account_status': new_ctx.account_status,
                'context_generation': new_ctx.context_generation,
                'authorization_version': new_ctx.authorization_version,
            }
        except Exception as exc:
            actx.invalidate_and_clear(reason='context_rebind_failed', raise_on_error=False)
            return {
                'ok': False,
                'multi_account': True,
                'operable': False,
                'changed': True,
                'reason': type(exc).__name__,
                'error': str(exc),
                'active_account_uuid': active_auid,
                'account_status': st,
            }

    return {
        'ok': True,
        'multi_account': True,
        'operable': True,
        'changed': False,
        'reason': 'in_sync',
        'active_account_uuid': cur.account_uuid,
        'storage_uuid': cur.storage_uuid,
        'db_path': str(cur.db_path),
        'account_status': cur.account_status,
        'context_generation': cur.context_generation,
        'authorization_version': cur.authorization_version,
    }


def guard_business_lifecycle(
    db,
    *,
    op_name='business_op',
    require_verified=True,
    allow_readonly_browse=False,
    expected_account_id=None,
    fence=None,
):
    """P0-03: Unified formal business lifecycle guard called by background_sync, ai_assistant,
    autopilot, and message_ledger at startup, task creation, and result commit.

    Verifies:
    1. DB ownership metadata & strict rejection of `'default'` or missing account identity.
    2. Active account context exists, external storage is mounted, and DB UUID matches context UUID.
    3. Account status is `VERIFIED` (unless explicit `allow_readonly_browse=True` with `require_verified=False`),
       no global emergency stop, and no unresolved pending safety cleanups.
    4. Optional async `fence` is still valid under the active generation & authorization_version.
    """
    db_auid = guard.resolve_db_account_id(
        db,
        explicit_account_id=expected_account_id,
        allow_legacy_default=False,
    )
    if fence is not None:
        ok_f, why_f = is_fence_valid(
            fence,
            check_global_stop=require_verified,
            require_verified=require_verified,
            allow_readonly_browse=allow_readonly_browse,
        )
        if not ok_f:
            raise guard.AccountNotOperableError(f'[{op_name}] 异步任务凭证已失效或状态不满足要求: {why_f}')
        if str(fence.get('account_uuid') or '').strip().lower() != db_auid:
            raise guard.AccountOwnershipMismatchError(
                f'[{op_name}] 任务凭证账号 ({fence.get("account_uuid")}) 与目标数据库 ({db_auid}) 不一致'
            )
    ctx = actx.require_context(
        require_verified=require_verified,
        allow_readonly_browse=allow_readonly_browse,
        allow_during_global_stop=(allow_readonly_browse and not require_verified),
    )
    if ctx.account_uuid != db_auid:
        raise guard.AccountOwnershipMismatchError(
            f'[{op_name}] 当前活动账号 ({ctx.account_uuid}) 与目标数据库归属 ({db_auid}) 不一致'
        )
    if require_verified:
        assert_startup_recovery_clean(base_root=ctx.base_root, op_name=op_name)
    return {
        'ok': True,
        'account_uuid': db_auid,
        'context_generation': ctx.context_generation,
        'authorization_version': ctx.authorization_version,
        'fence': fence or ctx.token(),
    }


def late_discard_log():
    return list(_LATE_DISCARD_LOG)


# ── Internal DB Freeze / Revoke Helper (Preserves ALL Historical Evidence & Terminal States!) ──

def _freeze_and_revoke_account_db(
    account_uuid,
    *,
    storage_uuid=None,
    reason='account_switch',
    disable_cloud_consent=False,
    base_root=None,
):
    """Freeze pending/active tasks, revoke unused authorizations/grants, and ensure real send is OFF
    in `account_uuid`'s isolated DB. Strictly preserves ALL historical messages, receipts, and
    `reply_execution.TERMINAL_STATES` (including SIMULATED/EXPIRED/CANCELLED)."""
    auid = guard.assert_valid_account_uuid(account_uuid)
    rec = reg.get_account(auid, base_root=base_root)
    if not rec:
        return {'ok': False, 'cleanup_completed': False, 'skipped': False, 'reason': 'account_not_found', 'failure_code': 'account_not_found', 'detail': auid}
    suid = guard.assert_valid_account_uuid(storage_uuid or rec['storage_uuid'])
    try:
        dbp = storage.account_db_path(auid, storage_uuid=suid, base_root=base_root, allow_missing=True)
    except Exception as exc:
        return {
            'ok': False,
            'cleanup_completed': False,
            'skipped': False,
            'reason': 'db_inaccessible',
            'failure_code': type(exc).__name__,
            'detail': str(exc),
        }
    if not dbp.is_file():
        return {
            'ok': False,
            'cleanup_completed': False,
            'skipped': False,
            'reason': 'db_missing',
            'failure_code': 'db_missing',
            'detail': str(dbp),
        }
    if not os.access(str(dbp), os.R_OK):
        return {
            'ok': False,
            'cleanup_completed': False,
            'skipped': False,
            'reason': 'db_inaccessible',
            'failure_code': 'db_inaccessible',
            'detail': f'permission denied reading {dbp}',
        }

    # Never write to a readonly archive DB (verify it actually opens & is a genuine readonly archive!)
    try:
        probe = storage.open_account_db(auid, storage_uuid=suid, readonly=True, base_root=base_root)
        try:
            meta = guard.verify_db_ownership(probe, auid, suid)
            if meta.get('readonly_archive') or int(rec.get('is_legacy_readonly') or 0) == 1:
                reg.clear_pending_safety_cleanup(auid, reason='readonly_archive_verified_safe', base_root=base_root)
                return {'ok': True, 'cleanup_completed': True, 'skipped': True, 'reason': 'readonly_archive_already_safe'}
        finally:
            probe.close()
    except sqlite3.DatabaseError as exc:
        msg_l = str(exc).lower()
        is_inacc = ('unable to open' in msg_l or 'permission' in msg_l or 'access' in msg_l)
        fc = 'db_inaccessible' if is_inacc else 'db_corrupted'
        return {
            'ok': False,
            'cleanup_completed': False,
            'skipped': False,
            'reason': fc,
            'failure_code': fc,
            'detail': str(exc),
        }
    except (PermissionError, OSError) as exc:
        return {
            'ok': False,
            'cleanup_completed': False,
            'skipped': False,
            'reason': 'db_inaccessible',
            'failure_code': 'db_inaccessible',
            'detail': str(exc),
        }
    except guard.AccountGuardError as exc:
        return {
            'ok': False,
            'cleanup_completed': False,
            'skipped': False,
            'reason': 'db_ownership_or_boundary_error',
            'failure_code': type(exc).__name__,
            'detail': str(exc),
        }

    stats = {
        'ack_grants_revoked': 0,
        'send_auths_invalidated': 0,
        'draft_jobs_frozen': 0,
        'bg_tasks_cancelled': 0,
        'ingest_queue_cancelled': 0,
        'reply_exec_tasks_cancelled': 0,
        'ai_reply_tasks_cancelled': 0,
        'cloud_consent_disabled': False,
        'send_disabled': False,
    }
    now_iso = _now_iso()
    now_ts = time.time()

    try:
        con = storage.open_account_db(auid, storage_uuid=suid, readonly=False, maintenance=True, base_root=base_root)
    except sqlite3.DatabaseError as exc:
        return {
            'ok': False,
            'cleanup_completed': False,
            'skipped': False,
            'reason': 'db_corrupted',
            'failure_code': 'db_corrupted',
            'detail': str(exc),
        }
    except (PermissionError, OSError) as exc:
        return {
            'ok': False,
            'cleanup_completed': False,
            'skipped': False,
            'reason': 'db_inaccessible',
            'failure_code': 'db_inaccessible',
            'detail': str(exc),
        }
    except Exception as exc:
        return {
            'ok': False,
            'cleanup_completed': False,
            'skipped': False,
            'reason': 'db_open_failed',
            'failure_code': type(exc).__name__,
            'detail': str(exc),
        }
    try:
        tables = mig._table_set(con)
        with con:
            if 'ack_grants' in tables:
                cur = con.execute('UPDATE ack_grants SET expires=0 WHERE expires>0')
                stats['ack_grants_revoked'] = int(cur.rowcount or 0)

            if 'real_send_authorizations' in tables:
                cur = con.execute(
                    """UPDATE real_send_authorizations
                       SET status='invalidated', invalidate_reason=?, updated_at=?
                       WHERE status='pending'""",
                    (str(reason), now_iso),
                )
                stats['send_auths_invalidated'] = int(cur.rowcount or 0)

            if 'inbox_draft_jobs' in tables:
                marks = ','.join('?' * len(mig.DRAFT_JOB_ACTIVE_STATES))
                cur = con.execute(
                    f"UPDATE inbox_draft_jobs SET status='frozen_switched' WHERE status IN ({marks})",
                    tuple(mig.DRAFT_JOB_ACTIVE_STATES),
                )
                stats['draft_jobs_frozen'] = int(cur.rowcount or 0)

            if 'background_task_queue' in tables:
                marks = ','.join('?' * len(mig.BG_TASK_ACTIVE_STATES))
                cur = con.execute(
                    f"UPDATE background_task_queue SET state='CANCELLED', reason=?, updated_at=? WHERE state IN ({marks})",
                    (str(reason), now_iso, *mig.BG_TASK_ACTIVE_STATES),
                )
                stats['bg_tasks_cancelled'] = int(cur.rowcount or 0)

            if 'native_ingest_queue' in tables:
                marks = ','.join('?' * len(mig.INGEST_QUEUE_ACTIVE_STATES))
                cur = con.execute(
                    f"UPDATE native_ingest_queue SET status='cancelled_switched', reason=?, updated_at_ts=? WHERE status IN ({marks})",
                    (str(reason), now_ts, *mig.INGEST_QUEUE_ACTIVE_STATES),
                )
                stats['ingest_queue_cancelled'] = int(cur.rowcount or 0)

            if 'reply_execution_tasks' in tables:
                marks = ','.join('?' * len(mig.REPLY_EXEC_TERMINAL_STATES))
                cur = con.execute(
                    f"UPDATE reply_execution_tasks SET state='CANCELLED', cancel_reason=?, updated_at=? WHERE state NOT IN ({marks})",
                    (str(reason), now_iso, *mig.REPLY_EXEC_TERMINAL_STATES),
                )
                stats['reply_exec_tasks_cancelled'] = int(cur.rowcount or 0)

            if 'ai_reply_tasks' in tables:
                marks = ','.join('?' * len(mig.AI_TASK_ACTIVE_STATES))
                cur = con.execute(
                    f"UPDATE ai_reply_tasks SET status='cancelled', invalidated_reason=?, updated_at=? WHERE status IN ({marks})",
                    (str(reason), now_iso, *mig.AI_TASK_ACTIVE_STATES),
                )
                stats['ai_reply_tasks_cancelled'] = int(cur.rowcount or 0)

            if 'real_send_policies' in tables:
                for pid_row, pjson in con.execute('SELECT id, policy_json FROM real_send_policies').fetchall():
                    try:
                        pobj = json.loads(pjson or '{}')
                    except Exception:
                        pobj = {}
                    pobj['real_manual_send_enabled'] = False
                    pobj['real_auto_send_enabled'] = False
                    pobj['real_send_emergency_stop'] = True
                    pobj['real_send_emergency_reason'] = str(reason)
                    pobj['real_send_emergency_at'] = now_ts
                    con.execute(
                        'UPDATE real_send_policies SET policy_json=?, updated_by=?, updated_at=? WHERE id=?',
                        (json.dumps(pobj, ensure_ascii=False), 'account_switch', now_iso, pid_row),
                    )
                stats['send_disabled'] = True

            if 'reply_policies' in tables:
                for rpid, cjson in con.execute('SELECT id, config_json FROM reply_policies').fetchall():
                    try:
                        cobj = json.loads(cjson or '{}')
                    except Exception:
                        cobj = {}
                    cobj['real_auto_send_enabled'] = False
                    cobj['simulation_only'] = True
                    cobj['emergency_stop_active'] = True
                    cobj['emergency_stop_reason'] = str(reason)
                    cobj['emergency_stop_at'] = now_ts
                    con.execute(
                        'UPDATE reply_policies SET config_json=?, updated_at=? WHERE id=?',
                        (json.dumps(cobj, ensure_ascii=False), now_iso, rpid),
                    )

            if 'reply_execution_policies' in tables:
                for epid, pjson in con.execute(
                    "SELECT id, policy_json FROM reply_execution_policies WHERE scope_type='global' AND scope_key='global'"
                ).fetchall():
                    try:
                        eobj = json.loads(pjson or '{}')
                    except Exception:
                        eobj = {}
                    eobj['real_auto_send_enabled'] = False
                    eobj['simulation_only'] = True
                    eobj['emergency_stop_active'] = True
                    eobj['emergency_stop_reason'] = str(reason)
                    eobj['emergency_stop_at'] = now_ts
                    con.execute(
                        'UPDATE reply_execution_policies SET policy_json=?, updated_at=? WHERE id=?',
                        (json.dumps(eobj, ensure_ascii=False), now_iso, epid),
                    )

            if disable_cloud_consent and 'inbox_draft_consent' in tables:
                cur = con.execute('UPDATE inbox_draft_consent SET enabled=0 WHERE enabled!=0')
                stats['cloud_consent_disabled'] = bool(cur.rowcount)
    except sqlite3.DatabaseError as exc:
        return {
            'ok': False,
            'cleanup_completed': False,
            'skipped': False,
            'reason': 'db_corrupted',
            'failure_code': 'db_corrupted',
            'detail': str(exc),
        }
    except (PermissionError, OSError) as exc:
        return {
            'ok': False,
            'cleanup_completed': False,
            'skipped': False,
            'reason': 'db_inaccessible',
            'failure_code': 'db_inaccessible',
            'detail': str(exc),
        }
    finally:
        con.close()
    reg.clear_pending_safety_cleanup(auid, reason=f'freeze_completed:{reason}', base_root=base_root)
    return {'ok': True, 'cleanup_completed': True, 'skipped': False, 'stats': stats}


def _ensure_target_send_disabled(account_uuid, *, storage_uuid=None, reason='account_switch_safe_default', base_root=None):
    """Step 15 of switch flow: ensure the newly entered account ALWAYS starts with real send OFF."""
    auid = guard.assert_valid_account_uuid(account_uuid)
    rec = reg.get_account(auid, base_root=base_root)
    if not rec:
        return False
    suid = guard.assert_valid_account_uuid(storage_uuid or rec['storage_uuid'])
    probe = storage.open_account_db(auid, storage_uuid=suid, readonly=True, base_root=base_root)
    try:
        meta = guard.verify_db_ownership(probe, auid, suid)
        if meta.get('readonly_archive') or int(rec.get('is_legacy_readonly') or 0) == 1:
            return True
    finally:
        probe.close()

    now_iso = _now_iso()
    now_ts = time.time()
    con = storage.open_account_db(auid, storage_uuid=suid, readonly=False, maintenance=True, base_root=base_root)
    try:
        tables = mig._table_set(con)
        with con:
            if 'real_send_policies' in tables:
                for pid_row, pjson in con.execute('SELECT id, policy_json FROM real_send_policies').fetchall():
                    try:
                        pobj = json.loads(pjson or '{}')
                    except Exception:
                        pobj = {}
                    pobj['real_manual_send_enabled'] = False
                    pobj['real_auto_send_enabled'] = False
                    pobj['real_send_emergency_stop'] = True
                    pobj['real_send_emergency_reason'] = str(reason)
                    pobj['real_send_emergency_at'] = now_ts
                    con.execute(
                        'UPDATE real_send_policies SET policy_json=?, updated_by=?, updated_at=? WHERE id=?',
                        (json.dumps(pobj, ensure_ascii=False), 'account_switch', now_iso, pid_row),
                    )
            if 'reply_policies' in tables:
                for rpid, cjson in con.execute('SELECT id, config_json FROM reply_policies').fetchall():
                    try:
                        cobj = json.loads(cjson or '{}')
                    except Exception:
                        cobj = {}
                    cobj['real_auto_send_enabled'] = False
                    cobj['simulation_only'] = True
                    con.execute(
                        'UPDATE reply_policies SET config_json=?, updated_at=? WHERE id=?',
                        (json.dumps(cobj, ensure_ascii=False), now_iso, rpid),
                    )
    finally:
        con.close()
    return True


# ── Task 5.2: Safe 15-Step Account Switch ──

def switch_account(
    target_account_uuid,
    *,
    platform_evidence=None,
    allow_unverified_readonly=True,
    allow_restricted_readonly=False,
    base_root=None,
    _fault_hook=None,
):
    """Execute the full 15-step safe account switch transaction.

    - Any step failure enters PAUSED state (never resumes old account, never auto-binds target).
    - Keeps global emergency stop untouched (T15).
    - Keeps target account real sending OFF after switch.
    - Guarantees zero cross-account connection, cache, draft, or late-async leaks (T02-T10, T13-T16).
    """
    reg.require_external_storage(base_root)
    tgt_auid = guard.assert_valid_account_uuid(target_account_uuid)
    tgt_rec = reg.get_account(tgt_auid, base_root=base_root)
    if not tgt_rec:
        raise AccountSwitchError(f'目标账号档案不存在: {tgt_auid}')

    if tgt_rec['account_status'] == 'ARCHIVED' and not allow_unverified_readonly:
        raise AccountSwitchError('目标账号已归档，仅允许只读查阅')
    if tgt_rec['account_status'] == 'RESTRICTED' and not allow_restricted_readonly:
        raise guard.AccountNotOperableError('目标账号处于受限状态（RESTRICTED），禁止切换进入业务执行')

    prev_ctx = actx.current_context()
    prev_auid = prev_ctx.account_uuid if prev_ctx is not None else reg.get_active_account_uuid(base_root=base_root)
    prev_rec = reg.get_account(prev_auid, base_root=base_root) if prev_auid else None

    txn_id = f'sw-{uuid.uuid4().hex[:16]}'
    txn_record = {
        'txn_id': txn_id,
        'from_account_uuid': prev_auid,
        'to_account_uuid': tgt_auid,
        'started_at': _now_iso(),
        'stage': 'entering_switching',
    }
    reg.set_registry_state('active_switch_txn', json.dumps(txn_record, ensure_ascii=False), base_root=base_root)

    prev_orig_status = prev_rec['account_status'] if prev_rec else None
    tgt_orig_status = tgt_rec['account_status']
    freeze_report = None

    try:
        # Step 1-2: Enter SWITCHING state & immediately block claiming new tasks
        if prev_rec and prev_orig_status not in ('RESTRICTED', 'ARCHIVED'):
            reg.update_account_status(
                prev_auid, 'SWITCHING',
                bump_auth_version=True, bump_context_gen=True,
                reason=f'switch_out:{txn_id}', base_root=base_root,
            )
        if tgt_auid != prev_auid and tgt_orig_status not in ('RESTRICTED', 'ARCHIVED'):
            reg.update_account_status(
                tgt_auid, 'SWITCHING',
                bump_context_gen=True,
                reason=f'switch_in:{txn_id}', base_root=base_root,
            )

        if callable(_fault_hook):
            _fault_hook('entered_switching')

        # Step 3-4: Cancel in-flight async operations & close ALL old connections (never swallow close errors!)
        cancel_all_inflight(reason=f'account_switch:{txn_id}')
        actx.invalidate_and_clear(reason=f'account_switch:{txn_id}', raise_on_error=True)

        if callable(_fault_hook):
            _fault_hook('connections_closed')

        # Step 5-6: Freeze incomplete tasks & revoke unused authorizations/grants in old account DB
        if prev_rec:
            freeze_report = _freeze_and_revoke_account_db(
                prev_auid,
                storage_uuid=prev_rec['storage_uuid'],
                reason=f'account_switch:{txn_id}',
                disable_cloud_consent=False,
                base_root=base_root,
            )
            if not freeze_report.get('cleanup_completed'):
                pend_rec = reg.record_pending_safety_cleanup(
                    prev_auid,
                    prev_rec['storage_uuid'],
                    f'account_switch:{txn_id}',
                    freeze_report.get('failure_code') or freeze_report.get('reason') or 'freeze_failed',
                    freeze_report.get('detail') or '',
                    base_root=base_root,
                )
                # P0-01: Old account cleanup incomplete -> MUST abort switch & enter safe PAUSED state!
                # NEVER allow target account to become active or report ok=True!
                actx.invalidate_and_clear(reason='switch_old_cleanup_incomplete', raise_on_error=False)
                paused_accts = []
                for auid_p, orig_st in ((prev_auid, prev_orig_status), (tgt_auid, tgt_orig_status)):
                    if not auid_p or orig_st in ('RESTRICTED', 'ARCHIVED'):
                        continue
                    reg.update_account_status(
                        auid_p, 'PAUSED',
                        bump_auth_version=True, bump_context_gen=True,
                        reason=f'switch_aborted_cleanup_incomplete:{txn_id}',
                        base_root=base_root,
                    )
                    if auid_p not in paused_accts:
                        paused_accts.append(auid_p)
                reg.set_active_account_uuid('', base_root=base_root)
                reg.set_registry_state('active_switch_txn', '', base_root=base_root)
                failed_item = {
                    'account_uuid': prev_auid,
                    'failure_code': freeze_report.get('failure_code') or freeze_report.get('reason') or 'freeze_failed',
                    'detail': freeze_report.get('detail') or '',
                    'pending_record': pend_rec,
                }
                pending_all = reg.list_pending_safety_cleanups(base_root=base_root)
                csum = _cleanup_summary_fields(pending_all, [failed_item])
                return {
                    'ok': False,
                    'switched': False,
                    'error_code': 'old_account_cleanup_incomplete',
                    'error': f'旧账号 {prev_auid} 授权清理未完成（{failed_item["failure_code"]}），已中止切换并进入安全暂停，请先恢复旧库完成清理补偿',
                    'txn_id': txn_id,
                    'from_account_uuid': prev_auid,
                    'to_account_uuid': tgt_auid,
                    'active_account_uuid': None,
                    'account_status': 'PAUSED',
                    'paused_accounts': paused_accts,
                    'old_account_freeze': freeze_report,
                    'real_send_enabled': False,
                    'tasks_transferred': 0,
                    'global_emergency_stop': reg.get_global_emergency_stop(base_root=base_root),
                    **csum,
                }
            # Old account rests cleanly in PAUSED (preserving RESTRICTED/ARCHIVED untouched!)
            if prev_auid != tgt_auid and prev_orig_status not in ('RESTRICTED', 'ARCHIVED'):
                reg.update_account_status(
                    prev_auid, 'PAUSED',
                    reason=f'switched_away:{txn_id}', base_root=base_root,
                )

        if callable(_fault_hook):
            _fault_hook('old_frozen_and_revoked')

        # P1-01: If target account has an unresolved pending safety cleanup (e.g. DB was missing/corrupted
        # during an earlier global stop), MUST complete compensation freeze BEFORE resuming business!
        if reg.has_pending_safety_cleanup(tgt_auid, base_root=base_root):
            comp = reconcile_pending_safety_cleanups(account_uuid=tgt_auid, base_root=base_root)
            if not comp.get('all_resolved'):
                raise guard.AccountNotOperableError(
                    f'目标账号 {tgt_auid} 存在未完成的安全清理补偿，核实清理完成前禁止恢复业务: {comp.get("remaining")}'
                )

        # Step 7: Evaluate target account identity (NEVER equates manual selection to verified!)
        if tgt_orig_status in ('RESTRICTED', 'ARCHIVED'):
            new_status = tgt_orig_status
            new_id_status = tgt_rec['identity_status']
            id_eval = {'verified': False, 'identity_status': new_id_status, 'account_status': new_status, 'reason': f'preserved_{tgt_orig_status.lower()}'}
        elif int(tgt_rec.get('is_legacy_readonly') or 0) == 1:
            id_eval = guard.evaluate_platform_identity_evidence(tgt_rec, platform_evidence, base_root=base_root)
            new_status = 'PAUSED'
            new_id_status = id_eval['identity_status']
        else:
            id_eval = guard.evaluate_platform_identity_evidence(tgt_rec, platform_evidence, base_root=base_root)
            hard_block_reasons = (
                'platform_identity_mismatch',
                'ambiguous_multiple_platform_candidates',
                'multiple_local_accounts_match_platform_ref',
                'platform_evidence_expired',
                'platform_evidence_future_timestamp',
                'platform_evidence_invalid_timestamp',
                'platform_evidence_missing_timestamp',
                'platform_evidence_incomplete',
            )
            if id_eval['reason'] in hard_block_reasons:
                reg.update_account_status(
                    tgt_auid, 'PAUSED', identity_status=id_eval['identity_status'],
                    bump_auth_version=True, bump_context_gen=True,
                    reason=id_eval['reason'], base_root=base_root,
                )
                raise AccountSwitchError(f'目标账号平台身份核验被拦截（{id_eval["reason"]}），已进入安全暂停')
            if id_eval['verified']:
                new_status = 'VERIFIED'
                new_id_status = 'verified'
            else:
                if not allow_unverified_readonly:
                    raise AccountSwitchError(f'目标账号身份未核实（{id_eval["reason"]}），禁止切换进入业务态')
                new_status = 'UNVERIFIED'
                new_id_status = id_eval['identity_status']

        reg.update_account_status(
            tgt_auid,
            new_status,
            identity_status=new_id_status,
            mark_verified=(new_status == 'VERIFIED'),
            reason=f'switch_target_resolved:{id_eval["reason"]}',
            base_root=base_root,
        )

        if callable(_fault_hook):
            _fault_hook('before_open_target')

        # Step 8-9: Verify target DB ownership & ensure real send is OFF!
        tgt_suid = tgt_rec['storage_uuid']
        probe = storage.open_account_db(tgt_auid, storage_uuid=tgt_suid, readonly=True, base_root=base_root)
        try:
            owner_meta = guard.verify_db_ownership(probe, tgt_auid, tgt_suid)
        finally:
            probe.close()

        _ensure_target_send_disabled(tgt_auid, storage_uuid=tgt_suid, reason='post_switch_real_send_off', base_root=base_root)

        if callable(_fault_hook):
            _fault_hook('before_bind_target')

        # Step 10: Bind new account context (allocates fresh persistent monotonic context_generation)
        ctx = actx.bind_account(
            tgt_auid,
            base_root=base_root,
            require_verified=(new_status == 'VERIFIED' and not allow_unverified_readonly),
            allow_readonly_browse=True,
            allow_during_global_stop=True,
            persist_active=True,
        )

        # Clear switch transaction cleanly
        reg.set_registry_state('active_switch_txn', '', base_root=base_root)
        gstop = reg.get_global_emergency_stop(base_root=base_root)
        pending_all = reg.list_pending_safety_cleanups(base_root=base_root)
        return {
            'ok': True,
            'switched': True,
            'txn_id': txn_id,
            'from_account_uuid': prev_auid,
            'to_account_uuid': tgt_auid,
            'active_account_uuid': tgt_auid,
            'account_status': new_status,
            'identity_status': new_id_status,
            'identity_evaluation': id_eval,
            'context': ctx.as_dict(),
            'token': ctx.token(),
            'db_ownership': owner_meta,
            'old_account_freeze': freeze_report,
            'real_send_enabled': False,
            'tasks_transferred': 0,
            'global_emergency_stop': gstop,
            **_cleanup_summary_fields(pending_all, []),
        }
    except Exception as exc:
        # Step failure -> MUST enter safe PAUSED state (never auto-resume old, never auto-bind target!)
        actx.invalidate_and_clear(reason=f'switch_failed:{type(exc).__name__}', raise_on_error=False)
        for auid_p, orig_st in ((prev_auid, prev_orig_status), (tgt_auid, tgt_orig_status)):
            if not auid_p or orig_st in ('RESTRICTED', 'ARCHIVED'):
                continue
            try:
                reg.update_account_status(
                    auid_p, 'PAUSED',
                    bump_auth_version=True, bump_context_gen=True,
                    reason=f'switch_aborted:{type(exc).__name__}',
                    base_root=base_root,
                )
            except Exception:
                pass
        try:
            reg.set_active_account_uuid('', base_root=base_root)
            reg.set_registry_state('active_switch_txn', '', base_root=base_root)
        except Exception:
            pass
        if isinstance(exc, (AccountSwitchError, actx.ConnectionCloseError, guard.AccountGuardError, reg.StorageUnavailableError)):
            raise
        raise AccountSwitchError(f'账号切换失败并已进入安全暂停: {type(exc).__name__}: {exc}') from exc


# ── Task 5.2 (T10) & T21: Startup / Crash Recovery ──

def recover_on_restart(*, revoke_business_authorizations=True, base_root=None):
    """Run on workbench / service startup after normal restart or mid-switch crash (T10 & T21).

    1. Detects any interrupted `active_switch_txn` or account stuck in `SWITCHING` -> transitions
       all involved accounts safely to `PAUSED` with bumped `authorization_version` & `context_generation`.
    2. When `revoke_business_authorizations=True` (T21): NEVER auto-restores old account's
       business authorizations (`ack_grants`, `real_send_authorizations.pending`, `VERIFIED` auto-run);
       places previously active accounts into `PAUSED` until re-verified, while strictly preserving
       `RESTRICTED`, `ARCHIVED`, and `global_emergency_stop` untouched!
    """
    reg.require_external_storage(base_root)
    actx.invalidate_and_clear(reason='restart_recovery', raise_on_error=False)
    if not reg.registry_exists(base_root):
        return {
            'ok': True,
            'registry_exists': False,
            'interrupted_switch_recovered': False,
            'paused_accounts': [],
            'revoked_accounts': [],
            **_cleanup_summary_fields([], []),
        }

    raw_txn = reg.get_registry_state('active_switch_txn', '', base_root=base_root)
    interrupted_txn = None
    if raw_txn:
        try:
            interrupted_txn = json.loads(raw_txn)
        except Exception:
            interrupted_txn = {'raw': raw_txn}

    accts = reg.list_accounts(include_archived=True, base_root=base_root)
    paused_accounts = []
    revoked_accounts = []
    failed_cleanups = []
    had_switching = bool(interrupted_txn)

    def _record_freeze(auid_f, suid_f, reason_f):
        frep = _freeze_and_revoke_account_db(auid_f, storage_uuid=suid_f, reason=reason_f, base_root=base_root)
        if not frep.get('cleanup_completed'):
            pend_r = reg.record_pending_safety_cleanup(
                auid_f, suid_f, reason_f,
                frep.get('failure_code') or frep.get('reason') or 'freeze_failed',
                frep.get('detail') or '', base_root=base_root,
            )
            failed_cleanups.append({
                'account_uuid': auid_f,
                'failure_code': frep.get('failure_code') or frep.get('reason') or 'freeze_failed',
                'detail': frep.get('detail') or '',
                'pending_record': pend_r,
            })
        return frep

    for rec in accts:
        auid = rec['account_uuid']
        st = rec['account_status']
        if st in ('RESTRICTED', 'ARCHIVED'):
            # Never auto-clear RESTRICTED or ARCHIVED on restart!
            continue
        if st == 'SWITCHING':
            had_switching = True
            reg.update_account_status(
                auid, 'PAUSED',
                bump_auth_version=True, bump_context_gen=True,
                reason='recovered_interrupted_switch_on_restart',
                base_root=base_root,
            )
            paused_accounts.append(auid)
            _record_freeze(auid, rec['storage_uuid'], 'restart_switch_recovery')
            revoked_accounts.append(auid)
        elif revoke_business_authorizations and st == 'VERIFIED':
            # T21: Workbench restart NEVER auto-restores old business authorizations!
            reg.update_account_status(
                auid, 'PAUSED',
                bump_auth_version=True, bump_context_gen=True,
                reason='restart_requires_reconfirm_no_auto_auth',
                base_root=base_root,
            )
            paused_accounts.append(auid)
            _record_freeze(auid, rec['storage_uuid'], 'restart_revoke_auth')
            revoked_accounts.append(auid)

    if interrupted_txn:
        for k in ('from_account_uuid', 'to_account_uuid'):
            auid = interrupted_txn.get(k)
            if auid and auid not in paused_accounts and reg.is_valid_account_uuid(auid):
                r = reg.get_account(auid, base_root=base_root)
                if r and r['account_status'] not in ('RESTRICTED', 'ARCHIVED'):
                    if r['account_status'] != 'PAUSED':
                        reg.update_account_status(
                            auid, 'PAUSED',
                            bump_auth_version=True, bump_context_gen=True,
                            reason='recovered_interrupted_switch_txn',
                            base_root=base_root,
                        )
                    paused_accounts.append(auid)
                    _record_freeze(auid, r['storage_uuid'], 'restart_interrupted_switch_txn')
                    revoked_accounts.append(auid)

    reg.set_registry_state('active_switch_txn', '', base_root=base_root)
    reg.set_active_account_uuid('', base_root=base_root)
    comp = reconcile_pending_safety_cleanups(base_root=base_root)
    pending_all = reg.list_pending_safety_cleanups(base_root=base_root)
    # Merge any unresolved remaining cleanups from compensation into failed_cleanups
    seen_fail_ids = {f['account_uuid'] for f in failed_cleanups}
    for rem in (comp.get('remaining') or []):
        rauid = rem.get('account_uuid')
        if rauid and rauid not in seen_fail_ids:
            fr = rem.get('freeze') or {}
            failed_cleanups.append({
                'account_uuid': rauid,
                'failure_code': fr.get('failure_code') or fr.get('reason') or 'freeze_failed',
                'detail': fr.get('detail') or '',
                'pending_record': rem.get('record'),
            })
            seen_fail_ids.add(rauid)
    # Keep only failures that are STILL pending after reconciliation
    pending_ids = {p['account_uuid'] for p in pending_all}
    unresolved_fails = [f for f in failed_cleanups if f['account_uuid'] in pending_ids]
    csum = _cleanup_summary_fields(pending_all, unresolved_fails)
    return {
        'ok': csum['cleanup_completed'],
        'recovery_executed': True,
        'interrupted_switch_recovered': had_switching,
        'interrupted_txn': interrupted_txn,
        'paused_accounts': paused_accounts,
        'revoked_accounts': revoked_accounts,
        'pending_cleanups_reconciliation': comp,
        'global_emergency_stop': reg.get_global_emergency_stop(base_root=base_root),
        **csum,
    }


def assert_startup_recovery_clean(*, base_root=None, op_name='business_op'):
    """P1-01: Verify startup recovery has no unresolved interrupted switch, SWITCHING account,
    failed recovery marker, or pending safety cleanups before allowing active business execution."""
    if not reg.registry_exists(base_root):
        return True
    raw_txn = reg.get_registry_state('active_switch_txn', '', base_root=base_root)
    if raw_txn:
        raise guard.AccountNotOperableError(
            f'[{op_name}] 存在未恢复的中断切换事务，必须先完成启动恢复检查才能进入业务执行'
        )
    pending = reg.list_pending_safety_cleanups(base_root=base_root)
    if pending:
        raise guard.AccountNotOperableError(
            f'[{op_name}] 存在 {len(pending)} 个未完成授权清理补偿的账号，核实清理完成前禁止进入业务执行'
        )
    for rec in reg.list_accounts(include_archived=False, base_root=base_root):
        if rec.get('account_status') == 'SWITCHING':
            raise guard.AccountNotOperableError(
                f'[{op_name}] 账号 {rec["account_uuid"]} 仍处于 SWITCHING 中断态，必须先完成启动恢复'
            )
    raw_boot = reg.get_registry_state('last_startup_recovery_json', '', base_root=base_root)
    if raw_boot:
        try:
            binfo = json.loads(raw_boot)
            if isinstance(binfo, dict) and binfo.get('ok') is False:
                raise guard.AccountNotOperableError(
                    f'[{op_name}] 最近一次启动恢复存在未完成清理（partial_failure=True，待清理={binfo.get("pending_cleanup_count", 0)}），禁止进入正常业务状态'
                )
        except guard.AccountGuardError:
            raise
        except Exception:
            pass
    return True


def ensure_startup_recovery_completed(
    *,
    boot_owner='app',
    boot_session_key=None,
    revoke_business_authorizations=True,
    hold_session_lease=False,
    base_root=None,
):
    """P0-01 & P1-01: Cross-process lock-protected, kernel-liveness-backed startup recovery gate.

    Distinguishes Mac OS boot cycle from 信笺助手 application run cycle using a kernel-enforced
    shared lease lock (`LOCK_SH`) on `<base_root>/账号管理/.app-run-session.lock`:
    1. When NO live 信笺助手 process holds `.app-run-session.lock` (`LOCK_EX | LOCK_NB` succeeds),
       this is guaranteed to be a NEW application run cycle (even on the same Mac boot!):
       allocates a fresh `run_session_id` UUID and ALWAYS executes full `recover_on_restart()`
       to recover interrupted switches, revoke old authorizations, and pause previously verified accounts.
    2. While ANY 信笺助手 participant (Background Listener or Workbench) holds `LOCK_SH`, concurrent
       launches or re-showing the Workbench window observe `BlockingIOError` on `LOCK_EX | LOCK_NB`,
       verify `last_startup_recovery_json` (`ok=True`, no interrupted switch, no pending cleanup),
       and safely reuse the live run cycle WITHOUT duplicating revocation or disturbing freshly verified accounts.
    3. When ALL participant processes exit (normally or via crash/SIGKILL), the macOS kernel immediately
       releases every `LOCK_SH`, so the next launch automatically starts a new app run cycle!
    4. Never relies solely on `kern.boottime` or `ppid`."""
    reg.require_external_storage(base_root)
    if not reg.registry_exists(base_root):
        return {
            'ok': True,
            'ready_for_business': True,
            'registry_exists': False,
            'skipped': True,
            'already_completed': False,
            'reused_boot_session': False,
            'reused_run_session': False,
            'boot_owner': str(boot_owner),
            **_cleanup_summary_fields([], []),
        }

    explicit_key = str(boot_session_key).strip() if boot_session_key else None
    rdir = reg.registry_dir(base_root)
    rkey = str(reg.resolve_base_root(base_root))
    lock_path = rdir / STARTUP_RECOVERY_LOCK_NAME
    session_lock_path = rdir / APP_RUN_SESSION_LOCK_NAME

    with _STARTUP_LOCK:
        with open(lock_path, 'a+', encoding='utf-8') as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            probe_fh = None
            try:
                raw_prev = reg.get_registry_state('last_startup_recovery_json', '', base_root=base_root)
                prev_info = None
                if raw_prev:
                    try:
                        prev_info = json.loads(raw_prev)
                    except Exception:
                        prev_info = None

                has_interrupted = bool(reg.get_registry_state('active_switch_txn', '', base_root=base_root))
                has_switching = any(
                    r.get('account_status') == 'SWITCHING'
                    for r in reg.list_accounts(include_archived=False, base_root=base_root)
                )
                pending_now = reg.list_pending_safety_cleanups(base_root=base_root)
                clean_state = (not has_interrupted and not has_switching and len(pending_now) == 0)

                # Probe kernel-enforced app run cycle liveness (LOCK_SH held by any live participant)
                app_cycle_alive = (rkey in _HELD_SESSION_LEASES)
                if not app_cycle_alive:
                    probe_fh = open(session_lock_path, 'a+', encoding='utf-8')
                    try:
                        fcntl.flock(probe_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        app_cycle_alive = False  # ZERO live processes -> guaranteed NEW app run cycle!
                    except BlockingIOError:
                        app_cycle_alive = True   # At least one live Workbench / Background process exists!
                        probe_fh.close()
                        probe_fh = None

                can_reuse = False
                if isinstance(prev_info, dict) and prev_info.get('ok') is True and clean_state:
                    if explicit_key is not None:
                        can_reuse = (prev_info.get('boot_session_key') == explicit_key)
                    else:
                        can_reuse = (app_cycle_alive and bool(prev_info.get('run_session_id')))

                if can_reuse:
                    if hold_session_lease and rkey not in _HELD_SESSION_LEASES:
                        if probe_fh is not None:
                            fcntl.flock(probe_fh.fileno(), fcntl.LOCK_SH)
                            _HELD_SESSION_LEASES[rkey] = probe_fh
                            probe_fh = None
                        else:
                            sh_fh = open(session_lock_path, 'a+', encoding='utf-8')
                            fcntl.flock(sh_fh.fileno(), fcntl.LOCK_SH)
                            _HELD_SESSION_LEASES[rkey] = sh_fh
                    return {
                        'ok': True,
                        'ready_for_business': True,
                        'already_completed': True,
                        'reused_boot_session': True,
                        'reused_run_session': True,
                        'app_run_cycle_alive': True,
                        'boot_owner': str(boot_owner),
                        'boot_session_key': prev_info.get('boot_session_key') or explicit_key or '',
                        'run_session_id': prev_info.get('run_session_id') or '',
                        'previous_boot_owner': prev_info.get('boot_owner'),
                        'completed_at': prev_info.get('completed_at'),
                        'paused_accounts': prev_info.get('paused_accounts', []),
                        'revoked_accounts': prev_info.get('revoked_accounts', []),
                        **_cleanup_summary_fields([], []),
                    }

                # New app run cycle (or retry after failure / interrupted switch / pending cleanup)
                run_sid = _new_app_run_session_id()
                eff_bkey = explicit_key if explicit_key is not None else run_sid
                rec = recover_on_restart(
                    revoke_business_authorizations=revoke_business_authorizations,
                    base_root=base_root,
                )
                record = {
                    'run_session_id': run_sid,
                    'boot_session_key': eff_bkey,
                    'boot_owner': str(boot_owner),
                    'pid': os.getpid(),
                    'completed_at': _now_iso(),
                    'ok': bool(rec.get('ok')),
                    'partial_failure': bool(rec.get('partial_failure')),
                    'pending_cleanup_count': int(rec.get('pending_cleanup_count') or 0),
                    'interrupted_switch_recovered': bool(rec.get('interrupted_switch_recovered')),
                    'paused_accounts': list(rec.get('paused_accounts') or []),
                    'revoked_accounts': list(rec.get('revoked_accounts') or []),
                }
                reg.set_registry_state(
                    'last_startup_recovery_json',
                    json.dumps(record, ensure_ascii=False),
                    base_root=base_root,
                )

                # Hold LOCK_SH lease ONLY if caller is a long-lived app process AND recovery succeeded cleanly!
                if hold_session_lease and rec.get('ok'):
                    if rkey not in _HELD_SESSION_LEASES:
                        if probe_fh is not None:
                            fcntl.flock(probe_fh.fileno(), fcntl.LOCK_SH)
                            _HELD_SESSION_LEASES[rkey] = probe_fh
                            probe_fh = None
                        else:
                            sh_fh = open(session_lock_path, 'a+', encoding='utf-8')
                            fcntl.flock(sh_fh.fileno(), fcntl.LOCK_SH)
                            _HELD_SESSION_LEASES[rkey] = sh_fh

                out = dict(rec)
                out['ready_for_business'] = bool(rec.get('ok'))
                out['already_completed'] = False
                out['reused_boot_session'] = False
                out['reused_run_session'] = False
                out['app_run_cycle_alive'] = bool(hold_session_lease and rec.get('ok')) or app_cycle_alive
                out['boot_owner'] = str(boot_owner)
                out['boot_session_key'] = eff_bkey
                out['run_session_id'] = run_sid
                return out
            finally:
                if probe_fh is not None:
                    try:
                        fcntl.flock(probe_fh.fileno(), fcntl.LOCK_UN)
                    except Exception:
                        pass
                    try:
                        probe_fh.close()
                    except Exception:
                        pass
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


# ── P1-01 & Task 7.1: Unified Global Safety Stop & Pending Cleanup Compensation ──

def reconcile_pending_safety_cleanups(*, account_uuid=None, base_root=None):
    """P1-01: Attempt to complete any deferred DB freeze/revocation records after a missing,
    corrupted, or inaccessible account database becomes recoverable again."""
    reg.require_external_storage(base_root)
    pending = reg.list_pending_safety_cleanups(base_root=base_root)
    if account_uuid is not None:
        tgt = guard.assert_valid_account_uuid(account_uuid)
        pending = [p for p in pending if p['account_uuid'] == tgt]

    resolved = []
    remaining = []
    for item in pending:
        auid = item['account_uuid']
        suid = item['storage_uuid']
        frep = _freeze_and_revoke_account_db(
            auid,
            storage_uuid=suid,
            reason=f'compensated:{item.get("reason") or "global_safety_stop"}',
            disable_cloud_consent=True,
            base_root=base_root,
        )
        if frep.get('cleanup_completed'):
            reg.clear_pending_safety_cleanup(auid, reason='compensated_cleanup_verified', base_root=base_root)
            resolved.append({'account_uuid': auid, 'freeze': frep})
        else:
            rec_up = reg.record_pending_safety_cleanup(
                auid,
                suid,
                item.get('reason') or 'global_safety_stop',
                frep.get('failure_code') or frep.get('reason') or 'freeze_failed',
                frep.get('detail') or '',
                base_root=base_root,
            )
            remaining.append({'account_uuid': auid, 'freeze': frep, 'record': rec_up})

    pending_left = reg.list_pending_safety_cleanups(base_root=base_root)
    if len(remaining) == 0 and len(pending_left) == 0:
        raw_boot = reg.get_registry_state('last_startup_recovery_json', '', base_root=base_root)
        if raw_boot:
            try:
                binfo = json.loads(raw_boot)
                if isinstance(binfo, dict) and binfo.get('ok') is False:
                    has_txn = bool(reg.get_registry_state('active_switch_txn', '', base_root=base_root))
                    has_sw = any(
                        r.get('account_status') == 'SWITCHING'
                        for r in reg.list_accounts(include_archived=False, base_root=base_root)
                    )
                    if not has_txn and not has_sw:
                        binfo['ok'] = True
                        binfo['partial_failure'] = False
                        binfo['pending_cleanup_count'] = 0
                        binfo['compensated_at'] = _now_iso()
                        reg.set_registry_state(
                            'last_startup_recovery_json',
                            json.dumps(binfo, ensure_ascii=False),
                            base_root=base_root,
                        )
            except Exception:
                pass

    return {
        'ok': len(remaining) == 0,
        'all_resolved': len(remaining) == 0,
        'pending_cleanup_count': len(pending_left),
        'resolved': resolved,
        'remaining': remaining,
    }


def trigger_global_safety_stop(reason='用户触发全局紧急停止', *, apply_all_accounts=True, base_root=None):
    """Task 7.1 (T15) & P1-01: Unified safety stop covering data processing, AI requests, real send,
    all unused temporary authorizations, and preventing restart resumption — independent of any account!

    Explicitly separates:
    - `global_stop_active`: True as soon as registry global stop & in-flight cancellation succeed.
    - `all_accounts_cleaned`: True ONLY when EVERY target account DB was verified frozen & revoked.
    - `partial_failure`: True whenever any target DB was missing, corrupted, or inaccessible;
      records persistent `pending_safety_cleanups` entries blocking business resumption until resolved!"""
    reg.require_external_storage(base_root)
    gstop = reg.set_global_emergency_stop(True, reason=str(reason or '全局紧急停止'), base_root=base_root)
    cancelled_inflight = cancel_all_inflight(reason='global_emergency_stop')

    affected = []
    failed_cleanups = []
    if reg.registry_exists(base_root):
        accts = reg.list_accounts(include_archived=False, base_root=base_root)
        active_auid = (actx.current_context().account_uuid if actx.current_context() else reg.get_active_account_uuid(base_root=base_root))
        targets = accts if apply_all_accounts else [a for a in accts if a['account_uuid'] == active_auid]
        for rec in targets:
            auid = rec['account_uuid']
            if rec['account_status'] not in ('RESTRICTED', 'ARCHIVED'):
                reg.update_account_status(
                    auid, 'PAUSED',
                    bump_auth_version=True, bump_context_gen=True,
                    reason=f'global_safety_stop:{reason}',
                    base_root=base_root,
                )
            else:
                reg.advance_context_generation(auid, bump_auth_version=True, mark_opened=False, reason='global_safety_stop', base_root=base_root)
            frep = _freeze_and_revoke_account_db(
                auid,
                storage_uuid=rec['storage_uuid'],
                reason='global_safety_stop',
                disable_cloud_consent=True,
                base_root=base_root,
            )
            if not frep.get('cleanup_completed'):
                pend_rec = reg.record_pending_safety_cleanup(
                    auid,
                    rec['storage_uuid'],
                    f'global_safety_stop:{reason}',
                    frep.get('failure_code') or frep.get('reason') or 'freeze_failed',
                    frep.get('detail') or '',
                    base_root=base_root,
                )
                failed_cleanups.append({
                    'account_uuid': auid,
                    'failure_code': frep.get('failure_code') or frep.get('reason'),
                    'detail': frep.get('detail') or '',
                    'pending_record': pend_rec,
                })
            affected.append({'account_uuid': auid, 'freeze': frep})

    actx.invalidate_and_clear(reason='global_safety_stop', raise_on_error=False)
    pending_all = reg.list_pending_safety_cleanups(base_root=base_root)
    csum = _cleanup_summary_fields(pending_all, failed_cleanups)
    return {
        'ok': csum['cleanup_completed'],
        'global_stop_active': True,
        'global_emergency_stop': gstop,
        'cancelled_inflight': cancelled_inflight,
        'affected_accounts': affected,
        **csum,
    }


def clear_global_safety_stop(*, base_root=None):
    """Explicitly clear global emergency stop.
    P1-01: First runs pending safety cleanup compensation; REFUSES to clear global stop while
    any account DB cleanup remains unverified! NEVER re-enables real sending or old grants automatically!"""
    reg.require_external_storage(base_root)
    comp = reconcile_pending_safety_cleanups(base_root=base_root)
    if not comp.get('all_resolved'):
        gstop = reg.get_global_emergency_stop(base_root=base_root)
        return {
            'ok': False,
            'active': bool(gstop.get('active', True)),
            'error_code': 'pending_safety_cleanups_unresolved',
            'error': '存在未完成授权撤销与冻结的账号数据库，在数据库恢复并核实清理完成前禁止解除全局急停',
            'pending_cleanups': comp.get('remaining', []),
        }
    res = reg.set_global_emergency_stop(False, '', base_root=base_root)
    res['ok'] = True
    res['compensated_cleanups'] = comp.get('resolved', [])
    return res


def is_global_safety_stopped(*, base_root=None):
    if not reg.registry_exists(base_root):
        return False
    return bool(reg.get_global_emergency_stop(base_root=base_root).get('active'))


# ── Task 7.2: RESTRICTED Account Freezing (T14) ──

def mark_account_restricted(account_uuid, reason='account_restricted', *, base_root=None):
    """Task 7.2 (T14): Freeze a RESTRICTED account's pending tasks, preserve 100% of history/evidence,
    NEVER transfer tasks to another account, NEVER auto-switch, and NEVER auto-clear."""
    reg.require_external_storage(base_root)
    auid = guard.assert_valid_account_uuid(account_uuid)
    rec = reg.get_account(auid, base_root=base_root)
    if not rec:
        raise KeyError(f'账号不存在: {auid}')

    cancel_all_inflight(reason=f'account_restricted:{auid}')
    cur = actx.current_context()
    if cur is not None and cur.account_uuid == auid:
        actx.invalidate_and_clear(reason='account_restricted', raise_on_error=False)
    if reg.get_active_account_uuid(base_root=base_root) == auid:
        reg.set_active_account_uuid('', base_root=base_root)

    updated = reg.update_account_status(
        auid, 'RESTRICTED',
        bump_auth_version=True, bump_context_gen=True,
        reason=str(reason or 'account_restricted'),
        base_root=base_root,
    )
    frep = _freeze_and_revoke_account_db(
        auid,
        storage_uuid=rec['storage_uuid'],
        reason=f'account_restricted:{reason}',
        disable_cloud_consent=True,
        base_root=base_root,
    )
    failed_cleanups = []
    if not frep.get('cleanup_completed'):
        pend_rec = reg.record_pending_safety_cleanup(
            auid,
            rec['storage_uuid'],
            f'account_restricted:{reason}',
            frep.get('failure_code') or frep.get('reason') or 'freeze_failed',
            frep.get('detail') or '',
            base_root=base_root,
        )
        failed_cleanups.append({
            'account_uuid': auid,
            'failure_code': frep.get('failure_code') or frep.get('reason') or 'freeze_failed',
            'detail': frep.get('detail') or '',
            'pending_record': pend_rec,
        })
    # Persist settings safe-off
    try:
        st = storage.read_account_settings(auid, storage_uuid=rec['storage_uuid'], base_root=base_root)
        st['send_enabled'] = False
        st['auto_reply_enabled'] = False
        st['cloud_ai_enabled'] = False
        st['restricted'] = True
        st['restricted_reason'] = str(reason or 'account_restricted')
        storage.write_account_settings(auid, st, storage_uuid=rec['storage_uuid'], base_root=base_root)
    except Exception:
        pass
    pending_all = reg.list_pending_safety_cleanups(base_root=base_root)
    csum = _cleanup_summary_fields(pending_all, failed_cleanups)
    return {
        'ok': bool(frep.get('cleanup_completed')),
        'restricted_applied': True,
        'account': updated,
        'freeze': frep,
        'auto_switched': False,
        'tasks_transferred': 0,
        **csum,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description='信笺助手多账号切换与启动恢复工具')
    sub = ap.add_subparsers(dest='cmd', required=True)
    p_sr = sub.add_parser('startup-recover')
    p_sr.add_argument('--owner', default='workbench')
    p_sr.add_argument('--boot-key', default='')
    p_sr.add_argument('--base-root', default='')
    p_sr.add_argument('--hold-lease-sec', type=float, default=0.0,
                      help='If > 0, hold app run-cycle LOCK_SH lease for N seconds after printing JSON (simulating a live daemon)')
    p_rc = sub.add_parser('reconcile-cleanups')
    p_rc.add_argument('--base-root', default='')
    args = ap.parse_args(argv)
    broot = Path(args.base_root) if args.base_root else None
    if args.cmd == 'startup-recover':
        hold_sec = float(args.hold_lease_sec or 0.0)
        out = ensure_startup_recovery_completed(
            boot_owner=args.owner,
            boot_session_key=(args.boot_key or None),
            hold_session_lease=(hold_sec > 0),
            base_root=broot,
        )
        print(json.dumps(out, ensure_ascii=False), flush=True)
        if hold_sec > 0 and out.get('ok'):
            try:
                time.sleep(hold_sec)
            finally:
                release_app_run_session_lease(broot)
        return 0 if out.get('ok') else 2
    else:
        out = reconcile_pending_safety_cleanups(base_root=broot)
        print(json.dumps(out, ensure_ascii=False), flush=True)
        return 0 if out.get('ok') else 2


if __name__ == '__main__':
    raise SystemExit(main())

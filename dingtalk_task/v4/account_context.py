"""Active runtime account context, generation fencing, and connection lifecycle manager.

Guarantees:
1. All database access goes through one bound account context (never guesses 'default').
2. Every open connection is tracked and closed when switching/clearing contexts.
3. Every async/background task can attach a context token
   `(account_uuid, storage_uuid, context_generation, authorization_version)` and verify
   it is STILL current before writing or surfacing any result (preventing late cross-account leaks).
"""
import sqlite3
import sys
import threading
import time
import weakref
from pathlib import Path

import account_guard as guard
import account_registry as reg
import account_storage as storage


class AccountContextError(RuntimeError):
    """Raised when an operation requires a valid active account context that is absent or stale."""


class ConnectionCloseError(AccountContextError):
    """P0-01: Raised when one or more tracked DB connections fail to close during account switch.
    Never swallowed; triggers safe PAUSED state instead of declaring switch success."""

    def __init__(self, message, *, failures=None, paused_accounts=None):
        super().__init__(message)
        self.failures = list(failures or [])
        self.paused_accounts = list(paused_accounts or [])


class FencedConnection(sqlite3.Connection):
    """P0-01: Thread-safe generation-fenced SQLite connection.

    - Serializes all C-level operations via a per-connection RLock (safe under SQLite MULTITHREAD mode).
    - Installs a C-level SQLite authorizer (`set_authorizer`) wired to an atomic `threading.Event`
      so any concurrent or subsequent SQL statement on ANY thread (including via pre-existing Cursors)
      is immediately denied (`SQLITE_DENY`) the instant the connection is revoked.
    - `revoke_and_close()` interrupts in-flight SQL via thread-safe `sqlite3_interrupt()`, acquires
      `_op_lock` with bounded timeout, and truly closes the underlying C handle from any thread.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._op_lock = threading.RLock()
        self._revoked = threading.Event()
        self._closed_flag = False
        self._revoke_reason = ''
        self._owner_thread_id = threading.get_ident()
        self.set_authorizer(self._fenced_authorizer)

    def _fenced_authorizer(self, action, arg1, arg2, dbname, source):
        if self._revoked.is_set() or self._closed_flag:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def _check_open_locked(self):
        if self._revoked.is_set() or self._closed_flag:
            raise sqlite3.ProgrammingError(
                f'Cannot operate on a closed database ({self._revoke_reason or "account_context_invalidated"})'
            )

    def execute(self, *args, **kwargs):
        with self._op_lock:
            self._check_open_locked()
            return super().execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        with self._op_lock:
            self._check_open_locked()
            return super().executemany(*args, **kwargs)

    def executescript(self, *args, **kwargs):
        with self._op_lock:
            self._check_open_locked()
            return super().executescript(*args, **kwargs)

    def cursor(self, *args, **kwargs):
        with self._op_lock:
            self._check_open_locked()
            return super().cursor(*args, **kwargs)

    def commit(self):
        with self._op_lock:
            self._check_open_locked()
            return super().commit()

    def rollback(self):
        with self._op_lock:
            self._check_open_locked()
            return super().rollback()

    def backup(self, target, *args, **kwargs):
        with self._op_lock:
            self._check_open_locked()
            return super().backup(target, *args, **kwargs)

    def revoke_and_close(self, *, reason='account_switch', timeout=2.0):
        """Thread-safely revoke all future/in-flight SQL and close the underlying SQLite handle.
        Raises TimeoutError or sqlite3.Error if close cannot complete — NEVER swallows errors."""
        self._revoke_reason = str(reason or 'account_switch')
        self._revoked.set()
        try:
            super().interrupt()
        except Exception:
            pass
        acquired = self._op_lock.acquire(timeout=float(timeout))
        if not acquired:
            raise TimeoutError(f'跨线程连接关闭超时（可能仍有阻塞查询未退出）: reason={self._revoke_reason}')
        try:
            if not self._closed_flag:
                super().close()
                self._closed_flag = True
        finally:
            self._op_lock.release()
        unregister_connection(self)

    def close(self):
        self._revoked.set()
        with self._op_lock:
            if not self._closed_flag:
                super().close()
                self._closed_flag = True
        unregister_connection(self)


def connect_fenced(dsn, *, uri=False, timeout=5.0, readonly=False):
    """Open a thread-safe `FencedConnection` (compatible with cross-thread revocation/close)."""
    con = sqlite3.connect(
        dsn,
        uri=uri,
        timeout=timeout,
        check_same_thread=False,
        factory=FencedConnection,
    )
    con.execute('PRAGMA busy_timeout=5000')
    if readonly:
        con.execute('PRAGMA query_only=ON')
    return con


class AccountContext:
    def __init__(
        self,
        *,
        account_uuid,
        storage_uuid,
        platform,
        display_name,
        account_status,
        identity_status,
        authorization_version,
        context_generation,
        db_path,
        base_root=None,
    ):
        self.account_uuid = account_uuid
        self.storage_uuid = storage_uuid
        self.platform = platform
        self.display_name = display_name
        self.account_status = account_status
        self.identity_status = identity_status
        self.authorization_version = int(authorization_version)
        self.context_generation = int(context_generation)
        self.db_path = db_path
        self.base_root = base_root

    def token(self):
        return {
            'account_uuid': self.account_uuid,
            'storage_uuid': self.storage_uuid,
            'context_generation': self.context_generation,
            'authorization_version': self.authorization_version,
        }

    def as_dict(self):
        return {
            'account_uuid': self.account_uuid,
            'storage_uuid': self.storage_uuid,
            'platform': self.platform,
            'display_name': self.display_name,
            'account_status': self.account_status,
            'identity_status': self.identity_status,
            'authorization_version': self.authorization_version,
            'context_generation': self.context_generation,
            'db_path': str(self.db_path),
        }


_LOCK = threading.RLock()
_ACTIVE_CONTEXT = None
_TRACKED_CONNECTIONS = []
_CACHE_CLEAR_HOOKS = []
_PENDING_STORAGE_RECOVERY = {}  # str(resolved_root) -> {'account_uuids': set, 'reason': str, 'ts': float}
_RECONCILING_ROOTS = set()


def _root_key(base_root):
    return str(reg.resolve_base_root(base_root))


def handle_storage_unavailable(root=None, reason='external_storage_unavailable'):
    """P0-01: Immediately invalidate runtime context, close all tracked DB connections,
    cancel in-flight tasks, and mark this storage root as requiring PAUSE + re-verification
    upon reconnect (even if the process is NOT restarted!)."""
    rkey = _root_key(root)
    with _LOCK:
        global _ACTIVE_CONTEXT
        prev = _ACTIVE_CONTEXT
        entry = _PENDING_STORAGE_RECOVERY.setdefault(
            rkey,
            {'account_uuids': set(), 'reason': str(reason or 'storage_unavailable'), 'ts': time.time()},
        )
        entry['reason'] = str(reason or entry['reason'])
        entry['ts'] = time.time()
        should_clear = False
        if prev is not None:
            prev_rkey = _root_key(prev.base_root)
            if root is None or prev_rkey == rkey:
                entry['account_uuids'].add(prev.account_uuid)
                should_clear = True
        if should_clear:
            _ACTIVE_CONTEXT = None
            close_all_connections(reason=f'storage_unavailable:{reason}', raise_on_error=False)
            clear_registered_caches()
    asw_mod = sys.modules.get('account_switch')
    if asw_mod is not None and hasattr(asw_mod, 'cancel_all_inflight'):
        try:
            asw_mod.cancel_all_inflight(reason=f'storage_unavailable:{reason}')
        except Exception:
            pass


def reconcile_storage_reconnect(root=None):
    """P0-01: Automatically executed on the first registry/storage probe after an external disk
    reconnects WITHOUT restarting the process. Transitions affected/VERIFIED accounts to PAUSED,
    bumps `authorization_version` & `context_generation`, freezes active DB tasks/grants, and
    clears active account binding so old task fences NEVER resurrect."""
    rkey = _root_key(root)
    with _LOCK:
        if rkey not in _PENDING_STORAGE_RECOVERY or rkey in _RECONCILING_ROOTS:
            return {'reconciled': False, 'paused_accounts': []}
        info = _PENDING_STORAGE_RECOVERY.pop(rkey)
        _RECONCILING_ROOTS.add(rkey)

    paused = []
    try:
        rpath = Path(rkey)
        if not reg.registry_exists(rpath):
            return {'reconciled': True, 'paused_accounts': []}
        affected_set = set(info.get('account_uuids') or ())
        asw_mod = sys.modules.get('account_switch')
        for rec in reg.list_accounts(include_archived=True, base_root=rpath):
            auid = rec['account_uuid']
            st = rec['account_status']
            if st in ('RESTRICTED', 'ARCHIVED'):
                continue
            if auid in affected_set or st in ('VERIFIED', 'SWITCHING'):
                reg.update_account_status(
                    auid,
                    'PAUSED',
                    bump_auth_version=True,
                    bump_context_gen=True,
                    reason='storage_reconnected_requires_reverify',
                    base_root=rpath,
                )
                paused.append(auid)
                if asw_mod is not None and hasattr(asw_mod, '_freeze_and_revoke_account_db'):
                    try:
                        frep = asw_mod._freeze_and_revoke_account_db(
                            auid,
                            storage_uuid=rec['storage_uuid'],
                            reason='storage_reconnected_requires_reverify',
                            disable_cloud_consent=True,
                            base_root=rpath,
                        )
                        if not frep.get('cleanup_completed'):
                            reg.record_pending_safety_cleanup(
                                auid,
                                rec['storage_uuid'],
                                'storage_reconnected_requires_reverify',
                                frep.get('failure_code') or frep.get('reason') or 'freeze_failed',
                                frep.get('detail') or '',
                                base_root=rpath,
                            )
                    except Exception as exc:
                        try:
                            reg.record_pending_safety_cleanup(
                                auid,
                                rec['storage_uuid'],
                                'storage_reconnected_requires_reverify',
                                type(exc).__name__,
                                str(exc),
                                base_root=rpath,
                            )
                        except Exception:
                            pass
        reg.set_active_account_uuid('', base_root=rpath)
        return {'reconciled': True, 'paused_accounts': paused}
    except Exception:
        # Put back if reconnect was transient so next probe retries!
        with _LOCK:
            _PENDING_STORAGE_RECOVERY.setdefault(rkey, info)
        raise
    finally:
        with _LOCK:
            _RECONCILING_ROOTS.discard(rkey)


reg.register_storage_unavailable_hook(handle_storage_unavailable)
reg.register_storage_available_hook(reconcile_storage_reconnect)


def register_cache_clear_hook(fn):
    """Register a zero-arg callable invoked whenever account context is invalidated or switched."""
    with _LOCK:
        if callable(fn) and fn not in _CACHE_CLEAR_HOOKS:
            _CACHE_CLEAR_HOOKS.append(fn)


def register_connection(con, *, account_uuid=None, context_generation=None):
    """P0-03: Register ANY SQLite connection (including unified.Store / sync.Timeline)
    under the unified account lifecycle so switching accounts closes ALL old handles."""
    if con is None:
        return con
    with _LOCK:
        if account_uuid is not None and _ACTIVE_CONTEXT is not None:
            if str(account_uuid).strip().lower() != _ACTIVE_CONTEXT.account_uuid:
                try:
                    con.close()
                except Exception:
                    pass
                raise guard.AccountOwnershipMismatchError(
                    f'连接归属账号 {account_uuid} 与当前活动账号 {_ACTIVE_CONTEXT.account_uuid} 不一致，已关闭'
                )
        if context_generation is not None and _ACTIVE_CONTEXT is not None:
            if int(context_generation) != _ACTIVE_CONTEXT.context_generation:
                try:
                    con.close()
                except Exception:
                    pass
                raise AccountContextError('连接所属运行环境代次已失效，已关闭')
        if con not in _TRACKED_CONNECTIONS:
            _TRACKED_CONNECTIONS.append(con)
    return con


def unregister_connection(con):
    with _LOCK:
        _TRACKED_CONNECTIONS[:] = [c for c in _TRACKED_CONNECTIONS if c is not con]


def close_all_connections(*, reason='context_switch', raise_on_error=True, timeout=2.0):
    """P0-01: Thread-safely revoke and close every tracked SQLite connection.

    - NEVER swallows close exceptions.
    - Unclosed handles remain tracked (never silently dropped).
    - When `raise_on_error=True` and any handle fails to close, raises `ConnectionCloseError`.
    """
    closed = 0
    failures = []
    still_open = []
    with _LOCK:
        handles = list(_TRACKED_CONNECTIONS)
        _TRACKED_CONNECTIONS.clear()
    for ref in handles:
        con = ref() if isinstance(ref, weakref.ref) else ref
        if con is None:
            continue
        try:
            if isinstance(con, FencedConnection):
                con.revoke_and_close(reason=reason, timeout=timeout)
            else:
                con.close()
            closed += 1
        except Exception as exc:
            failures.append((type(con).__name__, type(exc).__name__, str(exc)))
            still_open.append(con)
    if still_open:
        with _LOCK:
            for c in still_open:
                if c not in _TRACKED_CONNECTIONS:
                    _TRACKED_CONNECTIONS.append(c)
    if failures and raise_on_error:
        raise ConnectionCloseError(
            f'切换账号时有 {len(failures)} 个旧数据库连接无法关闭，已中止切换并进入安全暂停: {failures}',
            failures=failures,
        )
    return closed


def clear_registered_caches():
    with _LOCK:
        hooks = list(_CACHE_CLEAR_HOOKS)
    for fn in hooks:
        try:
            fn()
        except Exception:
            pass


def current_context():
    with _LOCK:
        return _ACTIVE_CONTEXT


def current_token():
    with _LOCK:
        return _ACTIVE_CONTEXT.token() if _ACTIVE_CONTEXT is not None else None


def is_token_current(token):
    """Return True ONLY if token matches the active account_uuid, context_generation,
    AND authorization_version (rejects stale/late async results after switch or revoke)."""
    if not isinstance(token, dict):
        return False
    with _LOCK:
        ctx = _ACTIVE_CONTEXT
        if ctx is None:
            return False
        return (
            token.get('account_uuid') == ctx.account_uuid
            and token.get('storage_uuid') == ctx.storage_uuid
            and int(token.get('context_generation') or -1) == ctx.context_generation
            and int(token.get('authorization_version') or -1) == ctx.authorization_version
        )


def bind_account(
    account_uuid,
    *,
    base_root=None,
    require_verified=False,
    allow_readonly_browse=True,
    allow_during_global_stop=True,
    persist_active=False,
    advance_generation=True,
):
    """Bind the runtime context to a specific isolated account after verifying registry,
    storage mount, boundary isolation, and DB ownership stamp.

    - `advance_generation=True` (default): allocates a fresh globally monotonic `context_generation`
      so account switches (`A -> B -> A`) NEVER resurrect stale tokens.
    - `advance_generation=False`: attaches this process's in-memory context to the registry's
      CURRENT `context_generation` without invalidating sibling processes (`Workbench`,
      `background_sync`, CLI workers) that are sharing the same active verified account!"""
    auid = guard.assert_valid_account_uuid(account_uuid)
    reg.require_external_storage(base_root)
    rec = reg.get_account(auid, base_root=base_root)
    if not rec:
        raise AccountContextError(f'账号档案不存在: {auid}')

    guard.assert_account_operable(
        rec,
        allow_readonly_browse=allow_readonly_browse,
        require_verified=require_verified,
        allow_during_global_stop=allow_during_global_stop,
        base_root=base_root,
    )

    suid = guard.assert_valid_account_uuid(rec['storage_uuid'])
    dbp = storage.account_db_path(auid, storage_uuid=suid, base_root=base_root, allow_missing=False)

    # Probe & verify DB internal ownership before binding!
    probe = storage.open_account_db(auid, storage_uuid=suid, readonly=True, base_root=base_root)
    probe.close()

    with _LOCK:
        global _ACTIVE_CONTEXT
        prev_ctx = _ACTIVE_CONTEXT
        try:
            close_all_connections(reason='bind_account', raise_on_error=True)
        except ConnectionCloseError as exc:
            # P0-01: Switch MUST fail safely into PAUSED state when any old connection refuses to close!
            _ACTIVE_CONTEXT = None
            clear_registered_caches()
            paused = []
            for p_auid, p_root in (
                (prev_ctx.account_uuid if prev_ctx is not None else None, prev_ctx.base_root if prev_ctx is not None else base_root),
                (auid, base_root),
            ):
                if not p_auid or p_auid in paused:
                    continue
                try:
                    p_rec = reg.get_account(p_auid, base_root=p_root)
                    if p_rec and p_rec['account_status'] not in ('ARCHIVED', 'RESTRICTED'):
                        reg.update_account_status(
                            p_auid,
                            'PAUSED',
                            bump_context_gen=True,
                            reason='switch_failed_unclosed_connection',
                            base_root=p_root,
                        )
                        paused.append(p_auid)
                except Exception:
                    pass
            try:
                reg.set_active_account_uuid('', base_root=base_root)
            except Exception:
                pass
            exc.paused_accounts = paused
            raise
        clear_registered_caches()
        if advance_generation:
            # P0-04: Allocate a fresh globally monotonic persistent context_generation on switch/rebind
            # so returning A -> B -> A NEVER resurrects stale tokens from the first A session!
            fresh_rec = reg.advance_context_generation(
                auid,
                bump_auth_version=False,
                mark_opened=True,
                reason='bind_account',
                base_root=base_root,
            )
        else:
            # P0 #3: Cross-process attach adopts the registry's current generation without
            # invalidating sibling processes (Workbench / background_sync / CLI tools)!
            fresh_rec = reg.get_account(auid, base_root=base_root) or rec
        _ACTIVE_CONTEXT = AccountContext(
            account_uuid=auid,
            storage_uuid=suid,
            platform=fresh_rec['platform'],
            display_name=fresh_rec['display_name'],
            account_status=fresh_rec['account_status'],
            identity_status=fresh_rec['identity_status'],
            authorization_version=fresh_rec['authorization_version'],
            context_generation=fresh_rec['context_generation'],
            db_path=dbp,
            base_root=base_root,
        )
        if persist_active:
            reg.set_active_account_uuid(auid, base_root=base_root)
        return _ACTIVE_CONTEXT


def attach_active_account(
    account_uuid=None,
    *,
    base_root=None,
    require_verified=False,
    allow_readonly_browse=True,
    allow_during_global_stop=True,
):
    """P0 #3: Attach a secondary process (background worker or CLI tool) to the active
    account's current `context_generation` WITHOUT bumping generation in `accounts.sqlite3`."""
    reg.require_external_storage(base_root)
    auid = account_uuid if account_uuid is not None else reg.get_active_account_uuid(base_root=base_root)
    if not auid:
        raise AccountContextError('当前注册库未设置活动账号，无法附加账号上下文')
    return bind_account(
        auid,
        base_root=base_root,
        require_verified=require_verified,
        allow_readonly_browse=allow_readonly_browse,
        allow_during_global_stop=allow_during_global_stop,
        persist_active=False,
        advance_generation=False,
    )


def invalidate_and_clear(*, reason='', raise_on_error=False):
    """Immediately drop the active context, close all tracked DB connections, and clear caches."""
    with _LOCK:
        global _ACTIVE_CONTEXT
        prev = _ACTIVE_CONTEXT
        _ACTIVE_CONTEXT = None
        closed = close_all_connections(reason=reason or 'invalidate_and_clear', raise_on_error=raise_on_error)
        clear_registered_caches()
    return {'cleared': prev is not None, 'closed_connections': closed, 'reason': str(reason or '')}


def require_context(*, require_verified=False, allow_readonly_browse=True, allow_during_global_stop=False):
    with _LOCK:
        ctx = _ACTIVE_CONTEXT
    if ctx is None:
        raise AccountContextError('当前未绑定有效账号环境，禁止自动回退默认数据库')
    # Re-verify external storage & live registry status on every gated access!
    reg.require_external_storage(ctx.base_root)
    rec = reg.get_account(ctx.account_uuid, base_root=ctx.base_root)
    if not rec:
        invalidate_and_clear(reason='account_missing_from_registry')
        raise AccountContextError(f'当前账号已不存在于注册库: {ctx.account_uuid}')
    if int(rec['context_generation']) != ctx.context_generation or int(rec['authorization_version']) != ctx.authorization_version:
        invalidate_and_clear(reason='context_generation_stale')
        raise AccountContextError('当前账号运行环境代次已失效，请重新切换绑定')
    guard.assert_account_operable(
        rec,
        allow_readonly_browse=allow_readonly_browse,
        require_verified=require_verified,
        allow_during_global_stop=allow_during_global_stop,
        base_root=ctx.base_root,
    )
    return ctx


def open_connection(
    *,
    readonly=None,
    expected_account_uuid=None,
    require_verified=False,
    allow_during_global_stop=True,
):
    """Open a verified SQLite connection bound strictly to the current account context.

    P0-02:
    - If `readonly=False` on a readonly/paused/unverified/restricted/archived account,
      IMMEDIATELY raises `guard.AccountReadOnlyError`.
    - If `readonly=None`, defaults to `True` for non-verified/readonly accounts and `False`
      only for verified writable accounts.
    - Every read-only connection opens with `?mode=ro` + `PRAGMA query_only=ON`.
    """
    ctx = require_context(
        require_verified=require_verified,
        allow_readonly_browse=(not require_verified),
        allow_during_global_stop=allow_during_global_stop,
    )
    if expected_account_uuid is not None:
        exp = guard.assert_valid_account_uuid(expected_account_uuid)
        if exp != ctx.account_uuid:
            raise guard.AccountOwnershipMismatchError(
                f'连接请求账号 {exp} 与当前运行账号 {ctx.account_uuid} 不一致'
            )
    rec = reg.get_account(ctx.account_uuid, base_root=ctx.base_root)
    is_ro, _ = guard.is_account_readonly(rec)
    eff_ro = is_ro if readonly is None else bool(readonly)
    if not eff_ro:
        guard.assert_write_permitted(
            rec,
            allow_during_global_stop=allow_during_global_stop,
            base_root=ctx.base_root,
        )
    con = storage.open_account_db(
        ctx.account_uuid,
        storage_uuid=ctx.storage_uuid,
        readonly=eff_ro,
        allow_during_global_stop=allow_during_global_stop,
        base_root=ctx.base_root,
    )
    with _LOCK:
        # Guard against race if context changed while opening
        if _ACTIVE_CONTEXT is None or _ACTIVE_CONTEXT.account_uuid != ctx.account_uuid or _ACTIVE_CONTEXT.context_generation != ctx.context_generation:
            con.close()
            raise AccountContextError('打开连接期间账号环境发生变化，已关闭旧连接')
        _TRACKED_CONNECTIONS.append(con)
    return con


def tracked_connection_count():
    with _LOCK:
        return len(_TRACKED_CONNECTIONS)

"""Unified local account registry for 信笺助手 4.1 multi-account isolation.

Stores ONLY account profiles, lifecycle states, authorization versions, context generations,
global emergency stop state, and desensitized audit logs in:
    <data_root>/账号管理/accounts.sqlite3

NEVER stores chat message bodies, contact long-term memories, passwords, cookies,
session tokens, or plaintext API keys.
"""
import json
import os
import sqlite3
import time
import uuid
from pathlib import Path

DEFAULT_BASE_ROOT = Path.home() / 'Library' / 'Application Support' / 'ReplyPilot'
REGISTRY_DIR_NAME = '账号管理'
REGISTRY_DB_NAME = 'accounts.sqlite3'
ACCOUNTS_DATA_DIR_NAME = '账号数据'

ACCOUNT_STATES = (
    'UNBOUND',
    'UNVERIFIED',
    'VERIFIED',
    'SWITCHING',
    'PAUSED',
    'LOGGED_OUT',
    'RESTRICTED',
    'STORAGE_ERROR',
    'ARCHIVED',
)
ACCOUNT_STATE_SET = frozenset(ACCOUNT_STATES)

IDENTITY_STATUSES = (
    'unconfirmed',
    'pending_verification',
    'verified',
    'mismatch',
    'legacy_readonly',
)
IDENTITY_STATUS_SET = frozenset(IDENTITY_STATUSES)

ALLOWED_PLATFORMS = ('dingtalk', 'wecom', 'feishu')
FORBIDDEN_ACCOUNT_IDS = frozenset({'', 'default', 'null', 'none', 'unknown', 'legacy'})


class StorageUnavailableError(OSError):
    """Raised when the external storage root (数据盘 disk) is unmounted or inaccessible."""


class AccountRegistryError(RuntimeError):
    """Base error for account registry operations."""


_STORAGE_UNAVAILABLE_HOOKS = []
_STORAGE_AVAILABLE_HOOKS = []


def register_storage_unavailable_hook(fn):
    """Register callback(root: Path, reason: str) fired immediately when external storage disappears."""
    if callable(fn) and fn not in _STORAGE_UNAVAILABLE_HOOKS:
        _STORAGE_UNAVAILABLE_HOOKS.append(fn)


def register_storage_available_hook(fn):
    """Register callback(root: Path) fired when external storage is confirmed available (for reconnect recovery)."""
    if callable(fn) and fn not in _STORAGE_AVAILABLE_HOOKS:
        _STORAGE_AVAILABLE_HOOKS.append(fn)


def _fire_storage_unavailable(root: Path, reason: str):
    for fn in list(_STORAGE_UNAVAILABLE_HOOKS):
        try:
            fn(root, reason)
        except Exception:
            pass


def _fire_storage_available(root: Path):
    for fn in list(_STORAGE_AVAILABLE_HOOKS):
        try:
            fn(root)
        except Exception:
            pass


def _now_iso():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def resolve_base_root(base_root=None):
    if base_root is not None:
        return Path(base_root)
    env_root = os.environ.get('XINJIAN_DATA_ROOT', '').strip()
    if env_root:
        return Path(env_root)
    return DEFAULT_BASE_ROOT


def require_external_storage(base_root=None):
    """Verify the external storage volume is mounted and writable.
    NEVER silently falls back to local disk (/tmp or $HOME) when 数据盘 is disconnected.
    P0-01: Immediately notifies runtime invalidation hooks on the very first disconnect detection,
    and notifies reconnect hooks when the volume becomes reachable again."""
    root = resolve_base_root(base_root)
    if root.parts[:2] == ('/', 'Volumes') and len(root.parts) > 2:
        vol = Path('/Volumes') / root.parts[2]
        if not vol.is_dir() or not os.path.ismount(str(vol)):
            _fire_storage_unavailable(root, 'external_volume_unmounted')
            raise StorageUnavailableError(2, '外接磁盘 数据盘 未挂载，拒绝在本机创建替代数据库', str(root))
    if not root.exists() or not root.is_dir():
        _fire_storage_unavailable(root, 'storage_root_missing')
        raise StorageUnavailableError(2, '数据根目录不可用，拒绝创建替代存储', str(root))
    if os.path.islink(str(root)):
        _fire_storage_unavailable(root, 'storage_root_symlink')
        raise StorageUnavailableError(2, '数据根目录不允许为符号链接', str(root))
    _fire_storage_available(root)
    return root


def registry_dir(base_root=None):
    return resolve_base_root(base_root) / REGISTRY_DIR_NAME


def registry_db_path(base_root=None):
    return registry_dir(base_root) / REGISTRY_DB_NAME


def accounts_data_root(base_root=None):
    return resolve_base_root(base_root) / ACCOUNTS_DATA_DIR_NAME


def is_valid_account_uuid(account_uuid):
    if not isinstance(account_uuid, str):
        return False
    val = account_uuid.strip()
    if not val or val.lower() in FORBIDDEN_ACCOUNT_IDS:
        return False
    if '/' in val or '\\' in val or '..' in val:
        return False
    try:
        parsed = uuid.UUID(val)
    except (ValueError, AttributeError):
        return False
    return str(parsed) == val.lower()


def new_account_uuid():
    return str(uuid.uuid4())


def registry_exists(base_root=None):
    try:
        p = registry_db_path(base_root)
        return p.is_file() and not os.path.islink(str(p))
    except OSError:
        return False


def _ensure_no_symlink_chain(root: Path, target: Path):
    cur = root
    rel = target.relative_to(root)
    for part in rel.parts:
        cur = cur / part
        if cur.exists() and os.path.islink(str(cur)):
            raise AccountRegistryError(f'检测到非法符号链接路径: {cur}')


def _install_schema(con: sqlite3.Connection):
    con.execute('PRAGMA foreign_keys=ON')
    con.execute('PRAGMA busy_timeout=5000')
    with con:
        con.execute(
            """CREATE TABLE IF NOT EXISTS accounts(
                account_uuid TEXT PRIMARY KEY,
                platform TEXT NOT NULL DEFAULT 'dingtalk',
                display_name TEXT NOT NULL,
                platform_identity_ref TEXT,
                storage_uuid TEXT NOT NULL UNIQUE,
                identity_status TEXT NOT NULL DEFAULT 'unconfirmed',
                account_status TEXT NOT NULL DEFAULT 'UNVERIFIED',
                is_legacy_readonly INTEGER NOT NULL DEFAULT 0,
                migration_source_hash TEXT,
                created_at TEXT NOT NULL,
                last_verified_at TEXT,
                last_opened_at TEXT,
                authorization_version INTEGER NOT NULL DEFAULT 1,
                context_generation INTEGER NOT NULL DEFAULT 1,
                archived_at TEXT,
                notes TEXT NOT NULL DEFAULT ''
            )"""
        )
        con.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_migration_source_hash
               ON accounts(migration_source_hash)
               WHERE migration_source_hash IS NOT NULL AND migration_source_hash != ''"""
        )
        con.execute(
            """CREATE TABLE IF NOT EXISTS registry_state(
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        con.execute(
            """CREATE TABLE IF NOT EXISTS account_audit_log(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_time TEXT NOT NULL,
                account_uuid TEXT,
                action TEXT NOT NULL,
                old_status TEXT,
                new_status TEXT,
                detail_json TEXT NOT NULL DEFAULT '{}'
            )"""
        )
        con.execute(
            """CREATE TABLE IF NOT EXISTS migration_jobs(
                job_id TEXT PRIMARY KEY,
                source_hash TEXT NOT NULL,
                target_account_uuid TEXT NOT NULL,
                target_storage_uuid TEXT NOT NULL,
                staging_dir TEXT NOT NULL,
                state TEXT NOT NULL,
                stage TEXT NOT NULL DEFAULT 'init',
                error_detail TEXT NOT NULL DEFAULT '',
                started_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        con.execute(
            """CREATE TABLE IF NOT EXISTS pending_safety_cleanups(
                account_uuid TEXT PRIMARY KEY,
                storage_uuid TEXT NOT NULL,
                reason TEXT NOT NULL,
                failure_code TEXT NOT NULL,
                failure_detail TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        now = _now_iso()
        con.execute(
            "INSERT OR IGNORE INTO registry_state(key, value, updated_at) VALUES('schema_version', '2', ?)",
            (now,),
        )
        con.execute(
            "INSERT OR IGNORE INTO registry_state(key, value, updated_at) VALUES('global_context_generation', '1', ?)",
            (now,),
        )
        con.execute(
            "INSERT OR IGNORE INTO registry_state(key, value, updated_at) VALUES('global_emergency_stop', '0', ?)",
            (now,),
        )
        con.execute(
            "INSERT OR IGNORE INTO registry_state(key, value, updated_at) VALUES('global_emergency_reason', '', ?)",
            (now,),
        )
        con.execute(
            "INSERT OR IGNORE INTO registry_state(key, value, updated_at) VALUES('global_emergency_at', '', ?)",
            (now,),
        )


def open_registry(base_root=None, *, create=True, readonly=False):
    root = require_external_storage(base_root)
    rdir = root / REGISTRY_DIR_NAME
    dbp = rdir / REGISTRY_DB_NAME
    if rdir.exists() and os.path.islink(str(rdir)):
        raise AccountRegistryError(f'账号管理目录不允许为符号链接: {rdir}')
    if dbp.exists() and os.path.islink(str(dbp)):
        raise AccountRegistryError(f'账号注册库不允许为符号链接: {dbp}')
    if readonly:
        if not dbp.is_file():
            raise FileNotFoundError(f'账号注册数据库不存在: {dbp}')
        con = sqlite3.connect('file:' + str(dbp) + '?mode=ro', uri=True, timeout=5)
        con.row_factory = sqlite3.Row
        con.execute('PRAGMA busy_timeout=5000')
        return con
    if create:
        rdir.mkdir(parents=True, exist_ok=True)
    elif not dbp.is_file():
        raise FileNotFoundError(f'账号注册数据库不存在: {dbp}')
    _ensure_no_symlink_chain(root, dbp)
    con = sqlite3.connect(str(dbp), timeout=5)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA journal_mode=WAL')
    _install_schema(con)
    return con


def _row_to_dict(row):
    return dict(row) if row is not None else None


def _log_audit(con, account_uuid, action, old_status=None, new_status=None, detail=None):
    con.execute(
        """INSERT INTO account_audit_log(event_time, account_uuid, action, old_status, new_status, detail_json)
           VALUES(?,?,?,?,?,?)""",
        (
            _now_iso(),
            account_uuid,
            str(action),
            old_status,
            new_status,
            json.dumps(detail or {}, ensure_ascii=False, sort_keys=True),
        ),
    )


def create_account(
    display_name,
    *,
    platform='dingtalk',
    platform_identity_ref=None,
    identity_status='unconfirmed',
    account_status='UNVERIFIED',
    is_legacy_readonly=False,
    migration_source_hash=None,
    notes='',
    account_uuid=None,
    storage_uuid=None,
    base_root=None,
):
    name = str(display_name or '').strip()
    if not name or len(name) > 64:
        raise ValueError('账号显示名称不能为空且不超过 64 个字符')
    plat = str(platform or 'dingtalk').strip().lower()
    if plat not in ALLOWED_PLATFORMS:
        raise ValueError(f'不支持的平台标识: {plat}')
    if identity_status not in IDENTITY_STATUS_SET:
        raise ValueError(f'无效的身份确认状态: {identity_status}')
    if account_status not in ACCOUNT_STATE_SET:
        raise ValueError(f'无效的账号状态: {account_status}')

    auid = str(account_uuid).strip().lower() if account_uuid else new_account_uuid()
    if not is_valid_account_uuid(auid):
        raise ValueError('account_uuid 必须为合法 UUID，禁止使用 default/姓名/手机号')
    suid = str(storage_uuid).strip().lower() if storage_uuid else auid
    if not is_valid_account_uuid(suid):
        raise ValueError('storage_uuid 必须为合法 UUID')

    ref = str(platform_identity_ref).strip() if platform_identity_ref else None
    mhash = str(migration_source_hash).strip() if migration_source_hash else None
    now = _now_iso()

    con = open_registry(base_root=base_root, create=True)
    try:
        with con:
            con.execute(
                """INSERT INTO accounts(
                    account_uuid, platform, display_name, platform_identity_ref,
                    storage_uuid, identity_status, account_status, is_legacy_readonly,
                    migration_source_hash, created_at, last_verified_at, last_opened_at,
                    authorization_version, context_generation, archived_at, notes
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1,1,NULL,?)""",
                (
                    auid,
                    plat,
                    name,
                    ref,
                    suid,
                    identity_status,
                    account_status,
                    1 if is_legacy_readonly else 0,
                    mhash,
                    now,
                    now if identity_status == 'verified' else None,
                    None,
                    str(notes or ''),
                ),
            )
            _log_audit(
                con,
                auid,
                'create_account',
                None,
                account_status,
                {'platform': plat, 'identity_status': identity_status, 'is_legacy_readonly': bool(is_legacy_readonly)},
            )
        row = con.execute('SELECT * FROM accounts WHERE account_uuid=?', (auid,)).fetchone()
        return _row_to_dict(row)
    finally:
        con.close()


def get_account(account_uuid, *, base_root=None):
    if not is_valid_account_uuid(account_uuid):
        return None
    if not registry_exists(base_root):
        return None
    con = open_registry(base_root=base_root, create=False, readonly=True)
    try:
        row = con.execute('SELECT * FROM accounts WHERE account_uuid=?', (account_uuid.strip().lower(),)).fetchone()
        return _row_to_dict(row)
    finally:
        con.close()


def find_by_migration_source_hash(source_hash, *, base_root=None):
    sh = str(source_hash or '').strip()
    if not sh or not registry_exists(base_root):
        return None
    con = open_registry(base_root=base_root, create=False, readonly=True)
    try:
        row = con.execute('SELECT * FROM accounts WHERE migration_source_hash=?', (sh,)).fetchone()
        return _row_to_dict(row)
    finally:
        con.close()


def list_accounts(*, include_archived=True, platform=None, base_root=None):
    if not registry_exists(base_root):
        return []
    con = open_registry(base_root=base_root, create=False, readonly=True)
    try:
        clauses = []
        params = []
        if not include_archived:
            clauses.append("account_status != 'ARCHIVED'")
        if platform:
            clauses.append('platform = ?')
            params.append(str(platform).strip().lower())
        where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
        rows = con.execute(f'SELECT * FROM accounts{where} ORDER BY created_at ASC, account_uuid ASC', params).fetchall()
        return [_row_to_dict(r) for r in rows]
    finally:
        con.close()


def rename_account(account_uuid, new_display_name, *, base_root=None):
    if not is_valid_account_uuid(account_uuid):
        raise ValueError('无效的 account_uuid')
    name = str(new_display_name or '').strip()
    if not name or len(name) > 64:
        raise ValueError('账号显示名称不能为空且不超过 64 个字符')
    auid = account_uuid.strip().lower()
    con = open_registry(base_root=base_root, create=False)
    try:
        row = con.execute('SELECT * FROM accounts WHERE account_uuid=?', (auid,)).fetchone()
        if not row:
            raise KeyError(f'账号不存在: {auid}')
        with con:
            con.execute('UPDATE accounts SET display_name=? WHERE account_uuid=?', (name, auid))
            _log_audit(con, auid, 'rename_account', row['account_status'], row['account_status'], {'name_len': len(name)})
        return _row_to_dict(con.execute('SELECT * FROM accounts WHERE account_uuid=?', (auid,)).fetchone())
    finally:
        con.close()


def rollback_failed_account_creation(account_uuid, *, reason='storage_init_failed', base_root=None):
    """P0-02: Atomically roll back a newly inserted account row when storage initialization fails.
    Refuses to delete any account that is legacy_readonly, already verified, or already opened."""
    if not is_valid_account_uuid(account_uuid):
        raise ValueError('无效的 account_uuid')
    auid = account_uuid.strip().lower()
    con = open_registry(base_root=base_root, create=False)
    try:
        row = con.execute('SELECT * FROM accounts WHERE account_uuid=?', (auid,)).fetchone()
        if not row:
            return {'ok': True, 'rolled_back': False, 'reason': 'not_found'}
        if int(row['is_legacy_readonly'] or 0) == 1 or row['account_status'] != 'UNVERIFIED' or row['last_opened_at']:
            raise AccountRegistryError(
                f'账号 {auid} 不属于刚创建的未初始化档案，禁止执行创建失败回退删除'
            )
        with con:
            act_row = con.execute("SELECT value FROM registry_state WHERE key='active_account_uuid'").fetchone()
            if act_row and str(act_row['value'] or '').strip().lower() == auid:
                con.execute(
                    "UPDATE registry_state SET value='', updated_at=? WHERE key='active_account_uuid'",
                    (_now_iso(),),
                )
            con.execute('DELETE FROM accounts WHERE account_uuid=?', (auid,))
            _log_audit(
                con,
                auid,
                'create_account_rolled_back',
                row['account_status'],
                'ROLLED_BACK',
                {'reason': str(reason or 'storage_init_failed')[:120]},
            )
        return {'ok': True, 'rolled_back': True, 'account_uuid': auid}
    finally:
        con.close()


def update_account_status(
    account_uuid,
    account_status,
    *,
    identity_status=None,
    platform_identity_ref=None,
    bump_auth_version=False,
    bump_context_gen=False,
    mark_opened=False,
    mark_verified=False,
    reason='',
    base_root=None,
):
    if not is_valid_account_uuid(account_uuid):
        raise ValueError('无效的 account_uuid')
    if account_status not in ACCOUNT_STATE_SET:
        raise ValueError(f'无效的账号状态: {account_status}')
    if identity_status is not None and identity_status not in IDENTITY_STATUS_SET:
        raise ValueError(f'无效的身份状态: {identity_status}')

    auid = account_uuid.strip().lower()
    now = _now_iso()
    con = open_registry(base_root=base_root, create=False)
    try:
        row = con.execute('SELECT * FROM accounts WHERE account_uuid=?', (auid,)).fetchone()
        if not row:
            raise KeyError(f'账号不存在: {auid}')
        old_status = row['account_status']
        new_id_status = identity_status if identity_status is not None else row['identity_status']
        new_ref = row['platform_identity_ref'] if platform_identity_ref is None else (str(platform_identity_ref).strip() or None)
        auth_v = int(row['authorization_version'] or 1) + (1 if bump_auth_version else 0)
        ctx_g = int(row['context_generation'] or 1) + (1 if bump_context_gen else 0)
        last_ver = now if (mark_verified or (account_status == 'VERIFIED' and new_id_status == 'verified')) else row['last_verified_at']
        last_open = now if mark_opened else row['last_opened_at']
        arch_at = now if account_status == 'ARCHIVED' else row['archived_at']

        with con:
            con.execute(
                """UPDATE accounts
                   SET account_status=?, identity_status=?, platform_identity_ref=?,
                       authorization_version=?, context_generation=?,
                       last_verified_at=?, last_opened_at=?, archived_at=?
                   WHERE account_uuid=?""",
                (account_status, new_id_status, new_ref, auth_v, ctx_g, last_ver, last_open, arch_at, auid),
            )
            _log_audit(
                con,
                auid,
                'update_status',
                old_status,
                account_status,
                {
                    'identity_status': new_id_status,
                    'authorization_version': auth_v,
                    'context_generation': ctx_g,
                    'reason': str(reason or ''),
                },
            )
        return _row_to_dict(con.execute('SELECT * FROM accounts WHERE account_uuid=?', (auid,)).fetchone())
    finally:
        con.close()


def advance_context_generation(
    account_uuid,
    *,
    bump_auth_version=False,
    mark_opened=True,
    reason='bind_or_switch',
    base_root=None,
):
    """Atomically allocate a brand-new globally monotonic persistent `context_generation`
    for `account_uuid`. Guarantees A -> B -> A NEVER reuses an earlier generation token,
    even across process restarts (P0-04)."""
    if not is_valid_account_uuid(account_uuid):
        raise ValueError('无效的 account_uuid')
    auid = account_uuid.strip().lower()
    now = _now_iso()
    con = open_registry(base_root=base_root, create=False)
    try:
        with con:
            con.execute('BEGIN IMMEDIATE')
            row = con.execute('SELECT * FROM accounts WHERE account_uuid=?', (auid,)).fetchone()
            if not row:
                raise KeyError(f'账号不存在: {auid}')
            g_row = con.execute(
                "SELECT value FROM registry_state WHERE key='global_context_generation'"
            ).fetchone()
            cur_global = int(g_row['value']) if (g_row and str(g_row['value']).isdigit()) else 1
            cur_acct = int(row['context_generation'] or 1)
            next_gen = max(cur_global, cur_acct) + 1
            next_auth = int(row['authorization_version'] or 1) + (1 if bump_auth_version else 0)
            last_open = now if mark_opened else row['last_opened_at']
            con.execute(
                "INSERT OR REPLACE INTO registry_state(key, value, updated_at) VALUES('global_context_generation', ?, ?)",
                (str(next_gen), now),
            )
            con.execute(
                """UPDATE accounts
                   SET context_generation=?, authorization_version=?, last_opened_at=?
                   WHERE account_uuid=?""",
                (next_gen, next_auth, last_open, auid),
            )
            _log_audit(
                con,
                auid,
                'advance_context_generation',
                row['account_status'],
                row['account_status'],
                {'context_generation': next_gen, 'authorization_version': next_auth, 'reason': str(reason or '')},
            )
        return _row_to_dict(con.execute('SELECT * FROM accounts WHERE account_uuid=?', (auid,)).fetchone())
    finally:
        con.close()


def archive_account(account_uuid, *, reason='user_archived', base_root=None):
    return update_account_status(
        account_uuid,
        'ARCHIVED',
        bump_auth_version=True,
        bump_context_gen=True,
        reason=reason,
        base_root=base_root,
    )


def get_registry_state(key, default='', *, base_root=None):
    if not registry_exists(base_root):
        return default
    con = open_registry(base_root=base_root, create=False, readonly=True)
    try:
        row = con.execute('SELECT value FROM registry_state WHERE key=?', (str(key),)).fetchone()
        return row['value'] if row is not None else default
    finally:
        con.close()


def set_registry_state(key, value, *, base_root=None):
    now = _now_iso()
    con = open_registry(base_root=base_root, create=True)
    try:
        with con:
            con.execute(
                'INSERT OR REPLACE INTO registry_state(key, value, updated_at) VALUES(?,?,?)',
                (str(key), str(value), now),
            )
    finally:
        con.close()


def get_active_account_uuid(*, base_root=None):
    val = str(get_registry_state('active_account_uuid', '', base_root=base_root) or '').strip().lower()
    return val if is_valid_account_uuid(val) else None


def set_active_account_uuid(account_uuid, *, base_root=None):
    if account_uuid is None or account_uuid == '':
        set_registry_state('active_account_uuid', '', base_root=base_root)
        return None
    if not is_valid_account_uuid(account_uuid):
        raise ValueError('active_account_uuid 必须为合法 UUID')
    auid = account_uuid.strip().lower()
    rec = get_account(auid, base_root=base_root)
    if not rec:
        raise KeyError(f'账号不存在: {auid}')
    set_registry_state('active_account_uuid', auid, base_root=base_root)
    return auid


def get_global_emergency_stop(*, base_root=None):
    if not registry_exists(base_root):
        return {'active': False, 'reason': '', 'at': ''}
    con = open_registry(base_root=base_root, create=False, readonly=True)
    try:
        vals = {
            r['key']: r['value']
            for r in con.execute(
                "SELECT key, value FROM registry_state WHERE key IN ('global_emergency_stop','global_emergency_reason','global_emergency_at')"
            ).fetchall()
        }
        return {
            'active': vals.get('global_emergency_stop') == '1',
            'reason': vals.get('global_emergency_reason', ''),
            'at': vals.get('global_emergency_at', ''),
        }
    finally:
        con.close()


def set_global_emergency_stop(active, reason='', *, base_root=None):
    now = _now_iso()
    con = open_registry(base_root=base_root, create=True)
    try:
        with con:
            con.execute(
                'INSERT OR REPLACE INTO registry_state(key, value, updated_at) VALUES(?,?,?)',
                ('global_emergency_stop', '1' if active else '0', now),
            )
            con.execute(
                'INSERT OR REPLACE INTO registry_state(key, value, updated_at) VALUES(?,?,?)',
                ('global_emergency_reason', str(reason or '') if active else '', now),
            )
            con.execute(
                'INSERT OR REPLACE INTO registry_state(key, value, updated_at) VALUES(?,?,?)',
                ('global_emergency_at', now if active else '', now),
            )
            _log_audit(
                con,
                None,
                'global_emergency_stop_on' if active else 'global_emergency_stop_off',
                None,
                'STOPPED' if active else 'CLEARED',
                {'reason': str(reason or '')},
            )
        return {'active': bool(active), 'reason': str(reason or '') if active else '', 'at': now if active else ''}
    finally:
        con.close()


# ── P1-01: Persistent Pending Safety Cleanups (Survives Missing/Corrupted/Inaccessible DBs!) ──

def record_pending_safety_cleanup(
    account_uuid,
    storage_uuid,
    reason,
    failure_code,
    failure_detail='',
    *,
    base_root=None,
):
    if not is_valid_account_uuid(account_uuid):
        raise ValueError(f'非法 account_uuid: {account_uuid!r}')
    auid = account_uuid.strip().lower()
    suid = str(storage_uuid or auid).strip().lower()
    now = _now_iso()
    con = open_registry(base_root=base_root, create=True)
    try:
        with con:
            existing = con.execute(
                'SELECT attempts FROM pending_safety_cleanups WHERE account_uuid=?',
                (auid,),
            ).fetchone()
            attempts = (int(existing['attempts']) + 1) if existing else 1
            con.execute(
                """INSERT INTO pending_safety_cleanups(
                    account_uuid, storage_uuid, reason, failure_code, failure_detail,
                    attempts, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(account_uuid) DO UPDATE SET
                    storage_uuid=excluded.storage_uuid,
                    reason=excluded.reason,
                    failure_code=excluded.failure_code,
                    failure_detail=excluded.failure_detail,
                    attempts=excluded.attempts,
                    updated_at=excluded.updated_at""",
                (auid, suid, str(reason or ''), str(failure_code or 'unknown'), str(failure_detail or '')[:400], attempts, now, now),
            )
            _log_audit(
                con,
                auid,
                'pending_safety_cleanup_recorded',
                None,
                'PENDING_CLEANUP',
                {'failure_code': str(failure_code or ''), 'attempts': attempts, 'reason': str(reason or '')},
            )
        row = con.execute('SELECT * FROM pending_safety_cleanups WHERE account_uuid=?', (auid,)).fetchone()
        return dict(row)
    finally:
        con.close()


def clear_pending_safety_cleanup(account_uuid, *, reason='cleanup_completed', base_root=None):
    if not is_valid_account_uuid(account_uuid):
        return False
    auid = account_uuid.strip().lower()
    if not registry_exists(base_root):
        return False
    con = open_registry(base_root=base_root, create=False)
    try:
        with con:
            cur = con.execute('DELETE FROM pending_safety_cleanups WHERE account_uuid=?', (auid,))
            if cur.rowcount:
                _log_audit(con, auid, 'pending_safety_cleanup_resolved', 'PENDING_CLEANUP', 'RESOLVED', {'reason': str(reason or '')})
                return True
            return False
    finally:
        con.close()


def list_pending_safety_cleanups(*, base_root=None):
    if not registry_exists(base_root):
        return []
    con = open_registry(base_root=base_root, create=False, readonly=True)
    try:
        has_tbl = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_safety_cleanups'"
        ).fetchone()
        if not has_tbl:
            return []
        return [dict(r) for r in con.execute('SELECT * FROM pending_safety_cleanups ORDER BY updated_at ASC').fetchall()]
    finally:
        con.close()


def has_pending_safety_cleanup(account_uuid, *, base_root=None):
    if not is_valid_account_uuid(account_uuid):
        return False
    auid = account_uuid.strip().lower()
    if not registry_exists(base_root):
        return False
    con = open_registry(base_root=base_root, create=False, readonly=True)
    try:
        has_tbl = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_safety_cleanups'"
        ).fetchone()
        if not has_tbl:
            return False
        return bool(con.execute('SELECT 1 FROM pending_safety_cleanups WHERE account_uuid=?', (auid,)).fetchone())
    finally:
        con.close()

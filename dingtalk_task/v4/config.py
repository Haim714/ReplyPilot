"""统一路径与多账号隔离数据库身份配置。

所有 Python 端后台、适配层、诊断脚本应通过本模块取得路径与连接，避免后台与工作台各写一份。
多账号隔离模式下：
  - 注册库：<data_root>/账号管理/accounts.sqlite3
  - 独立账号库：<data_root>/账号数据/<storage_uuid>/unified.sqlite3
严格约束：
  1. 账号未知或处于严格多账号模式时，禁止静默回退到旧默认库或将空账号转换为 default。
  2. 外接磁盘 数据盘 未挂载时，禁止在本机创建替代数据库。
  3. 仅在隔离测试指定 root / XINJIAN_DB_ROOT 或尚未启用多账号注册库的历史只读检查时允许解析旧路径。
"""
import hashlib
import os
import sqlite3
from pathlib import Path

DATA_HOME = Path.home() / 'Library' / 'Application Support' / 'ReplyPilot'
DEFAULT_DATA_ROOT = DATA_HOME
APP_BUNDLE = Path(os.environ.get('REPLYPILOT_APP', Path.home() / 'Applications' / '信笺助手.app')).expanduser()
APP_EXEC = APP_BUNDLE / 'Contents' / 'MacOS' / '信笺助手'
DATA_ROOT = Path(os.environ.get('XINJIAN_DATA_ROOT', str(DEFAULT_DATA_ROOT)))
ACCOUNTS_REGISTRY_DIR = DATA_ROOT / '账号管理'
ACCOUNTS_DATA_DIR = DATA_ROOT / '账号数据'

DEFAULT_DB_ROOT = DATA_HOME / 'History'
DB_ROOT = Path(os.environ.get('XINJIAN_DB_ROOT', str(DEFAULT_DB_ROOT)))
PROFILE = os.environ.get('XINJIAN_PROFILE', '个人')
LEGACY_DB = Path(os.environ.get('XINJIAN_LEGACY_DB', DATA_HOME / 'Legacy' / '信笺消息.sqlite3'))
RUNTIME_STATE_DIR_NAME = '运行状态'
LOCAL_APP_SUPPORT_DIR = DATA_HOME


def data_root(base_root=None):
    if base_root is not None:
        return Path(base_root)
    env = os.environ.get('XINJIAN_DATA_ROOT', '').strip()
    return Path(env) if env else DEFAULT_DATA_ROOT


def runtime_state_dir(base_root=None, *, create=True):
    """P0 #7: Writable directory for mutable runtime state (.sync-health, .sync-lock, .sync-stop, etc.).
    NEVER writes mutable runtime files inside a codesigned .app/Contents/Resources/runtime/ bundle or dev source dir!"""
    env = os.environ.get('XINJIAN_RUNTIME_STATE_DIR', '').strip()
    if env and base_root is None:
        d = Path(env)
    else:
        dr = data_root(base_root)
        use_dr = False
        if base_root is not None or os.environ.get('XINJIAN_DATA_ROOT', '').strip():
            use_dr = True
        else:
            use_dr = dr.is_dir()
        d = (dr / RUNTIME_STATE_DIR_NAME) if use_dr else (LOCAL_APP_SUPPORT_DIR / 'runtime')
    if create:
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            fallback = LOCAL_APP_SUPPORT_DIR / 'runtime'
            try:
                fallback.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
            return fallback
    return d


def local_spool_dir(*, create=True):
    """Local-disk spool directory for offline-queue when external 数据盘 disk disconnects."""
    env = os.environ.get('XINJIAN_LOCAL_SPOOL_DIR', '').strip()
    d = Path(env) if env else (LOCAL_APP_SUPPORT_DIR / 'spool')
    if create:
        try:
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o700)
        except OSError:
            pass
    return d


def runtime_state_file(filename, base_root=None, *, create_dir=True):
    return runtime_state_dir(base_root=base_root, create=create_dir) / filename


def health_file(base_root=None, *, create_dir=True):
    return runtime_state_file('.sync-health', base_root=base_root, create_dir=create_dir)


def stop_file(base_root=None, *, create_dir=True):
    return runtime_state_file('.sync-stop', base_root=base_root, create_dir=create_dir)


def lock_file(base_root=None, *, create_dir=True):
    return runtime_state_file('.sync-lock', base_root=base_root, create_dir=create_dir)


def scroll_lock_file(base_root=None, *, create_dir=True):
    return runtime_state_file('.scroll-lock', base_root=base_root, create_dir=create_dir)


def agent_proof_file(base_root=None, *, create_dir=True):
    return runtime_state_file('.agent-proof', base_root=base_root, create_dir=create_dir)


def offline_queue_file(*, create_dir=True):
    env = os.environ.get('XINJIAN_OFFLINE_QUEUE', '').strip()
    if env:
        p = Path(env)
        if create_dir:
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
        return p
    return local_spool_dir(create=create_dir) / 'offline-queue.jsonl'


def avatar_cache_dir(db_path=None, base_root=None, *, create=False):
    """P0 #7: Per-account isolated avatar cache directory (never shared across accounts)."""
    env = os.environ.get('XINJIAN_AVATAR_CACHE_DIR', '').strip()
    if env:
        d = Path(env)
    elif db_path is not None:
        p = Path(db_path)
        try:
            rp = p.resolve()
        except OSError:
            rp = p
        if rp.parent.parent.name == '账号数据':
            d = rp.parent / 'cache' / 'avatar_cache'
        else:
            d = rp.parent / 'avatar_cache'
    else:
        d = runtime_state_dir(base_root=base_root, create=create) / 'avatar_cache'
    if create:
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    return d


HEALTH_FILE = health_file(create_dir=False)
STOP_FILE = stop_file(create_dir=False)
LOCK_FILE = lock_file(create_dir=False)
SCROLL_LOCK_FILE = scroll_lock_file(create_dir=False)
AGENT_PROOF_FILE = agent_proof_file(create_dir=False)
OFFLINE_QUEUE_FILE = offline_queue_file(create_dir=False)
CONFIG_FILE = DATA_HOME / '.db-path'
ACTIVE_ACCOUNT_FILE = DATA_HOME / '.active-account'


def _strict_account_mode_enabled(base_root=None):
    if os.environ.get('XINJIAN_STRICT_ACCOUNT_MODE', '').strip() in ('1', 'true', 'yes'):
        return True
    try:
        import account_registry as reg
        return reg.registry_exists(base_root=base_root)
    except Exception:
        return False


def db_name(profile=PROFILE):
    p = str(profile or '').strip()
    if not p:
        raise ValueError('profile 不能为空')
    return '统一历史-' + hashlib.sha256(p.encode()).hexdigest()[:20] + '.sqlite3'


def resolve_active_db_path(*, strict=True, base_root=None, allow_missing=False):
    """通过统一账号上下文解析当前激活账号的独立数据库路径。
    strict=True 时若未绑定有效账号或外接盘不可用，立即抛错，绝不静默回退旧默认库。"""
    import account_context as ctx_mod
    import account_registry as reg
    import account_storage as storage

    reg.require_external_storage(base_root=base_root)
    ctx = ctx_mod.current_context()
    if ctx is not None:
        return storage.account_db_path(
            ctx.account_uuid,
            storage_uuid=ctx.storage_uuid,
            base_root=ctx.base_root if base_root is None else base_root,
            allow_missing=allow_missing,
        )
    env_auid = os.environ.get('XINJIAN_ACCOUNT_UUID', '').strip()
    if env_auid:
        return storage.account_db_path(env_auid, base_root=base_root, allow_missing=allow_missing)
    if strict:
        raise ctx_mod.AccountContextError('未绑定有效账号上下文，禁止自动回退到旧默认数据库')
    return None


def open_account_db(
    account_uuid=None,
    *,
    readonly=None,
    require_verified=False,
    base_root=None,
):
    """统一数据库连接入口：强制经过账号上下文、只读门禁与内部 account_uuid 归属校验。"""
    import account_context as ctx_mod
    import account_guard as guard
    import account_registry as reg
    import account_storage as storage

    if account_uuid is not None:
        auid = guard.assert_valid_account_uuid(account_uuid)
        rec = reg.get_account(auid, base_root=base_root)
        is_ro, _ = guard.is_account_readonly(rec) if rec else (False, '')
        eff_ro = is_ro if readonly is None else bool(readonly)
        con = storage.open_account_db(auid, readonly=eff_ro, base_root=base_root)
        cur = ctx_mod.current_context()
        if cur is not None and cur.account_uuid == auid:
            ctx_mod.register_connection(con, account_uuid=auid, context_generation=cur.context_generation)
        return con
    return ctx_mod.open_connection(
        readonly=readonly,
        require_verified=require_verified,
    )


def open_unified_db(
    path,
    *,
    readonly=False,
    allow_during_global_stop=False,
    timeout=5.0,
    attach_context=False,
    require_verified=False,
    base_root=None,
    maintenance=False,
):
    """P0 #2 & P0 #5: Single authoritative SQLite entrypoint for ALL business & CLI modules.

    - Rejects symlinks (`StorageBoundaryError`).
    - When `readonly=True`: opens SQLite with `?mode=ro` (+ safe WAL-without-shm fallback)
      and `PRAGMA query_only=ON`.
    - When `readonly=False`:
      1) Blocks writes to preserved production legacy DBs (`<data_root>/历史补录/...`)
         whenever multi-account isolation mode is enabled.
      2) On any DB stamped with `account_db_metadata`: probes metadata read-only FIRST,
         enforces `readonly_archive=1`, and enforces `account_guard.assert_write_permitted()`
         against `accounts.sqlite3` (blocking writes on `UNVERIFIED`, `PAUSED`, `RESTRICTED`,
         `ARCHIVED`, `is_legacy_readonly=1`, or active global emergency stop!).
      3) Optionally attaches `account_context` (`advance_generation=False`) when `attach_context=True`
         so CLI tools share the active verified context WITHOUT bumping `context_generation`!
    """
    import account_context as ctx_mod
    import account_guard as guard
    import account_registry as reg
    import account_storage as storage

    p = Path(path)
    if os.path.islink(str(p)):
        raise guard.StorageBoundaryError(f'数据库路径不允许为符号链接: {p}')

    # Guard against accidental writes to the preserved production legacy DB in multi-account mode
    if not readonly and not maintenance:
        try:
            rp = p.resolve()
            if rp.parent == DEFAULT_DB_ROOT.resolve() and _strict_account_mode_enabled(base_root=base_root):
                raise guard.AccountReadOnlyError(
                    f'多账号隔离模式已启用，严禁写入旧版历史数据库: {rp}'
                )
        except guard.AccountGuardError:
            raise
        except OSError:
            pass

    # If the file exists, inspect `account_db_metadata` read-only FIRST before ever opening rw!
    db_auid = None
    db_suid = None
    db_meta = None
    if p.is_file():
        probe = storage._open_fenced_ro(p, timeout=min(float(timeout), 5.0))
        try:
            has_meta = probe.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_db_metadata'"
            ).fetchone()
            if has_meta:
                row = probe.execute(
                    'SELECT account_uuid, storage_uuid, platform, schema_kind, coalesce(readonly_archive, 0) '
                    'FROM account_db_metadata WHERE id=1'
                ).fetchone()
                if row and reg.is_valid_account_uuid(row[0]):
                    db_auid = str(row[0]).strip().lower()
                    db_suid = str(row[1] or '').strip().lower()
                    db_meta = {
                        'ok': True,
                        'account_uuid': db_auid,
                        'storage_uuid': db_suid,
                        'platform': str(row[2] or 'dingtalk'),
                        'schema_kind': str(row[3] or 'unified_account_db'),
                        'readonly_archive': bool(row[4]),
                    }
            if readonly:
                if db_auid is not None:
                    cur = ctx_mod.current_context()
                    if cur is not None and cur.account_uuid == db_auid:
                        ctx_mod.register_connection(probe, account_uuid=db_auid, context_generation=cur.context_generation)
                return probe
        except Exception:
            probe.close()
            raise
        probe.close()
    elif readonly:
        raise FileNotFoundError(f'数据库文件不存在: {p}')

    # Writable open path
    if db_auid is not None:
        eff_root = base_root if base_root is not None else storage._infer_base_root_for_db(p)
        rec = None
        if eff_root is not None:
            try:
                rec = reg.get_account(db_auid, base_root=eff_root)
            except Exception:
                rec = None
        if not maintenance:
            if db_meta and db_meta.get('readonly_archive'):
                raise guard.AccountReadOnlyError(
                    '当前数据库为只读历史归档（readonly_archive=1），禁止写入'
                )
            if rec is not None:
                guard.assert_write_permitted(
                    rec,
                    db_meta=db_meta,
                    allow_during_global_stop=allow_during_global_stop,
                    base_root=eff_root,
                )
            elif eff_root is not None:
                raise guard.AccountReadOnlyError(
                    f'账号数据库 {db_auid} 未在注册库登记为有效活跃账号，禁止写入'
                )
            # Note: if eff_root is None (isolated unit test DB stamped with metadata outside any
            # registry root), allow writable open as long as readonly_archive=0.

        if attach_context and rec is not None and eff_root is not None:
            cur = ctx_mod.current_context()
            if (
                cur is None
                or cur.account_uuid != db_auid
                or int(cur.context_generation) != int(rec['context_generation'])
                or int(cur.authorization_version) != int(rec['authorization_version'])
            ):
                ctx_mod.bind_account(
                    db_auid,
                    base_root=eff_root,
                    require_verified=require_verified,
                    allow_readonly_browse=(not require_verified),
                    allow_during_global_stop=allow_during_global_stop,
                    persist_active=False,
                    advance_generation=False,
                )

        con = storage._open_fenced_sqlite(str(p), uri=False, timeout=timeout, readonly=False)
        try:
            guard.verify_db_ownership(con, db_auid, db_suid or None)
        except Exception:
            con.close()
            raise
        cur = ctx_mod.current_context()
        if cur is not None and cur.account_uuid == db_auid:
            ctx_mod.register_connection(con, account_uuid=db_auid, context_generation=cur.context_generation)
        return con

    # Non-isolated standalone/temp test DB without account_db_metadata
    con = sqlite3.connect(str(p), timeout=timeout)
    con.execute('pragma foreign_keys=ON')
    con.execute(f'pragma busy_timeout={int(float(timeout) * 1000)}')
    return con


def _is_legacy_default_db_root(root_val):
    if root_val is None:
        return True
    try:
        return Path(root_val).resolve() == DEFAULT_DB_ROOT.resolve()
    except OSError:
        return str(root_val).rstrip('/') == str(DEFAULT_DB_ROOT).rstrip('/')


def db_path(profile=PROFILE, root=None, *, account_uuid=None, strict_account=False, base_root=None):
    """解析数据库路径。
    - 显式传入 account_uuid：严格校验 UUID（拒绝 default/空值）并返回对应隔离库路径。
    - 存在已绑定 account_context 且未显式覆盖非默认隔离测试 root：直接返回当前账号隔离库。
    - 严格多账号模式或已存在 accounts.sqlite3 且目标为默认/旧版历史补录目录但未绑定账号：
      P0 #2 强制拒绝回退到旧版统一历史数据库！
    - 历史兼容/隔离测试（显式非默认临时 root 或尚未迁移到多账号注册库）：返回对应库路径。
    """
    if account_uuid is not None:
        import account_storage as storage
        return storage.account_db_path(account_uuid, base_root=base_root, allow_missing=True)

    is_legacy_or_default = _is_legacy_default_db_root(root)
    if is_legacy_or_default:
        try:
            import account_context as ctx_mod
            ctx = ctx_mod.current_context()
            if ctx is not None:
                return Path(ctx.db_path)
        except Exception:
            pass
        env_auid = os.environ.get('XINJIAN_ACCOUNT_UUID', '').strip()
        if env_auid:
            import account_storage as storage
            return storage.account_db_path(env_auid, base_root=base_root, allow_missing=True)
        if strict_account or _strict_account_mode_enabled(base_root=base_root):
            import account_context as ctx_mod
            raise ctx_mod.AccountContextError('多账号隔离模式已启用但当前未绑定账号，严禁打开旧版历史数据库')

    return (Path(root) if root else DB_ROOT) / db_name(profile)


def publish_path(path=None, *, account_uuid=None):
    """把当前已确认数据库路径写入用户目录供工作台读取；不修改应用签名或 Bundle ID。
    多账号模式下仅允许发布已核验账号上下文对应的路径。"""
    if path is None:
        target_p = db_path(account_uuid=account_uuid)
    else:
        target_p = Path(path)
    target = str(target_p)
    if DB_ROOT != DEFAULT_DB_ROOT and account_uuid is None:
        return target
    for p in (CONFIG_FILE, DB_ROOT / '.db-path'):
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(target, encoding='utf-8')
            os.chmod(p, 0o600)
        except OSError:
            pass
    return target


def configured_path(*, strict_account=False, base_root=None):
    if strict_account or _strict_account_mode_enabled(base_root=base_root):
        return resolve_active_db_path(strict=True, base_root=base_root, allow_missing=False)
    try:
        import account_context as ctx_mod
        ctx = ctx_mod.current_context()
        if ctx is not None:
            return Path(ctx.db_path)
    except Exception:
        pass
    try:
        text = CONFIG_FILE.read_text(encoding='utf-8').strip()
        if text and Path(text).is_file():
            return Path(text)
    except OSError:
        pass
    return db_path()


def require_root():
    if not DB_ROOT.is_dir():
        raise OSError(2, '数据盘 外接磁盘不可用', str(DB_ROOT))
    if DB_ROOT.parts[:2] == ('/', 'Volumes') and len(DB_ROOT.parts) > 2:
        vol = Path('/Volumes') / DB_ROOT.parts[2]
        if not vol.is_dir() or not os.path.ismount(str(vol)):
            raise OSError(2, '数据盘 外接磁盘未挂载，拒绝在本机创建替代数据库', str(DB_ROOT))
    return DB_ROOT


def verify_db(path, *, expected_account_uuid=None, expected_storage_uuid=None):
    """恢复连接后确认是预期的统一库、结构完整，且（如指定）内部账号 UUID 归属匹配。"""
    path = Path(path)
    if os.path.islink(str(path)):
        return False, 'symlink_rejected'
    if not path.is_file():
        return False, 'missing'
    try:
        db = sqlite3.connect('file:' + str(path) + '?mode=ro', uri=True, timeout=2)
    except sqlite3.Error:
        return False, 'open_failed'
    try:
        names = {r[0] for r in db.execute("select name from sqlite_master where type='table'")}
        if not {'events', 'conversations', 'pending', 'identities'}.issubset(names):
            return False, 'not_unified_db'
        if db.execute('pragma integrity_check').fetchone() != ('ok',):
            return False, 'integrity_failed'
        if expected_account_uuid is not None:
            import account_guard as guard
            try:
                guard.verify_db_ownership(db, expected_account_uuid, expected_storage_uuid)
            except guard.AccountGuardError:
                return False, 'account_ownership_mismatch'
        return True, 'ok'
    except sqlite3.Error:
        return False, 'verify_failed'
    finally:
        db.close()

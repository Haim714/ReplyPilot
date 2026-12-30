"""Identity, boundary, and database ownership enforcement for multi-account isolation."""
import os
import sqlite3
from pathlib import Path

import account_registry as reg


class AccountGuardError(RuntimeError):
    """Base guard violation blocking unsafe account or storage access."""


class InvalidAccountIdError(AccountGuardError):
    """Raised when an empty, legacy 'default', or malformed account identifier is supplied."""


class StorageBoundaryError(AccountGuardError):
    """Raised when a DB path escapes its account directory or uses symlinks."""


class AccountOwnershipMismatchError(AccountGuardError):
    """Raised when an opened SQLite DB does not belong to the expected account_uuid."""


class AccountNotOperableError(AccountGuardError):
    """Raised when an account's status or global emergency stop blocks the requested operation."""


class AccountReadOnlyError(AccountGuardError):
    """Raised when write access is attempted on a readonly archive, unverified, or paused account (P0-02)."""


class MixedAccountDatabaseError(AccountGuardError):
    """Raised when a database contains rows belonging to more than one account identity (P0-01)."""


class BackupRestoreError(AccountGuardError):
    """Raised when a backup fails integrity, foreign-key, schema, or atomic restore verification (P0-02)."""


def assert_valid_account_uuid(account_uuid):
    if not reg.is_valid_account_uuid(account_uuid):
        raise InvalidAccountIdError(
            f'非法账号标识（禁止空值、default 或非 UUID）: {account_uuid!r}'
        )
    return account_uuid.strip().lower()


def check_storage_isolation(target_path, expected_account_dir, *, allow_missing=False):
    """Strictly verify target_path lives inside expected_account_dir with ZERO symlinks."""
    acc_dir = Path(expected_account_dir)
    tgt = Path(target_path)

    # Check symlink on expected_account_dir and its parent chain up to base_root
    if acc_dir.exists() and os.path.islink(str(acc_dir)):
        raise StorageBoundaryError(f'账号数据目录不允许为符号链接: {acc_dir}')
    if acc_dir.parent.exists() and os.path.islink(str(acc_dir.parent)):
        raise StorageBoundaryError(f'账号总数据目录不允许为符号链接: {acc_dir.parent}')

    if tgt.exists() or os.path.islink(str(tgt)):
        if os.path.islink(str(tgt)):
            raise StorageBoundaryError(f'账号数据库或子路径不允许为符号链接: {tgt}')
    elif not allow_missing:
        raise FileNotFoundError(f'目标路径不存在: {tgt}')

    # Walk intermediate components between acc_dir and tgt
    try:
        rel = tgt.relative_to(acc_dir)
    except ValueError as exc:
        raise StorageBoundaryError(f'路径越界：目标 {tgt} 不属于账号目录 {acc_dir}') from exc

    cur = acc_dir
    for part in rel.parts:
        cur = cur / part
        if os.path.islink(str(cur)):
            raise StorageBoundaryError(f'检测到符号链接越界风险: {cur}')

    resolved_dir = acc_dir.resolve()
    resolved_tgt = tgt.resolve() if tgt.exists() else (tgt.parent.resolve() / tgt.name)
    try:
        resolved_tgt.relative_to(resolved_dir)
    except ValueError as exc:
        raise StorageBoundaryError(
            f'规范化路径越界：{resolved_tgt} 超出账号隔离目录 {resolved_dir}'
        ) from exc
    return resolved_tgt


def verify_db_ownership(con: sqlite3.Connection, expected_account_uuid, expected_storage_uuid=None):
    """Verify internal account_db_metadata stamp inside an opened SQLite database."""
    exp_auid = assert_valid_account_uuid(expected_account_uuid)
    exp_suid = assert_valid_account_uuid(expected_storage_uuid) if expected_storage_uuid else None

    has_meta = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_db_metadata'"
    ).fetchone()
    if not has_meta:
        raise AccountOwnershipMismatchError(
            f'数据库缺少 account_db_metadata 归属标识，拒绝为账号 {exp_auid} 打开'
        )
    row = con.execute(
        'SELECT account_uuid, storage_uuid, platform, schema_kind, coalesce(readonly_archive, 0) FROM account_db_metadata WHERE id=1'
    ).fetchone()
    if not row:
        raise AccountOwnershipMismatchError(
            f'数据库 account_db_metadata 为空，拒绝为账号 {exp_auid} 打开'
        )
    db_auid = str(row[0] or '').strip().lower()
    db_suid = str(row[1] or '').strip().lower()
    if db_auid != exp_auid:
        raise AccountOwnershipMismatchError(
            f'数据库归属不匹配：期望账号 {exp_auid}，实际数据库归属 {db_auid}'
        )
    if exp_suid and db_suid != exp_suid:
        raise AccountOwnershipMismatchError(
            f'存储目录编号不匹配：期望 {exp_suid}，实际数据库归属 {db_suid}'
        )
    return {
        'ok': True,
        'account_uuid': db_auid,
        'storage_uuid': db_suid,
        'platform': str(row[2] or 'dingtalk'),
        'schema_kind': str(row[3] or 'unified_account_db'),
        'readonly_archive': bool(row[4]),
    }


def is_account_readonly(account_rec, db_meta=None):
    """Return (is_ro: bool, reason: str) for enforcing SQLite read-only mode on legacy/paused/unverified accounts."""
    if isinstance(db_meta, dict) and db_meta.get('readonly_archive'):
        return True, 'db_marked_readonly_archive'
    if not isinstance(account_rec, dict):
        return True, 'missing_account_record'
    if int(account_rec.get('is_legacy_readonly') or 0) == 1:
        return True, 'account_is_legacy_readonly'
    status = str(account_rec.get('account_status') or 'UNBOUND')
    id_status = str(account_rec.get('identity_status') or 'unconfirmed')
    if status != 'VERIFIED':
        return True, f'account_status_{status.lower()}_readonly'
    if id_status != 'verified':
        return True, f'identity_status_{id_status}_readonly'
    return False, ''


def assert_write_permitted(account_rec, *, db_meta=None, allow_during_global_stop=False, base_root=None):
    """Strict write gate: blocks ALL normal business writable DB connections on readonly/unverified/paused/restricted/archived accounts."""
    is_ro, why = is_account_readonly(account_rec, db_meta=db_meta)
    if is_ro:
        raise AccountReadOnlyError(
            f'当前账号档案处于只读/待核实/暂停状态（{why}），禁止申请可写数据库连接'
        )
    if not allow_during_global_stop:
        gstop = reg.get_global_emergency_stop(base_root=base_root)
        if gstop.get('active'):
            raise AccountReadOnlyError(
                f'全局紧急停止生效中（{gstop.get("reason") or "已停止"}），禁止申请业务可写连接'
            )
    return True


def check_single_account_ownership(con: sqlite3.Connection, expected_account_uuid):
    """P0-01: Verify EVERY table with an `account_id` column contains ONLY `expected_account_uuid`
    (zero 'default', zero NULL/empty, and zero foreign account_id rows!)."""
    exp_auid = assert_valid_account_uuid(expected_account_uuid)
    foreign_rows = {}
    distinct_all = set()
    tables = [
        r[0]
        for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    ]
    for t in sorted(tables):
        cols = [c[1] for c in con.execute(f'PRAGMA table_info("{t}")').fetchall()]
        if 'account_id' not in cols:
            continue
        rows = con.execute(
            f'SELECT coalesce(account_id, "<NULL>"), count(*) FROM "{t}" GROUP BY account_id'
        ).fetchall()
        for aid_val, cnt in rows:
            val_str = str(aid_val)
            distinct_all.add(val_str)
            if val_str.strip().lower() != exp_auid:
                foreign_rows.setdefault(t, {})[val_str] = int(cnt)
    return {
        'ok': len(foreign_rows) == 0,
        'expected_account_uuid': exp_auid,
        'distinct_account_ids': sorted(distinct_all),
        'foreign_rows': foreign_rows,
    }


def check_no_default_account_leak(con: sqlite3.Connection):
    """Audit all tables with an account_id column to confirm zero 'default' rows exist."""
    leaks = {}
    tables = [
        r[0]
        for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    ]
    for t in tables:
        cols = [c[1] for c in con.execute(f'PRAGMA table_info("{t}")').fetchall()]
        if 'account_id' in cols:
            cnt = con.execute(
                f'SELECT count(*) FROM "{t}" WHERE lower(coalesce(account_id, "")) = \'default\' OR trim(coalesce(account_id, "")) = \'\''
            ).fetchone()[0]
            if cnt > 0:
                leaks[t] = int(cnt)
    return leaks


def assert_account_operable(
    account_rec,
    *,
    allow_readonly_browse=False,
    require_verified=True,
    allow_during_global_stop=False,
    base_root=None,
):
    """Validate whether an account is permitted to run the requested operation.

    - Global emergency stop blocks ALL active business/AI/send operations regardless of account.
    - RESTRICTED / SWITCHING / STORAGE_ERROR / LOGGED_OUT / ARCHIVED / UNBOUND block active operations.
    - UNVERIFIED allows ONLY offline read-only local profile browsing (never platform execution!).
    - Only VERIFIED + identity_status=='verified' passes `require_verified=True`.
    """
    if not isinstance(account_rec, dict) or not reg.is_valid_account_uuid(account_rec.get('account_uuid')):
        raise AccountNotOperableError('未绑定合法账号档案，已进入安全暂停状态')

    status = str(account_rec.get('account_status') or 'UNBOUND')
    id_status = str(account_rec.get('identity_status') or 'unconfirmed')

    if not allow_during_global_stop:
        gstop = reg.get_global_emergency_stop(base_root=base_root)
        if gstop.get('active'):
            raise AccountNotOperableError(
                f'全局紧急停止生效中（{gstop.get("reason") or "已停止"}），禁止执行业务操作'
            )

    if status == 'SWITCHING':
        raise AccountNotOperableError('账号正在切换中，禁止领取或执行任务')
    if status == 'STORAGE_ERROR':
        raise AccountNotOperableError('外接存储异常，账号已进入安全暂停状态')
    if status == 'RESTRICTED':
        if allow_readonly_browse and not require_verified:
            return {'ok': True, 'mode': 'restricted_readonly', 'account_status': status}
        raise AccountNotOperableError('账号处于受限状态（RESTRICTED），任务已冻结且禁止转移或执行')
    if status == 'ARCHIVED':
        if allow_readonly_browse and not require_verified:
            return {'ok': True, 'mode': 'archived_readonly', 'account_status': status}
        raise AccountNotOperableError('账号已归档，仅允许离线只读查阅')
    if status in ('UNBOUND', 'LOGGED_OUT', 'PAUSED', 'UNVERIFIED'):
        if allow_readonly_browse and not require_verified and status in ('PAUSED', 'UNVERIFIED', 'LOGGED_OUT'):
            return {'ok': True, 'mode': 'local_readonly', 'account_status': status, 'identity_status': id_status}
        raise AccountNotOperableError(
            f'账号当前状态为 {status}（身份：{id_status}），不满足业务执行条件'
        )
    if require_verified and (status != 'VERIFIED' or id_status != 'verified'):
        raise AccountNotOperableError(
            f'账号身份未核实（status={status}, identity={id_status}），禁止进入正常业务执行'
        )
    if require_verified and reg.has_pending_safety_cleanup(account_rec['account_uuid'], base_root=base_root):
        raise AccountNotOperableError(
            f'账号 {account_rec["account_uuid"]} 存在未完成的安全清理/授权撤销记录，核实完成前禁止恢复业务'
        )
    return {'ok': True, 'mode': 'verified_active', 'account_status': status, 'identity_status': id_status}


# ── Phase 5 & Phase 6 Helpers: Identity Evidence, Restricted Transfer Guard & DB Account Resolution ──

WEAK_IDENTITY_EVIDENCE_KINDS = frozenset({
    'nickname',
    'avatar',
    'company',
    'shared_contacts',
    'shared_groups',
    'pid',
    'last_login_record',
    'manual_profile_pick',
})
# Fail-closed whitelist: only a stable platform-assigned identity ref is admissible.
STRONG_IDENTITY_EVIDENCE_KINDS = frozenset({'platform_stable_id'})


DEFAULT_MAX_IDENTITY_EVIDENCE_AGE_SEC = 120.0
MAX_ALLOWED_EVIDENCE_AGE_CAP_SEC = 300.0
MAX_ALLOWED_FUTURE_CLOCK_SKEW_SEC = 30.0


def _parse_evidence_ts(raw_val):
    """Parse an epoch float/int or ISO-8601 timestamp string into finite epoch seconds (or None)."""
    import math
    if raw_val is None or raw_val == '' or isinstance(raw_val, bool):
        return None
    if isinstance(raw_val, (int, float)):
        v = float(raw_val)
        return v if (math.isfinite(v) and v > 0) else None
    s = str(raw_val).strip()
    if not s:
        return None
    try:
        v = float(s)
        return v if (math.isfinite(v) and v > 0) else None
    except ValueError:
        pass
    from datetime import datetime
    try:
        dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
        ts = dt.timestamp()
        return ts if (math.isfinite(ts) and ts > 0) else None
    except Exception:
        return None


def evaluate_platform_identity_evidence(
    account_rec,
    platform_evidence=None,
    *,
    base_root=None,
    now_ts=None,
    max_evidence_age_sec=DEFAULT_MAX_IDENTITY_EVIDENCE_AGE_SEC,
):
    """Task 5.1 & P0 #4: Evaluate whether platform evidence reliably, uniquely, and freshly verifies `account_rec`.

    - Rejects nickname, avatar, company name, shared contacts, shared groups, DingTalk PID,
      last-login record, and manual profile selection as standalone identity proof.
    - Never requests or accepts passwords, verification codes, cookies, or login tokens.
    - Rejects ambiguous multi-candidate platform evidence AND multi-account local ref collisions!
    - Rejects expired, stale, or future-dated platform evidence!
    - When reliable fresh unique platform identity evidence is absent, returns `UNVERIFIED`/`PAUSED`
      (offline read-only local browse only; NEVER equates profile pick to verified!).
    """
    import time as _time

    if not isinstance(account_rec, dict) or not reg.is_valid_account_uuid(account_rec.get('account_uuid')):
        return {
            'verified': False,
            'identity_status': 'unconfirmed',
            'account_status': 'UNBOUND',
            'reason': 'invalid_account_record',
        }
    if account_rec.get('account_status') == 'RESTRICTED':
        return {
            'verified': False,
            'identity_status': str(account_rec.get('identity_status') or 'unconfirmed'),
            'account_status': 'RESTRICTED',
            'reason': 'account_restricted',
        }
    if account_rec.get('account_status') == 'ARCHIVED':
        return {
            'verified': False,
            'identity_status': str(account_rec.get('identity_status') or 'unconfirmed'),
            'account_status': 'ARCHIVED',
            'reason': 'account_archived',
        }
    if not isinstance(platform_evidence, dict) or not platform_evidence:
        return {
            'verified': False,
            'identity_status': 'unconfirmed',
            'account_status': 'UNVERIFIED',
            'reason': 'platform_identity_unavailable',
        }

    # Explicitly reject credential fields if ever passed accidentally
    for forbidden_key in ('password', 'sms_code', 'verification_code', 'cookie', 'cookies', 'auth_token', 'access_token'):
        if platform_evidence.get(forbidden_key):
            raise AccountGuardError(f'禁止传入平台登录凭据字段: {forbidden_key}')

    # P0-03: Incomplete / truncated / partial platform evidence MUST be rejected (cannot prove uniqueness)!
    if (
        platform_evidence.get('truncated') is True
        or platform_evidence.get('incomplete') is True
        or platform_evidence.get('partial') is True
        or platform_evidence.get('probe_incomplete') is True
        or platform_evidence.get('collection_complete') is False
        or platform_evidence.get('window_readable') is False
        or str(platform_evidence.get('collection_status') or '').strip().lower() not in ('', 'complete', 'ok')
    ):
        return {
            'verified': False,
            'identity_status': 'unconfirmed',
            'account_status': 'PAUSED',
            'reason': 'platform_evidence_incomplete',
        }

    # P0 #4A: Multi-candidate / ambiguous platform evidence check (multiple windows/accounts/refs)!
    if platform_evidence.get('ambiguous') is True:
        return {
            'verified': False,
            'identity_status': 'unconfirmed',
            'account_status': 'PAUSED',
            'reason': 'ambiguous_multiple_platform_candidates',
        }
    cand_count = platform_evidence.get('candidate_count')
    if cand_count is not None:
        try:
            if int(cand_count) > 1:
                return {
                    'verified': False,
                    'identity_status': 'unconfirmed',
                    'account_status': 'PAUSED',
                    'candidate_count': int(cand_count),
                    'reason': 'ambiguous_multiple_platform_candidates',
                }
        except (TypeError, ValueError):
            pass
    for ckey in ('candidate_refs', 'candidates', 'observed_refs', 'matched_accounts'):
        cval = platform_evidence.get(ckey)
        if isinstance(cval, (list, tuple, set)):
            norm_cands = {str(x).strip() for x in cval if str(x or '').strip()}
            if len(norm_cands) > 1:
                return {
                    'verified': False,
                    'identity_status': 'unconfirmed',
                    'account_status': 'PAUSED',
                    'candidate_count': len(norm_cands),
                    'reason': 'ambiguous_multiple_platform_candidates',
                }

    # P0 #4B: Evidence freshness & expiration check!
    now = float(now_ts if now_ts is not None else _time.time())
    eff_max_age = min(
        float(platform_evidence.get('max_age_sec', max_evidence_age_sec) or max_evidence_age_sec),
        MAX_ALLOWED_EVIDENCE_AGE_CAP_SEC,
    )
    if eff_max_age <= 0:
        eff_max_age = DEFAULT_MAX_IDENTITY_EVIDENCE_AGE_SEC

    if platform_evidence.get('expired') is True:
        return {
            'verified': False,
            'identity_status': 'unconfirmed',
            'account_status': 'PAUSED',
            'reason': 'platform_evidence_expired',
        }
    exp_ts = _parse_evidence_ts(platform_evidence.get('expires_at') or platform_evidence.get('expires_at_ts'))
    if exp_ts is not None and now > exp_ts:
        return {
            'verified': False,
            'identity_status': 'unconfirmed',
            'account_status': 'PAUSED',
            'reason': 'platform_evidence_expired',
        }
    explicit_age = platform_evidence.get('evidence_age_sec')
    if explicit_age is not None:
        try:
            age_f = float(explicit_age)
            if age_f < -MAX_ALLOWED_FUTURE_CLOCK_SKEW_SEC:
                return {
                    'verified': False,
                    'identity_status': 'unconfirmed',
                    'account_status': 'PAUSED',
                    'reason': 'platform_evidence_future_timestamp',
                }
            if age_f > eff_max_age:
                return {
                    'verified': False,
                    'identity_status': 'unconfirmed',
                    'account_status': 'PAUSED',
                    'reason': 'platform_evidence_expired',
                }
        except (TypeError, ValueError):
            return {
                'verified': False,
                'identity_status': 'unconfirmed',
                'account_status': 'PAUSED',
                'reason': 'platform_evidence_invalid_timestamp',
            }

    ev_kind = str(platform_evidence.get('evidence_kind') or '').strip().lower()
    if ev_kind not in STRONG_IDENTITY_EVIDENCE_KINDS:
        return {
            'verified': False,
            'identity_status': 'unconfirmed',
            'account_status': 'UNVERIFIED',
            'reason': f'weak_evidence_insufficient:{ev_kind or "unknown"}',
        }

    obs_raw = None
    for tkey in ('observed_at', 'captured_at', 'captured_at_ts', 'verified_at', 'timestamp', 'observed_at_ts'):
        if platform_evidence.get(tkey) not in (None, ''):
            obs_raw = platform_evidence.get(tkey)
            break
    if obs_raw is not None:
        obs_ts = _parse_evidence_ts(obs_raw)
        if obs_ts is None:
            return {
                'verified': False,
                'identity_status': 'unconfirmed',
                'account_status': 'PAUSED',
                'reason': 'platform_evidence_invalid_timestamp',
            }
        age_sec = now - obs_ts
        if age_sec > eff_max_age:
            return {
                'verified': False,
                'identity_status': 'unconfirmed',
                'account_status': 'PAUSED',
                'evidence_age_sec': round(age_sec, 1),
                'reason': 'platform_evidence_expired',
            }
        if age_sec < -MAX_ALLOWED_FUTURE_CLOCK_SKEW_SEC:
            return {
                'verified': False,
                'identity_status': 'unconfirmed',
                'account_status': 'PAUSED',
                'reason': 'platform_evidence_future_timestamp',
            }
    elif explicit_age is None:
        # P0-03: Missing trusted collection timestamp MUST be rejected (never accept timeless evidence)!
        return {
            'verified': False,
            'identity_status': 'unconfirmed',
            'account_status': 'PAUSED',
            'reason': 'platform_evidence_missing_timestamp',
        }

    observed_ref = str(
        platform_evidence.get('platform_identity_ref')
        or platform_evidence.get('stable_identity_ref')
        or ''
    ).strip()
    if not observed_ref or not platform_evidence.get('platform_authorized', True):
        return {
            'verified': False,
            'identity_status': 'unconfirmed',
            'account_status': 'UNVERIFIED',
            'reason': 'missing_stable_platform_identity_ref',
        }

    expected_ref = str(account_rec.get('platform_identity_ref') or '').strip()
    if not expected_ref:
        # Profile has no bound stable platform ref yet: NEVER silently claim verified on first unknown match
        return {
            'verified': False,
            'identity_status': 'pending_verification',
            'account_status': 'UNVERIFIED',
            'observed_ref': observed_ref,
            'reason': 'profile_platform_ref_unbound',
        }
    if observed_ref != expected_ref:
        return {
            'verified': False,
            'identity_status': 'mismatch',
            'account_status': 'PAUSED',
            'observed_ref': observed_ref,
            'reason': 'platform_identity_mismatch',
        }

    # P0 #4C: Registry uniqueness check — reject if multiple non-archived local profiles share this platform_identity_ref!
    if base_root is not None:
        try:
            if reg.registry_exists(base_root):
                acct_plat = str(account_rec.get('platform') or 'dingtalk').strip().lower()
                all_accts = reg.list_accounts(include_archived=False, base_root=base_root)
                matching_uuids = [
                    a['account_uuid']
                    for a in all_accts
                    if str(a.get('platform') or 'dingtalk').strip().lower() == acct_plat
                    and str(a.get('platform_identity_ref') or '').strip() == observed_ref
                ]
                if len(matching_uuids) > 1:
                    return {
                        'verified': False,
                        'identity_status': 'mismatch',
                        'account_status': 'PAUSED',
                        'observed_ref': observed_ref,
                        'matching_account_count': len(matching_uuids),
                        'reason': 'multiple_local_accounts_match_platform_ref',
                    }
        except Exception:
            pass

    return {
        'verified': True,
        'identity_status': 'verified',
        'account_status': 'VERIFIED',
        'observed_ref': observed_ref,
        'reason': 'stable_platform_identity_verified',
    }


def assert_no_restricted_task_transfer(source_account_uuid, target_account_uuid=None, *, base_root=None):
    """Task 7.2 (T14): Strictly forbid transferring or executing tasks belonging to a RESTRICTED account."""
    src_auid = assert_valid_account_uuid(source_account_uuid)
    src_rec = reg.get_account(src_auid, base_root=base_root)
    if src_rec and str(src_rec.get('account_status') or '') == 'RESTRICTED':
        raise AccountNotOperableError(
            f'账号 {src_auid} 处于受限状态（RESTRICTED），其任务已冻结，严禁转移至其他账号执行'
        )
    if target_account_uuid is not None:
        tgt_auid = assert_valid_account_uuid(target_account_uuid)
        if tgt_auid != src_auid:
            raise AccountOwnershipMismatchError(
                f'严禁跨账号转移任务：来源账号 {src_auid} != 目标账号 {tgt_auid}'
            )
    return True


def resolve_db_account_id(db: sqlite3.Connection, explicit_account_id=None, *, allow_legacy_default=False):
    """Phase 6 & P1-02 authoritative account_id resolver for business SQL queries.

    Strict fail-closed by default (`allow_legacy_default=False`):
    1. Rejects explicit `'default'` unless caller explicitly opts into `allow_legacy_default=True`
       (reserved strictly for migration or offline legacy inspection).
    2. On an isolated multi-account DB (`account_db_metadata` exists): ALWAYS validates its UUID,
       cross-checks against any active `account_context` (rejecting DB-vs-context mismatch!),
       and rejects any conflicting explicit `account_id`.
    3. On a DB lacking `account_db_metadata`: when `allow_legacy_default=False`, REFUSES to fall back
       to `'default'` or guess ownership; raises `AccountOwnershipMismatchError` / `InvalidAccountIdError`.
    """
    exp = str(explicit_account_id).strip() if explicit_account_id is not None else ''
    if exp.lower() == 'default' and not allow_legacy_default:
        raise InvalidAccountIdError('正式业务禁止使用 default 作为 account_id')

    active_ctx = None
    try:
        import account_context as _actx
        active_ctx = _actx.current_context()
    except ImportError:
        active_ctx = None

    if db is not None:
        try:
            has_meta = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_db_metadata'"
            ).fetchone()
            if has_meta:
                row = db.execute('SELECT account_uuid FROM account_db_metadata WHERE id=1').fetchone()
                if not row or not reg.is_valid_account_uuid(row[0]):
                    raise AccountOwnershipMismatchError('数据库 account_db_metadata 缺少合法 account_uuid')
                db_auid = str(row[0]).strip().lower()
                if active_ctx is not None and active_ctx.account_uuid != db_auid:
                    raise AccountOwnershipMismatchError(
                        f'数据库归属账号 ({db_auid}) 与当前活动账号上下文 ({active_ctx.account_uuid}) 不一致'
                    )
                if exp and exp.lower() not in (db_auid, 'default'):
                    raise AccountOwnershipMismatchError(
                        f'传入 account_id ({exp}) 与数据库归属账号 ({db_auid}) 不一致'
                    )
                return db_auid
        except AccountGuardError:
            raise
        except sqlite3.Error as exc:
            if not allow_legacy_default:
                raise AccountOwnershipMismatchError(f'无法核实数据库账号归属元数据: {exc}') from exc

        # DB exists but lacks `account_db_metadata`
        if not allow_legacy_default:
            if active_ctx is not None:
                raise AccountOwnershipMismatchError(
                    f'数据库缺少 account_db_metadata 归属元数据，无法核实与当前账号上下文 ({active_ctx.account_uuid}) 一致性'
                )
            raise InvalidAccountIdError('正式业务数据库缺少账号归属元数据且无合法账号上下文，禁止默认回退 default')

    if active_ctx is not None:
        if exp and exp.lower() not in (active_ctx.account_uuid, 'default'):
            raise AccountOwnershipMismatchError(
                f'传入 account_id ({exp}) 与当前运行账号 ({active_ctx.account_uuid}) 不一致'
            )
        return active_ctx.account_uuid

    if exp and reg.is_valid_account_uuid(exp):
        return exp.lower()
    if allow_legacy_default:
        return exp if (exp and exp.lower() != 'default') else 'default'
    raise InvalidAccountIdError('正式业务缺少合法账号 UUID，禁止静默回退 default')

"""Platform identity evidence collection & explicit binding for multi-account isolation (4083).

Design invariants (same strict boundary as account_guard.evaluate_platform_identity_evidence):
- ONLY a stable platform-assigned identity ref is accepted (normalized to `dt:<24hex>` digest).
  Never nickname, avatar, company, shared contacts/groups, DingTalk PID, last-login record,
  or manual profile pick.
- NEVER requests or accepts passwords, SMS codes, cookies, or login tokens.
- Evidence is collected read-only from the currently visible DingTalk window via AX
  (`platform_identity_probe`), with NO focus stealing, mouse movement, keystrokes, or clipboard access.
- A manual value typed by the user from DingTalk's own profile page can only be bound when it
  cross-checks against a live read-only AX observation of the same ref.
- Binding never marks the account VERIFIED and never enables real sending; it only records a
  stable platform ref so a subsequent switch can verify live evidence against it.
- All persisted/returned audit fields are desensitized: only the digest ref, label, and source.
"""
import hashlib
import json
import re
import subprocess
import time
from pathlib import Path

import account_guard as guard
import account_registry as reg

STRONG_EVIDENCE_KIND = 'platform_stable_id'
VALID_SOURCES = frozenset({'ax_readonly', 'user_entered_cross_checked'})
FORBIDDEN_EVIDENCE_KEYS = frozenset({
    'password', 'sms_code', 'verification_code', 'cookie', 'cookies',
    'auth_token', 'access_token', 'refresh_token', 'session_token',
})

# Strict whitelist of DingTalk surfaces that expose a platform-assigned stable identifier.
# Values must be ASCII identifier-like; pure short numbers (PID / phone / employee no.) are rejected.
_LABEL_VALUE_RE = re.compile(
    r'(?<![A-Za-z0-9_])'
    r'(钉钉号|钉钉ID|DingTalk\s*ID|用户ID|User\s*ID|UID|员工ID|Staff\s*ID|openDingTalkId|open_dingtalk_id)'
    r'\s*[:：=]\s*'
    r'([A-Za-z0-9][A-Za-z0-9_.-]{5,63})',
    re.IGNORECASE,
)
_LABEL_NEXT_LINE_RE = re.compile(
    r'(?<![A-Za-z0-9_])'
    r'(钉钉号|钉钉ID|DingTalk\s*ID|用户ID|User\s*ID|UID|员工ID|Staff\s*ID|openDingTalkId|open_dingtalk_id)'
    r'\s*[:：=]?\s*[\r\n]+\s*'
    r'([A-Za-z0-9][A-Za-z0-9_.-]{5,63})',
    re.IGNORECASE,
)
_WEAK_VALUES = frozenset({
    'default', 'unknown', 'none', 'null', 'self', 'true', 'false', 'test', 'demo',
    'dingtalk', 'unconfirmed', 'pending', 'verified',
})
_REF_RE = re.compile(r'^[a-z][a-z0-9_]{0,15}:[0-9a-f]{24}$')


class IdentityEvidenceError(RuntimeError):
    """Raised when platform identity evidence is missing, weak, forged, or cannot be bound."""


def canonical_value(raw):
    """Normalize a platform-assigned identifier value; reject weak/PID-like shapes."""
    v = str(raw or '').strip()
    if not v or len(v) < 6 or len(v) > 64:
        return ''
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', v):
        return ''
    if v.lower() in _WEAK_VALUES:
        return ''
    # Pure short numeric strings are PIDs / phone numbers / employee numbers (weak evidence).
    if v.isdigit() and len(v) < 16:
        return ''
    if not re.search(r'[A-Za-z]', v) and not v.isdigit():
        return ''
    return v.lower()


def normalize_ref(raw, *, platform='dingtalk'):
    """Return a stable desensitized `dt:<sha256[:24]>` ref for a platform identifier."""
    v = canonical_value(raw)
    if not v:
        return ''
    plat = str(platform or 'dingtalk').strip().lower()
    prefix = 'dt' if plat == 'dingtalk' else re.sub(r'[^a-z0-9_]', '', plat) or 'plat'
    digest = hashlib.sha256(f'{plat}|{v}'.encode('utf-8')).hexdigest()[:24]
    return f'{prefix}:{digest}'


def mask_ref(ref):
    """Short display form for UI: never exposes the raw platform identifier."""
    s = str(ref or '').strip()
    return s if (len(s) <= 10 or ':' not in s) else f'{s[:6]}…{s[-4:]}'


def mask_raw_value(raw):
    v = str(raw or '').strip()
    if len(v) <= 4:
        return '*' * len(v)
    return f'{v[:2]}***{v[-2:]}'


def hash_label(label):
    return hashlib.sha256(str(label or '').encode('utf-8')).hexdigest()[:12]


def parse_candidates_from_texts(texts, *, platform='dingtalk'):
    """Pure parser shared by the native AX probe contract and offline verification.

    `texts` is an iterable of plain strings read from visible DingTalk AX static/text elements.
    Returns desensitized candidate dicts; NEVER returns raw platform values.
    """
    out = []
    seen = set()
    for item in (texts or ()):
        text = str(item or '')
        if not text:
            continue
        matches = list(_LABEL_VALUE_RE.finditer(text)) + list(_LABEL_NEXT_LINE_RE.finditer(text))
        for m in matches:
            label = re.sub(r'\s+', ' ', m.group(1)).strip()
            raw = m.group(2)
            val = canonical_value(raw)
            if not val:
                continue
            ref = normalize_ref(val, platform=platform)
            if not ref or ref in seen:
                continue
            seen.add(ref)
            out.append({
                'evidence_kind': STRONG_EVIDENCE_KIND,
                'label': label,
                'label_hash': hash_label(label),
                'platform_identity_ref': ref,
                'raw_masked': mask_raw_value(val),
                'platform_authorized': True,
            })
    return out


DEFAULT_EVIDENCE_MAX_AGE_SEC = 120.0
MAX_FUTURE_SKEW_SEC = 30.0


def validate_evidence(evidence, *, now_ts=None, max_age_sec=DEFAULT_EVIDENCE_MAX_AGE_SEC):
    """Validate a collected/platform_evidence dict strictly before guard consumption.
    P0 #4: Rejects multi-candidate ambiguity and expired/stale/future timestamps."""
    if not isinstance(evidence, dict) or not evidence:
        raise IdentityEvidenceError('platform_identity_unavailable')
    for k in FORBIDDEN_EVIDENCE_KEYS:
        if evidence.get(k):
            raise IdentityEvidenceError(f'禁止传入平台登录凭据字段: {k}')
    # P0-03: Reject truncated, partial, or incomplete collection unconditionally!
    if (
        evidence.get('truncated') is True
        or evidence.get('incomplete') is True
        or evidence.get('partial') is True
        or evidence.get('probe_incomplete') is True
        or evidence.get('collection_complete') is False
        or evidence.get('window_readable') is False
        or str(evidence.get('collection_status') or '').strip().lower() not in ('', 'complete', 'ok')
    ):
        raise IdentityEvidenceError('平台身份采集不完整或被截断，拒绝采信，请重试完整采集')
    if evidence.get('ambiguous') is True or int(evidence.get('candidate_count') or 1) > 1:
        raise IdentityEvidenceError('平台身份证据存在多个候选标识，存在歧义，拒绝采信')
    for ckey in ('candidate_refs', 'candidates', 'observed_refs'):
        cval = evidence.get(ckey)
        if isinstance(cval, (list, tuple, set)):
            norm = {
                str(x.get('platform_identity_ref') if isinstance(x, dict) else x).strip()
                for x in cval
                if str(x.get('platform_identity_ref') if isinstance(x, dict) else x or '').strip()
            }
            if len(norm) > 1:
                raise IdentityEvidenceError('平台身份证据存在多个候选标识，存在歧义，拒绝采信')
    kind = str(evidence.get('evidence_kind') or '').strip().lower()
    if kind != STRONG_EVIDENCE_KIND:
        raise IdentityEvidenceError(f'仅接受平台稳定身份引用证据: {kind or "empty"}')
    ref = str(evidence.get('platform_identity_ref') or '').strip()
    if not _REF_RE.fullmatch(ref):
        raise IdentityEvidenceError('平台身份引用格式不合法（需为已脱敏的平台稳定标识摘要）')
    if not evidence.get('platform_authorized', True):
        raise IdentityEvidenceError('平台身份证据未获授权')
    source = str(evidence.get('source') or 'ax_readonly').strip().lower()
    if source not in VALID_SOURCES:
        raise IdentityEvidenceError(f'不支持的证据来源: {source}')

    now = float(now_ts if now_ts is not None else time.time())
    # P0-03: A trusted, parseable, non-zero capture timestamp is MANDATORY!
    raw_ts = None
    for tkey in ('captured_at_ts', 'observed_at', 'captured_at', 'observed_at_ts', 'verified_at', 'timestamp'):
        if evidence.get(tkey) not in (None, ''):
            raw_ts = evidence.get(tkey)
            break
    cap_ts = guard._parse_evidence_ts(raw_ts)
    if cap_ts is None or cap_ts <= 0:
        raise IdentityEvidenceError('平台身份证据缺少可信采集时间戳，拒绝采信')
    age = now - cap_ts
    if age > float(max_age_sec):
        raise IdentityEvidenceError(f'平台身份证据已过期（已过 {int(age)} 秒），请重新实时采集')
    if age < -MAX_FUTURE_SKEW_SEC:
        raise IdentityEvidenceError('平台身份证据时间戳异常（晚于当前时间），拒绝采信')
    exp_raw = evidence.get('expires_at_ts') if evidence.get('expires_at_ts') not in (None, '') else evidence.get('expires_at')
    if exp_raw not in (None, ''):
        exp_ts = guard._parse_evidence_ts(exp_raw)
        if exp_ts is None:
            raise IdentityEvidenceError('平台身份证据过期时间格式无效，拒绝采信')
        if now > exp_ts:
            raise IdentityEvidenceError('平台身份证据已过期，请重新实时采集')

    return {
        'evidence_kind': STRONG_EVIDENCE_KIND,
        'platform_identity_ref': ref,
        'platform_authorized': True,
        'source': source,
        'label': str(evidence.get('label') or '')[:40],
        'label_hash': str(evidence.get('label_hash') or hash_label(evidence.get('label')))[:12],
        'raw_masked': str(evidence.get('raw_masked') or '')[:24],
        'window_title_hash': str(evidence.get('window_title_hash') or '')[:16],
        'captured_at_ts': cap_ts,
        'dingtalk_pid': int(evidence.get('dingtalk_pid') or 0),
    }


def _probe_path():
    base = Path(__file__).resolve().parent
    return base / 'platform_identity_probe'


def collect_evidence(*, probe_path=None, runner=None, timeout_sec=6.0):
    """Collect live read-only platform identity evidence from the visible DingTalk window.

    Returns a dict with `ok` and, on success, a validated `evidence` ready for switch-account.
    `runner` may be injected for offline tests; it must return (returncode, stdout, stderr).
    """
    binp = Path(probe_path) if probe_path else _probe_path()
    if runner is None:
        if not binp.is_file():
            return {'ok': False, 'code': 'probe_unavailable',
                    'error': '平台身份只读采集器不存在，请重新部署工作台'}
        def _run():
            try:
                p = subprocess.run([str(binp)], capture_output=True, text=True,
                                   timeout=float(timeout_sec))
                return p.returncode, p.stdout, p.stderr
            except Exception as exc:
                return -1, '', f'{type(exc).__name__}: {exc}'
        runner = _run
    try:
        rc, out, err = runner()
    except Exception as exc:
        return {'ok': False, 'code': 'probe_failed', 'error': f'{type(exc).__name__}: {exc}'}
    parsed = {}
    for line in reversed(str(out or '').splitlines()):
        line = line.strip()
        if not line.startswith('{'):
            continue
        try:
            cand = json.loads(line)
            if isinstance(cand, dict):
                parsed = cand
                break
        except ValueError:
            continue
    if rc != 0 or not parsed.get('ok'):
        code = str(parsed.get('code') or ('probe_exit_' + str(rc)))
        msg = str(parsed.get('error') or err or '').strip()[:200]
        return {'ok': False, 'code': code, 'error': msg}
    # P0-03: Reject truncated/incomplete AX walk (could have missed additional candidates!)
    if (
        parsed.get('truncated') is True
        or parsed.get('incomplete') is True
        or parsed.get('partial') is True
        or parsed.get('probe_incomplete') is True
        or parsed.get('collection_complete') is False
        or parsed.get('window_readable') is False
        or str(parsed.get('collection_status') or '').strip().lower() not in ('', 'complete', 'ok')
    ):
        return {
            'ok': False,
            'code': 'platform_evidence_incomplete',
            'error': '平台身份采集不完整或超时截断，拒绝采信，请保持钉钉账号信息页稳定后重试',
        }
    # P0-03: Require a real probe capture timestamp — NEVER fabricate time.time()!
    probe_ts = guard._parse_evidence_ts(
        parsed.get('captured_at_ts')
        if parsed.get('captured_at_ts') not in (None, '')
        else (parsed.get('observed_at') or parsed.get('captured_at'))
    )
    if probe_ts is None or probe_ts <= 0:
        return {
            'ok': False,
            'code': 'platform_evidence_missing_timestamp',
            'error': '平台身份采集结果缺少可信采集时间，拒绝采信',
        }
    cands = parsed.get('candidates') or []
    if not cands:
        return {
            'ok': False,
            'code': 'platform_identity_unavailable',
            'error': '当前钉钉可见页面未读到平台稳定身份标识；请在钉钉「我的 → 设置 → 账号与安全/个人信息」打开含钉钉号或用户ID的页面后重试（系统不会自动切换或抢焦点）',
        }
    # P0 #4: Multiple distinct platform identity candidates MUST be rejected — NEVER silently pick cands[0]!
    distinct_refs = sorted({
        str(c.get('platform_identity_ref') or '').strip()
        for c in cands
        if isinstance(c, dict) and str(c.get('platform_identity_ref') or '').strip()
    })
    if len(distinct_refs) > 1:
        return {
            'ok': False,
            'code': 'ambiguous_multiple_platform_candidates',
            'candidate_count': len(distinct_refs),
            'error': f'当前钉钉窗口同时检测到 {len(distinct_refs)} 个不同的平台稳定身份标识，存在歧义，已拒绝自动选择，请仅保留当前账号个人信息页后重试',
        }
    try:
        ev = validate_evidence(dict(cands[0], **{
            'source': 'ax_readonly',
            'captured_at_ts': probe_ts,
            'collection_complete': True,
            'truncated': False,
            'window_title_hash': parsed.get('window_title_hash') or '',
            'dingtalk_pid': parsed.get('dingtalk_pid') or 0,
        }))
    except IdentityEvidenceError as exc:
        return {'ok': False, 'code': 'invalid_evidence', 'error': str(exc)}
    return {
        'ok': True,
        'code': 'ok',
        'evidence': ev,
        'candidate_count': len(cands),
        'ref_masked': mask_ref(ev['platform_identity_ref']),
        'source': 'ax_readonly',
        'hint_zh': '仅采集到平台稳定标识摘要，未读取密码、验证码、Cookie 或登录令牌；绑定后仍需在切换时实时核验。',
    }


def bind_platform_identity_ref(account_uuid, *, evidence, expected_ref=None,
                               confirmed=False, base_root=None):
    """Explicitly bind a live-observed stable platform ref to one isolated account.

    - Requires user confirmation and a validated live evidence dict.
    - If `expected_ref` (user-entered value normalized to digest) is provided, it MUST match
      the live AX evidence digest; otherwise the bind is refused (anti-forgery cross-check).
    - Never overwrites an existing different binding; one ref cannot be bound to two accounts.
    - Sets identity_status='pending_verification' and account_status='UNVERIFIED'; never VERIFIED.
    """
    auid = guard.assert_valid_account_uuid(account_uuid)
    if not confirmed:
        raise IdentityEvidenceError('绑定平台身份引用必须经过用户明确确认')
    ev = validate_evidence(evidence)
    ref = ev['platform_identity_ref']
    if expected_ref is not None:
        want = str(expected_ref).strip()
        if not _REF_RE.fullmatch(want):
            want = normalize_ref(want)
        if not want or want != ref:
            raise IdentityEvidenceError('手工输入的平台标识与当前钉钉只读采集结果不一致，拒绝绑定')
    rec = reg.get_account(auid, base_root=base_root)
    if not rec:
        raise IdentityEvidenceError('账号档案不存在')
    if str(rec.get('account_status') or '') in ('RESTRICTED', 'ARCHIVED'):
        raise IdentityEvidenceError('受限或已归档账号禁止绑定平台身份引用')
    old_ref = str(rec.get('platform_identity_ref') or '').strip()
    if old_ref and old_ref != ref:
        raise IdentityEvidenceError('该账号已绑定其他平台身份引用，禁止静默改绑')

    con = reg.open_registry(base_root=base_root, create=False)
    try:
        clash = con.execute(
            'SELECT account_uuid FROM accounts WHERE platform_identity_ref=? AND account_uuid!=?',
            (ref, auid),
        ).fetchone()
        if clash:
            raise IdentityEvidenceError('该平台身份引用已绑定至其他账号，禁止跨账号复用')
    finally:
        con.close()

    updated = reg.update_account_status(
        auid, 'UNVERIFIED',
        identity_status='pending_verification',
        platform_identity_ref=ref,
        bump_auth_version=True,
        bump_context_gen=True,
        reason='platform_identity_ref_bound',
        base_root=base_root,
    )
    con = reg.open_registry(base_root=base_root, create=False)
    try:
        with con:
            reg._log_audit(con, auid, 'bind_platform_identity_ref', rec.get('account_status'), 'UNVERIFIED', {
                'ref': ref,
                'source': ev['source'],
                'evidence_kind': ev['evidence_kind'],
                'label_hash': ev['label_hash'],
                'confirmed': True,
            })
    finally:
        con.close()
    return {
        'ok': True,
        'account_uuid': auid,
        'platform_identity_ref': ref,
        'ref_masked': mask_ref(ref),
        'identity_status': 'pending_verification',
        'account_status': 'UNVERIFIED',
        'real_send_enabled': False,
        'identity_status_zh': '等待平台核验（请执行核实切换）',
        'account': updated,
    }

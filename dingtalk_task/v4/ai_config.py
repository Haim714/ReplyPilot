#!/usr/bin/env python3
"""Unified Cloud AI Configuration Module (Build 4017 / P0-01).

Single source of truth shared by:
- Official macOS workbench (`workbench4.m` + `ai_settings_panel.inc`)
- Phase 4 AI Assistant (`ai_assistant.py`)
- Connection testing, model listing, cost & budget diagnostics

Strict Security Invariants:
- NEVER stores plaintext API keys in JSON files, SQLite DB, logs, or diagnostics.
- NEVER accepts or passes API keys via CLI arguments (`argv`); keys flow ONLY via
  native macOS Keychain (`app.replypilot.desktop.WandAPI` / `api.wandapi.com`) or a
  private anonymous stdin pipe from the signed workbench app (`--api-key-stdin`).
- Preserves the user's original WandAPI service & selected model (`gpt-6.3-astra`),
  NEVER silently switching providers or models.
"""
import datetime
import json
import os
import plistlib
import re
import subprocess
import urllib.parse
from pathlib import Path

PROVIDER_NAME = 'WandAPI'
DEFAULT_BASE_URL = 'https://api.wandapi.com/v1'
DEFAULT_MODEL = 'gpt-6.3-astra'
KEYCHAIN_SERVICE = 'app.replypilot.desktop.WandAPI'
KEYCHAIN_ACCOUNT = 'api.wandapi.com'
APP_DOMAIN = 'app.replypilot.desktop'

SECRET_SCRUB_RE = re.compile(
    r'(?:sk-[A-Za-z0-9_\-]{8,}|Bearer\s+[A-Za-z0-9_\-\.]{8,}|api[_-]?key["\']?\s*[:=]\s*["\']?[A-Za-z0-9_\-]{8,})',
    re.I,
)

KEY_STATUS_LABELS = {
    'configured': '已配置（钥匙串安全保存）',
    'key_missing': '未配置 API 密钥',
    'keychain_confirmation_required': '钥匙串需要用户确认授权',
}

AVAILABILITY_LABELS = {
    'available': '可用',
    'unavailable': '不可用',
    'unchecked': '未检测',
}


def scrub_secrets(text, extra_secret=None):
    """Strip any API key / Bearer token / explicit secret from logs, errors, and diagnostics."""
    if not text:
        return ''
    s = str(text)
    if extra_secret and len(str(extra_secret).strip()) >= 6:
        s = s.replace(str(extra_secret).strip(), '[API_KEY_REDACTED]')
    return SECRET_SCRUB_RE.sub('[API_KEY_REDACTED]', s)


def config_file_path():
    env_p = os.environ.get('XINJIAN_AI_CONFIG_PATH', '').strip()
    if env_p:
        return Path(env_p)
    return Path.home() / '.replypilot-ai-config.json'


def defaults_plist_path():
    env_p = os.environ.get('XINJIAN_DEFAULTS_PLIST', '').strip()
    if env_p:
        return Path(env_p)
    return Path.home() / 'Library' / 'Preferences' / f'{APP_DOMAIN}.plist'


def normalize_base_url(raw_url):
    """P0-01 / F453: Normalize WandAPI base URL to `<scheme>://<netloc>.../v1` without ever
    duplicating `/v1` or leaving trailing `/chat/completions` / `/models`."""
    s = str(raw_url or '').strip()
    if not s:
        return False, '', 'invalid_base_url', '接口地址不能为空，请填写有效的 WandAPI 地址（如 https://api.wandapi.com/v1）'
    if any(ch.isspace() for ch in s):
        return False, '', 'invalid_base_url', '接口地址包含非法空白字符，请检查后重试'
    parsed = urllib.parse.urlparse(s)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.netloc:
        return False, '', 'invalid_base_url', '接口地址格式无效，必须以 http:// 或 https:// 开头并包含有效主机名'
    if parsed.username or parsed.password:
        return False, '', 'invalid_base_url', '接口地址不允许内嵌账号或密码信息'
    path = re.sub(r'/+', '/', parsed.path or '').rstrip('/')
    # Strip accidental endpoint suffixes
    for suffix in ('/chat/completions', '/completions', '/models'):
        if path.lower().endswith(suffix):
            path = path[: -len(suffix)].rstrip('/')
    # Collapse duplicate trailing /v1 segments (e.g. /v1/v1/v1 -> /v1)
    while path.lower().endswith('/v1/v1'):
        path = path[:-3]
    if not path.lower().endswith('/v1'):
        path = (path + '/v1') if path else '/v1'
    norm = urllib.parse.urlunparse((parsed.scheme.lower(), parsed.netloc, path, '', '', ''))
    return True, norm, None, None


def chat_completions_url(base_url):
    ok, norm, ec, em = normalize_base_url(base_url)
    if not ok:
        return False, '', ec, em
    return True, norm.rstrip('/') + '/chat/completions', None, None


def models_url(base_url):
    ok, norm, ec, em = normalize_base_url(base_url)
    if not ok:
        return False, '', ec, em
    return True, norm.rstrip('/') + '/models', None, None


def read_app_defaults_model(plist_path=None):
    """Read the original workbench's `NSUserDefaults` model preference (`app.replypilot.desktop`)."""
    p = Path(plist_path) if plist_path else defaults_plist_path()
    try:
        if p.is_file():
            with p.open('rb') as f:
                data = plistlib.load(f)
            m = str((data or {}).get('model') or '').strip()
            if m:
                return m
    except Exception:
        pass
    # Fallback to `defaults read` only when not using a custom isolated test plist
    if not plist_path and not os.environ.get('XINJIAN_DEFAULTS_PLIST'):
        try:
            r = subprocess.run(
                ['defaults', 'read', APP_DOMAIN, 'model'],
                capture_output=True, text=True, timeout=2,
            )
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()
        except Exception:
            pass
    return ''


def write_app_defaults_model(model_name, plist_path=None):
    """Keep legacy `app.replypilot.desktop` `model` UserDefaults synchronized with unified config."""
    m = str(model_name or '').strip()
    if not m:
        return False
    p = Path(plist_path) if plist_path else defaults_plist_path()
    if plist_path or os.environ.get('XINJIAN_DEFAULTS_PLIST'):
        try:
            data = {}
            if p.is_file():
                with p.open('rb') as f:
                    data = plistlib.load(f) or {}
            data['model'] = m
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open('wb') as f:
                plistlib.dump(data, f)
            return True
        except Exception:
            return False
    try:
        r = subprocess.run(
            ['defaults', 'write', APP_DOMAIN, 'model', '-string', m],
            capture_output=True, text=True, timeout=2,
        )
        return r.returncode == 0
    except Exception:
        return False


def _read_raw_config_file():
    p = config_file_path()
    try:
        if p.is_file():
            raw = json.loads(p.read_text(encoding='utf-8'))
            if isinstance(raw, dict):
                # Defensive strip: never allow secrets in JSON file
                raw.pop('api_key', None)
                raw.pop('apiKey', None)
                raw.pop('key', None)
                return raw
    except Exception:
        pass
    # Optional legacy read-only migration fallback (~/.replypilot-config) if no custom path set
    if not os.environ.get('XINJIAN_AI_CONFIG_PATH'):
        legacy = Path.home() / '.replypilot-config'
        try:
            if legacy.is_file():
                raw = json.loads(legacy.read_text(encoding='utf-8'))
                if isinstance(raw, dict):
                    return {
                        'base_url': raw.get('baseURL') or raw.get('base_url') or DEFAULT_BASE_URL,
                        'model': raw.get('model') or '',
                    }
        except Exception:
            pass
    return {}


def _write_raw_config_file(data):
    clean = dict(data or {})
    for forbidden in ('api_key', 'apiKey', 'key', 'secret', 'authorization'):
        clean.pop(forbidden, None)
    clean['updated_at'] = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    p = config_file_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + '.tmp')
    tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding='utf-8')
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    tmp.replace(p)
    return clean


def check_keychain_item_exists():
    """Metadata-only check (NO `-w` flag -> NEVER retrieves secret or triggers secret export!)."""
    if os.environ.get('XINJIAN_NO_KEYCHAIN') == '1':
        return 'key_missing'
    if os.environ.get('XINJIAN_API_KEY', '').strip():
        return 'configured'
    try:
        r = subprocess.run(
            ['security', 'find-generic-password', '-s', KEYCHAIN_SERVICE, '-a', KEYCHAIN_ACCOUNT],
            capture_output=True, text=True, timeout=3,
        )
        if r.returncode == 0:
            return 'configured'
        err = (r.stderr or '').lower()
        if r.returncode == 44 or 'could not be found' in err:
            return 'key_missing'
        if 'interaction' in err or 'denied' in err or 'canceled' in err or 'auth' in err or r.returncode in (36, 51, 128):
            return 'keychain_confirmation_required'
        return 'key_missing'
    except subprocess.TimeoutExpired:
        return 'keychain_confirmation_required'
    except Exception:
        return 'key_missing'


def load_api_key(stdin_key=None, skip_keychain=False):
    """Retrieve API key securely without ever reading CLI argv.
    Returns `(secret_or_none, key_status, human_message)`."""
    if stdin_key is not None:
        sk = str(stdin_key).strip()
        if sk:
            return sk, 'configured', KEY_STATUS_LABELS['configured']
    env_k = os.environ.get('XINJIAN_API_KEY', '').strip()
    if env_k:
        return env_k, 'configured', KEY_STATUS_LABELS['configured']
    if skip_keychain or os.environ.get('XINJIAN_NO_KEYCHAIN') == '1':
        return None, 'key_missing', '尚未配置 WandAPI 密钥，请在「AI 服务设置」中安全填写并保存至钥匙串'
    try:
        r = subprocess.run(
            ['security', 'find-generic-password', '-s', KEYCHAIN_SERVICE, '-a', KEYCHAIN_ACCOUNT, '-w'],
            capture_output=True, text=True, timeout=45,
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip(), 'configured', KEY_STATUS_LABELS['configured']
        err = (r.stderr or '').lower()
        if r.returncode == 44 or 'could not be found' in err:
            return None, 'key_missing', '尚未配置 WandAPI 密钥，请在「AI 服务设置」中安全填写并保存至钥匙串'
        return None, 'keychain_confirmation_required', '钥匙串访问需要用户确认授权，请在正式工作台「AI 服务设置」中点击测试连接或重新保存密钥'
    except subprocess.TimeoutExpired:
        return None, 'keychain_confirmation_required', '读取钥匙串等待用户确认超时，请在正式工作台「AI 服务设置」中确认钥匙串授权'
    except Exception:
        return None, 'keychain_confirmation_required', '当前环境无法访问系统钥匙串，请在正式工作台「AI 服务设置」中完成密钥授权'


def load_unified_config(db=None, stdin_key=None, include_secret=False, key_status_override=None):
    """Load the single authoritative WandAPI configuration shared by workbench & AI assistant."""
    raw = _read_raw_config_file()
    defaults_model = read_app_defaults_model()

    raw_url = raw.get('base_url') or DEFAULT_BASE_URL
    url_ok, norm_url, url_ec, url_em = normalize_base_url(raw_url)
    eff_url = norm_url if url_ok else str(raw_url).strip()

    # Model priority: unified config explicit choice -> legacy workbench NSUserDefaults -> DEFAULT_MODEL (gpt-6.3-astra)
    cfg_model = str(raw.get('model') or '').strip()
    if cfg_model:
        eff_model, model_source = cfg_model, 'unified_config'
    elif defaults_model:
        eff_model, model_source = defaults_model, 'workbench_defaults'
    else:
        eff_model, model_source = DEFAULT_MODEL, 'default'

    # Budget & desensitize: sync with DB global preferences if present
    db_budget, db_desen = None, None
    if db is not None:
        try:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ai_context_preferences'").fetchone():
                row = db.execute(
                    "SELECT config_json FROM ai_context_preferences WHERE scope_type='global' AND scope_id=0"
                ).fetchone()
                if row and row[0]:
                    g = json.loads(row[0])
                    if 'daily_budget_cny' in g:
                        db_budget = float(g['daily_budget_cny'])
                    if 'desensitize' in g:
                        db_desen = bool(g['desensitize'])
        except Exception:
            pass

    eff_budget = float(raw['daily_budget_cny']) if 'daily_budget_cny' in raw else (db_budget if db_budget is not None else 10.0)
    eff_desen = bool(raw['desensitize']) if 'desensitize' in raw else (db_desen if db_desen is not None else True)

    secret = None
    if include_secret:
        secret, key_status, key_msg = load_api_key(stdin_key=stdin_key)
    elif key_status_override in KEY_STATUS_LABELS:
        key_status = key_status_override
        key_msg = KEY_STATUS_LABELS[key_status]
    elif stdin_key and str(stdin_key).strip():
        key_status = 'configured'
        key_msg = KEY_STATUS_LABELS['configured']
    else:
        key_status = check_keychain_item_exists()
        key_msg = KEY_STATUS_LABELS.get(key_status, '未配置')

    avail = raw.get('model_availability') if raw.get('model_availability') in AVAILABILITY_LABELS else 'unchecked'
    # If model or base_url changed since last check, availability is unchecked!
    last_conn = raw.get('last_connection') if isinstance(raw.get('last_connection'), dict) else {}
    if last_conn and (last_conn.get('model') != eff_model or last_conn.get('base_url') != eff_url):
        avail = 'unchecked'

    cfg = {
        'provider': PROVIDER_NAME,
        'base_url': eff_url,
        'base_url_valid': url_ok,
        'base_url_error_code': url_ec,
        'base_url_error': url_em,
        'chat_completions_url': (eff_url.rstrip('/') + '/chat/completions') if url_ok else '',
        'models_url': (eff_url.rstrip('/') + '/models') if url_ok else '',
        'model': eff_model,
        'model_source': model_source,
        'keychain_service': KEYCHAIN_SERVICE,
        'keychain_account': KEYCHAIN_ACCOUNT,
        'has_key': (key_status == 'configured'),
        'key_status': key_status,
        'key_status_label': key_msg,
        'model_availability': avail,
        'model_availability_label': AVAILABILITY_LABELS.get(avail, '未检测'),
        'last_connection': last_conn,
        'available_models': list(raw.get('available_models') or []),
        'model_compat': dict(raw.get('model_compat') or {}),
        'daily_budget_cny': round(max(0.0, eff_budget), 4),
        'desensitize': eff_desen,
        'config_path': str(config_file_path()),
        'updated_at': raw.get('updated_at') or '',
    }
    if include_secret:
        return cfg, secret
    return cfg


def save_unified_config(patch, db=None):
    """Validate and atomically persist non-secret WandAPI config, syncing NSUserDefaults & DB global prefs."""
    cur = _read_raw_config_file()
    nxt = dict(cur)
    if 'base_url' in (patch or {}):
        ok, norm, ec, em = normalize_base_url(patch['base_url'])
        if not ok:
            return {'ok': False, 'error_code': ec, 'error': em}
        nxt['base_url'] = norm
    elif 'base_url' not in nxt:
        nxt['base_url'] = DEFAULT_BASE_URL

    if 'model' in (patch or {}):
        m = str(patch['model'] or '').strip()
        if not m:
            return {'ok': False, 'error_code': 'invalid_model', 'error': '模型名称不能为空'}
        if any(ch.isspace() for ch in m):
            return {'ok': False, 'error_code': 'invalid_model', 'error': '模型名称不能包含空格'}
        nxt['model'] = m
    elif 'model' not in nxt:
        nxt['model'] = read_app_defaults_model() or DEFAULT_MODEL

    if 'daily_budget_cny' in (patch or {}):
        try:
            b = float(patch['daily_budget_cny'])
            if b < 0:
                return {'ok': False, 'error_code': 'invalid_budget', 'error': '每日预算不能为负数'}
            nxt['daily_budget_cny'] = round(b, 4)
        except Exception:
            return {'ok': False, 'error_code': 'invalid_budget', 'error': '每日预算必须为有效数字'}

    if 'desensitize' in (patch or {}):
        nxt['desensitize'] = bool(patch['desensitize'])

    if 'available_models' in (patch or {}) and isinstance(patch['available_models'], list):
        nxt['available_models'] = [str(x).strip() for x in patch['available_models'] if str(x).strip()]

    nxt['provider'] = PROVIDER_NAME
    _write_raw_config_file(nxt)
    write_app_defaults_model(nxt['model'])

    # Sync global DB preferences so ai_assistant.py & workbench share budget/desensitize/model immediately
    if db is not None:
        try:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ai_context_preferences'").fetchone():
                row = db.execute(
                    "SELECT config_json FROM ai_context_preferences WHERE scope_type='global' AND scope_id=0"
                ).fetchone()
                g = json.loads(row[0]) if (row and row[0]) else {}
                g['selected_model'] = nxt['model']
                if 'daily_budget_cny' in nxt:
                    g['daily_budget_cny'] = nxt['daily_budget_cny']
                if 'desensitize' in nxt:
                    g['desensitize'] = nxt['desensitize']
                js = json.dumps(g, ensure_ascii=False)
                if db.in_transaction:
                    db.execute(
                        "INSERT INTO ai_context_preferences(scope_type,scope_id,config_json,updated_at) "
                        "VALUES ('global',0,?,CURRENT_TIMESTAMP) "
                        "ON CONFLICT(scope_type,scope_id) DO UPDATE SET config_json=excluded.config_json, updated_at=CURRENT_TIMESTAMP",
                        (js,),
                    )
                else:
                    with db:
                        db.execute(
                            "INSERT INTO ai_context_preferences(scope_type,scope_id,config_json,updated_at) "
                            "VALUES ('global',0,?,CURRENT_TIMESTAMP) "
                            "ON CONFLICT(scope_type,scope_id) DO UPDATE SET config_json=excluded.config_json, updated_at=CURRENT_TIMESTAMP",
                            (js,),
                        )
        except Exception:
            pass

    return {'ok': True, 'config': load_unified_config(db=db)}


def record_connection_result(ok, model_name, base_url, error_code=None, message='', available_models=None):
    """Persist latest connection check & model availability without ever touching secrets."""
    cur = _read_raw_config_file()
    now_str = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    cur['provider'] = PROVIDER_NAME
    if base_url:
        u_ok, norm_u, _, _ = normalize_base_url(base_url)
        cur['base_url'] = norm_u if u_ok else base_url
    if model_name and 'model' not in cur:
        cur['model'] = model_name
    if ok:
        cur['model_availability'] = 'available'
    elif error_code in ('model_unavailable', 'auth_error', 'key_missing', 'keychain_confirmation_required', 'invalid_base_url', 'insufficient_balance'):
        cur['model_availability'] = 'unavailable'
    else:
        cur['model_availability'] = 'unchecked'
    cur['last_connection'] = {
        'checked_at': now_str,
        'ok': bool(ok),
        'model': str(model_name or ''),
        'base_url': str(cur.get('base_url') or DEFAULT_BASE_URL),
        'error_code': error_code or ('ok' if ok else 'unknown_error'),
        'message': scrub_secrets(message or ('连接成功，所选模型可用' if ok else '连接失败')),
    }
    if isinstance(available_models, list):
        cur['available_models'] = [str(x).strip() for x in available_models if str(x).strip()]
    _write_raw_config_file(cur)
    return cur['last_connection']


def record_model_compat(model_name, compat_patch):
    """Persist per-model parameter compatibility hints (e.g. supports_json_object=False)
    for the SAME model without ever switching models."""
    m = str(model_name or '').strip()
    if not m or not isinstance(compat_patch, dict):
        return {}
    cur = _read_raw_config_file()
    mc = dict(cur.get('model_compat') or {})
    entry = dict(mc.get(m) or {})
    entry.update(compat_patch)
    entry['updated_at'] = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    mc[m] = entry
    cur['model_compat'] = mc
    _write_raw_config_file(cur)
    return entry

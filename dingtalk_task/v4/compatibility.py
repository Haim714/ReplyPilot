"""钉钉版本与界面结构只读自检；异常时只标记，不进入任何发送流程。

第三轮修正：
- 不把一次结构哈希变化直接视为重大不兼容；按能力分别验证会话列表、聊天正文、发送人姓名、输入框定位。
- 记录 last_check / last_validated；长期未更新的结果标记 stale。
- 后台在启动、版本变化、窗口恢复、发现恢复等条件下主动调用 check()。
"""
import argparse, hashlib, json, os, sqlite3, subprocess, time
from pathlib import Path

from config import db_path
from sync import Timeline

HERE = Path(__file__).resolve().parent
RULE_VERSION = 'dingtalk-ax-v4'
STALE_AFTER = 900


def app_version():
    try:
        out = subprocess.run(['mdfind', "kMDItemCFBundleIdentifier == 'com.alibaba.DingTalkMac'"],
                             capture_output=True, text=True, timeout=5).stdout.splitlines()
        for p in out:
            plist = Path(p) / 'Contents/Info.plist'
            if plist.is_file():
                r = subprocess.run(['/usr/libexec/PlistBuddy', '-c', 'Print CFBundleShortVersionString', str(plist)],
                                   capture_output=True, text=True, timeout=5)
                if r.returncode == 0:
                    return r.stdout.strip(), str(plist)
    except (OSError, subprocess.SubprocessError):
        pass
    return 'unknown', ''


def _run_probe(exe):
    p = HERE / exe
    if not p.exists():
        return {'ok': False, 'reason': 'probe_unavailable'}
    try:
        r = subprocess.run([str(p)], capture_output=True, text=True, timeout=8)
        return json.loads(r.stdout) if r.stdout.strip() else {'ok': False, 'reason': 'empty'}
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return {'ok': False, 'reason': 'probe_failed'}


def structure_probe():
    window = _run_probe('window_probe')
    session = _run_probe('session_probe')
    try:
        from discover_sessions import parse_sessions
        parsed = parse_sessions(session)
        sessions_n = len(parsed.get('sessions', []))
        diag = parsed.get('diag', {})
    except Exception:
        sessions_n = 0
        diag = {}
    shape = {
        'window_ok': bool(window.get('ok')),
        'window_state': window.get('state'),
        'window_count': 1 if window.get('ok') else 0,
        'session_ok': bool(session.get('ok')),
        'session_containers': len(session.get('containers', [])),
        'session_rows': sessions_n,
        'raw_text_nodes': diag.get('raw_nodes', 0),
        'structure_hash_basis': {
            'window_state_kind': 'visible' if window.get('ok') and window.get('state') not in ('app_not_running', 'window_minimized') else window.get('state'),
            'container_roles': diag.get('container_roles', []),
            'has_table': 'AXTable' in (diag.get('container_roles') or []),
        },
    }
    return hashlib.sha256(json.dumps(shape['structure_hash_basis'], sort_keys=True).encode()).hexdigest()[:20], shape, window, parsed if sessions_n else {'sessions': []}


def _ensure_schema(db):
    for name, ddl in (
        ('capabilities', 'TEXT'), ('last_validated', 'TEXT'), ('hash_changed', 'INTEGER DEFAULT 0'),
    ):
        cols = {r[1] for r in db.execute('pragma table_info(compatibility_profile)')}
        if name not in cols:
            db.execute('alter table compatibility_profile add column %s %s' % (name, ddl))


def check(path=None, persist=True, db=None, runtime=None, now=None):
    now = now or time.time()
    version, _bundle = app_version()
    structure_hash, shape, window, parsed = structure_probe()
    sessions = parsed.get('sessions', []) if isinstance(parsed, dict) else []
    rt = runtime or {}
    caps = {
        'session_list': 'ok' if sessions else ('unavailable' if not shape.get('session_ok') else 'empty'),
        'chat_body': rt.get('chat_body') or 'unknown',
        'sender_names': rt.get('sender_names') or 'unknown',
        'input_box': 'ok' if window.get('input_box') else 'not_found',
        'window_state': shape.get('window_state'),
    }
    if shape.get('window_state')=='accessibility_not_trusted':
        status='unavailable'
    elif shape.get('window_state') in ('app_not_running', 'window_minimized', 'window_not_visible'):
        status = 'window_not_visible'
    elif caps['session_list'] == 'ok' and caps['chat_body'] == 'ok':
        status = 'ok'
    elif caps['session_list'] == 'ok' or caps['chat_body'] == 'ok':
        status = 'partial'
    elif shape.get('session_ok') or shape.get('window_ok'):
        status = 'structure_not_visible'
    else:
        status = 'unavailable'
    own = db is None
    p = Path(path) if path else db_path()
    if own:
        t = Timeline(p); db = t.db
    try:
        if persist:
            with db:
                db.execute('''create table if not exists compatibility_profile(
                    id integer primary key check(id=1),app_version text,structure_hash text,
                    rule_version text not null default 'dingtalk-ax-v4',validated_at text,
                    last_check text,status text not null default 'unknown')''')
                _ensure_schema(db)
            old = db.execute('select app_version,structure_hash,validated_at,last_check,rule_version from compatibility_profile where id=1').fetchone()
            old_hash = old[1] if old else None
            hash_changed = bool(old_hash and old_hash != structure_hash)
            # 同版本+同规则下保留最近一次有效通过时间，不因短暂切后台/切页抹除历史验证记录。
            validated = old[2] if old and old[0] == version and old[4] == RULE_VERSION else None
            now_text = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(now))
            if status == 'ok':
                validated = now_text
            caps_json = json.dumps(caps, ensure_ascii=False, sort_keys=True)
            with db:
                db.execute('''insert into compatibility_profile(id,app_version,structure_hash,rule_version,validated_at,last_check,status,capabilities,last_validated,hash_changed)
                              values(1,?,?,?,?,?,?,?,?,?)
                              on conflict(id) do update set app_version=excluded.app_version,
                              structure_hash=excluded.structure_hash,rule_version=excluded.rule_version,
                              validated_at=excluded.validated_at,last_check=excluded.last_check,status=excluded.status,
                              capabilities=excluded.capabilities,last_validated=excluded.last_validated,hash_changed=excluded.hash_changed''',
                           (version, structure_hash, RULE_VERSION, validated, now_text, status, caps_json, validated, int(hash_changed)))
                db.execute("insert or replace into sync_state(key,value) values('compatibility',?)",
                           (json.dumps({'app_version': version, 'structure_hash': structure_hash, 'shape': shape,
                                        'status': status, 'capabilities': caps, 'rule_version': RULE_VERSION,
                                        'last_check': now_text, 'last_validated': validated,
                                        'hash_changed': hash_changed}, ensure_ascii=False),))
        row = db.execute('select validated_at,last_check from compatibility_profile where id=1').fetchone() if persist else None
        return {'app_version': version, 'structure_hash': structure_hash, 'status': status, 'shape': shape,
                'capabilities': caps, 'last_check': row[1] if row else None,
                'last_validated': row[0] if row else None, 'rule_version': RULE_VERSION}
    finally:
        if own:
            db.close()


def is_stale(profile_row, now=None, max_age=STALE_AFTER):
    if not profile_row:
        return True
    try:
        ts = time.mktime(time.strptime(profile_row[0], '%Y-%m-%dT%H:%M:%S'))
    except (ValueError, TypeError):
        return True
    return (now or time.time()) - ts > max_age


if __name__ == '__main__':
    ap = argparse.ArgumentParser(); ap.add_argument('--db')
    args = ap.parse_args()
    print(json.dumps(check(args.db), ensure_ascii=False))

"""隔离验证后台健康语义、磁盘保护、同步缺口和静止页调度。"""
import json, os, shutil, subprocess, sys, tempfile, time, sqlite3
from pathlib import Path

V4 = Path(__file__).resolve().parent
FILES = ('background_sync.py', 'auto_sync.py', 'sync.py', 'room_identity.py', 'contacts.py', 'evidence.py', 'schema.sql', 'unified.py', 'config.py', 'discover_sessions.py', 'compatibility.py')


def prepare(root):
    root.mkdir(exist_ok=True)
    for f in FILES:
        shutil.copy(V4 / f, root / f)
    reader = root / 'passive_reader'
    return reader


def set_reader(reader, mode):
    if mode == 'ok':
        body = '''#!/usr/bin/env python3\nimport json\nprint(json.dumps(["测试会话",[[None,"other","甲","消息一",None],[None,"self","","回复一",None]]],ensure_ascii=False))\n'''
    elif mode == 'static':
        body = '''#!/usr/bin/env python3\nimport json\nprint(json.dumps(["测试会话",[[None,"other","甲",str(i),None] for i in range(1,6)]],ensure_ascii=False))\n'''
    elif mode in ('minimized', 'app_not_running', 'non_chat_page'):
        stage = 'window_minimized' if mode == 'minimized' else mode
        body = '''#!/usr/bin/env python3\nimport sys\nsys.stderr.write('{"stage":"%s"}')\nsys.exit(4)\n''' % stage
    else:
        body = '#!/usr/bin/env python3\nimport sys\nsys.exit(%d)\n' % int(mode)
    reader.write_text(body)
    reader.chmod(0o755)


def health(root):
    return json.loads((root / '.sync-health').read_text())


def wait(pred, label, root, timeout=35):
    end = time.time() + timeout
    while time.time() < end:
        try:
            h = health(root)
            if pred(h):
                print('OK', label, {k: h.get(k) for k in ('state', 'error', 'exit_code', 'failures', 'session_verified', 'storage_ok')})
                return h
        except Exception:
            pass
        time.sleep(.35)
    raise SystemExit('FAIL ' + label + ' last=' + json.dumps(health(root), ensure_ascii=False))


def start(root, env):
    return subprocess.Popen([sys.executable, '-B', str(root / 'background_sync.py')], cwd=root, env=env)


def stop(p):
    p.terminate()
    try:
        p.wait(5)
    except subprocess.TimeoutExpired:
        p.kill()


def run():
    with tempfile.TemporaryDirectory(prefix='runtime-check-') as td:
        root = Path(td)
        reader = prepare(root / 'app')
        env = dict(os.environ, XINJIAN_DB_ROOT=str(root / 'app'))
        db_path = root / 'app' / ('统一历史-' + __import__('hashlib').sha256('个人'.encode()).hexdigest()[:20] + '.sqlite3')
        set_reader(reader, 'ok')
        p = start(root / 'app', env)
        try:
            h = wait(lambda h: h.get('state') == 'storage_unavailable' and h.get('error') == 'db_identity_missing', '缺库不自动创建', root / 'app', 12)
            assert not db_path.exists(), '磁盘目录空库被自动创建'
            print('OK 数据库缺失时暂停写入且不创建替代空库')
        finally:
            stop(p)

        from sync import Timeline
        t = Timeline(db_path)
        t.db.close()
        set_reader(reader, 'ok')
        p = start(root / 'app', env)
        try:
            h = wait(lambda h: h.get('state') == 'ok' and h.get('session_verified') is True, '正常读取入库', root / 'app')
            r0, a0, w0 = h['last_ok_read'], h['last_ok_write'], h.get('last_db_commit')
            h = wait(lambda h: h.get('state') == 'waiting_for_new_page' and h.get('last_ok_read', 0) > r0, '静态页心跳推进', root / 'app')
            r1 = h['last_ok_read']
            assert h['last_ok_write'] == a0 and h.get('last_db_commit') == w0, '静态页伪造写入时间'
            set_reader(reader, 'minimized')
            h = wait(lambda h: h.get('state') == 'window_minimized', '最小化细分状态', root / 'app', 10)
            assert h['exit_code'] == 4 and h['session_verified'] is False
            assert h['last_ok_read'] == r1 and h.get('sync_gap_state') == 'read_paused'
            print('OK 最小化期间标记读取暂停和同步缺口，不推进成功时间')
            set_reader(reader, 'ok')
            h = wait(lambda h: h.get('state') == 'ok' and h.get('sync_gap_state') in ('none', 'needs_recheck', 'unverified'), '恢复后重核缺口', root / 'app', 15)
            assert h['session_verified'] is True and h['last_ok_read'] > r1
            assert h.get('last_gap_resolved_at') and h.get('active_gaps') == 0, '重叠证据充足时缺口未结束清理'
            print('OK 窗口恢复后重新读取并标记缺口状态')
            set_reader(reader, 'app_not_running')
            h = wait(lambda h: h.get('state') == 'app_not_running', '钉钉未启动细分状态', root / 'app', 10)
            assert h['error'] == 'app_not_running' and h['session_verified'] is False
            set_reader(reader, 'ok')
            h = wait(lambda h: h.get('state') in ('ok', 'waiting_for_new_page'), '进程恢复后自动继续', root / 'app', 15)
            print('OK 钉钉进程不可用/恢复后自动继续，不重置权限')
        finally:
            stop(p)
    print('PASS runtime isolation')


if __name__ == '__main__':
    run()

#!/usr/bin/env python3
"""Phase 6 P0-02 (Build 4050): Unified Formal App Deployment & Version Consistency Engine.

Guarantees that the on-disk formal app, running desktop workbench binary, running Python
background worker, and build_version.py stay strictly synchronized — NEVER leaving an old
desktop binary running silently after an overwrite, NEVER creating duplicate apps, NEVER
changing CFBundleIdentifier (app.replypilot.desktop), NEVER touching 信笺监听服务.app or WandDraft.
"""
import config as rp_config
import argparse
import hashlib
import json
import os
import plistlib
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

V4_DIR = Path(__file__).resolve().parent
if str(V4_DIR) not in sys.path:
    sys.path.insert(0, str(V4_DIR))

import build_version as bv
import config
import listener_service as svc

APP_BUNDLE = rp_config.APP_BUNDLE
APP_EXEC = APP_BUNDLE / 'Contents' / 'MacOS' / '信笺助手'
APP_PLIST = APP_BUNDLE / 'Contents' / 'Info.plist'
BUNDLE_ID = 'app.replypilot.desktop'
WORKBENCH_RUNTIME_FILE = Path('/tmp/replypilot_workbench_runtime.json')


def _sha256_file(path):
    p = Path(path)
    if not p.is_file():
        return ''
    h = hashlib.sha256()
    with p.open('rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def _pid_alive(pid):
    try:
        p = int(pid)
        if p <= 0:
            return False
        os.kill(p, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _proc_pidpath(pid):
    """Return full UTF-8 executable path for `pid` on macOS via libproc (immune to ps UTF-8 escaping)."""
    import ctypes
    try:
        libproc = ctypes.CDLL('/usr/lib/libSystem.B.dylib')
        buf = ctypes.create_string_buffer(4096)
        n = libproc.proc_pidpath(ctypes.c_int(int(pid)), buf, ctypes.c_uint32(4096))
        if n > 0:
            return buf.value.decode('utf-8', errors='replace')
    except Exception:
        pass
    return ''


def list_running_workbench_pids(app_bundle=None):
    """P0-03: Enumerate ALL running processes executing the formal Workbench binary."""
    bundle = Path(app_bundle) if app_bundle else APP_BUNDLE
    target_exec = str((bundle / 'Contents' / 'MacOS' / '信笺助手').resolve())
    pids = []
    try:
        out = subprocess.check_output(['/bin/ps', '-axo', 'pid='], text=True, timeout=5)
        for line in out.splitlines():
            s = line.strip()
            if not s.isdigit():
                continue
            pid = int(s)
            if pid == os.getpid():
                continue
            ep = _proc_pidpath(pid)
            if not ep:
                continue
            try:
                if str(Path(ep).resolve()) == target_exec or ep == target_exec:
                    pids.append(pid)
            except OSError:
                if ep == target_exec:
                    pids.append(pid)
    except Exception:
        pass
    # Fallback: include runtime json PID if alive and not already listed
    wb = read_running_workbench_info()
    if wb.get('running') and wb.get('pid') and int(wb['pid']) not in pids:
        pids.append(int(wb['pid']))
    return sorted(set(pids))


def read_disk_app_info(app_bundle=None):
    bundle = Path(app_bundle) if app_bundle else APP_BUNDLE
    plist_p = bundle / 'Contents/Info.plist'
    exec_p = bundle / 'Contents/MacOS/信笺助手'
    out = {
        'bundle_path': str(bundle),
        'product_version': str(getattr(bv, 'PRODUCT_VERSION', '4.1')),
        'disk_installed_build': '',
        'disk_build_time': '',
        'bundle_id': '',
        'disk_executable_sha256': '',
        'disk_executable_mtime': 0.0,
    }
    if plist_p.is_file():
        try:
            with plist_p.open('rb') as f:
                pl = plistlib.load(f)
            out['product_version'] = str(pl.get('CFBundleShortVersionString') or getattr(bv, 'PRODUCT_VERSION', '4.1'))
            out['disk_installed_build'] = str(pl.get('CFBundleVersion') or '')
            out['disk_build_time'] = str(pl.get('XJBuildTime') or '')
            out['bundle_id'] = str(pl.get('CFBundleIdentifier') or '')
        except Exception:
            pass
    if exec_p.is_file():
        try:
            out['disk_executable_sha256'] = _sha256_file(exec_p)
            out['disk_executable_mtime'] = float(exec_p.stat().st_mtime)
        except Exception:
            pass
    return out


def read_running_workbench_info(runtime_file=None):
    candidates = [Path(runtime_file)] if runtime_file else [WORKBENCH_RUNTIME_FILE, Path.home() / '.replypilot-workbench-runtime.json']
    rf = next((p for p in candidates if p.is_file()), None)
    if rf is None:
        return {'running': False, 'pid': None, 'running_build': '', 'build_time': '', 'executable_sha256': '', 'started_at': None}
    try:
        data = json.loads(rf.read_text(encoding='utf-8'))
        pid = int(data.get('pid') or 0)
        alive = _pid_alive(pid)
        return {
            'running': alive,
            'pid': pid if alive else None,
            'running_build': str(data.get('running_build') or '') if alive else '',
            'build_time': str(data.get('build_time') or '') if alive else '',
            'executable_sha256': str(data.get('executable_sha256') or '') if alive else '',
            'started_at': data.get('started_at') if alive else None,
            'start_hidden': bool(data.get('start_hidden')) if alive else False,
        }
    except Exception:
        return {'running': False, 'pid': None, 'running_build': '', 'build_time': '', 'executable_sha256': '', 'started_at': None}


def collect_version_details(health=None, *, app_bundle=None, runtime_file=None):
    """P0-02: Single source of truth comparing product version, running workbench build,
    running background worker build, disk installed build, build time, and binary hash."""
    h = dict(health) if isinstance(health, dict) else svc.read_health()
    disk = read_disk_app_info(app_bundle)
    wb = read_running_workbench_info(runtime_file)
    worker_build = str(h.get('code_build_version') or '')
    code_build = str(bv.CODE_BUILD_VERSION)
    disk_build = disk['disk_installed_build']

    wb_matches_disk = True
    if wb['running']:
        if wb['running_build'] and disk_build and wb['running_build'] != disk_build:
            wb_matches_disk = False
        if wb['executable_sha256'] and disk['disk_executable_sha256'] and wb['executable_sha256'] != disk['disk_executable_sha256']:
            wb_matches_disk = False
    worker_matches_disk = bool(worker_build and disk_build and worker_build == disk_build)
    code_matches_disk = bool(code_build and disk_build and code_build == disk_build)
    # P1-04 (4062): the RUNNING worker must have loaded the CURRENT Python logic (not just any
    # process reporting the same unchanged CODE_BUILD_VERSION 4059).
    cur_logic = str(getattr(bv, 'LOGIC_BUILD_VERSION', '') or '')
    cur_fp = bv.source_fingerprint() if hasattr(bv, 'source_fingerprint') else ''
    worker_logic = str(h.get('logic_build_version') or '')
    worker_fp = str(h.get('loaded_source_fingerprint') or '')
    worker_running = bool(h.get('pid'))
    worker_logic_matches_source = (bool(worker_logic and worker_logic == cur_logic and worker_fp and worker_fp == cur_fp)
                                   if worker_running else False)
    needs_restart = bool((wb['running'] and not wb_matches_disk) or not worker_matches_disk
                         or (worker_running and not worker_logic_matches_source))
    all_consistent = bool(code_matches_disk and worker_matches_disk and worker_logic_matches_source
                          and (not wb['running'] or wb_matches_disk))

    wb_disp = wb['running_build'] if wb['running'] else '未打开桌面窗'
    if needs_restart:
        summary_zh = f"⚠ 版本不一致（工作台 {wb_disp} · 后台 {worker_build or '未知'} · 磁盘 {disk_build or '未知'}），需要重启更新"
    else:
        summary_zh = f"v{disk['product_version']} · 工作台 {wb_disp} · 后台 {worker_build or '未知'} · 磁盘 {disk_build or '未知'}（{disk['disk_build_time'] or '-'}）"

    if not needs_restart and cur_logic:
        summary_zh += f" · 逻辑 {cur_logic}/{cur_fp}"
    wb_pids = list_running_workbench_pids(app_bundle)
    duplicate_wb = len(wb_pids) > 1
    expected_prod_ver = str(getattr(bv, 'PRODUCT_VERSION', '4.1'))
    prod_ver_matches = (disk['product_version'] == expected_prod_ver)
    return {
        'ok': True,
        'product_version': disk['product_version'],
        'expected_product_version': expected_prod_ver,
        'product_version_matches': prod_ver_matches,
        'code_build_version': code_build,
        'disk_installed_build': disk_build,
        'disk_build_time': disk['disk_build_time'],
        'disk_executable_sha256': disk['disk_executable_sha256'],
        'bundle_id': disk['bundle_id'],
        'workbench_running': wb['running'] or bool(wb_pids),
        'workbench_pid': wb['pid'] or (wb_pids[0] if wb_pids else None),
        'workbench_running_pids': wb_pids,
        'workbench_instance_count': len(wb_pids),
        'duplicate_workbench_detected': duplicate_wb,
        'workbench_running_build': wb['running_build'],
        'workbench_build_time': wb['build_time'],
        'workbench_started_at': wb['started_at'],
        'workbench_matches_disk': bool(wb_matches_disk and not duplicate_wb and prod_ver_matches),
        'worker_pid': h.get('pid'),
        'host_pid': h.get('host_pid'),
        'worker_running_build': worker_build,
        'worker_matches_disk': worker_matches_disk,
        'logic_build_version': cur_logic,
        'source_fingerprint': cur_fp,
        'worker_loaded_logic_build': worker_logic,
        'worker_loaded_source_fingerprint': worker_fp,
        'worker_logic_matches_source': worker_logic_matches_source,
        'needs_restart': bool(needs_restart or duplicate_wb or not prod_ver_matches),
        'all_consistent': bool(all_consistent and not duplicate_wb and prod_ver_matches),
        'summary_zh': summary_zh,
    }


def gracefully_quit_running_workbench(timeout_sec=8.0, *, app_bundle=None):
    """P0-03: Gracefully ask ALL running desktop 信笺助手.app instances to save state and quit
    (NEVER touches listener host, NEVER leaves stale duplicate processes holding old DBs!)."""
    import signal
    try:
        subprocess.run(
            ['/usr/bin/osascript', '-e', f'if application id "{BUNDLE_ID}" is running then tell application id "{BUNDLE_ID}" to quit'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
        )
    except Exception:
        pass
    deadline = time.time() + min(3.0, float(timeout_sec) / 2.0)
    while time.time() < deadline:
        if not list_running_workbench_pids(app_bundle):
            return True
        time.sleep(0.25)

    # Gracefully send SIGTERM to any remaining duplicate/older formal Workbench PIDs
    rem = list_running_workbench_pids(app_bundle)
    for pid in rem:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline2 = time.time() + max(2.0, float(timeout_sec) / 2.0)
    while time.time() < deadline2:
        if not list_running_workbench_pids(app_bundle):
            return True
        time.sleep(0.25)
    return not list_running_workbench_pids(app_bundle)


def backup_before_deploy():
    stamp = time.strftime('%Y%m%d_%H%M%S')
    bdir = rp_config.DATA_HOME / 'Backups' / f'deploy_pre{bv.CODE_BUILD_VERSION}_{stamp}'
    bdir.mkdir(parents=True, exist_ok=True)
    if APP_BUNDLE.is_dir():
        zip_path = bdir / 'workbench.zip'
        subprocess.run(
            ['/usr/bin/ditto', '-c', '-k', '--sequesterRsrc', '--keepParent', str(APP_BUNDLE), str(zip_path)],
            check=True,
        )
    try:
        db_p = config.db_path()
    except Exception:
        db_p = (rp_config.DB_ROOT / rp_config.db_name())
    if db_p.is_file():
        scon = sqlite3.connect(db_p.as_uri() + '?mode=ro', uri=True, timeout=5)
        dcon = sqlite3.connect(str(bdir / db_p.name))
        scon.backup(dcon, pages=128)
        dcon.commit()
        dcon.close()
        scon.close()
    return str(bdir)


def sync_formal_runtime_bundle(app_bundle=None):
    """P1 #8: Copy a clean, self-contained formal runtime (all production .py modules + helper binaries)
    into `<app_bundle>/Contents/Resources/runtime` so the deployed formal app runs independently
    of edits in the dev source directory."""
    bundle = Path(app_bundle) if app_bundle else APP_BUNDLE
    runtime_dir = bundle / 'Contents' / 'Resources' / 'runtime'
    stage_dir = bundle / 'Contents' / 'Resources' / '.runtime-stage'
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)

    deployed_files = {}
    # 1) Copy all formal Python runtime modules (exclude dev tests / scratch)
    for pyf in sorted(V4_DIR.glob('*.py')):
        name = pyf.name
        if name.startswith('verify_') or name.startswith('test_'):
            continue
        dst = stage_dir / name
        shutil.copy2(pyf, dst)
        deployed_files[name] = _sha256_file(dst)

    # 1b) Copy required schema & resource files (fixes P0 #1 FileNotFoundError on schema.sql!)
    required_resources = ('schema.sql',)
    for rname in required_resources:
        rp = V4_DIR / rname
        if not rp.is_file():
            raise FileNotFoundError(f'缺少正式运行时必需资源文件: {rp}')
        dst = stage_dir / rname
        shutil.copy2(rp, dst)
        deployed_files[rname] = _sha256_file(dst)

    # 2) Copy ALL required native helper binaries referenced by production modules
    helper_names = (
        'WandDraft', 'window_probe', 'dingtalk_send_bridge', 'passive_reader',
        'native_table_reader', 'native_sidebar', 'dingtalk_focus_helper',
        'review_popup_helper', 'session_probe', 'session_switch',
        'platform_identity_probe', 'bg_ops_bridge', 'bottom_geometry_probe',
        'chat_scroll', 'extra_windows_reader', 'history_cursor', 'history_step',
        'idle_seconds', 'notification_probe', 'passive_overlap', 'restore_nav',
        'review_composer', 'review_popup', 'window_recovery', 'axattrs', 'axtext',
    )
    for hname in helper_names:
        hp = V4_DIR / hname
        if hp.is_file() and os.access(str(hp), os.X_OK):
            dst = stage_dir / hname
            shutil.copy2(hp, dst)
            os.chmod(dst, 0o755)
            deployed_files[hname] = _sha256_file(dst)

    # P0 #1: Verify critical bundled dependencies before promoting runtime_dir
    critical_required = (
        'schema.sql', 'config.py', 'sync.py', 'unified.py', 'contacts.py',
        'account_registry.py', 'account_context.py', 'account_guard.py',
        'account_storage.py', 'account_switch.py', 'account_ui_bridge.py',
        'ai_assistant.py', 'memory_engine.py', 'background_sync.py',
    )
    missing_crit = [c for c in critical_required if c not in deployed_files]
    if missing_crit:
        raise RuntimeError(f'正式运行时打包缺少关键依赖: {missing_crit}')

    manifest = {
        'deployed_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
        'product_version': str(getattr(bv, 'PRODUCT_VERSION', '4.1')),
        'code_build_version': str(bv.CODE_BUILD_VERSION),
        'logic_build_version': str(getattr(bv, 'LOGIC_BUILD_VERSION', bv.CODE_BUILD_VERSION)),
        'source_fingerprint': bv.source_fingerprint() if hasattr(bv, 'source_fingerprint') else '',
        'file_count': len(deployed_files),
        'files_sha256': deployed_files,
    }
    (stage_dir / 'runtime_manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    if runtime_dir.exists():
        shutil.rmtree(runtime_dir)
    os.replace(stage_dir, runtime_dir)
    return {'runtime_dir': str(runtime_dir), 'file_count': len(deployed_files), 'source_fingerprint': manifest['source_fingerprint']}


def compile_and_sign_app():
    prod_ver = str(getattr(bv, 'PRODUCT_VERSION', '4.1'))
    build_ver = str(bv.CODE_BUILD_VERSION)
    build_time = time.strftime('%Y-%m-%d %H:%M')
    cmd_cc = [
        'clang', '-fobjc-arc', '-O2',
        '-framework', 'Cocoa', '-framework', 'Carbon', '-framework', 'Security',
        '-framework', 'ApplicationServices', '-framework', 'QuartzCore', '-lsqlite3',
        str(V4_DIR / 'workbench4.m'), '-o', str(APP_EXEC),
    ]
    subprocess.run(cmd_cc, check=True)
    rt_info = sync_formal_runtime_bundle(APP_BUNDLE)
    subprocess.run(['plutil', '-replace', 'CFBundleShortVersionString', '-string', prod_ver, str(APP_PLIST)], check=True)
    subprocess.run(['plutil', '-replace', 'CFBundleVersion', '-string', build_ver, str(APP_PLIST)], check=True)
    subprocess.run(['plutil', '-replace', 'XJBuildTime', '-string', build_time, str(APP_PLIST)], check=True)
    subprocess.run(['codesign', '--force', '--deep', '--sign', '-', '--identifier', BUNDLE_ID, str(APP_BUNDLE)], check=True)
    subprocess.run(['codesign', '--verify', '--deep', '--strict', str(APP_BUNDLE)], check=True)
    return {'product_version': prod_ver, 'build': build_ver, 'build_time': build_time, 'runtime_bundle': rt_info}


def launch_formal_app(*, start_hidden=True, wait_sec=8.0):
    # P0-03: Ensure ZERO duplicate old instances remain before launching single formal instance!
    if list_running_workbench_pids():
        gracefully_quit_running_workbench(timeout_sec=8.0)
    args = ['/usr/bin/open', str(APP_BUNDLE)]
    if start_hidden:
        args.extend(['--args', '--start-hidden'])
    subprocess.run(args, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + float(wait_sec)
    disk_sha = _sha256_file(APP_EXEC)
    while time.time() < deadline:
        wb = read_running_workbench_info()
        pids = list_running_workbench_pids()
        if wb['running'] and wb['executable_sha256'] == disk_sha and wb['running_build'] == str(bv.CODE_BUILD_VERSION) and len(pids) == 1:
            return wb
        time.sleep(0.3)
    return read_running_workbench_info()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('cmd', choices=['status', 'deploy', 'quit-workbench', 'launch-workbench'])
    ap.add_argument('--show-window', action='store_true', help='Show main window instead of --start-hidden')
    ap.add_argument('--skip-backup', action='store_true')
    ap.add_argument('--skip-compile', action='store_true')
    args = ap.parse_args()
    if args.cmd == 'status':
        print(json.dumps(collect_version_details(), ensure_ascii=False, indent=2))
        return
    if args.cmd == 'quit-workbench':
        ok = gracefully_quit_running_workbench()
        print(json.dumps({'ok': ok}, ensure_ascii=False))
        return
    if args.cmd == 'launch-workbench':
        wb = launch_formal_app(start_hidden=not args.show_window)
        print(json.dumps({'ok': wb['running'], 'workbench': wb, 'details': collect_version_details()}, ensure_ascii=False, indent=2))
        return
    # Full safe deploy flow
    bak = '' if args.skip_backup else backup_before_deploy()
    quit_ok = gracefully_quit_running_workbench()
    built = {} if args.skip_compile else compile_and_sign_app()
    wb = launch_formal_app(start_hidden=not args.show_window)
    det = collect_version_details()
    print(json.dumps({
        'ok': bool(det['workbench_matches_disk'] and wb['running']),
        'backup_dir': bak,
        'old_workbench_quit': quit_ok,
        'built': built,
        'workbench': wb,
        'version_details': det,
    }, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()

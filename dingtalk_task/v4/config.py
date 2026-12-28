"""统一路径与数据库身份配置。

所有 Python 端后台、适配层、诊断脚本应通过本模块取得路径，避免后台与工作台各写一份。
可用环境变量 XINJIAN_DB_ROOT 覆盖，便于隔离测试；默认使用当前用户的应用数据目录。
"""
import hashlib
import os
import sqlite3
from pathlib import Path

DATA_HOME = Path.home() / 'Library' / 'Application Support' / 'ReplyPilot'
DEFAULT_DB_ROOT = DATA_HOME / 'History'
APP_BUNDLE = Path(os.environ.get('REPLYPILOT_APP', Path.home() / 'Applications' / '信笺助手.app')).expanduser()
APP_EXEC = APP_BUNDLE / 'Contents' / 'MacOS' / '信笺助手'
DB_ROOT = Path(os.environ.get('XINJIAN_DB_ROOT', str(DEFAULT_DB_ROOT))).expanduser()
PROFILE = os.environ.get('XINJIAN_PROFILE', '个人')
LEGACY_DB = Path(os.environ.get('XINJIAN_LEGACY_DB', DATA_HOME / 'Legacy' / '信笺消息.sqlite3'))
HEALTH_FILE = Path(__file__).resolve().parent / '.sync-health'
CONFIG_FILE = DATA_HOME / '.db-path'


def db_name(profile=PROFILE):
    return '统一历史-' + hashlib.sha256(profile.strip().encode()).hexdigest()[:20] + '.sqlite3'


def db_path(profile=PROFILE, root=None):
    return (Path(root) if root else DB_ROOT) / db_name(profile)


def publish_path(path=None):
    """把当前正式库完整路径写入用户目录供工作台读取；不修改应用签名或 Bundle ID。"""
    target = str(path or db_path())
    if DB_ROOT!=DEFAULT_DB_ROOT:return target
    for p in (CONFIG_FILE, DB_ROOT / '.db-path'):
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(target, encoding='utf-8')
            os.chmod(p, 0o600)
        except OSError:
            pass
    return target


def configured_path():
    return db_path()


def require_root():
    if not DB_ROOT.is_dir():
        raise OSError(2, '数据盘 外接磁盘不可用', str(DB_ROOT))
    return DB_ROOT


def verify_db(path):
    """恢复连接后确认是预期的统一库，且结构完整。"""
    path = Path(path)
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
        return True, 'ok'
    except sqlite3.Error:
        return False, 'verify_failed'
    finally:
        db.close()

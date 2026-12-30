"""Shared multi-account test fixture helper (dev/test only — NEVER bundled into formal .app).

Provides real-UUID multi-account DB stamping and isolated temporary multi-account
environments so business unit/integration tests run under strict fail-closed
multi-account isolation WITHOUT weakening any production guard!
"""
import os
import sqlite3
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

import account_context as actx
import account_registry as reg
import account_storage as storage
import account_switch as asw

TEST_ACCOUNT_UUID = '11111111-1111-4111-8111-111111111111'
TEST_STORAGE_UUID = '22222222-2222-4222-8222-222222222222'
TEST_ACCOUNT_UUID_B = '33333333-3333-4333-8333-333333333333'


def historical_readonly_db_path():
    """Return read-only path to migrated historical archive DB (or preserved legacy DB) for copy-only tests."""
    return Path(os.environ.get('REPLYPILOT_TEST_DB', str(Path(__file__).with_name('fixture-unavailable.sqlite3')))).expanduser()


def stamp_test_db(db: sqlite3.Connection, account_uuid=TEST_ACCOUNT_UUID, storage_uuid=TEST_STORAGE_UUID, platform='dingtalk'):
    """Stamp `account_db_metadata` onto an isolated temporary/in-memory test DB and rewrite
    any legacy `'default'` / empty `account_id` rows to `account_uuid`."""
    auid = str(account_uuid or TEST_ACCOUNT_UUID).strip().lower()
    suid = str(storage_uuid or TEST_STORAGE_UUID).strip().lower()
    storage.stamp_db_ownership(db, auid, suid, platform=platform, readonly_archive=False)
    tables = [
        r[0]
        for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    ]
    with db:
        for t in tables:
            cols = [c[1] for c in db.execute(f'PRAGMA table_info("{t}")').fetchall()]
            if 'account_id' in cols:
                db.execute(
                    f'UPDATE "{t}" SET account_id=? WHERE account_id IS NULL OR trim(account_id)=\'\' OR lower(account_id)=\'default\'',
                    (auid,),
                )
    return auid


class IsolatedAccountEnv:
    """Context-managed or cleanup-registered isolated multi-account test root with one VERIFIED account."""

    def __init__(self, tmp_dir=None, *, display_name='测试账号', account_uuid=None):
        self._own_td = None
        if tmp_dir is None:
            self._own_td = tempfile.TemporaryDirectory()
            self.root = Path(self._own_td.name)
        else:
            self.root = Path(tmp_dir)
            self.root.mkdir(parents=True, exist_ok=True)
        self.runtime_dir = self.root / '运行状态'
        self.spool_dir = self.root / 'spool'
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.spool_dir.mkdir(parents=True, exist_ok=True)
        self._env_patch = patch.dict(
            os.environ,
            {
                'XINJIAN_DATA_ROOT': str(self.root),
                'XINJIAN_RUNTIME_STATE_DIR': str(self.runtime_dir),
                'XINJIAN_LOCAL_SPOOL_DIR': str(self.spool_dir),
            },
        )
        self._env_patch.start()
        actx.invalidate_and_clear(reason='test_fixture_init', raise_on_error=False)
        self.rec = reg.create_account(
            display_name,
            platform='dingtalk',
            platform_identity_ref=f'dt_test_{uuid.uuid4().hex[:12]}',
            base_root=self.root,
        )
        self.account_uuid = self.rec['account_uuid']
        self.storage_uuid = self.rec['storage_uuid']
        sinfo = storage.init_account_storage(
            self.account_uuid,
            storage_uuid=self.storage_uuid,
            platform='dingtalk',
            base_root=self.root,
        )
        self.db_path = Path(sinfo['db_path'])
        # Establish live run-session lease BEFORE verifying/binding so in-test autopilotBootstrap
        # reuses this active run cycle instead of treating it as a cold crash restart!
        asw.ensure_startup_recovery_completed(
            boot_owner='test_fixture',
            hold_session_lease=True,
            base_root=self.root,
        )
        reg.update_account_status(
            self.account_uuid,
            'VERIFIED',
            identity_status='verified',
            bump_context_gen=True,
            reason='test_fixture_verified',
            base_root=self.root,
        )
        reg.set_active_account_uuid(self.account_uuid, base_root=self.root)
        self.ctx = actx.bind_account(
            self.account_uuid,
            base_root=self.root,
            require_verified=True,
            allow_readonly_browse=False,
            persist_active=True,
        )

    def cleanup(self):
        try:
            asw.release_app_run_session_lease(self.root)
        except Exception:
            pass
        try:
            actx.invalidate_and_clear(reason='test_fixture_cleanup', raise_on_error=False)
        except Exception:
            pass
        try:
            self._env_patch.stop()
        except Exception:
            pass
        if self._own_td is not None:
            try:
                self._own_td.cleanup()
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.cleanup()
        return False

"""Round 1 (Phases 1-4) automated verification for multi-account registry, physical DB isolation,
strict storage/ownership guards, and idempotent legacy migration on isolated copies.

NEVER modifies the official legacy database, NEVER starts background listening,
NEVER triggers real sending, and NEVER calls cloud AI.
"""
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from synthetic_examples import phone
from pathlib import Path

import account_context as actx
import account_guard as guard
import account_migration as mig
import account_registry as reg
import account_storage as storage
import config
from sync import Timeline


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


class TestRound1AccountIsolation(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix='xinjian_r1_iso_')
        self.root = Path(self._td.name)
        actx.invalidate_and_clear(reason='test_setup')

    def tearDown(self):
        actx.invalidate_and_clear(reason='test_teardown')
        self._td.cleanup()

    def _create_verified_account(self, name):
        rec = reg.create_account(
            name,
            platform='dingtalk',
            identity_status='verified',
            account_status='VERIFIED',
            base_root=self.root,
        )
        storage.init_account_storage(rec['account_uuid'], storage_uuid=rec['storage_uuid'], base_root=self.root)
        return rec

    def test_01_registry_schema_states_and_uuid_enforcement(self):
        # Reject empty, 'default', names, phones, path traversal as account_uuid
        for bad in ('', 'default', 'DEFAULT', '张三', phone(1), '../other', 'a/b'):
            self.assertFalse(reg.is_valid_account_uuid(bad))
            with self.assertRaises(guard.InvalidAccountIdError):
                guard.assert_valid_account_uuid(bad)

        rec = reg.create_account('账号A', base_root=self.root)
        self.assertTrue(reg.is_valid_account_uuid(rec['account_uuid']))
        self.assertEqual(rec['account_status'], 'UNVERIFIED')
        self.assertEqual(rec['identity_status'], 'unconfirmed')
        self.assertEqual(rec['authorization_version'], 1)
        self.assertEqual(rec['context_generation'], 1)

        # Verify all 9 required canonical account states exist and work
        expected_states = {
            'UNBOUND', 'UNVERIFIED', 'VERIFIED', 'SWITCHING', 'PAUSED',
            'LOGGED_OUT', 'RESTRICTED', 'STORAGE_ERROR', 'ARCHIVED',
        }
        self.assertEqual(set(reg.ACCOUNT_STATES), expected_states)

        # Registry DB must NOT contain chat message or long-term memory tables
        rcon = reg.open_registry(base_root=self.root, create=False, readonly=True)
        try:
            tbls = {r[0] for r in rcon.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertNotIn('events', tbls)
            self.assertNotIn('person_memories', tbls)
            self.assertIn('accounts', tbls)
        finally:
            rcon.close()

        # Global emergency stop persists independently in registry
        st_on = reg.set_global_emergency_stop(True, 'test_stop', base_root=self.root)
        self.assertTrue(st_on['active'])
        self.assertTrue(reg.get_global_emergency_stop(base_root=self.root)['active'])
        reg.set_global_emergency_stop(False, base_root=self.root)
        self.assertFalse(reg.get_global_emergency_stop(base_root=self.root)['active'])

    def test_02_new_account_b_starts_completely_empty_and_safe_off(self):
        """T01: New Account B has 0 messages, 0 contacts, 0 memories, send/AI OFF, zero 'default' leaks."""
        rec_b = self._create_verified_account('账号B')
        stats = storage.account_storage_stats(rec_b['account_uuid'], base_root=self.root)
        self.assertEqual(stats['events'], 0)
        self.assertEqual(stats['conversations'], 0)
        self.assertEqual(stats['contacts'], 0)
        self.assertEqual(stats['person_memories'], 0)
        self.assertEqual(stats['active_ack_grants'], 0)
        self.assertEqual(stats['integrity_check'], 'ok')
        self.assertEqual(stats['foreign_key_errors'], 0)

        con = storage.open_account_db(rec_b['account_uuid'], readonly=True, base_root=self.root)
        try:
            self.assertEqual(guard.check_no_default_account_leak(con), {})
            flags = mig._policy_flags(con, mig._table_set(con))
            self.assertFalse(flags['real_manual_send_enabled'])
            self.assertFalse(flags['real_auto_send_enabled'])
            self.assertFalse(flags['cloud_ai_enabled'])
            self.assertTrue(flags['real_send_emergency_stop'])
        finally:
            con.close()

        settings = storage.read_account_settings(rec_b['account_uuid'], base_root=self.root)
        self.assertFalse(settings['send_enabled'])
        self.assertFalse(settings['cloud_ai_enabled'])
        self.assertFalse(settings['auto_reply_enabled'])

    def test_03_physical_isolation_same_names_groups_and_room_ids(self):
        """T02/T03/T04/T05/T06: Same contact name, same group title, same room_id stay 100% isolated."""
        rec_a = self._create_verified_account('账号A')
        rec_b = self._create_verified_account('账号B')

        db_a = storage.account_db_path(rec_a['account_uuid'], base_root=self.root, allow_missing=False)
        db_b = storage.account_db_path(rec_b['account_uuid'], base_root=self.root, allow_missing=False)
        self.assertNotEqual(db_a, db_b)

        # Populate Account A with a DM ("林测试") and a group ("项目群")
        tl_a = Timeline(db_a, account_id=rec_a['account_uuid'])
        try:
            tl_a.ingest('林测试', [['a-dm-1', 'other', '林测试', 'A账号专属私聊消息', '10:00']], 'history')
            tl_a.ingest('项目群', [['a-gp-1', 'other', '王同学', 'A账号专属群消息', '10:01']], 'history')
            a_dm_id = tl_a.db.execute("SELECT id FROM conversations WHERE title='林测试'").fetchone()[0]
        finally:
            tl_a.db.close()

        # Populate Account B with IDENTICAL contact name ("林测试") & IDENTICAL group title ("项目群") & same room_id!
        tl_b = Timeline(db_b, account_id=rec_b['account_uuid'])
        try:
            tl_b.ingest('林测试', [['b-dm-1', 'other', '林测试', 'B账号专属私聊消息', '11:00']], 'history')
            tl_b.ingest('项目群', [['b-gp-1', 'other', '王同学', 'B账号专属群消息', '11:01']], 'history')
            b_dm_id = tl_b.db.execute("SELECT id FROM conversations WHERE title='林测试'").fetchone()[0]
        finally:
            tl_b.db.close()

        self.assertEqual(a_dm_id, b_dm_id, 'Both isolated DBs start room IDs identically — proving T06')

        # Bind Account B -> MUST only see Account B messages, NEVER Account A!
        actx.bind_account(rec_b['account_uuid'], base_root=self.root)
        con_b = actx.open_connection(readonly=True)
        bodies_b = [r[0] for r in con_b.execute('SELECT body FROM events ORDER BY id').fetchall()]
        self.assertEqual(bodies_b, ['B账号专属私聊消息', 'B账号专属群消息'])
        self.assertEqual(actx.tracked_connection_count(), 1)

        # Bind back to Account A -> closes Account B connection & sees ONLY Account A messages!
        actx.bind_account(rec_a['account_uuid'], base_root=self.root)
        with self.assertRaises(sqlite3.ProgrammingError):
            con_b.execute('SELECT 1')  # old connection was closed cleanly!
        con_a = actx.open_connection(readonly=True)
        bodies_a = [r[0] for r in con_a.execute('SELECT body FROM events ORDER BY id').fetchall()]
        self.assertEqual(bodies_a, ['A账号专属私聊消息', 'A账号专属群消息'])

    def test_04_ownership_mismatch_symlink_and_unmounted_storage_rejected(self):
        """T11 & T18: Cross-account DB rejected, symlinks rejected, missing external disk never falls back locally."""
        rec_a = self._create_verified_account('账号A')
        rec_b = self._create_verified_account('账号B')
        db_a = storage.account_db_path(rec_a['account_uuid'], base_root=self.root, allow_missing=False)
        db_b = storage.account_db_path(rec_b['account_uuid'], base_root=self.root, allow_missing=False)

        # T18: Opening Account A's DB while expecting Account B MUST raise AccountOwnershipMismatchError!
        with self.assertRaises(guard.AccountOwnershipMismatchError):
            storage.open_and_verify_explicit_db(db_a, rec_b['account_uuid'])
        ok_v, why_v = config.verify_db(db_a, expected_account_uuid=rec_b['account_uuid'])
        self.assertFalse(ok_v)
        self.assertEqual(why_v, 'account_ownership_mismatch')

        # Replacing Account B's DB file with a symlink to Account A's DB MUST raise StorageBoundaryError!
        db_b.unlink()
        os.symlink(str(db_a), str(db_b))
        with self.assertRaises(guard.StorageBoundaryError):
            storage.open_account_db(rec_b['account_uuid'], base_root=self.root)
        ok_s, why_s = config.verify_db(db_b, expected_account_uuid=rec_b['account_uuid'])
        self.assertFalse(ok_s)
        self.assertEqual(why_s, 'symlink_rejected')

        # T11: Unmounted/missing external disk root MUST raise StorageUnavailableError & create NOTHING!
        missing_vol = self.root / 'unmounted_zxx_disk'
        with self.assertRaises(reg.StorageUnavailableError):
            reg.open_registry(base_root=missing_vol, create=True)
        self.assertFalse(missing_vol.exists())

        # Strict mode with unbound context MUST NOT fall back to legacy default DB
        actx.invalidate_and_clear()
        with self.assertRaises(actx.AccountContextError):
            config.db_path(strict_account=True, base_root=self.root)
        with self.assertRaises(actx.AccountContextError):
            config.configured_path(strict_account=True, base_root=self.root)

    def test_05_per_account_backup_and_restore_isolation(self):
        """T20: Independent backup & restore works for same account and refuses cross-account restore."""
        rec_a = self._create_verified_account('账号A')
        rec_b = self._create_verified_account('账号B')
        db_a = storage.account_db_path(rec_a['account_uuid'], base_root=self.root, allow_missing=False)

        tl_a = Timeline(db_a, account_id=rec_a['account_uuid'])
        try:
            tl_a.ingest('陈测试', [['m1', 'other', '陈测试', '原始重要消息', '09:00']], 'history')
        finally:
            tl_a.db.close()

        bak = storage.backup_account_db(rec_a['account_uuid'], base_root=self.root, label='pretest')
        self.assertTrue(bak['ok'])

        # Cross-account restore (A's backup into B) MUST be rejected!
        with self.assertRaises(guard.AccountOwnershipMismatchError):
            storage.restore_account_db(rec_b['account_uuid'], bak['backup_path'], base_root=self.root)

        # Mutate A's DB then restore from backup -> original message returns intact
        con_a = storage.open_account_db(rec_a['account_uuid'], readonly=False, base_root=self.root)
        try:
            with con_a:
                con_a.execute("UPDATE events SET body='被意外改动'")
        finally:
            con_a.close()
        res = storage.restore_account_db(rec_a['account_uuid'], bak['backup_path'], base_root=self.root)
        self.assertTrue(res['ok'])
        con_a2 = storage.open_account_db(rec_a['account_uuid'], readonly=True, base_root=self.root)
        try:
            self.assertEqual(con_a2.execute('SELECT body FROM events').fetchone()[0], '原始重要消息')
        finally:
            con_a2.close()

    def test_06_idempotent_legacy_migration_on_isolated_official_db_copy(self):
        """T17 & Phase 4: Migrate an isolated copy of the real unified DB, verify 100% reconciliation,
        zero 'default' leaks, all grants/tasks disabled, idempotent re-run, and original DB untouched."""
        from test_account_fixture import historical_readonly_db_path
        official_db = historical_readonly_db_path()
        if not official_db.is_file():
            self.skipTest('Official DB not mounted')

        # Work strictly on an isolated copy of the official DB inside temp dir!
        iso_legacy = self.root / 'isolated_legacy_source.sqlite3'
        s_con = sqlite3.connect('file:' + str(official_db) + '?mode=ro', uri=True)
        d_con = sqlite3.connect(str(iso_legacy))
        try:
            s_con.backup(d_con)
            d_con.execute('PRAGMA journal_mode=DELETE')
            d_con.commit()
        finally:
            d_con.close()
            s_con.close()

        before_sha = _sha256_file(iso_legacy)
        mig_root = self.root / 'zxx_sim'
        mig_root.mkdir()

        # Preview first
        prev = mig.preview_migration(iso_legacy, base_root=mig_root, display_name='原账号')
        self.assertTrue(prev['ok'])
        self.assertFalse(prev['already_migrated'])

        # Run migration #1
        res1 = mig.migrate_legacy_db(iso_legacy, base_root=mig_root, display_name='原账号')
        self.assertTrue(res1['ok'])
        self.assertFalse(res1['already_migrated'])
        self.assertTrue(res1['reconciliation']['ok'])
        self.assertTrue(all(res1['reconciliation']['digest_checks'].values()))

        # Verify original source DB was NOT modified by even 1 byte!
        self.assertEqual(_sha256_file(iso_legacy), before_sha)

        # Verify registry record is PAUSED + unconfirmed + legacy_readonly
        rec = reg.get_account(res1['account_uuid'], base_root=mig_root)
        self.assertEqual(rec['display_name'], '原账号')
        self.assertEqual(rec['account_status'], 'PAUSED')
        self.assertEqual(rec['identity_status'], 'unconfirmed')
        self.assertEqual(rec['is_legacy_readonly'], 1)

        # Run migration #2 (idempotency check T17!)
        res2 = mig.migrate_legacy_db(iso_legacy, base_root=mig_root, display_name='原账号')
        self.assertTrue(res2['ok'])
        self.assertTrue(res2['already_migrated'])
        self.assertEqual(res2['account_uuid'], res1['account_uuid'])
        self.assertEqual(len(reg.list_accounts(base_root=mig_root)), 1)

        # Full verification & zero default leaks
        ver = mig.verify_migrated_account(res1['account_uuid'], legacy_db_path=iso_legacy, base_root=mig_root)
        self.assertTrue(ver['ok'])
        self.assertEqual(ver['default_leaks'], {})
        self.assertEqual(ver['integrity_check'], 'ok')
        self.assertEqual(ver['foreign_key_errors'], 0)

        # Rollback check
        rb = mig.rollback_migration(res1['account_uuid'], base_root=mig_root)
        self.assertTrue(rb['ok'])
        self.assertEqual(reg.get_account(res1['account_uuid'], base_root=mig_root)['account_status'], 'ARCHIVED')
        self.assertEqual(_sha256_file(iso_legacy), before_sha)

    def _clone_official_db(self, name):
        from test_account_fixture import historical_readonly_db_path
        official_db = historical_readonly_db_path()
        if not official_db.is_file():
            self.skipTest('Official DB not mounted')
        dst = self.root / name
        s_con = sqlite3.connect('file:' + str(official_db) + '?mode=ro', uri=True)
        d_con = sqlite3.connect(str(dst))
        try:
            s_con.backup(d_con)
            d_con.execute('PRAGMA journal_mode=DELETE')
            d_con.commit()
        finally:
            d_con.close()
            s_con.close()
        return dst

    def test_07_r1_01_and_r1_02_mixed_account_db_rejected_and_sole_owner_verified(self):
        """R1-01 & R1-02 (P0-01): Mixed-account source DB MUST be rejected; migrated DB MUST fail
        verification if ANY foreign account_id row exists in any business table."""
        mixed_db = self._clone_official_db('mixed_source.sqlite3')
        # Inject a second distinct account_id into conversations (simulating mixed-account legacy DB)
        con = sqlite3.connect(str(mixed_db))
        try:
            cid = con.execute('SELECT id FROM conversations ORDER BY id DESC LIMIT 1').fetchone()[0]
            with con:
                con.execute("UPDATE conversations SET account_id='acct-foreign-999' WHERE id=?", (cid,))
        finally:
            con.close()

        mig_root = self.root / 'zxx_mixed'
        mig_root.mkdir()

        # Preview MUST flag mixed_account_database
        prev = mig.preview_migration(mixed_db, base_root=mig_root, display_name='混合库')
        self.assertFalse(prev['ok'])
        self.assertEqual(prev['blocked_reason'], 'mixed_account_database')

        # migrate_legacy_db MUST raise MixedAccountDatabaseError and create ZERO accounts
        with self.assertRaises(guard.MixedAccountDatabaseError):
            mig.migrate_legacy_db(mixed_db, base_root=mig_root, display_name='混合库')
        self.assertEqual(reg.list_accounts(base_root=mig_root), [])

        # R1-02: Migrate a clean DB, confirm sole ownership passes, then tamper 1 row to a foreign account_id
        # and confirm BOTH verify_migrated_account() and compare_migration() immediately FAIL!
        clean_db = self._clone_official_db('clean_source.sqlite3')
        mig_root2 = self.root / 'zxx_clean'
        mig_root2.mkdir()
        res = mig.migrate_legacy_db(clean_db, base_root=mig_root2, display_name='原账号')
        self.assertTrue(res['ok'])
        ver_ok = mig.verify_migrated_account(res['account_uuid'], legacy_db_path=clean_db, base_root=mig_root2)
        self.assertTrue(ver_ok['ok'])
        self.assertTrue(ver_ok['sole_account_ownership']['ok'])
        self.assertEqual(ver_ok['sole_account_ownership']['distinct_account_ids'], [res['account_uuid']])

        # Tamper 1 row inside migrated DB to a foreign non-default account_id
        tcon = sqlite3.connect(res['migrated_db_path'])
        try:
            pid = tcon.execute('SELECT id FROM people ORDER BY id DESC LIMIT 1').fetchone()[0]
            with tcon:
                tcon.execute("UPDATE people SET account_id='acct-intruder-888' WHERE id=?", (pid,))
        finally:
            tcon.close()

        ver_bad = mig.verify_migrated_account(res['account_uuid'], legacy_db_path=clean_db, base_root=mig_root2)
        self.assertFalse(ver_bad['ok'])
        self.assertFalse(ver_bad['sole_account_ownership']['ok'])
        self.assertIn('people', ver_bad['sole_account_ownership']['foreign_rows'])
        self.assertEqual(ver_bad['default_leaks'], {}, 'Must catch foreign non-default account even when default==0!')

    def test_08_r1_03_and_r1_04_readonly_archive_blocks_all_write_paths(self):
        """R1-03 & R1-04 (P0-02): Legacy readonly / paused / unverified archive strictly refuses
        writable connections across storage, account_context, config, and unified.Store."""
        import unified

        clean_db = self._clone_official_db('ro_source.sqlite3')
        mig_root = self.root / 'zxx_ro'
        mig_root.mkdir()
        res = mig.migrate_legacy_db(clean_db, base_root=mig_root, display_name='原账号')
        auid = res['account_uuid']

        # R1-03: Direct writable open via account_storage MUST raise AccountReadOnlyError!
        with self.assertRaises(guard.AccountReadOnlyError):
            storage.open_account_db(auid, readonly=False, base_root=mig_root)

        # SQLite read-only open MUST allow SELECT and reject UPDATE/INSERT at engine level!
        ro_con = storage.open_account_db(auid, readonly=True, base_root=mig_root)
        try:
            self.assertEqual(ro_con.execute('SELECT count(*) FROM events').fetchone()[0], 488)
            with self.assertRaises(sqlite3.OperationalError):
                ro_con.execute("UPDATE events SET body='illegal' WHERE id=(SELECT min(id) FROM events)")
        finally:
            ro_con.close()

        # R1-04: Bind into account_context -> ALL unified write entrypoints MUST reject writes!
        actx.bind_account(auid, base_root=mig_root, require_verified=False, allow_readonly_browse=True)
        with self.assertRaises(guard.AccountReadOnlyError):
            actx.open_connection(readonly=False)
        with self.assertRaises(guard.AccountReadOnlyError):
            config.open_account_db(readonly=False)
        with self.assertRaises(guard.AccountReadOnlyError):
            config.open_account_db(account_uuid=auid, readonly=False, base_root=mig_root)
        with self.assertRaises(guard.AccountReadOnlyError):
            unified.Store(None, '个人', readonly=False)
        with self.assertRaises(guard.AccountReadOnlyError):
            unified.Store(None, '个人', account_uuid=auid, base_root=mig_root, readonly=False)

        # Default (readonly=None) opens read-only cleanly for offline browsing and blocks SQL write!
        ctx_ro = actx.open_connection()
        self.assertEqual(ctx_ro.execute('SELECT count(*) FROM events').fetchone()[0], 488)
        with self.assertRaises(sqlite3.OperationalError):
            ctx_ro.execute("DELETE FROM events WHERE id=-1")

        st_ro = unified.Store(None, '个人')
        self.assertTrue(st_ro.readonly)
        self.assertEqual(st_ro.db.execute('SELECT count(*) FROM events').fetchone()[0], 488)
        with self.assertRaises(sqlite3.OperationalError):
            st_ro.db.execute("DELETE FROM events WHERE id=-1")

    def test_09_r1_05_switch_closes_store_timeline_config_and_context_connections(self):
        """R1-05 (P0-03): Switching Account A -> B closes ALL open handles from account_context,
        config.open_account_db, unified.Store, and sync.Timeline."""
        import unified

        rec_a = self._create_verified_account('账号A')
        rec_b = self._create_verified_account('账号B')

        actx.bind_account(rec_a['account_uuid'], base_root=self.root)
        con_ctx = actx.open_connection(readonly=True)
        con_cfg = config.open_account_db(account_uuid=rec_a['account_uuid'], readonly=True, base_root=self.root)
        store_a = unified.Store(None, '个人')
        tl_a = Timeline(storage.account_db_path(rec_a['account_uuid'], base_root=self.root, allow_missing=False),
                        account_id=rec_a['account_uuid'], readonly=True)

        # All 4 handles work while bound to Account A
        for c in (con_ctx, con_cfg, store_a.db, tl_a.db):
            self.assertIsNotNone(c.execute('SELECT 1').fetchone())

        # Switch to Account B -> EVERY SINGLE ONE of the 4 old handles MUST be closed!
        actx.bind_account(rec_b['account_uuid'], base_root=self.root)
        for label, c in (('account_context', con_ctx), ('config', con_cfg), ('unified.Store', store_a.db), ('sync.Timeline', tl_a.db)):
            with self.assertRaises(sqlite3.ProgrammingError, msg=f'{label} connection remained open after switch!'):
                c.execute('SELECT 1')

    def test_10_r1_06_a_to_b_to_a_invalidates_first_a_token_persistently(self):
        """R1-06 (P0-04): A -> B -> A MUST permanently invalidate the first A context token,
        with persistent monotonic context_generation in accounts.sqlite3."""
        rec_a = self._create_verified_account('账号A')
        rec_b = self._create_verified_account('账号B')

        ctx_a1 = actx.bind_account(rec_a['account_uuid'], base_root=self.root)
        tok_a1 = ctx_a1.token()
        self.assertTrue(actx.is_token_current(tok_a1))

        ctx_b1 = actx.bind_account(rec_b['account_uuid'], base_root=self.root)
        tok_b1 = ctx_b1.token()
        self.assertFalse(actx.is_token_current(tok_a1))
        self.assertTrue(actx.is_token_current(tok_b1))
        self.assertGreater(ctx_b1.context_generation, ctx_a1.context_generation)

        # Switch BACK to Account A -> first A token MUST STILL BE FALSE!
        ctx_a2 = actx.bind_account(rec_a['account_uuid'], base_root=self.root)
        tok_a2 = ctx_a2.token()
        self.assertFalse(actx.is_token_current(tok_a1), 'A->B->A MUST NOT resurrect first A token!')
        self.assertFalse(actx.is_token_current(tok_b1))
        self.assertTrue(actx.is_token_current(tok_a2))
        self.assertGreater(ctx_a2.context_generation, ctx_b1.context_generation)

        # Verify persisted generation in accounts.sqlite3 and 10 rapid round-trips produce 10 unique monotonic generations
        seen_gens = {ctx_a1.context_generation, ctx_b1.context_generation, ctx_a2.context_generation}
        prev_gen = ctx_a2.context_generation
        for i in range(10):
            target = rec_b['account_uuid'] if i % 2 == 0 else rec_a['account_uuid']
            c = actx.bind_account(target, base_root=self.root)
            self.assertGreater(c.context_generation, prev_gen)
            self.assertNotIn(c.context_generation, seen_gens)
            seen_gens.add(c.context_generation)
            prev_gen = c.context_generation
            self.assertFalse(actx.is_token_current(tok_a1))

        persisted_a = reg.get_account(rec_a['account_uuid'], base_root=self.root)
        self.assertGreaterEqual(int(persisted_a['context_generation']), prev_gen - 1)

    def test_11_r1_07_mid_migration_crashes_at_every_stage_recover_cleanly(self):
        """R1-07 (P1-01): Fault-injecting failures at copy_db, sanitize_db, write_settings, and reconcile
        leaves ZERO half-baked account records and allows immediate clean retry without duplicating."""
        clean_db = self._clone_official_db('crash_source.sqlite3')
        before_sha = _sha256_file(clean_db)
        mig_root = self.root / 'zxx_crash'
        mig_root.mkdir()

        for fail_stage in ('copy_db', 'sanitize_db', 'write_settings', 'reconcile'):
            def _boom(st, target=fail_stage):
                if st == target:
                    raise RuntimeError(f'simulated_crash_at_{st}')

            with self.assertRaisesRegex(RuntimeError, f'simulated_crash_at_{fail_stage}'):
                mig.migrate_legacy_db(clean_db, base_root=mig_root, display_name='原账号', _fault_hook=_boom)
            # Zero half-baked accounts published in registry!
            self.assertEqual(reg.list_accounts(base_root=mig_root), [], f'Stage {fail_stage} leaked partial account!')
            # Original DB completely untouched
            self.assertEqual(_sha256_file(clean_db), before_sha)

        # Also simulate an uncleaned SIGKILL crash leaving a leftover .staging-* dir & MIGRATING job row
        rcon = reg.open_registry(base_root=mig_root, create=True)
        orphan_dir = mig_root / reg.ACCOUNTS_DATA_DIR_NAME / '.staging-orphan-crash'
        orphan_dir.mkdir(parents=True, exist_ok=True)
        (orphan_dir / 'unified.sqlite3').write_bytes(b'corrupt_partial')
        shash = mig.compute_legacy_source_hash(clean_db)
        try:
            with rcon:
                mig._record_migration_job(
                    rcon, 'mig-sigkill-test', shash, reg.new_account_uuid(), reg.new_account_uuid(),
                    orphan_dir, 'MIGRATING', 'copy_db',
                )
        finally:
            rcon.close()

        # Retry succeeds cleanly, cleans up the orphan staging dir, creates exactly 1 verified account!
        res = mig.migrate_legacy_db(clean_db, base_root=mig_root, display_name='原账号')
        self.assertTrue(res['ok'])
        self.assertFalse(res['already_migrated'])
        self.assertFalse(orphan_dir.exists(), 'Orphan staging dir from SIGKILL must be cleaned on retry!')
        self.assertEqual(len(reg.list_accounts(base_root=mig_root)), 1)
        self.assertEqual(_sha256_file(clean_db), before_sha)

    def test_12_r1_08_migration_preserves_all_31_simulated_and_terminal_task_states(self):
        """R1-08 (P1-02): Migration MUST preserve ALL 31 SIMULATED and all other terminal task records
        (EXPIRED, CANCELLED, etc.) while still cancelling genuinely active non-terminal tasks."""
        clean_db = self._clone_official_db('term_source.sqlite3')
        mig_root = self.root / 'zxx_term'
        mig_root.mkdir()

        before = mig.inspect_legacy_db(clean_db)
        b_dist = before['task_state_distributions']['reply_execution_tasks']
        self.assertEqual(b_dist.get('SIMULATED', 0), 31)
        self.assertEqual(b_dist.get('EXPIRED', 0), 54)
        self.assertEqual(b_dist.get('CANCELLED', 0), 10)

        res = mig.migrate_legacy_db(clean_db, base_root=mig_root, display_name='原账号')
        self.assertTrue(res['ok'])
        rec = res['reconciliation']
        self.assertTrue(rec['ok'])
        self.assertTrue(rec['digest_checks']['terminal_task_states_preserved'])

        a_dist = rec['after_task_distributions']['reply_execution_tasks']
        self.assertEqual(a_dist.get('SIMULATED', 0), 31, 'All 31 SIMULATED historical records MUST be preserved!')
        self.assertEqual(a_dist.get('EXPIRED', 0), 54, 'All 54 EXPIRED historical records MUST be preserved!')
        self.assertEqual(a_dist.get('CANCELLED', 0), 10, 'Historical CANCELLED count MUST remain 10 (0 non-terminal tasks)!')
        self.assertEqual(res['invalidation_stats']['reply_exec_tasks_cancelled'], 0)
        # Meanwhile genuinely active tasks (draft_ready=1, ai_reply_tasks.ready=4) WERE cancelled!
        self.assertEqual(res['invalidation_stats']['draft_jobs_cancelled'], 1)
        self.assertEqual(res['invalidation_stats']['ai_reply_tasks_cancelled'], 4)

    def test_13_p0_01_cross_thread_connection_invalidation_and_rapid_switches(self):
        """P0-01: Connections (and pre-created cursors) opened on a background thread MUST become
        unusable immediately when the main thread switches accounts, across repeated cycles."""
        import threading
        import unified

        rec_a = self._create_verified_account('账号A')
        rec_b = self._create_verified_account('账号B')
        db_a = storage.account_db_path(rec_a['account_uuid'], base_root=self.root, allow_missing=False)
        db_b = storage.account_db_path(rec_b['account_uuid'], base_root=self.root, allow_missing=False)

        tl_a = Timeline(db_a, account_id=rec_a['account_uuid'])
        try:
            tl_a.ingest('跨线程测试', [['a-1', 'other', '跨线程测试', '账号A数据', '10:00']], 'history')
        finally:
            tl_a.db.close()
        tl_b = Timeline(db_b, account_id=rec_b['account_uuid'])
        try:
            tl_b.ingest('跨线程测试', [['b-1', 'other', '跨线程测试', '账号B数据', '10:01']], 'history')
        finally:
            tl_b.db.close()

        actx.bind_account(rec_a['account_uuid'], base_root=self.root)
        opened = threading.Event()
        proceed = threading.Event()
        results = {}

        def _bg_worker():
            con_bg = actx.open_connection(readonly=True)
            cur_bg = con_bg.cursor()
            store_bg = unified.Store(None, '个人', readonly=True)
            results['before_con'] = con_bg.execute('SELECT body FROM events').fetchall()
            results['before_cur'] = cur_bg.execute('SELECT body FROM events').fetchall()
            results['before_store'] = store_bg.db.execute('SELECT body FROM events').fetchall()
            opened.set()
            proceed.wait(timeout=5.0)
            for label, fn in (
                ('after_con', lambda: con_bg.execute('SELECT body FROM events').fetchall()),
                ('after_cur', lambda: cur_bg.execute('SELECT body FROM events').fetchall()),
                ('after_store', lambda: store_bg.db.execute('SELECT body FROM events').fetchall()),
            ):
                try:
                    val = fn()
                    results[label] = ('UNEXPECTED_OK', val)
                except (sqlite3.ProgrammingError, sqlite3.DatabaseError) as exc:
                    results[label] = ('BLOCKED', type(exc).__name__)

        t = threading.Thread(target=_bg_worker, daemon=True)
        t.start()
        self.assertTrue(opened.wait(timeout=5.0))

        # Main thread switches from Account A -> Account B while background thread holds open handles!
        actx.bind_account(rec_b['account_uuid'], base_root=self.root)
        proceed.set()
        t.join(timeout=5.0)

        self.assertEqual(results['before_con'], [('账号A数据',)])
        self.assertEqual(results['before_cur'], [('账号A数据',)])
        self.assertEqual(results['before_store'], [('账号A数据',)])
        self.assertEqual(results['after_con'][0], 'BLOCKED', f'Background connection still readable: {results}')
        self.assertEqual(results['after_cur'][0], 'BLOCKED', f'Background pre-created cursor still readable: {results}')
        self.assertEqual(results['after_store'][0], 'BLOCKED', f'Background Store connection still readable: {results}')

        # Continuous cross-thread read & switch stress (10 consecutive switches A <-> B)
        for i in range(10):
            target = rec_a if i % 2 == 0 else rec_b
            expected_body = '账号A数据' if i % 2 == 0 else '账号B数据'
            actx.bind_account(target['account_uuid'], base_root=self.root)
            ev_open = threading.Event()
            ev_go = threading.Event()
            out_i = {}

            def _worker(e1=ev_open, e2=ev_go, o=out_i):
                c = actx.open_connection(readonly=True)
                o['pre'] = c.execute('SELECT body FROM events').fetchone()[0]
                e1.set()
                e2.wait(timeout=5.0)
                try:
                    c.execute('SELECT body FROM events').fetchone()
                    o['post'] = 'STILL_OPEN'
                except (sqlite3.ProgrammingError, sqlite3.DatabaseError):
                    o['post'] = 'CLOSED'

            th = threading.Thread(target=_worker, daemon=True)
            th.start()
            self.assertTrue(ev_open.wait(timeout=5.0))
            nxt = rec_b if i % 2 == 0 else rec_a
            actx.bind_account(nxt['account_uuid'], base_root=self.root)
            ev_go.set()
            th.join(timeout=5.0)
            self.assertEqual(out_i['pre'], expected_body)
            self.assertEqual(out_i['post'], 'CLOSED')

    def test_14_p0_01_unclosable_cross_thread_connection_triggers_safe_pause(self):
        """P0-01: When a tracked cross-thread connection cannot be closed, switch MUST NOT swallow
        the error or declare success — it MUST raise ConnectionCloseError and pause accounts safely."""
        import threading

        rec_a = self._create_verified_account('账号A')
        rec_b = self._create_verified_account('账号B')
        db_a = storage.account_db_path(rec_a['account_uuid'], base_root=self.root, allow_missing=False)

        actx.bind_account(rec_a['account_uuid'], base_root=self.root)
        ready = threading.Event()
        cleanup = threading.Event()
        raw_holder = {}

        def _bg_raw():
            # Raw default check_same_thread=True connection created on a background thread cannot be closed from main thread!
            raw = sqlite3.connect(str(db_a))
            raw_holder['con'] = raw
            actx.register_connection(raw, account_uuid=rec_a['account_uuid'])
            ready.set()
            cleanup.wait(timeout=5.0)
            raw.close()
            actx.unregister_connection(raw)

        th = threading.Thread(target=_bg_raw, daemon=True)
        th.start()
        self.assertTrue(ready.wait(timeout=5.0))

        try:
            with self.assertRaises(actx.ConnectionCloseError) as cm:
                actx.bind_account(rec_b['account_uuid'], base_root=self.root)
            self.assertTrue(cm.exception.failures, 'Close failure details must be reported, never swallowed!')
            # Switch MUST NOT have declared success: active context cleared & accounts placed into PAUSED!
            self.assertIsNone(actx.current_context())
            self.assertEqual(reg.get_account(rec_a['account_uuid'], base_root=self.root)['account_status'], 'PAUSED')
            self.assertEqual(reg.get_account(rec_b['account_uuid'], base_root=self.root)['account_status'], 'PAUSED')
            self.assertGreaterEqual(actx.tracked_connection_count(), 1, 'Unclosed handle must remain tracked!')
        finally:
            cleanup.set()
            th.join(timeout=5.0)

    def test_15_p0_02_explicit_db_entrypoint_rejects_readonly_archive_writes(self):
        """P0-02: open_and_verify_explicit_db() MUST strictly block writable connections on readonly
        historical archives and PAUSED/UNVERIFIED accounts, both with and without base_root."""
        clean_db = self._clone_official_db('explicit_ro_source.sqlite3')
        mig_root = self.root / 'zxx_exp_ro'
        mig_root.mkdir()
        res = mig.migrate_legacy_db(clean_db, base_root=mig_root, display_name='原账号')
        auid = res['account_uuid']
        mig_dbp = res['migrated_db_path']

        # Writable open via explicit DB entrypoint MUST fail WITH and WITHOUT base_root!
        with self.assertRaises(guard.AccountReadOnlyError):
            storage.open_and_verify_explicit_db(mig_dbp, auid, readonly=False, base_root=mig_root)
        with self.assertRaises(guard.AccountReadOnlyError):
            storage.open_and_verify_explicit_db(mig_dbp, auid, readonly=False)

        # Also verify a non-legacy PAUSED/UNVERIFIED account is blocked via open_and_verify_explicit_db!
        rec_u = reg.create_account('待核实账号', account_status='UNVERIFIED', identity_status='unconfirmed', base_root=mig_root)
        storage.init_account_storage(rec_u['account_uuid'], storage_uuid=rec_u['storage_uuid'], base_root=mig_root)
        u_dbp = storage.account_db_path(rec_u['account_uuid'], base_root=mig_root, allow_missing=False)
        with self.assertRaises(guard.AccountReadOnlyError):
            storage.open_and_verify_explicit_db(u_dbp, rec_u['account_uuid'], readonly=False)
        with self.assertRaises(guard.AccountReadOnlyError):
            storage.open_and_verify_explicit_db(u_dbp, rec_u['account_uuid'], readonly=False, base_root=mig_root)

        # Read-only explicit open succeeds and blocks SQL writes at engine level!
        ro = storage.open_and_verify_explicit_db(mig_dbp, auid, readonly=True)
        try:
            self.assertEqual(ro.execute('SELECT count(*) FROM events').fetchone()[0], 488)
            with self.assertRaises(sqlite3.OperationalError):
                ro.execute("DELETE FROM events WHERE id=-1")
        finally:
            ro.close()

    def test_16_p1_01_hard_crash_after_promote_before_commit_recovers_1_to_1(self):
        """P1-01: Hard interruption AFTER os.rename(staging->final) and BEFORE accounts INSERT commit
        MUST recover and adopt the promoted DB on retry — producing EXACTLY 1 registered account and
        EXACTLY 1 valid database directory on disk (1:1 consistency), preserving all 488 events & 31 SIMULATED."""
        class _SimulatedPowerLoss(BaseException):
            pass

        clean_db = self._clone_official_db('promote_crash_source.sqlite3')
        before_sha = _sha256_file(clean_db)
        mig_root = self.root / 'zxx_promote_crash'
        mig_root.mkdir()

        def _crash_after_promote(st):
            if st == 'after_promote_before_commit':
                raise _SimulatedPowerLoss('power_loss_after_rename_before_commit')

        with self.assertRaises(_SimulatedPowerLoss):
            mig.migrate_legacy_db(clean_db, base_root=mig_root, display_name='原账号', _fault_hook=_crash_after_promote)

        # Confirm pre-recovery broken state: 0 registered accounts, 1 promoted dir already on disk!
        self.assertEqual(reg.list_accounts(base_root=mig_root), [])
        pre_audit = mig.audit_registry_storage_consistency(base_root=mig_root)
        self.assertFalse(pre_audit['ok'])
        self.assertEqual(pre_audit['registered_count'], 0)
        self.assertEqual(pre_audit['disk_account_dir_count'], 1)
        promoted_suid = pre_audit['unregistered_dirs'][0]

        # Retry migration -> MUST adopt & commit that exact promoted DB instead of creating a 2nd DB!
        res = mig.migrate_legacy_db(clean_db, base_root=mig_root, display_name='原账号')
        self.assertTrue(res['ok'])
        self.assertTrue(res.get('recovered_from_interrupted_commit'))
        self.assertEqual(res['storage_uuid'], promoted_suid)

        # Verify strict 1:1 correspondence between registered accounts and disk databases!
        post_audit = mig.audit_registry_storage_consistency(base_root=mig_root)
        self.assertTrue(post_audit['ok'], f'Registry-storage mismatch after recovery: {post_audit}')
        self.assertEqual(post_audit['registered_count'], 1)
        self.assertEqual(post_audit['disk_account_dir_count'], 1)
        self.assertEqual(post_audit['unregistered_dirs'], [])
        self.assertEqual(post_audit['staging_leftovers'], [])

        # Verify all 488 events + all 31 SIMULATED records intact & original source DB untouched
        ver = mig.verify_migrated_account(res['account_uuid'], legacy_db_path=clean_db, base_root=mig_root)
        self.assertTrue(ver['ok'])
        self.assertEqual(ver['reconciliation']['after_task_distributions']['reply_execution_tasks']['SIMULATED'], 31)
        self.assertEqual(_sha256_file(clean_db), before_sha)

    def test_17_p1_01_refuses_to_delete_unverified_orphan_directory(self):
        """P1-01: Recovery MUST NEVER delete an unregistered directory whose DB ownership cannot be verified."""
        clean_db = self._clone_official_db('unverified_orphan_source.sqlite3')
        mig_root = self.root / 'zxx_unverified_orphan'
        mig_root.mkdir()
        rcon = reg.open_registry(base_root=mig_root, create=True)
        auid = reg.new_account_uuid()
        unverified_dir = mig_root / reg.ACCOUNTS_DATA_DIR_NAME / auid
        unverified_dir.mkdir(parents=True, exist_ok=True)
        sentinel = unverified_dir / 'unknown_user_data.txt'
        sentinel.write_text('keep_me', encoding='utf-8')
        shash = mig.compute_legacy_source_hash(clean_db)
        try:
            with rcon:
                mig._record_migration_job(
                    rcon, 'mig-unverified-orphan', shash, auid, auid, unverified_dir,
                    'MIGRATING', 'promoted_pending_commit',
                )
        finally:
            rcon.close()

        with self.assertRaisesRegex(RuntimeError, '拒绝自动删除'):
            mig.migrate_legacy_db(clean_db, base_root=mig_root, display_name='原账号')
        self.assertTrue(sentinel.is_file(), 'Unverified directory MUST NOT be deleted!')


class TestRound2SwitchGuardAndFailClosed(unittest.TestCase):
    """Round 2 (Phases 5-7) verification: identity verification, safe 15-step switching,
    late async result fencing, mid-switch crash recovery, RESTRICTED isolation, global stop,
    50x switch stress, default-free business queries, and fail-closed _eval_decision_gate (T19)."""

    def setUp(self):
        import account_switch as asw
        self._td = tempfile.TemporaryDirectory(prefix='xinjian_r2_iso_')
        self.root = Path(self._td.name)
        asw.release_app_run_session_lease()
        actx.invalidate_and_clear(reason='r2_setup', raise_on_error=False)

    def tearDown(self):
        import account_switch as asw
        asw.release_app_run_session_lease()
        actx.invalidate_and_clear(reason='r2_teardown', raise_on_error=False)
        self._td.cleanup()

    def _make_account(self, name, *, platform_ref=None, status='VERIFIED', id_status='verified'):
        rec = reg.create_account(
            name,
            platform='dingtalk',
            platform_identity_ref=platform_ref,
            identity_status=id_status,
            account_status=status,
            base_root=self.root,
        )
        storage.init_account_storage(rec['account_uuid'], storage_uuid=rec['storage_uuid'], base_root=self.root)
        return rec

    def _ev_for(self, ref):
        return {
            'evidence_kind': 'platform_stable_id',
            'platform_identity_ref': ref,
            'platform_authorized': True,
            'captured_at_ts': time.time(),
            'collection_complete': True,
            'truncated': False,
        }

    def test_18_t13_identity_verification_rejects_weak_evidence_and_credentials(self):
        """Task 5.1 & T13: Rejects nickname/avatar/company/shared_contacts/shared_groups/pid/last_login;
        unverified new account NEVER auto-binds to old DB."""
        rec_a = self._make_account('账号A', platform_ref='dt-stable-ref-A')
        rec_b = self._make_account('账号B', platform_ref=None, status='UNVERIFIED', id_status='unconfirmed')

        for weak in ('nickname', 'avatar', 'company', 'shared_contacts', 'shared_groups', 'pid', 'last_login_record', 'manual_profile_pick'):
            ev = guard.evaluate_platform_identity_evidence(rec_a, {'evidence_kind': weak, 'platform_identity_ref': 'dt-stable-ref-A'})
            self.assertFalse(ev['verified'], f'Weak evidence {weak} MUST NOT verify identity!')
            self.assertEqual(ev['account_status'], 'UNVERIFIED')

        # Credential fields MUST be rejected
        for cred_key in ('password', 'sms_code', 'cookie', 'auth_token'):
            with self.assertRaises(guard.AccountGuardError):
                guard.evaluate_platform_identity_evidence(rec_a, {cred_key: 'secret-val'})

        # Mismatched stable ref -> PAUSED / mismatch
        mis = guard.evaluate_platform_identity_evidence(rec_a, self._ev_for('dt-stable-ref-WRONG'))
        self.assertFalse(mis['verified'])
        self.assertEqual(mis['identity_status'], 'mismatch')
        self.assertEqual(mis['account_status'], 'PAUSED')

        # T13: Unverified new Account B switches into UNVERIFIED readonly mode & NEVER binds to Account A's DB!
        import account_switch as asw
        sw_b = asw.switch_account(rec_b['account_uuid'], platform_evidence=None, allow_unverified_readonly=True, base_root=self.root)
        self.assertTrue(sw_b['ok'])
        self.assertEqual(sw_b['account_status'], 'UNVERIFIED')
        self.assertEqual(sw_b['identity_status'], 'unconfirmed')
        self.assertNotEqual(
            Path(sw_b['context']['db_path']).resolve(),
            storage.account_db_path(rec_a['account_uuid'], base_root=self.root, allow_missing=False).resolve(),
        )
        with self.assertRaises(guard.AccountReadOnlyError):
            actx.open_connection(readonly=False)

    def test_19_t07_t08_t09_switch_revokes_auth_freezes_drafts_and_discards_late_ai(self):
        """T07, T08, T09: Switching A -> B revokes A's pending auth/grants, freezes drafts,
        ensures B sees ZERO of A's drafts, and discards A's late-arriving AI result."""
        import account_switch as asw
        import inbox_pipeline as inbox
        import real_send_executor as RSE

        rec_a = self._make_account('账号A', platform_ref='dt-ref-A')
        rec_b = self._make_account('账号B', platform_ref='dt-ref-B')
        db_a = storage.account_db_path(rec_a['account_uuid'], base_root=self.root, allow_missing=False)
        db_b = storage.account_db_path(rec_b['account_uuid'], base_root=self.root, allow_missing=False)

        tl_a = Timeline(db_a, account_id=rec_a['account_uuid'])
        try:
            tl_a.ingest('客户甲', [['a-1', 'other', '客户甲', 'A账号待审核来信', '10:00']], 'history')
            inbox.install(tl_a.db)
            RSE.install_phase5_tables(tl_a.db)
            with tl_a.db:
                tl_a.db.execute(
                    "INSERT INTO inbox_draft_jobs VALUES(1, 1, '[1]', 'current', ?, 'draft_ready', NULL, 'draft-A-1', ?, 1.0)",
                    (time.time(), time.time()),
                )
                tl_a.db.execute(
                    """INSERT INTO real_send_authorizations(
                        confirmation_id, platform, account_id, room_id, room_kind, mode,
                        body_hash, body_len, boot_session_id, confirmed_by, confirmed_at_ts, expires_at_ts, status
                    ) VALUES('conf-A-pending','dingtalk',?,1,'direct','manual_confirmed','h',5,'b1','user',?,?, 'pending')""",
                    (rec_a['account_uuid'], time.time(), time.time() + 120),
                )
                tl_a.db.execute(
                    "CREATE TABLE IF NOT EXISTS ack_grants(room INTEGER PRIMARY KEY, person INTEGER NOT NULL, grant_id TEXT UNIQUE NOT NULL, boot TEXT NOT NULL, version INTEGER NOT NULL, epoch REAL NOT NULL, floor INTEGER NOT NULL, granted REAL NOT NULL, expires REAL NOT NULL)"
                )
                tl_a.db.execute(
                    "INSERT INTO ack_grants VALUES(1, 2, 'grant-A-1', 'b1', 1, 1.0, 1, ?, ?)",
                    (time.time(), time.time() + 3600),
                )
        finally:
            tl_a.db.close()

        # Enter Account A and capture async task fence BEFORE AI finishes
        sw_a = asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)
        self.assertTrue(sw_a['ok'])
        fence_a = asw.capture_task_fence(require_verified=True)
        canceller_called = {'n': 0}
        def _cancel_cb(reason):
            canceller_called['n'] += 1
        asw.register_inflight_canceller(_cancel_cb)

        try:
            # Switch A -> B while A's AI request is still in-flight!
            sw_b = asw.switch_account(rec_b['account_uuid'], platform_evidence=self._ev_for('dt-ref-B'), base_root=self.root)
            self.assertTrue(sw_b['ok'])
            self.assertEqual(canceller_called['n'], 1)
            self.assertFalse(sw_b['real_send_enabled'])

            # T07: Account A's late AI response arrives now -> MUST be discarded & NEVER write to B!
            b_writes = []
            res_late = asw.commit_fenced_result(
                fence_a,
                on_valid=lambda: b_writes.append('LEAKED_TO_B'),
                base_root=self.root,
            )
            self.assertFalse(res_late['ok'])
            self.assertTrue(res_late['discarded'])
            self.assertEqual(b_writes, [])

            # T08: Account B's DB has ZERO drafts from Account A!
            con_b = actx.open_connection(readonly=True)
            has_jobs_b = con_b.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_draft_jobs'").fetchone()
            if has_jobs_b:
                self.assertEqual(con_b.execute('SELECT count(*) FROM inbox_draft_jobs').fetchone()[0], 0)
            self.assertEqual(con_b.execute('SELECT count(*) FROM events').fetchone()[0], 0)

            # T09: Account A's pending auth & ack_grant & draft_ready job were ALL invalidated/frozen!
            con_a_ro = storage.open_account_db(rec_a['account_uuid'], readonly=True, base_root=self.root)
            try:
                self.assertEqual(
                    con_a_ro.execute("SELECT status FROM real_send_authorizations WHERE confirmation_id='conf-A-pending'").fetchone()[0],
                    'invalidated',
                )
                self.assertEqual(con_a_ro.execute('SELECT expires FROM ack_grants WHERE room=1').fetchone()[0], 0)
                self.assertEqual(con_a_ro.execute('SELECT status FROM inbox_draft_jobs WHERE tail=1').fetchone()[0], 'frozen_switched')
            finally:
                con_a_ro.close()
        finally:
            asw.unregister_inflight_canceller(_cancel_cb)

    def test_20_t10_and_t21_mid_switch_crash_and_restart_recovery(self):
        """T10 & T21: Mid-switch hard crash leaves system recoverable into safe PAUSED state;
        normal workbench restart NEVER auto-restores old account business authorizations."""
        import account_switch as asw

        class _HardCrash(BaseException):
            pass

        rec_a = self._make_account('账号A', platform_ref='dt-ref-A')
        rec_b = self._make_account('账号B', platform_ref='dt-ref-B')
        asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)

        # Simulate hard crash right after entering SWITCHING
        def _crash(stage):
            if stage == 'entered_switching':
                raise _HardCrash('process_killed_mid_switch')

        with self.assertRaises(_HardCrash):
            asw.switch_account(rec_b['account_uuid'], platform_evidence=self._ev_for('dt-ref-B'), base_root=self.root, _fault_hook=_crash)

        self.assertEqual(reg.get_account(rec_a['account_uuid'], base_root=self.root)['account_status'], 'SWITCHING')
        self.assertTrue(bool(reg.get_registry_state('active_switch_txn', '', base_root=self.root)))

        # T10: Startup recovery detects interrupted switch -> moves BOTH accounts safely to PAUSED!
        recov = asw.recover_on_restart(base_root=self.root)
        self.assertTrue(recov['ok'])
        self.assertTrue(recov['interrupted_switch_recovered'])
        self.assertIsNone(actx.current_context())
        self.assertEqual(reg.get_account(rec_a['account_uuid'], base_root=self.root)['account_status'], 'PAUSED')
        self.assertEqual(reg.get_account(rec_b['account_uuid'], base_root=self.root)['account_status'], 'PAUSED')
        self.assertEqual(reg.get_registry_state('active_switch_txn', '', base_root=self.root), '')

        # T21: Re-verify A, then simulate clean workbench restart -> A's business auth is NOT auto-restored!
        sw_a2 = asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)
        self.assertEqual(sw_a2['account_status'], 'VERIFIED')
        auth_v_before = reg.get_account(rec_a['account_uuid'], base_root=self.root)['authorization_version']
        recov2 = asw.recover_on_restart(revoke_business_authorizations=True, base_root=self.root)
        self.assertTrue(recov2['ok'])
        self.assertIsNone(actx.current_context())
        rec_a_after = reg.get_account(rec_a['account_uuid'], base_root=self.root)
        self.assertEqual(rec_a_after['account_status'], 'PAUSED')
        self.assertGreater(rec_a_after['authorization_version'], auth_v_before)

    def test_21_t14_restricted_account_frozen_and_cannot_transfer_tasks(self):
        """T14: RESTRICTED account freezes tasks, preserves history, never auto-switches,
        never auto-clears on restart, and forbids transferring tasks to another account."""
        import account_switch as asw

        rec_a = self._make_account('账号A', platform_ref='dt-ref-A')
        rec_b = self._make_account('账号B', platform_ref='dt-ref-B')
        db_a = storage.account_db_path(rec_a['account_uuid'], base_root=self.root, allow_missing=False)
        tl_a = Timeline(db_a, account_id=rec_a['account_uuid'])
        try:
            tl_a.ingest('王客户', [['r-1', 'other', '王客户', '重要历史记录必须保留', '09:30']], 'history')
        finally:
            tl_a.db.close()

        asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)
        mres = asw.mark_account_restricted(rec_a['account_uuid'], reason='platform_account_restricted', base_root=self.root)
        self.assertTrue(mres['ok'])
        self.assertFalse(mres['auto_switched'])
        self.assertEqual(mres['tasks_transferred'], 0)
        self.assertIsNone(actx.current_context())
        self.assertEqual(reg.get_account(rec_a['account_uuid'], base_root=self.root)['account_status'], 'RESTRICTED')

        # Restart MUST NOT auto-clear RESTRICTED!
        asw.recover_on_restart(base_root=self.root)
        self.assertEqual(reg.get_account(rec_a['account_uuid'], base_root=self.root)['account_status'], 'RESTRICTED')

        # Task transfer from RESTRICTED Account A to Account B MUST be strictly blocked!
        with self.assertRaises(guard.AccountNotOperableError):
            guard.assert_no_restricted_task_transfer(rec_a['account_uuid'], rec_b['account_uuid'], base_root=self.root)

        # Active switch into RESTRICTED account is blocked; history remains intact read-only!
        with self.assertRaises(guard.AccountNotOperableError):
            asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), allow_restricted_readonly=False, base_root=self.root)
        ro_a = storage.open_account_db(rec_a['account_uuid'], readonly=True, base_root=self.root)
        try:
            self.assertEqual(ro_a.execute('SELECT body FROM events').fetchone()[0], '重要历史记录必须保留')
        finally:
            ro_a.close()

    def test_22_t15_global_emergency_stop_persists_across_account_switches(self):
        """T15 (Task 7.1): Global emergency stop survives switching A -> B and is reflected in
        real_send_executor & reply_policy on Account B."""
        import account_switch as asw
        import real_send_executor as RSE
        import reply_policy as rp

        rec_a = self._make_account('账号A', platform_ref='dt-ref-A')
        rec_b = self._make_account('账号B', platform_ref='dt-ref-B')
        asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)

        stop_res = asw.trigger_global_safety_stop('紧急风险止损', base_root=self.root)
        self.assertTrue(stop_res['ok'])
        self.assertTrue(asw.is_global_safety_stopped(base_root=self.root))

        # Switch to Account B -> global emergency stop MUST remain ACTIVE!
        sw_b = asw.switch_account(rec_b['account_uuid'], platform_evidence=self._ev_for('dt-ref-B'), base_root=self.root)
        self.assertTrue(sw_b['ok'])
        self.assertTrue(sw_b['global_emergency_stop']['active'])
        self.assertTrue(asw.is_global_safety_stopped(base_root=self.root))

        con_b = actx.open_connection(readonly=True)
        rpol_b = RSE.get_real_send_policy(con_b)
        gpol_b = rp.get_global_execution_policy(con_b)
        self.assertTrue(rpol_b['real_send_emergency_stop'])
        self.assertFalse(rpol_b['real_manual_send_enabled'])
        self.assertTrue(gpol_b['emergency_stop_active'])
        # Account-level clear MUST NOT bypass global emergency stop!
        con_b_rw = storage.open_account_db(rec_b['account_uuid'], readonly=False, maintenance=True, base_root=self.root)
        try:
            clr = RSE.clear_real_send_emergency_stop(con_b_rw)
            self.assertFalse(clr['ok'])
            self.assertEqual(clr['error_code'], 'global_emergency_stop_active')
        finally:
            con_b_rw.close()

    def test_23_t16_50_consecutive_switches_zero_leaks_and_zero_lingering_connections(self):
        """T16: 50 consecutive switches between Account A and Account B with active queries:
        zero data mix-ups, zero lingering connections, strictly monotonic generations."""
        import account_switch as asw

        rec_a = self._make_account('账号A', platform_ref='dt-ref-A')
        rec_b = self._make_account('账号B', platform_ref='dt-ref-B')
        db_a = storage.account_db_path(rec_a['account_uuid'], base_root=self.root, allow_missing=False)
        db_b = storage.account_db_path(rec_b['account_uuid'], base_root=self.root, allow_missing=False)

        for dbp, auid, text in ((db_a, rec_a['account_uuid'], 'ONLY_A_MSG'), (db_b, rec_b['account_uuid'], 'ONLY_B_MSG')):
            tl = Timeline(dbp, account_id=auid)
            try:
                tl.ingest('共同联系名', [[f'k-{auid[:4]}', 'other', '共同联系名', text, '12:00']], 'history')
            finally:
                tl.db.close()

        prev_gen = 0
        old_cons = []
        for i in range(50):
            is_a = (i % 2 == 0)
            rec = rec_a if is_a else rec_b
            ref = 'dt-ref-A' if is_a else 'dt-ref-B'
            want = 'ONLY_A_MSG' if is_a else 'ONLY_B_MSG'
            res = asw.switch_account(rec['account_uuid'], platform_evidence=self._ev_for(ref), base_root=self.root)
            self.assertTrue(res['ok'])
            self.assertGreater(res['context']['context_generation'], prev_gen)
            prev_gen = res['context']['context_generation']
            self.assertEqual(actx.tracked_connection_count(), 0, 'Previous connections must be closed before new bind!')
            c = actx.open_connection(readonly=True)
            self.assertEqual(c.execute('SELECT body FROM events').fetchone()[0], want)
            old_cons.append(c)

        # Every single connection from iterations 0..48 MUST be closed!
        for c in old_cons[:-1]:
            with self.assertRaises(sqlite3.ProgrammingError):
                c.execute('SELECT 1')

    def test_24_t19_eval_decision_gate_exception_fail_closed_zero_cloud_calls(self):
        """T19 (Task 7.3): When risk/decision module throws an exception, _eval_decision_gate()
        MUST fail closed (UNKNOWN, allow_cloud_analysis=False, allow_auto_send=False,
        require_manual_review=True) and generate_reply_draft() MUST make ZERO cloud/network calls."""
        from unittest.mock import patch
        import account_switch as asw
        import ai_assistant as ai
        import decision_engine as de

        rec_a = self._make_account('账号A', platform_ref='dt-ref-A')
        asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)
        db_a = storage.account_db_path(rec_a['account_uuid'], base_root=self.root, allow_missing=False)
        tl = Timeline(db_a, account_id=rec_a['account_uuid'])
        try:
            tl.ingest('客户乙', [['e-1', 'other', '客户乙', '请问这个方案报价多少？', '14:00']], 'history')
            rid = tl.db.execute("SELECT id FROM conversations WHERE title='客户乙'").fetchone()[0]
            cloud_calls = {'n': 0}

            def _fake_transport(*args, **kwargs):
                cloud_calls['n'] += 1
                raise AssertionError('MUST NOT call cloud AI when decision gate fails!')

            with patch.object(de, 'evaluate_ai_execution_gate', side_effect=RuntimeError('simulated_risk_engine_crash')):
                gate = ai._eval_decision_gate(tl.db, rid, for_cloud=True)
                self.assertFalse(gate['ok'])
                self.assertTrue(gate['blocked'])
                self.assertTrue(gate['block_cloud'])
                self.assertEqual(gate['risk_level'], 'UNKNOWN')
                self.assertEqual(gate['decision_status'], 'DECISION_FAILED')
                self.assertFalse(gate['allow_cloud_analysis'])
                self.assertFalse(gate['allow_draft'])
                self.assertFalse(gate['allow_auto_send'])
                self.assertTrue(gate['require_manual_review'])

                res = ai.analyze_and_draft(
                    tl.db, rid, use_mock=False, transport_fn=_fake_transport,
                    enforce_decision_gate=True,
                )
                self.assertFalse(res['ok'])
                self.assertFalse(res['api_called'])
                self.assertEqual(res['error_code'], 'decision_gate_exception')
                self.assertEqual(res['risk_level'], 'UNKNOWN')
                self.assertTrue(res['require_manual_review'])
                self.assertFalse(res['allow_cloud_analysis'])
                self.assertFalse(res['allow_auto_send'])
                self.assertEqual(cloud_calls['n'], 0, 'ZERO cloud/network calls permitted on risk engine failure!')
        finally:
            tl.db.close()

    def test_25_t22_and_phase6_same_model_isolated_context_and_zero_default_dependency(self):
        """T22 & Phase 6: Two accounts sharing the same AI model keep 100% isolated AI context,
        policies, identity_policy candidates, group rules, and ledger with zero 'default' dependency."""
        import account_switch as asw
        import ai_assistant as ai
        import group_rules as gr
        import identity_policy as ipol
        import message_ledger as ml
        import real_send_executor as RSE
        import reply_policy as rp

        rec_a = self._make_account('账号A', platform_ref='dt-ref-A')
        rec_b = self._make_account('账号B', platform_ref='dt-ref-B')
        db_a = storage.account_db_path(rec_a['account_uuid'], base_root=self.root, allow_missing=False)
        db_b = storage.account_db_path(rec_b['account_uuid'], base_root=self.root, allow_missing=False)

        tl_a = Timeline(db_a, account_id=rec_a['account_uuid'])
        tl_b = Timeline(db_b, account_id=rec_b['account_uuid'])
        try:
            tl_a.ingest('张同姓', [['a1', 'other', '张同姓', '账号A机密项目X进度', '10:00']], 'history')
            tl_b.ingest('张同姓', [['b1', 'other', '张同姓', '账号B普通日程安排', '10:05']], 'history')

            # Phase 6: All refactored modules resolve each DB's exact UUID without passing 'default'
            self.assertEqual(guard.resolve_db_account_id(tl_a.db), rec_a['account_uuid'])
            self.assertEqual(guard.resolve_db_account_id(tl_b.db), rec_b['account_uuid'])
            self.assertEqual(len(ipol.candidate_rows(tl_a.db, name='张同姓')), 1)
            self.assertEqual(len(ipol.candidate_rows(tl_b.db, name='张同姓')), 1)

            # Bind Account A before formal ledger write (P0-03 lifecycle enforcement)
            asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)
            tl_a_active = Timeline(db_a, account_id=rec_a['account_uuid'])
            try:
                ml.upsert_ledger_entry(tl_a_active.db, room_id=1, tail_event_id=1, terminal_state='待人工审核')
                led_acct = tl_a_active.db.execute('SELECT account_id FROM message_processing_ledger WHERE tail_event_id=1').fetchone()[0]
                self.assertEqual(led_acct, rec_a['account_uuid'])
                self.assertIsInstance(RSE.get_real_send_policy(tl_a_active.db), dict)
                self.assertIsInstance(gr.group_status_map(tl_a_active.db), dict)
                b_a = ai.build_unified_context(tl_a_active.db, 1, desensitize=False)
                self.assertEqual(guard.check_no_default_account_leak(tl_a_active.db), {})
            finally:
                tl_a_active.db.close()

            asw.switch_account(rec_b['account_uuid'], platform_evidence=self._ev_for('dt-ref-B'), base_root=self.root)
            tl_b_active = Timeline(db_b, account_id=rec_b['account_uuid'])
            try:
                self.assertIsInstance(rp.get_global_execution_policy(tl_b_active.db), dict)
                b_b = ai.build_unified_context(tl_b_active.db, 1, desensitize=False)
                self.assertEqual(guard.check_no_default_account_leak(tl_b_active.db), {})
            finally:
                tl_b_active.db.close()

            # T22: Both accounts using the same model name produce 100% isolated AI context bundles!
            txt_a = json.dumps(b_a, ensure_ascii=False)
            txt_b = json.dumps(b_b, ensure_ascii=False)
            self.assertIn('账号A机密项目X进度', txt_a)
            self.assertNotIn('账号B普通日程安排', txt_a)
            self.assertIn('账号B普通日程安排', txt_b)
            self.assertNotIn('账号A机密项目X进度', txt_b)
        finally:
            try:
                tl_a.db.close()
            except Exception:
                pass
            try:
                tl_b.db.close()
            except Exception:
                pass

    def test_26_t12_external_disk_disconnect_and_reconnect_requires_reverify(self):
        """T12: When external disk disconnects mid-session, storage guard MUST fail with
        StorageUnavailableError (never creating a local fallback DB), and when the disk
        reconnects, active execution MUST require re-verification rather than silently resuming."""
        import account_switch as asw

        # Use a dedicated sub-root to simulate removable external volume mount point
        vol_root = self.root / 'mock_zxx_vol'
        vol_root.mkdir(parents=True, exist_ok=True)
        rec_a = reg.create_account(
            '账号A',
            platform='dingtalk',
            platform_identity_ref='dt-ref-A',
            identity_status='verified',
            account_status='VERIFIED',
            base_root=vol_root,
        )
        storage.init_account_storage(rec_a['account_uuid'], storage_uuid=rec_a['storage_uuid'], base_root=vol_root)
        sw = asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=vol_root)
        self.assertTrue(sw['ok'])
        self.assertEqual(actx.require_context().account_uuid, rec_a['account_uuid'])

        # Simulate sudden external disk disconnect by renaming the mount directory away
        unmounted = self.root / 'mock_zxx_vol_unmounted'
        vol_root.rename(unmounted)
        try:
            with self.assertRaises(reg.StorageUnavailableError):
                storage.account_db_path(rec_a['account_uuid'], base_root=vol_root, allow_missing=False)
            with self.assertRaises(reg.StorageUnavailableError):
                storage.open_account_db(rec_a['account_uuid'], readonly=True, base_root=vol_root)
            # No local fallback DB may be created at vol_root!
            self.assertFalse(vol_root.exists())
        finally:
            # Simulate disk reconnect
            unmounted.rename(vol_root)

        # After reconnect + restart/recovery, account MUST be PAUSED and require fresh identity confirmation
        recov = asw.recover_on_restart(revoke_business_authorizations=True, base_root=vol_root)
        self.assertTrue(recov['ok'])
        self.assertIsNone(actx.current_context())
        self.assertEqual(reg.get_account(rec_a['account_uuid'], base_root=vol_root)['account_status'], 'PAUSED')
        # Re-entering without verified platform evidence stays UNVERIFIED & strictly read-only (not silently VERIFIED)
        sw_no_ev = asw.switch_account(rec_a['account_uuid'], platform_evidence={}, allow_unverified_readonly=True, base_root=vol_root)
        self.assertTrue(sw_no_ev['ok'])
        self.assertEqual(sw_no_ev['account_status'], 'UNVERIFIED')
        self.assertFalse(sw_no_ev['real_send_enabled'])
        with self.assertRaises(guard.AccountReadOnlyError):
            actx.open_connection(readonly=False)

    def test_27_p0_01_disk_disconnect_and_reconnect_without_restart_invalidates_old_fences(self):
        """P0-01: Disconnecting external disk immediately invalidates runtime context, closes open
        connections, cancels in-flight ops, and reconnecting WITHOUT calling recover_on_restart()
        MUST keep the account PAUSED and prevent old task fences/callbacks from ever resurrecting."""
        import account_switch as asw

        vol_root = self.root / 'mock_zxx_norestart'
        vol_root.mkdir(parents=True, exist_ok=True)
        rec_a = reg.create_account(
            '账号A',
            platform='dingtalk',
            platform_identity_ref='dt-ref-A',
            identity_status='verified',
            account_status='VERIFIED',
            base_root=vol_root,
        )
        storage.init_account_storage(rec_a['account_uuid'], storage_uuid=rec_a['storage_uuid'], base_root=vol_root)
        asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=vol_root)

        fence_a = asw.capture_task_fence()
        gen_before = fence_a['context_generation']
        auth_before = fence_a['authorization_version']
        con_a = actx.open_connection(readonly=True)
        cancelled = {'n': 0}

        def _canc(_why=''):
            cancelled['n'] += 1

        asw.register_inflight_canceller(_canc)
        late_ran = {'n': 0}

        def _late_cb():
            late_ran['n'] += 1
            return 'SHOULD_NEVER_RUN'

        unmounted = self.root / 'mock_zxx_norestart_unmounted'
        try:
            # 1) Disconnect external disk
            vol_root.rename(unmounted)
            # First detection of unavailable storage MUST immediately invalidate active context & handles!
            with self.assertRaises(reg.StorageUnavailableError):
                storage.open_account_db(rec_a['account_uuid'], readonly=True, base_root=vol_root)

            self.assertIsNone(actx.current_context(), 'Active context MUST be cleared immediately on disconnect!')
            self.assertGreaterEqual(cancelled['n'], 1, 'In-flight cancellers MUST fire immediately on disconnect!')
            with self.assertRaises(sqlite3.ProgrammingError):
                con_a.execute('SELECT 1')

            # Late callback during disconnect MUST be discarded
            ok_disc, why_disc = asw.is_fence_valid(fence_a, base_root=vol_root)
            self.assertFalse(ok_disc)
            self.assertEqual(why_disc, 'storage_unavailable')
            res_disc = asw.commit_fenced_result(fence_a, _late_cb, base_root=vol_root)
            self.assertTrue(res_disc['discarded'])
            self.assertEqual(late_ran['n'], 0)

            # 2) Reconnect external disk WITHOUT calling recover_on_restart()!
            unmounted.rename(vol_root)

            rec_after = reg.get_account(rec_a['account_uuid'], base_root=vol_root)
            self.assertEqual(rec_after['account_status'], 'PAUSED', 'Account MUST remain PAUSED on reconnect without restart!')
            self.assertGreater(int(rec_after['context_generation']), int(gen_before))
            self.assertGreater(int(rec_after['authorization_version']), int(auth_before))
            self.assertIsNone(actx.current_context())

            # Old fence & late callback MUST NOT resurrect after reconnect!
            ok_reconn, _ = asw.is_fence_valid(fence_a, base_root=vol_root)
            self.assertFalse(ok_reconn)
            res_reconn = asw.commit_fenced_result(fence_a, _late_cb, base_root=vol_root)
            self.assertFalse(res_reconn['ok'])
            self.assertTrue(res_reconn['discarded'])
            self.assertEqual(late_ran['n'], 0)

            # Even after explicitly re-verifying Account A, the pre-disconnect fence stays permanently invalid!
            asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=vol_root)
            ok_after_reverify, _ = asw.is_fence_valid(fence_a, base_root=vol_root)
            self.assertFalse(ok_after_reverify)
            res_after_reverify = asw.commit_fenced_result(fence_a, _late_cb, base_root=vol_root)
            self.assertTrue(res_after_reverify['discarded'])
            self.assertEqual(late_ran['n'], 0)
        finally:
            asw.unregister_inflight_canceller(_canc)
            if unmounted.exists() and not vol_root.exists():
                unmounted.rename(vol_root)

    def test_28_p0_02_unverified_paused_and_storage_error_reject_default_business_fences(self):
        """P0-02: capture_task_fence / is_fence_valid / commit_fenced_result MUST require VERIFIED
        by default; UNVERIFIED, PAUSED, and STORAGE_ERROR reject business tasks & callbacks, while
        only explicit readonly_browse is permitted for local read-only browsing on UNVERIFIED/PAUSED."""
        import account_switch as asw

        rec_a = self._make_account('账号A', platform_ref='dt-ref-A')
        cb_ran = {'n': 0}

        def _biz_cb():
            cb_ran['n'] += 1
            return 'BIZ'

        # 1) UNVERIFIED state
        sw_unv = asw.switch_account(rec_a['account_uuid'], platform_evidence={}, allow_unverified_readonly=True, base_root=self.root)
        self.assertEqual(sw_unv['account_status'], 'UNVERIFIED')
        with self.assertRaises(guard.AccountNotOperableError):
            asw.capture_task_fence()  # default require_verified=True MUST reject UNVERIFIED!

        # Forged/current token cannot bypass default business commit_fenced_result
        forged_tok = actx.current_token()
        forged_tok['base_root'] = str(self.root)
        ok_u, why_u = asw.is_fence_valid(forged_tok)
        self.assertFalse(ok_u)
        self.assertIn('not_verified', why_u)
        res_u = asw.commit_fenced_result(forged_tok, _biz_cb)
        self.assertTrue(res_u['discarded'])
        self.assertEqual(cb_ran['n'], 0)

        # Explicit local readonly_browse fence works ONLY when commit also opts into allow_readonly_browse=True
        ro_fence = asw.capture_task_fence(require_verified=False, allow_readonly_browse=True, task_kind='readonly_browse')
        # Still rejected by default business commit_fenced_result!
        self.assertTrue(asw.commit_fenced_result(ro_fence, _biz_cb)['discarded'])
        self.assertEqual(cb_ran['n'], 0)
        # Permitted only for explicit readonly browse
        ro_res = asw.commit_fenced_result(ro_fence, lambda: 'LOCAL_RO_VIEW', allow_readonly_browse=True)
        self.assertTrue(ro_res['ok'])
        self.assertEqual(ro_res['result'], 'LOCAL_RO_VIEW')

        # 2) PAUSED state (capture valid fence while VERIFIED, then transition to PAUSED)
        asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)
        ver_fence = asw.capture_task_fence()
        reg.update_account_status(rec_a['account_uuid'], 'PAUSED', reason='manual_pause_test', base_root=self.root)
        with self.assertRaises(guard.AccountNotOperableError):
            asw.capture_task_fence()
        ok_p, why_p = asw.is_fence_valid(ver_fence)
        self.assertFalse(ok_p)
        self.assertIn('not_verified', why_p)
        self.assertTrue(asw.commit_fenced_result(ver_fence, _biz_cb)['discarded'])
        self.assertEqual(cb_ran['n'], 0)

        # 3) STORAGE_ERROR state rejects BOTH business AND readonly_browse!
        reg.update_account_status(rec_a['account_uuid'], 'STORAGE_ERROR', reason='disk_io_error', base_root=self.root)
        with self.assertRaises(guard.AccountNotOperableError):
            asw.capture_task_fence()
        with self.assertRaises(guard.AccountNotOperableError):
            asw.capture_task_fence(require_verified=False, allow_readonly_browse=True, task_kind='readonly_browse')
        ok_se, why_se = asw.is_fence_valid(ver_fence, require_verified=False, allow_readonly_browse=True)
        self.assertFalse(ok_se)
        self.assertEqual(why_se, 'account_status_storage_error')
        self.assertEqual(cb_ran['n'], 0)

    def test_29_p1_01_global_stop_partial_failure_missing_corrupted_inaccessible_and_compensation(self):
        """P1-01: Global safety stop with missing, corrupted, and inaccessible account DBs MUST
        explicitly distinguish global_stop_active=True from all_accounts_cleaned=False (partial_failure=True),
        persist pending_safety_cleanups, block business resumption until resolved, and revoke stale
        authorizations upon DB recovery compensation."""
        import account_switch as asw

        rec_a = self._make_account('账号A-缺失库', platform_ref='dt-ref-A')
        rec_b = self._make_account('账号B-损坏库', platform_ref='dt-ref-B')
        rec_c = self._make_account('账号C-无权限库', platform_ref='dt-ref-C')

        db_a = storage.account_db_path(rec_a['account_uuid'], base_root=self.root, allow_missing=False)
        db_b = storage.account_db_path(rec_b['account_uuid'], base_root=self.root, allow_missing=False)
        db_c = storage.account_db_path(rec_c['account_uuid'], base_root=self.root, allow_missing=False)

        # Plant active ack_grants & pending real_send_authorizations in Account A before hiding its DB
        con_a = storage.open_account_db(rec_a['account_uuid'], readonly=False, maintenance=True, base_root=self.root)
        try:
            with con_a:
                con_a.execute("CREATE TABLE IF NOT EXISTS ack_grants(room INTEGER, person INTEGER, grant_id TEXT, floor INTEGER, expires REAL)")
                con_a.execute("INSERT INTO ack_grants(room, person, grant_id, floor, expires) VALUES(1, 2, 'test-grant-a', 1, 9999999999)")
                con_a.execute(
                    """INSERT INTO real_send_authorizations(
                        confirmation_id, platform, account_id, room_id, body_hash, body_safe_summary,
                        mode, boot_session_id, status, confirmed_at_ts, expires_at_ts
                    ) VALUES('conf-a-1','dingtalk',?,1,'h','p','manual_confirmed','boot1','pending',1,9999999999)""",
                    (rec_a['account_uuid'],),
                )
        finally:
            con_a.close()

        # Backup A's DB & B's DB cleanly, then inject all 3 failure modes:
        bak_a = self.root / 'bak_a.sqlite3'
        bak_b = self.root / 'bak_b.sqlite3'
        shutil.copy2(db_a, bak_a)
        shutil.copy2(db_b, bak_b)
        db_a.unlink()                                        # 1) Missing DB
        db_b.write_bytes(b'CORRUPTED_NOT_A_SQLITE_FILE!!!')  # 2) Corrupted DB
        os.chmod(db_c, 0o000)                                # 3) Inaccessible DB

        try:
            stop_res = asw.trigger_global_safety_stop('部分数据库异常急停测试', base_root=self.root)
            self.assertTrue(stop_res['global_stop_active'], 'Global emergency stop MUST be active!')
            self.assertFalse(stop_res['all_accounts_cleaned'])
            self.assertTrue(stop_res['partial_failure'])
            self.assertFalse(stop_res['ok'])
            codes = {x['account_uuid']: x['failure_code'] for x in stop_res['failed_cleanups']}
            self.assertEqual(codes.get(rec_a['account_uuid']), 'db_missing')
            self.assertEqual(codes.get(rec_b['account_uuid']), 'db_corrupted')
            self.assertEqual(codes.get(rec_c['account_uuid']), 'db_inaccessible')

            pending = reg.list_pending_safety_cleanups(base_root=self.root)
            self.assertEqual(len(pending), 3)

            # Cannot clear global stop while unverified pending cleanups remain!
            clr_blocked = asw.clear_global_safety_stop(base_root=self.root)
            self.assertFalse(clr_blocked['ok'])
            self.assertTrue(clr_blocked['active'])
            self.assertEqual(clr_blocked['error_code'], 'pending_safety_cleanups_unresolved')

            # Cannot resume business on an account with unresolved pending cleanup!
            with self.assertRaises(guard.AccountNotOperableError):
                asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)

            # Recover all 3 DBs -> compensation MUST revoke A's stale grants/auths & resolve all 3!
            shutil.copy2(bak_a, db_a)
            shutil.copy2(bak_b, db_b)
            os.chmod(db_c, 0o600)

            comp = asw.reconcile_pending_safety_cleanups(base_root=self.root)
            self.assertTrue(comp['ok'])
            self.assertTrue(comp['all_resolved'])
            self.assertEqual(len(comp['resolved']), 3)
            self.assertEqual(reg.list_pending_safety_cleanups(base_root=self.root), [])

            # Verify Account A's stale grant & pending confirmation were actually revoked by compensation!
            ro_a = storage.open_account_db(rec_a['account_uuid'], readonly=True, base_root=self.root)
            try:
                self.assertEqual(ro_a.execute('SELECT count(*) FROM ack_grants WHERE expires > 0').fetchone()[0], 0)
                self.assertEqual(ro_a.execute("SELECT count(*) FROM real_send_authorizations WHERE status='pending'").fetchone()[0], 0)
            finally:
                ro_a.close()

            # Now clearing global stop succeeds cleanly!
            clr_ok = asw.clear_global_safety_stop(base_root=self.root)
            self.assertTrue(clr_ok['ok'])
            self.assertFalse(clr_ok['active'])
        finally:
            if db_c.exists():
                os.chmod(db_c, 0o600)

    def test_30_p0_03_business_modules_lifecycle_integration_and_midflight_ai_discard(self):
        """P0-03: End-to-end integration test across real business modules:
        background_sync, ai_assistant, autopilot, and message_ledger — proving startup, task creation,
        async result commit, mid-flight account switch discard, and anomaly blocking all go through
        unified account lifecycle guards."""
        import account_switch as asw
        import ai_assistant as ai
        import autopilot as ap
        import background_sync as BGS
        import message_ledger as ml

        rec_a = self._make_account('账号A', platform_ref='dt-ref-A')
        rec_b = self._make_account('账号B', platform_ref='dt-ref-B')
        db_a = storage.account_db_path(rec_a['account_uuid'], base_root=self.root, allow_missing=False)
        db_b = storage.account_db_path(rec_b['account_uuid'], base_root=self.root, allow_missing=False)

        # Seed one message into A and B
        for dbp, auid, title, body in (
            (db_a, rec_a['account_uuid'], '客户甲', '明天上午十点开会吗？'),
            (db_b, rec_b['account_uuid'], '客户乙', '收到谢谢'),
        ):
            tl = Timeline(dbp, account_id=auid)
            try:
                tl.ingest(title, [[f'k-{auid[:4]}', 'other', title, body, '10:00']], 'history')
            finally:
                tl.db.close()

        # 1) UNVERIFIED state blocks background_sync, ai_assistant, autopilot, and message_ledger!
        asw.switch_account(rec_a['account_uuid'], platform_evidence={}, allow_unverified_readonly=True, base_root=self.root)
        con_a_ro = storage.open_account_db(rec_a['account_uuid'], readonly=True, base_root=self.root)
        try:
            h_unv = {}
            st_unv = BGS.run_real_send_startup_once(con_a_ro, h_unv)
            self.assertFalse(st_unv['ok'])
            self.assertTrue(st_unv.get('account_guard_blocked'))

            dec_unv = BGS.run_decision_background_hook(con_a_ro, h_unv, force=True)
            self.assertFalse(dec_unv['ok'])
            self.assertTrue(dec_unv.get('account_guard_blocked'))

            exec_unv = BGS.run_execution_background_hook(con_a_ro, h_unv, force=True)
            self.assertFalse(exec_unv['ok'])
            self.assertTrue(exec_unv.get('account_guard_blocked'))

            ev_unv = BGS.resolve_real_account_evidence(con_a_ro, window_readable=True)
            self.assertFalse(ev_unv['live_account_verified'])

            with self.assertRaises(guard.AccountNotOperableError):
                ap.resume_autopilot(con_a_ro)
            with self.assertRaises(guard.AccountNotOperableError):
                ml.upsert_ledger_entry(con_a_ro, room_id=1, tail_event_id=1)

            calls_unv = {'n': 0}
            with self.assertRaises(guard.AccountNotOperableError):
                ai.analyze_and_draft(
                    con_a_ro, 1, use_mock=False,
                    transport_fn=lambda *a, **kw: calls_unv.__setitem__('n', calls_unv['n'] + 1),
                )
            self.assertEqual(calls_unv['n'], 0, 'ZERO model calls permitted while UNVERIFIED!')

            ap_unv = ap.ensure_runtime_ready(con_a_ro, allow_start_listener=False)
            self.assertFalse(ap_unv['ok'])
            self.assertTrue(ap_unv.get('account_guard_blocked'))
        finally:
            con_a_ro.close()

        # 2) VERIFIED Account A -> startup & ledger succeed, and mid-flight switch during ai_assistant
        #    analyze_and_draft() cancels & discards the late AI draft with ZERO writes to A or B!
        asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)
        con_a = actx.open_connection(readonly=False)
        try:
            h_ok = {}
            st_ok = BGS.run_real_send_startup_once(con_a, h_ok)
            self.assertTrue(st_ok['ok'])
            ml.upsert_ledger_entry(con_a, room_id=1, tail_event_id=1, terminal_state='待人工审核')
            self.assertEqual(
                con_a.execute('SELECT account_id FROM message_processing_ledger WHERE tail_event_id=1').fetchone()[0],
                rec_a['account_uuid'],
            )

            # Unlock Account A's per-account local execution policy so analyze_and_draft enters transport_fn
            import reply_policy as rp
            res_unlock = rp.save_global_execution_policy(con_a, {'global_mode': 'auto_draft', 'emergency_stop_active': False, 'emergency_stop_reason': ''})
            self.assertTrue(res_unlock.get('ok'))

            # Mid-flight switch A -> B inside ai_assistant.analyze_and_draft()'s transport_fn!
            cancel_seen = {'set': False}

            def _midflight_switch_transport(sys_p, usr_p, model_name, cancel_event=None):
                asw.switch_account(rec_b['account_uuid'], platform_evidence=self._ev_for('dt-ref-B'), base_root=self.root)
                cancel_seen['set'] = bool(cancel_event is not None and cancel_event.is_set())
                return {
                    'ok': True,
                    'data': {
                        'summary': {'one_line': '询问明天开会时间'},
                        'intent_code': 'general_inquiry',
                        'urgency_code': 'normal',
                        'reply_advice_code': 'suggest_reply',
                        'draft_text': '好的，明天十点见。',
                    },
                    'prompt_tokens': 50,
                    'completion_tokens': 20,
                    'total_tokens': 70,
                    'attempts': 1,
                }

            ai_res = ai.analyze_and_draft(
                con_a, 1, use_mock=False, transport_fn=_midflight_switch_transport,
                enforce_decision_gate=False,
            )
            self.assertFalse(ai_res['ok'])
            self.assertTrue(ai_res.get('discarded'))
            self.assertEqual(ai_res.get('error_code'), 'account_context_fenced_discarded')
            self.assertTrue(cancel_seen['set'], 'In-flight cancel_event MUST be triggered on mid-flight switch!')
        finally:
            try:
                con_a.close()
            except Exception:
                pass

        # Confirm ZERO drafts written into Account A OR Account B!
        for auid in (rec_a['account_uuid'], rec_b['account_uuid']):
            chk = storage.open_account_db(auid, readonly=True, base_root=self.root)
            try:
                has_t = chk.execute("SELECT 1 FROM sqlite_master WHERE name='ai_reply_drafts'").fetchone()
                cnt = chk.execute('SELECT count(*) FROM ai_reply_drafts').fetchone()[0] if has_t else 0
                self.assertEqual(cnt, 0, f'Account {auid} MUST have 0 leaked drafts after mid-flight switch!')
            finally:
                chk.close()

        # 3) Currently bound to Account B -> passing Account A's DB to message_ledger MUST fail closed!
        con_a_stale = storage.open_account_db(rec_a['account_uuid'], readonly=True, base_root=self.root)
        try:
            with self.assertRaises(guard.AccountOwnershipMismatchError):
                ml.upsert_ledger_entry(con_a_stale, room_id=1, tail_event_id=1)
        finally:
            con_a_stale.close()

    def test_31_p1_02_formal_business_forbids_default_fallback_and_mismatched_context(self):
        """P1-02: Formal business paths MUST reject missing account identity, unowned DBs without
        account_db_metadata, explicit 'default' account_id, and DB-vs-context mismatch (never
        silently falling back to 'default'). Legacy default is permitted ONLY with explicit opt-in."""
        import account_switch as asw
        import ai_assistant as ai
        import decision_engine as de
        import message_ledger as ml
        import real_send_executor as RSE

        # 1) Unowned DB (no account_db_metadata) + NO active context -> strict rejection!
        unowned_path = self.root / 'unowned_no_meta.sqlite3'
        unowned = sqlite3.connect(str(unowned_path))
        try:
            with self.assertRaises(guard.InvalidAccountIdError):
                guard.resolve_db_account_id(unowned)
            with self.assertRaises(guard.InvalidAccountIdError):
                RSE.get_real_send_policy(unowned)
            with self.assertRaises(guard.InvalidAccountIdError):
                de.get_global_policy(unowned)
            with self.assertRaises(guard.InvalidAccountIdError):
                ml.upsert_ledger_entry(unowned, room_id=1, tail_event_id=1)
            # Explicit migration/offline opt-in ONLY
            self.assertEqual(guard.resolve_db_account_id(unowned, allow_legacy_default=True), 'default')
        finally:
            unowned.close()

        # 2) Isolated DB A with explicit 'default' or missing active context or mismatched context -> strict rejection!
        rec_a = self._make_account('账号A', platform_ref='dt-ref-A')
        rec_b = self._make_account('账号B', platform_ref='dt-ref-B')
        con_a = storage.open_account_db(rec_a['account_uuid'], readonly=True, base_root=self.root)
        try:
            # Explicit 'default' forbidden on formal path
            with self.assertRaises(guard.InvalidAccountIdError):
                guard.resolve_db_account_id(con_a, 'default')

            # No active account context -> formal business lifecycle MUST reject (never fallback!)
            actx.invalidate_and_clear(reason='test_no_context')
            with self.assertRaises(actx.AccountContextError):
                asw.guard_business_lifecycle(con_a, op_name='test_no_ctx')
            with self.assertRaises(actx.AccountContextError):
                ml.upsert_ledger_entry(con_a, room_id=1, tail_event_id=1)
            with self.assertRaises(actx.AccountContextError):
                ai.analyze_and_draft(con_a, 1, use_mock=True)

            # Bind Account B -> passing DB A MUST raise AccountOwnershipMismatchError!
            asw.switch_account(rec_b['account_uuid'], platform_evidence=self._ev_for('dt-ref-B'), base_root=self.root)
            with self.assertRaises(guard.AccountOwnershipMismatchError):
                guard.resolve_db_account_id(con_a)
            with self.assertRaises(guard.AccountOwnershipMismatchError):
                asw.guard_business_lifecycle(con_a, op_name='test_mismatch')
            with self.assertRaises(guard.AccountOwnershipMismatchError):
                RSE.get_real_send_policy(con_a)
        finally:
            con_a.close()

    def test_32_p0_01_switch_aborts_and_pauses_when_old_account_db_missing(self):
        """P0-01: Switching Account A -> Account B when Account A's DB is missing MUST abort
        the switch, report ok=False & partial_failure=True & pending_cleanup_count>=1, put
        both accounts into PAUSED with NO active account (B MUST NOT become active!), and
        require compensation cleanup once A's DB returns before A can re-verify."""
        import account_switch as asw

        rec_a = self._make_account('账号A', platform_ref='dt-ref-A')
        rec_b = self._make_account('账号B', platform_ref='dt-ref-B')
        db_a = storage.account_db_path(rec_a['account_uuid'], base_root=self.root, allow_missing=False)

        # Plant stale grant & pending send authorization inside A's DB, then back it up and remove it
        con_a = storage.open_account_db(rec_a['account_uuid'], readonly=False, maintenance=True, base_root=self.root)
        try:
            with con_a:
                con_a.execute("CREATE TABLE IF NOT EXISTS ack_grants(room INTEGER, person INTEGER, grant_id TEXT, floor INTEGER, expires REAL)")
                con_a.execute("INSERT INTO ack_grants(room, person, grant_id, floor, expires) VALUES(1, 2, 'test-grant-sw', 1, 9999999999)")
                con_a.execute(
                    """INSERT INTO real_send_authorizations(
                        confirmation_id, platform, account_id, room_id, body_hash, body_safe_summary,
                        mode, boot_session_id, status, confirmed_at_ts, expires_at_ts
                    ) VALUES('conf-sw-1','dingtalk',?,1,'h','p','manual_confirmed','boot1','pending',1,9999999999)""",
                    (rec_a['account_uuid'],),
                )
        finally:
            con_a.close()

        asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)
        bak_a = self.root / 'bak_sw_a.sqlite3'
        shutil.copy2(db_a, bak_a)
        db_a.unlink()

        res = asw.switch_account(rec_b['account_uuid'], platform_evidence=self._ev_for('dt-ref-B'), base_root=self.root)
        self.assertFalse(res['ok'])
        self.assertFalse(res['switched'])
        self.assertTrue(res['partial_failure'])
        self.assertFalse(res['cleanup_completed'])
        self.assertEqual(res['pending_cleanup_count'], 1)
        self.assertEqual(res['error_code'], 'old_account_cleanup_incomplete')
        self.assertIsNone(res['active_account_uuid'])
        self.assertEqual(res['tasks_transferred'], 0)
        self.assertIsNone(actx.current_context(), 'Target Account B MUST NOT become active when A cleanup fails!')
        self.assertIsNone(reg.get_active_account_uuid(base_root=self.root))
        self.assertEqual(reg.get_account(rec_a['account_uuid'], base_root=self.root)['account_status'], 'PAUSED')
        self.assertEqual(reg.get_account(rec_b['account_uuid'], base_root=self.root)['account_status'], 'PAUSED')
        self.assertEqual(len(reg.list_pending_safety_cleanups(base_root=self.root)), 1)

        # While A's DB is still missing, re-verifying A MUST be refused
        with self.assertRaises(guard.AccountNotOperableError):
            asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)

        # Restore A's DB -> switching/re-verifying A MUST run cleanup compensation FIRST (revoking old grants/auths!)
        shutil.copy2(bak_a, db_a)
        sw_a_ok = asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)
        self.assertTrue(sw_a_ok['ok'])
        self.assertFalse(sw_a_ok['partial_failure'])
        self.assertEqual(sw_a_ok['pending_cleanup_count'], 0)
        ro_a = storage.open_account_db(rec_a['account_uuid'], readonly=True, base_root=self.root)
        try:
            self.assertEqual(ro_a.execute('SELECT count(*) FROM ack_grants WHERE expires > 0').fetchone()[0], 0)
            self.assertEqual(ro_a.execute("SELECT count(*) FROM real_send_authorizations WHERE status='pending'").fetchone()[0], 0)
        finally:
            ro_a.close()

    def test_33_p0_01_restricted_cleanup_failure_compensation_preserves_restricted(self):
        """P0-01: mark_account_restricted when DB is missing MUST mark RESTRICTED yet report
        ok=False & partial_failure=True & pending_cleanup_count=1; once DB returns and compensation
        succeeds, stale grants are revoked while account status STRICTLY REMAINS RESTRICTED."""
        import account_switch as asw

        rec_a = self._make_account('账号A-受限', platform_ref='dt-ref-A')
        db_a = storage.account_db_path(rec_a['account_uuid'], base_root=self.root, allow_missing=False)
        con_a = storage.open_account_db(rec_a['account_uuid'], readonly=False, maintenance=True, base_root=self.root)
        try:
            with con_a:
                con_a.execute("CREATE TABLE IF NOT EXISTS ack_grants(room INTEGER, person INTEGER, grant_id TEXT, floor INTEGER, expires REAL)")
                con_a.execute("INSERT INTO ack_grants(room, person, grant_id, floor, expires) VALUES(1, 2, 'test-grant-rst', 1, 9999999999)")
        finally:
            con_a.close()

        asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)
        bak_a = self.root / 'bak_rst_a.sqlite3'
        shutil.copy2(db_a, bak_a)
        db_a.unlink()

        mres = asw.mark_account_restricted(rec_a['account_uuid'], reason='platform_restricted', base_root=self.root)
        self.assertFalse(mres['ok'])
        self.assertTrue(mres['restricted_applied'])
        self.assertTrue(mres['partial_failure'])
        self.assertFalse(mres['cleanup_completed'])
        self.assertEqual(mres['pending_cleanup_count'], 1)
        self.assertFalse(mres['auto_switched'])
        self.assertEqual(mres['tasks_transferred'], 0)
        self.assertEqual(reg.get_account(rec_a['account_uuid'], base_root=self.root)['account_status'], 'RESTRICTED')
        self.assertIsNone(actx.current_context())

        # Restore DB & compensate -> cleanup succeeds, stale grant revoked, status REMAINS RESTRICTED!
        shutil.copy2(bak_a, db_a)
        comp = asw.reconcile_pending_safety_cleanups(base_root=self.root)
        self.assertTrue(comp['ok'])
        self.assertTrue(comp['all_resolved'])
        self.assertEqual(comp['pending_cleanup_count'], 0)
        self.assertEqual(reg.get_account(rec_a['account_uuid'], base_root=self.root)['account_status'], 'RESTRICTED')

        ro_a = storage.open_account_db(rec_a['account_uuid'], readonly=True, base_root=self.root)
        try:
            self.assertEqual(ro_a.execute('SELECT count(*) FROM ack_grants WHERE expires > 0').fetchone()[0], 0)
        finally:
            ro_a.close()

        # Compensation MUST NOT auto-restore RESTRICTED account to business active state!
        with self.assertRaises(guard.AccountNotOperableError):
            asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), allow_restricted_readonly=False, base_root=self.root)

    def test_34_p0_01_restart_recovery_partial_failure_when_account_db_unavailable(self):
        """P0-01: recover_on_restart when an account's DB is unavailable/corrupted MUST report
        ok=False, partial_failure=True, pending_cleanup_count>=1, and resolve cleanly once restored."""
        import account_switch as asw

        rec_a = self._make_account('账号A-重启缺失', platform_ref='dt-ref-A')
        db_a = storage.account_db_path(rec_a['account_uuid'], base_root=self.root, allow_missing=False)
        asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)

        bak_a = self.root / 'bak_recov_a.sqlite3'
        shutil.copy2(db_a, bak_a)
        db_a.unlink()

        recov = asw.recover_on_restart(base_root=self.root)
        self.assertFalse(recov['ok'])
        self.assertTrue(recov['partial_failure'])
        self.assertFalse(recov['cleanup_completed'])
        self.assertEqual(recov['pending_cleanup_count'], 1)
        self.assertEqual(reg.get_account(rec_a['account_uuid'], base_root=self.root)['account_status'], 'PAUSED')

        # Restore DB & re-run restart recovery -> completes cleanly!
        shutil.copy2(bak_a, db_a)
        recov2 = asw.recover_on_restart(base_root=self.root)
        self.assertTrue(recov2['ok'])
        self.assertFalse(recov2['partial_failure'])
        self.assertTrue(recov2['cleanup_completed'])
        self.assertEqual(recov2['pending_cleanup_count'], 0)

    def test_35_p1_01_formal_startup_entrypoints_run_recovery_and_coordinate_without_race(self):
        """P1-01: Formal startup entrypoints (background_sync.main, autopilot.bootstrap_workbench_startup,
        and account_switch CLI startup-recover) automatically recover interrupted switches & revoke stale
        grants BEFORE any business task runs, and coordinate within the same boot_session_key without
        duplicate revocation or disturbing freshly verified accounts."""
        import subprocess
        import sys
        import account_switch as asw
        import autopilot as ap
        import background_sync as BGS

        rec_a = self._make_account('账号A', platform_ref='dt-ref-A')
        rec_b = self._make_account('账号B', platform_ref='dt-ref-B')
        db_a = storage.account_db_path(rec_a['account_uuid'], base_root=self.root, allow_missing=False)

        # Seed active grant & simulate an interrupted switch transaction (A stuck in SWITCHING)
        con_a = storage.open_account_db(rec_a['account_uuid'], readonly=False, maintenance=True, base_root=self.root)
        try:
            with con_a:
                con_a.execute("CREATE TABLE IF NOT EXISTS ack_grants(room INTEGER, person INTEGER, grant_id TEXT, floor INTEGER, expires REAL)")
                con_a.execute("INSERT INTO ack_grants(room, person, grant_id, floor, expires) VALUES(1, 2, 'test-boot-grant', 1, 9999999999)")
        finally:
            con_a.close()
        reg.update_account_status(rec_a['account_uuid'], 'SWITCHING', reason='simulated_crash', base_root=self.root)
        reg.set_registry_state(
            'active_switch_txn',
            json.dumps({'txn_id': 'txn-crash-1', 'from_account_uuid': rec_a['account_uuid'], 'to_account_uuid': rec_b['account_uuid']}),
            base_root=self.root,
        )

        # 1) Invoke REAL formal background_sync.main() boot path (NOT recover_on_restart directly!)
        iso_lock = self.root / '.test-sync-lock'
        iso_state = self.root / '.test-sync-health'
        boot1 = BGS.main(
            base_root=self.root,
            boot_session_key='boot-session-001',
            stop_after_bootstrap=True,
            lock_path=iso_lock,
            state_path=iso_state,
        )
        self.assertTrue(boot1['ok'])
        self.assertTrue(boot1['ready_for_business'])
        self.assertTrue(boot1['interrupted_switch_recovered'])
        self.assertEqual(boot1['pending_cleanup_count'], 0)
        self.assertEqual(reg.get_registry_state('active_switch_txn', '', base_root=self.root), '')
        self.assertEqual(reg.get_account(rec_a['account_uuid'], base_root=self.root)['account_status'], 'PAUSED')
        self.assertEqual(reg.get_account(rec_b['account_uuid'], base_root=self.root)['account_status'], 'PAUSED')
        health_written = json.loads(iso_state.read_text(encoding='utf-8'))
        self.assertTrue(health_written['account_startup_ready'])
        ro_a = storage.open_account_db(rec_a['account_uuid'], readonly=True, base_root=self.root)
        try:
            self.assertEqual(ro_a.execute('SELECT count(*) FROM ack_grants WHERE expires > 0').fetchone()[0], 0)
        finally:
            ro_a.close()

        # 2) User verifies Account A -> Workbench & Background relaunch in SAME boot session MUST NOT re-revoke A!
        sw_a = asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)
        self.assertTrue(sw_a['ok'])
        auth_v_verified = reg.get_account(rec_a['account_uuid'], base_root=self.root)['authorization_version']

        wb_boot = ap.bootstrap_workbench_startup(base_root=self.root, boot_session_key='boot-session-001')
        self.assertTrue(wb_boot['ok'])
        self.assertTrue(wb_boot['already_completed'])
        self.assertTrue(wb_boot['reused_boot_session'])
        # Account A stays VERIFIED with unchanged authorization_version!
        rec_a_still = reg.get_account(rec_a['account_uuid'], base_root=self.root)
        self.assertEqual(rec_a_still['account_status'], 'VERIFIED')
        self.assertEqual(rec_a_still['authorization_version'], auth_v_verified)

        # 3) New boot session via real CLI subprocess -> re-runs full recovery and pauses Account A!
        proc = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parent / 'account_switch.py'),
                'startup-recover',
                '--owner', 'workbench',
                '--boot-key', 'boot-session-002',
                '--base-root', str(self.root),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        cli_out = json.loads(proc.stdout)
        self.assertTrue(cli_out['ok'])
        self.assertFalse(cli_out['already_completed'])
        self.assertEqual(reg.get_account(rec_a['account_uuid'], base_root=self.root)['account_status'], 'PAUSED')

    def test_36_p1_01_incomplete_startup_recovery_blocks_business_execution_across_modules(self):
        """P1-01: When formal startup recovery encounters a missing/corrupted account DB,
        background_sync.main and autopilot.ensure_runtime_ready MUST report partial_failure and
        block ALL business execution until the DB is recovered and compensation completes."""
        import account_switch as asw
        import ai_assistant as ai
        import autopilot as ap
        import background_sync as BGS
        import message_ledger as ml

        rec_a = self._make_account('账号A-启动缺库', platform_ref='dt-ref-A')
        rec_b = self._make_account('账号B-正常库', platform_ref='dt-ref-B')
        db_a = storage.account_db_path(rec_a['account_uuid'], base_root=self.root, allow_missing=False)
        db_b = storage.account_db_path(rec_b['account_uuid'], base_root=self.root, allow_missing=False)

        tl_b = Timeline(db_b, account_id=rec_b['account_uuid'])
        try:
            tl_b.ingest('客户B', [['kb-1', 'other', '客户B', '你好请问在吗？', '11:00']], 'history')
        finally:
            tl_b.db.close()

        # Leave Account A VERIFIED, hide A's DB, then boot formal background_sync.main()
        asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)
        bak_a = self.root / 'bak_boot_fail_a.sqlite3'
        shutil.copy2(db_a, bak_a)
        db_a.unlink()

        iso_lock = self.root / '.test-sync-lock-fail'
        iso_state = self.root / '.test-sync-health-fail'
        boot_fail = BGS.main(
            base_root=self.root,
            boot_session_key='boot-fail-001',
            stop_after_bootstrap=True,
            lock_path=iso_lock,
            state_path=iso_state,
        )
        self.assertFalse(boot_fail['ok'])
        self.assertFalse(boot_fail['ready_for_business'])
        self.assertTrue(boot_fail['partial_failure'])
        self.assertEqual(boot_fail['pending_cleanup_count'], 1)
        h_fail = json.loads(iso_state.read_text(encoding='utf-8'))
        self.assertEqual(h_fail['state'], 'account_recovery_blocked')
        self.assertFalse(h_fail['account_startup_ready'])

        # Workbench ensure_runtime_ready MUST also refuse to start/enter normal business state!
        con_b_ro = storage.open_account_db(rec_b['account_uuid'], readonly=True, base_root=self.root)
        try:
            ap_fail = ap.ensure_runtime_ready(
                con_b_ro,
                allow_start_listener=False,
                base_root=self.root,
                boot_session_key='boot-fail-001',
            )
            self.assertFalse(ap_fail['ok'])
            self.assertTrue(ap_fail['startup_recovery_blocked'])
            self.assertTrue(ap_fail['partial_failure'])
            self.assertEqual(ap_fail['pending_cleanup_count'], 1)
        finally:
            con_b_ro.close()

        # Even if someone binds Account B, business lifecycle guards MUST reject while startup recovery is incomplete!
        asw.switch_account(rec_b['account_uuid'], platform_evidence=self._ev_for('dt-ref-B'), base_root=self.root)
        con_b = actx.open_connection(readonly=False)
        try:
            with self.assertRaises(guard.AccountNotOperableError):
                asw.guard_business_lifecycle(con_b, op_name='test_blocked_by_incomplete_startup')
            with self.assertRaises(guard.AccountNotOperableError):
                ml.upsert_ledger_entry(con_b, room_id=1, tail_event_id=1)
            with self.assertRaises(guard.AccountNotOperableError):
                ai.analyze_and_draft(con_b, 1, use_mock=True)
            st_b = BGS.run_real_send_startup_once(con_b, {})
            self.assertFalse(st_b['ok'])
            self.assertTrue(st_b['account_guard_blocked'])
        finally:
            try:
                con_b.close()
            except Exception:
                pass

        # Restore A's DB -> re-running formal startup completes compensation and unblocks cleanly!
        shutil.copy2(bak_a, db_a)
        boot_ok = BGS.main(
            base_root=self.root,
            boot_session_key='boot-fail-001',
            stop_after_bootstrap=True,
            lock_path=iso_lock,
            state_path=iso_state,
        )
        self.assertTrue(boot_ok['ok'])
        self.assertTrue(boot_ok['ready_for_business'])
        self.assertFalse(boot_ok['partial_failure'])
        self.assertEqual(boot_ok['pending_cleanup_count'], 0)

    def test_37_p0_01_real_subprocesses_default_args_distinguish_app_run_cycles(self):
        """P0-01: Real independent OS subprocesses using DEFAULT arguments (NO --boot-key!):
        (A) Full app exit & relaunch on the SAME Mac boot MUST be recognized as a NEW app run cycle
            and MUST re-run recovery, pause VERIFIED accounts, and revoke old grants/authorizations.
        (B) While a live background process holds the kernel LOCK_SH run-cycle lease, a second
            independent process (Workbench launch/re-show) MUST reuse the active run cycle and
            MUST NOT revoke freshly verified accounts.
        (C) Once all participant processes exit, the next independent process with DEFAULT arguments
            MUST start a fresh run cycle and execute full recovery & revocation."""
        import subprocess
        import sys
        import account_switch as asw

        script = str(Path(__file__).resolve().parent / 'account_switch.py')
        rec_a = self._make_account('账号A-周期测试', platform_ref='dt-ref-A')

        def _plant_auths():
            con_a = storage.open_account_db(rec_a['account_uuid'], readonly=False, maintenance=True, base_root=self.root)
            try:
                with con_a:
                    con_a.execute("CREATE TABLE IF NOT EXISTS ack_grants(room INTEGER, person INTEGER, grant_id TEXT, floor INTEGER, expires REAL)")
                    con_a.execute("DELETE FROM ack_grants")
                    con_a.execute("INSERT INTO ack_grants(room, person, grant_id, floor, expires) VALUES(1, 2, 'test-cycle-grant', 1, 9999999999)")
                    con_a.execute("DELETE FROM real_send_authorizations")
                    con_a.execute(
                        """INSERT INTO real_send_authorizations(
                            confirmation_id, platform, account_id, room_id, body_hash, body_safe_summary,
                            mode, boot_session_id, status, confirmed_at_ts, expires_at_ts
                        ) VALUES('conf-cycle-1','dingtalk',?,1,'h','p','manual_confirmed','boot1','pending',1,9999999999)""",
                        (rec_a['account_uuid'],),
                    )
            finally:
                con_a.close()

        def _count_auths():
            ro = storage.open_account_db(rec_a['account_uuid'], readonly=True, base_root=self.root)
            try:
                g = ro.execute('SELECT count(*) FROM ack_grants WHERE expires > 0').fetchone()[0]
                a = ro.execute("SELECT count(*) FROM real_send_authorizations WHERE status='pending'").fetchone()[0]
                return g, a
            finally:
                ro.close()

        def _run_default_recover(owner='workbench'):
            p = subprocess.run(
                [sys.executable, script, 'startup-recover', '--owner', owner, '--base-root', str(self.root)],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            return json.loads(p.stdout)

        # (A) Process 1 runs default startup-recover and exits -> create VERIFIED account & grants ->
        #     Process 2 runs default startup-recover (NO --boot-key!) -> MUST execute NEW run cycle!
        out1 = _run_default_recover('workbench')
        self.assertTrue(out1['ok'])
        self.assertFalse(out1['already_completed'])
        self.assertFalse(out1['reused_run_session'])

        asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)
        _plant_auths()
        self.assertEqual(reg.get_account(rec_a['account_uuid'], base_root=self.root)['account_status'], 'VERIFIED')
        self.assertEqual(_count_auths(), (1, 1))

        out2 = _run_default_recover('workbench')
        self.assertTrue(out2['ok'])
        self.assertFalse(out2['already_completed'], 'Second independent process after exit MUST NOT reuse prior run cycle!')
        self.assertFalse(out2['reused_boot_session'])
        self.assertFalse(out2['reused_run_session'])
        self.assertNotEqual(out2['run_session_id'], out1['run_session_id'])
        self.assertEqual(reg.get_account(rec_a['account_uuid'], base_root=self.root)['account_status'], 'PAUSED')
        self.assertEqual(_count_auths(), (0, 0), 'Old grants & authorizations MUST be revoked on new app run cycle!')

        # (B) Background daemon starts & holds kernel LOCK_SH lease -> user verifies Account A ->
        #     Workbench re-opens / launches concurrently -> MUST reuse live run cycle & NOT revoke A!
        bg_proc = subprocess.Popen(
            [sys.executable, script, 'startup-recover', '--owner', 'background_sync', '--hold-lease-sec', '15', '--base-root', str(self.root)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            line = bg_proc.stdout.readline()
            bg_out = json.loads(line)
            self.assertTrue(bg_out['ok'])
            self.assertFalse(bg_out['already_completed'])
            self.assertTrue(asw.is_app_run_session_alive(self.root))

            # User verifies Account A & grants auth while background daemon is alive
            asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)
            _plant_auths()
            self.assertEqual(_count_auths(), (1, 1))

            # Workbench starts / re-shows window with DEFAULT args -> MUST reuse live app run cycle!
            wb_out = _run_default_recover('workbench')
            self.assertTrue(wb_out['ok'])
            self.assertTrue(wb_out['already_completed'])
            self.assertTrue(wb_out['reused_run_session'])
            self.assertEqual(wb_out['run_session_id'], bg_out['run_session_id'])
            self.assertEqual(reg.get_account(rec_a['account_uuid'], base_root=self.root)['account_status'], 'VERIFIED')
            self.assertEqual(_count_auths(), (1, 1), 'Must NOT re-revoke verified account while background daemon is alive!')
        finally:
            bg_proc.terminate()
            bg_proc.wait(timeout=5)
            if bg_proc.stdout:
                bg_proc.stdout.close()
            if bg_proc.stderr:
                bg_proc.stderr.close()

        # (C) All participant processes have now exited -> kernel released LOCK_SH ->
        #     Next independent launch with DEFAULT args MUST run full recovery & revoke A!
        self.assertFalse(asw.is_app_run_session_alive(self.root))
        out4 = _run_default_recover('workbench')
        self.assertTrue(out4['ok'])
        self.assertFalse(out4['already_completed'])
        self.assertFalse(out4['reused_run_session'])
        self.assertNotEqual(out4['run_session_id'], bg_out['run_session_id'])
        self.assertEqual(reg.get_account(rec_a['account_uuid'], base_root=self.root)['account_status'], 'PAUSED')
        self.assertEqual(_count_auths(), (0, 0))

    def test_38_p1_01_default_workbench_call_path_desk_rules_runs_startup_recovery(self):
        """P1-01: The exact default Workbench call path (`desk_rules.act(db, {'action': 'autopilotBootstrap'})`
        -> `autopilot.ensure_runtime_ready(db, allow_start_listener=True)` with ZERO extra kwargs)
        MUST unconditionally execute startup recovery, recover interrupted switches, revoke stale grants,
        and refuse to start listener / enter business state when recovery fails."""
        from unittest.mock import patch
        import account_switch as asw
        import desk_rules
        import listener_service as svc

        rec_a = self._make_account('账号A-默认入口', platform_ref='dt-ref-A')
        rec_b = self._make_account('账号B-默认入口', platform_ref='dt-ref-B')
        db_a = storage.account_db_path(rec_a['account_uuid'], base_root=self.root, allow_missing=False)
        db_b = storage.account_db_path(rec_b['account_uuid'], base_root=self.root, allow_missing=False)

        # Seed active grant + interrupted switch txn
        con_a_rw = storage.open_account_db(rec_a['account_uuid'], readonly=False, maintenance=True, base_root=self.root)
        try:
            with con_a_rw:
                con_a_rw.execute("CREATE TABLE IF NOT EXISTS ack_grants(room INTEGER, person INTEGER, grant_id TEXT, floor INTEGER, expires REAL)")
                con_a_rw.execute("INSERT INTO ack_grants(room, person, grant_id, floor, expires) VALUES(1, 2, 'test-default-wb', 1, 9999999999)")
        finally:
            con_a_rw.close()
        reg.update_account_status(rec_a['account_uuid'], 'SWITCHING', reason='crash_before_wb_boot', base_root=self.root)
        reg.set_registry_state(
            'active_switch_txn',
            json.dumps({'txn_id': 'txn-wb-default', 'from_account_uuid': rec_a['account_uuid'], 'to_account_uuid': rec_b['account_uuid']}),
            base_root=self.root,
        )

        listener_starts = {'n': 0}

        def _fake_start():
            listener_starts['n'] += 1

        # 1) Exact Workbench default call path via desk_rules.act(db, {'action': 'autopilotBootstrap'})!
        con_a_ro = storage.open_account_db(rec_a['account_uuid'], readonly=True, base_root=self.root)
        try:
            with patch.object(svc, 'start', side_effect=_fake_start):
                res1 = desk_rules.act(con_a_ro, {'action': 'autopilotBootstrap'})
            self.assertFalse(res1['ok'], 'Paused account after startup recovery must NOT enter active business state!')
            self.assertTrue(res1.get('account_guard_blocked'))
            self.assertIn('startup_recovery', res1)
            self.assertTrue(res1['startup_recovery']['ok'])
            self.assertTrue(res1['startup_recovery']['interrupted_switch_recovered'])
            self.assertFalse(res1['startup_recovery']['already_completed'])
            self.assertEqual(listener_starts['n'], 0, 'Must NOT start listener before account re-verification!')
            self.assertEqual(reg.get_account(rec_a['account_uuid'], base_root=self.root)['account_status'], 'PAUSED')
            self.assertEqual(reg.get_account(rec_b['account_uuid'], base_root=self.root)['account_status'], 'PAUSED')
            self.assertEqual(con_a_ro.execute('SELECT count(*) FROM ack_grants WHERE expires > 0').fetchone()[0], 0)
        finally:
            con_a_ro.close()

        # 2) Missing DB during default Workbench call path -> MUST report startup_recovery_blocked & partial_failure!
        asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)
        bak_a = self.root / 'bak_wb_def_a.sqlite3'
        shutil.copy2(db_a, bak_a)
        db_a.unlink()

        con_b_ro = storage.open_account_db(rec_b['account_uuid'], readonly=True, base_root=self.root)
        try:
            with patch.object(svc, 'start', side_effect=_fake_start):
                res2 = desk_rules.act(con_b_ro, {'action': 'autopilotBootstrap'})
            self.assertFalse(res2['ok'])
            self.assertTrue(res2.get('startup_recovery_blocked'))
            self.assertTrue(res2.get('partial_failure'))
            self.assertEqual(res2.get('pending_cleanup_count'), 1)
            self.assertEqual(listener_starts['n'], 0, 'Must NOT start listener when startup recovery partially failed!')
        finally:
            con_b_ro.close()

    def test_39_phase8_account_ui_bridge_end_to_end_flows_and_desensitization(self):
        """Phase 8: Workbench account_ui_bridge.py CLI & API cover create, confirmed switch
        (never equating pick to verified), strict desensitization, backup/restore, global stop,
        restricted, archive, and unmounted storage handling."""
        import subprocess
        import sys
        import account_ui_bridge as bridge

        script = str(Path(__file__).resolve().parent / 'account_ui_bridge.py')

        def _cli(payload):
            p = subprocess.run(
                [sys.executable, '-B', script, '--base-root', str(self.root)],
                input=json.dumps(payload, ensure_ascii=False),
                capture_output=True, text=True, timeout=15,
            )
            return p.returncode, json.loads(p.stdout)

        # 1) Uninitialized root
        rc0, st0 = _cli({'action': 'status'})
        self.assertEqual(rc0, 0)
        self.assertTrue(st0['storage_available'])
        self.assertFalse(st0['multi_account_initialized'])

        # 2) Create Account A and Account B -> both start empty with real send & cloud AI OFF
        rc_ca, ca = _cli({'action': 'create-account', 'display_name': '工作账号A'})
        self.assertEqual(rc_ca, 0)
        self.assertTrue(ca['ok'])
        self.assertFalse(ca['real_send_enabled'])
        self.assertFalse(ca['cloud_ai_enabled'])
        auid_a = ca['created_account']['account_uuid']

        rc_cb, cb = _cli({'action': 'create-account', 'display_name': '工作账号B'})
        self.assertEqual(rc_cb, 0)
        auid_b = cb['created_account']['account_uuid']

        # Seed secret message into Account A and verify status NEVER leaks raw chat text!
        db_a = storage.account_db_path(auid_a, base_root=self.root, allow_missing=False)
        tl = Timeline(db_a, account_id=auid_a)
        try:
            tl.ingest('重要客户', [['s-1', 'other', '重要客户', 'TOP_SECRET_CHAT_BODY_9999', '10:00']], 'history')
        finally:
            tl.db.close()

        rc_st, st1 = _cli({'action': 'status'})
        self.assertEqual(rc_st, 0)
        self.assertTrue(st1['multi_account_initialized'])
        self.assertEqual(st1['account_count'], 2)
        self.assertNotIn('TOP_SECRET_CHAT_BODY_9999', json.dumps(st1, ensure_ascii=False))
        acc_a_st = next(x for x in st1['accounts'] if x['account_uuid'] == auid_a)
        self.assertEqual(acc_a_st['events_count'], 1)
        self.assertEqual(acc_a_st['rooms_count'], 1)

        # 3) Switch requires confirmation; without platform evidence enters UNVERIFIED readonly!
        rc_nc, nc = _cli({'action': 'switch-account', 'account_uuid': auid_a, 'confirmed': False})
        self.assertEqual(rc_nc, 1)
        self.assertEqual(nc['error_code'], 'confirmation_required')

        rc_sw, sw = _cli({'action': 'switch-account', 'account_uuid': auid_a, 'confirmed': True})
        self.assertEqual(rc_sw, 0)
        self.assertTrue(sw['ok'])
        self.assertTrue(sw['clear_ui_caches'])
        self.assertEqual(sw['account_status'], 'UNVERIFIED')
        self.assertTrue(sw['active_db_path'].endswith('unified.sqlite3'))

        # 4) Independent backup, list, cross-account restore rejected, same-account restore works
        rc_bk, bk = _cli({'action': 'backup-account', 'account_uuid': auid_a, 'label': 'ui_test'})
        self.assertEqual(rc_bk, 0)
        bpath = bk['backup']['backup_path']
        rc_lb, lb = _cli({'action': 'list-backups', 'account_uuid': auid_a})
        self.assertEqual(rc_lb, 0)
        self.assertEqual(len(lb['backups']), 1)

        rc_xr, xr = _cli({'action': 'restore-account', 'account_uuid': auid_b, 'backup_path': bpath, 'confirmed': True})
        self.assertEqual(rc_xr, 1)
        self.assertFalse(xr['ok'])

        rc_sr, sr_out = _cli({'action': 'restore-account', 'account_uuid': auid_a, 'backup_path': bpath, 'confirmed': True})
        self.assertEqual(rc_sr, 0)
        self.assertTrue(sr_out['ok'])
        self.assertTrue(sr_out['clear_ui_caches'])

        # 5) Global emergency stop & clear via bridge
        rc_gs, gs = _cli({'action': 'global-stop', 'reason': 'UI急停测试'})
        self.assertEqual(rc_gs, 0)
        self.assertTrue(gs['global_stop_active'])
        self.assertTrue(gs['status']['global_emergency_stop']['active'])

        rc_cg, cg = _cli({'action': 'clear-global-stop'})
        self.assertEqual(rc_cg, 0)
        self.assertFalse(cg['active'])

        # 6) Restricted & Archive via bridge
        rc_rs, rs = _cli({'action': 'mark-restricted', 'account_uuid': auid_a, 'reason': 'ui_restricted'})
        self.assertEqual(rc_rs, 0)
        self.assertEqual(rs['account']['account_status'], 'RESTRICTED')
        rc_ar, ar = _cli({'action': 'archive-account', 'account_uuid': auid_b, 'confirmed': True})
        self.assertEqual(rc_ar, 0)
        self.assertEqual(ar['account']['account_status'], 'ARCHIVED')

        # 7) Unmounted external storage returns storage_available=False with zero fallback DB
        missing_root = self.root / 'unmounted_disk_root'
        st_unm = bridge.handle_action({'action': 'status'}, base_root=missing_root)
        self.assertTrue(st_unm['ok'])
        self.assertFalse(st_unm['storage_available'])
        self.assertEqual(st_unm['active_db_path'], '')
        self.assertFalse(missing_root.exists())

    def test_40_phase8_secondary_modules_zero_default_dependency_on_isolated_uuids(self):
        """Phase 8: All cleaned-up secondary modules resolve isolated DB UUIDs with zero
        'default' leaks and reject unowned DBs."""
        import account_switch as asw
        import background_ops as bgo
        import desk_rules
        import dingtalk_send_adapter as dsa
        import native_multiroom as nmr
        import personal_rules as pr
        import reply_execution as re_mod
        import send_guard as sg
        import sidebar_evidence as se

        rec_a = self._make_account('账号A-次级模块', platform_ref='dt-ref-A')
        asw.switch_account(rec_a['account_uuid'], platform_evidence=self._ev_for('dt-ref-A'), base_root=self.root)
        con_a = actx.open_connection(readonly=False)
        try:
            self.assertEqual(desk_rules.last_send(con_a, 1, 1, 'g1'), '')
            self.assertEqual(pr.contacts(con_a), [])
            self.assertEqual(nmr.authorized_rooms(con_a), {})
            self.assertEqual(se.staged_counts(con_a), {})
            self.assertIsInstance(re_mod.get_control_center_status(con_a), dict)
            enq = bgo.enqueue_background_task(con_a, room_id=1, room_title='测试会话', task_type='read_current')
            self.assertTrue(enq['ok'])
            rl = sg.check_persistent_rate_limits(con_a, room_id=1)
            self.assertFalse(rl['limited'])
            sim = dsa.SimulationAdapter(db=con_a, active_room_id=1)
            self.assertEqual(sim.account_id, rec_a['account_uuid'])
            self.assertTrue(sim.inspect_account()['ok'])
            self.assertEqual(guard.check_no_default_account_leak(con_a), {})
        finally:
            con_a.close()

        # Unowned DB without account_db_metadata MUST be rejected by secondary modules too!
        unowned = sqlite3.connect(str(self.root / 'sec_unowned.sqlite3'))
        try:
            actx.invalidate_and_clear(reason='test_sec_unowned')
            with self.assertRaises(guard.InvalidAccountIdError):
                bgo.enqueue_background_task(unowned, room_id=1)
            with self.assertRaises(guard.InvalidAccountIdError):
                re_mod.get_control_center_status(unowned)
            with self.assertRaises(guard.InvalidAccountIdError):
                sg.check_persistent_rate_limits(unowned, room_id=1)
        finally:
            unowned.close()

    def test_41_phase8_migration_preview_on_isolated_real_db_copy_via_bridge(self):
        """Phase 8: account_ui_bridge migration-preview inspects an isolated copy of the real
        unified DB read-only without modifying a single byte."""
        import account_ui_bridge as bridge

        from test_account_fixture import historical_readonly_db_path
        src = historical_readonly_db_path()
        if not src.is_file():
            self.skipTest('Official legacy DB not mounted')
        copy_db = self.root / 'preview_copy.sqlite3'
        shutil.copy2(src, copy_db)
        before_sha = _sha256_file(copy_db)

        res = bridge.handle_action({'action': 'migration-preview', 'legacy_db_path': str(copy_db)}, base_root=self.root)
        self.assertTrue(res['ok'])
        prev = res['preview']
        self.assertEqual(prev['counts']['events'], 488)
        self.assertEqual(prev['counts']['conversations'], 19)
        self.assertEqual(prev['counts']['people'], 19)
        self.assertEqual(prev['counts']['identities'], 80)
        self.assertEqual(prev['counts']['real_send_receipts'], 45)
        self.assertEqual(prev['counts']['person_memories'], 1)
        self.assertEqual(prev['integrity_check'], 'ok')
        self.assertEqual(prev['foreign_key_errors'], 0)
        self.assertEqual(_sha256_file(copy_db), before_sha, 'Preview MUST NOT modify source DB!')

    def test_42_phase9_full_t01_to_t22_coverage_and_zero_runtime_default_audit(self):
        """Phase 9: Verify every single acceptance case T01-T22 has live test coverage and
        all 32 refactored core + secondary Python modules have ZERO runtime 'default' account literals."""
        import re

        t_map = {
            'T01': 'test_02_new_account_b_starts_completely_empty_and_safe_off',
            'T02': 'test_03_physical_isolation_same_names_groups_and_room_ids',
            'T03': 'test_03_physical_isolation_same_names_groups_and_room_ids',
            'T04': 'test_03_physical_isolation_same_names_groups_and_room_ids',
            'T05': 'test_03_physical_isolation_same_names_groups_and_room_ids',
            'T06': 'test_03_physical_isolation_same_names_groups_and_room_ids',
            'T07': 'test_19_t07_t08_t09_switch_revokes_auth_freezes_drafts_and_discards_late_ai',
            'T08': 'test_19_t07_t08_t09_switch_revokes_auth_freezes_drafts_and_discards_late_ai',
            'T09': 'test_19_t07_t08_t09_switch_revokes_auth_freezes_drafts_and_discards_late_ai',
            'T10': 'test_20_t10_and_t21_mid_switch_crash_and_restart_recovery',
            'T11': 'test_04_ownership_mismatch_symlink_and_unmounted_storage_rejected',
            'T12': 'test_27_p0_01_disk_disconnect_and_reconnect_without_restart_invalidates_old_fences',
            'T13': 'test_18_t13_identity_verification_rejects_weak_evidence_and_credentials',
            'T14': 'test_21_t14_restricted_account_frozen_and_cannot_transfer_tasks',
            'T15': 'test_22_t15_global_emergency_stop_persists_across_account_switches',
            'T16': 'test_23_t16_50_consecutive_switches_zero_leaks_and_zero_lingering_connections',
            'T17': 'test_06_idempotent_legacy_migration_on_isolated_official_db_copy',
            'T18': 'test_04_ownership_mismatch_symlink_and_unmounted_storage_rejected',
            'T19': 'test_24_t19_eval_decision_gate_exception_fail_closed_zero_cloud_calls',
            'T20': 'test_05_per_account_backup_and_restore_isolation',
            'T21': 'test_37_p0_01_real_subprocesses_default_args_distinguish_app_run_cycles',
            'T22': 'test_25_t22_and_phase6_same_model_isolated_context_and_zero_default_dependency',
        }
        all_methods = set(dir(TestRound1AccountIsolation)) | set(dir(TestRound2SwitchGuardAndFailClosed))
        for tid, mname in t_map.items():
            self.assertIn(mname, all_methods, f'Missing test method {mname} for {tid}')

        import subprocess, sys
        v4_dir = Path(__file__).resolve().parent
        mods = [
            'config.py', 'background_sync.py', 'scoped_reply.py', 'real_send_executor.py',
            'autopilot.py', 'unified.py', 'group_rules.py', 'message_ledger.py',
            'reply_policy.py', 'ai_context.py', 'decision_engine.py', 'memory_engine.py',
            'reply_execution.py', 'send_guard.py', 'dingtalk_send_adapter.py', 'inbox_pipeline.py',
            'background_ops.py', 'dm_modes.py', 'review_handoff.py', 'personal_rules.py',
            'native_multiroom.py', 'passive_overlap.py', 'sidebar_evidence.py', 'dm_rename.py',
            'conversation_guard.py', 'desk_rules.py', 'discover_sessions.py', 'native_reply.py',
            'passive_baseline.py', 'role_rules.py', 'check_passive_burst.py', 'account_ui_bridge.py',
        ]
        pat = re.compile(r"['\"]default['\"]")
        leaks = []
        for fn in mods:
            with (v4_dir / fn).open(encoding='utf-8') as f:
                for i, line in enumerate(f, 1):
                    if pat.search(line) and any(k in line.lower() for k in ('account', 'acct')) and 'DEFAULT ' not in line:
                        leaks.append(f'{fn}:L{i}')
        self.assertEqual(leaks, [], f'Unexpected runtime default account references: {leaks}')

    def test_43_p0_01_restore_backup_never_reactivates_historical_authorizations(self):
        """P0-01: Restoring a backup taken while active grants / pending send authorizations /
        cloud AI / real send were enabled MUST preserve historical evidence while invalidating
        all old execution permissions and leaving the account PAUSED."""
        import account_migration as mig
        import account_switch as asw
        import account_ui_bridge as bridge
        from unified import Timeline

        rec_a = self._make_account('恢复清理账号A', platform_ref='dt-restore-A')
        auid = rec_a['account_uuid']
        asw.switch_account(auid, platform_evidence=self._ev_for('dt-restore-A'), base_root=self.root)
        db_a = storage.account_db_path(auid, base_root=self.root, allow_missing=False)
        tl = Timeline(db_a, account_id=auid)
        try:
            tl.ingest('客户甲', [['r-1', 'other', '客户甲', '请确认项目排期', '09:30']], 'history')
        finally:
            tl.db.close()

        # Seed 1 active temp grant + 1 pending real_send_authorization + cloud AI ON + real send ON + 1 SIMULATED history
        con = storage.open_account_db(auid, readonly=False, base_root=self.root)
        try:
            with con:
                con.execute(
                    """CREATE TABLE IF NOT EXISTS ack_grants(
                        room INTEGER PRIMARY KEY, scope TEXT, expires REAL, granted_at REAL)"""
                )
                con.execute(
                    "INSERT OR REPLACE INTO ack_grants(room, scope, expires, granted_at) VALUES(1, 'direct', ?, ?)",
                    (time.time() + 3600.0, time.time()),
                )
                con.execute(
                    """INSERT INTO real_send_authorizations(
                        confirmation_id, platform, account_id, room_id, body_hash,
                        confirmed_at_ts, expires_at_ts, status
                    ) VALUES('auth-restore-1', 'dingtalk', ?, 1, 'bh1', ?, ?, 'pending')""",
                    (auid, time.time(), time.time() + 3600.0),
                )
                con.execute(
                    """INSERT INTO real_send_receipts(
                        receipt_id, task_id, confirmation_id, platform, account_id, room_id,
                        body_hash, final_status
                    ) VALUES('rcpt-hist-1', 'task-hist-1', 'auth-hist-1', 'dingtalk', ?, 1, 'h1', 'ECHO_CONFIRMED')""",
                    (auid,),
                )
                con.execute(
                    "INSERT OR REPLACE INTO inbox_draft_consent(id, enabled, epoch, model, endpoint) "
                    "VALUES(1, 1, 1.0, 'gpt-6.3-astra', 'https://api.wandapi.com/v1')"
                )
                con.execute(
                    "INSERT OR REPLACE INTO inbox_draft_jobs(tail, room, event_ids, source, created, status, next_check, consent_epoch) "
                    "VALUES(1, 1, '[1]', 'current', ?, 'draft_ready', ?, 1)",
                    (time.time(), time.time()),
                )
                con.execute(
                    """CREATE TABLE IF NOT EXISTS reply_execution_tasks(
                        id INTEGER PRIMARY KEY, state TEXT, updated_at TEXT)"""
                )
                con.execute(
                    """INSERT INTO reply_execution_tasks(
                        task_id, idempotency_key, account_id, room_id, state, created_at_ts, expires_at_ts
                    ) VALUES('ret-sim-1', 'ik-sim-1', ?, 1, 'SIMULATED', ?, ?)""",
                    (auid, time.time(), time.time() + 3600.0),
                )
                con.execute(
                    """INSERT INTO reply_execution_tasks(
                        task_id, idempotency_key, account_id, room_id, state, created_at_ts, expires_at_ts
                    ) VALUES('ret-q-1', 'ik-q-1', ?, 1, 'QUEUED', ?, ?)""",
                    (auid, time.time(), time.time() + 3600.0),
                )
                con.execute(
                    """UPDATE real_send_policies SET policy_json=? WHERE account_id=?""",
                    (json.dumps({'real_manual_send_enabled': True, 'real_auto_send_enabled': True, 'real_send_emergency_stop': False}), auid),
                )
        finally:
            con.close()

        # Backup BEFORE pausing (backup contains active grant + pending auth + cloud AI ON + real send ON!)
        bak = storage.backup_account_db(auid, label='pre_pause', base_root=self.root)
        self.assertTrue(bak['ok'])

        # Pause account -> active grants & pending auths drop to 0
        p_res = bridge.handle_action({'action': 'pause-account', 'account_uuid': auid}, base_root=self.root)
        self.assertTrue(p_res['ok'])
        pre_info = mig.inspect_legacy_db(db_a)
        self.assertEqual(pre_info['counts']['active_ack_grants'], 0)
        self.assertEqual(pre_info['counts']['pending_send_authorizations'], 0)
        prev_rec = reg.get_account(auid, base_root=self.root)

        # Restore the pre-pause backup via UI bridge -> MUST NOT reactivate grants/auths/AI/real-send!
        r_res = bridge.handle_action(
            {'action': 'restore-account', 'account_uuid': auid, 'backup_path': bak['backup_path'], 'confirmed': True},
            base_root=self.root,
        )
        self.assertTrue(r_res['ok'], r_res)
        self.assertEqual(r_res['restore']['account_status'], 'PAUSED')
        self.assertEqual(r_res['restore']['active_ack_grants'], 0)
        self.assertEqual(r_res['restore']['pending_send_authorizations'], 0)
        self.assertFalse(r_res['restore']['cloud_ai_enabled'])
        self.assertFalse(r_res['restore']['real_send_enabled'])

        post_info = mig.inspect_legacy_db(db_a)
        self.assertEqual(post_info['counts']['active_ack_grants'], 0)
        self.assertEqual(post_info['counts']['pending_send_authorizations'], 0)
        self.assertFalse(post_info['policy_flags']['cloud_ai_enabled'])
        self.assertFalse(post_info['policy_flags']['real_manual_send_enabled'])
        self.assertFalse(post_info['policy_flags']['real_auto_send_enabled'])
        self.assertEqual(post_info['counts']['active_draft_jobs'], 0)
        # Historical evidence MUST be preserved!
        self.assertEqual(post_info['counts']['events'], 1)
        self.assertEqual(post_info['counts']['real_send_receipts'], 1)
        self.assertEqual(post_info['counts']['real_send_authorizations'], 1)
        self.assertEqual(post_info['task_state_distributions']['reply_execution_tasks'].get('SIMULATED'), 1)
        self.assertEqual(post_info['task_state_distributions']['reply_execution_tasks'].get('CANCELLED'), 1)

        # Account MUST remain PAUSED with bumped versions and MUST reject writable business opens!
        post_rec = reg.get_account(auid, base_root=self.root)
        self.assertEqual(post_rec['account_status'], 'PAUSED')
        self.assertGreater(post_rec['authorization_version'], prev_rec['authorization_version'])
        self.assertGreater(post_rec['context_generation'], prev_rec['context_generation'])
        with self.assertRaises(guard.AccountReadOnlyError):
            storage.open_account_db(auid, readonly=False, base_root=self.root)

    def test_44_p0_02_abnormal_backups_rejected_without_overwriting_live_db_and_ui_propagates_failure(self):
        """P0-02: Corrupted, empty, schema-incomplete, FK-broken, or cross-account backups MUST
        be rejected on isolated staging BEFORE touching live DB, live DB remains byte-for-byte
        intact, and account_ui_bridge MUST propagate ok=False accurately."""
        import account_switch as asw
        import account_ui_bridge as bridge
        from unified import Timeline

        rec_a = self._make_account('安全恢复账号A', platform_ref='dt-safe-restore-A')
        rec_b = self._make_account('安全恢复账号B', platform_ref='dt-safe-restore-B')
        auid_a = rec_a['account_uuid']
        auid_b = rec_b['account_uuid']
        asw.switch_account(auid_a, platform_evidence=self._ev_for('dt-safe-restore-A'), base_root=self.root)
        db_a = storage.account_db_path(auid_a, base_root=self.root, allow_missing=False)
        tl = Timeline(db_a, account_id=auid_a)
        try:
            tl.ingest('重要客户', [['safe-1', 'other', '重要客户', '核心重要消息_不可覆盖', '11:00']], 'history')
        finally:
            tl.db.close()

        live_sha_before = _sha256_file(db_a)

        # Case 1: Corrupted non-SQLite garbage file
        bad_corrupt = self.root / 'bad_corrupt.sqlite3'
        bad_corrupt.write_bytes(b'NOT A VALID SQLITE DATABASE FILE ' * 64)

        # Case 2: Empty 0-byte file
        bad_empty = self.root / 'bad_empty.sqlite3'
        bad_empty.write_bytes(b'')

        # Case 3: Valid SQLite with matching metadata but missing core schema tables!
        bad_schema = self.root / 'bad_schema.sqlite3'
        c3 = sqlite3.connect(str(bad_schema))
        try:
            storage.stamp_db_ownership(c3, auid_a, rec_a['storage_uuid'])
            c3.commit()
        finally:
            c3.close()

        # Case 4: Valid backup belonging to Account B (cross-account)
        bak_b = storage.backup_account_db(auid_b, label='b_only', base_root=self.root)

        # Case 5: Valid-looking backup with a foreign key violation inside events!
        bak_a = storage.backup_account_db(auid_a, label='to_corrupt_fk', base_root=self.root)
        bad_fk = self.root / 'bad_fk.sqlite3'
        shutil.copy2(bak_a['backup_path'], bad_fk)
        c5 = sqlite3.connect(str(bad_fk))
        try:
            c5.execute('PRAGMA foreign_keys=OFF')
            c5.execute("UPDATE events SET room = 999999 WHERE id = 1")
            c5.commit()
        finally:
            c5.close()

        for label, bad_path in (
            ('corrupt', bad_corrupt),
            ('empty', bad_empty),
            ('missing_schema', bad_schema),
            ('cross_account', Path(bak_b['backup_path'])),
            ('fk_broken', bad_fk),
        ):
            with self.assertRaises((guard.BackupRestoreError, guard.AccountOwnershipMismatchError), msg=label):
                storage.restore_account_db(auid_a, bad_path, base_root=self.root)
            ui_res = bridge.handle_action(
                {'action': 'restore-account', 'account_uuid': auid_a, 'backup_path': str(bad_path), 'confirmed': True},
                base_root=self.root,
            )
            self.assertFalse(ui_res['ok'], f'UI bridge MUST return ok=False for {label}: {ui_res}')
            self.assertFalse(ui_res.get('clear_ui_caches', False))
            self.assertEqual(_sha256_file(db_a), live_sha_before, f'Live DB mutated after failed {label} restore!')

        # Confirm live DB still opens cleanly and original message is 100% intact
        con_check = storage.open_account_db(auid_a, readonly=True, base_root=self.root)
        try:
            self.assertEqual(con_check.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            self.assertEqual(len(con_check.execute('PRAGMA foreign_key_check').fetchall()), 0)
            self.assertEqual(con_check.execute('SELECT body FROM events').fetchone()[0], '核心重要消息_不可覆盖')
        finally:
            con_check.close()

    def test_45_p1_01_wal_mode_without_shm_readonly_open_and_contacts_cli(self):
        """P1-01: A WAL-mode account DB closed cleanly (leaving no -shm/-wal) MUST still open
        read-only via storage, migration inspector, and contacts.py CLI without failing."""
        import account_migration as mig
        import account_ui_bridge as bridge
        from unified import Timeline

        ca = bridge.handle_action({'action': 'create-account', 'display_name': 'WAL只读测试A'}, base_root=self.root)
        auid = ca['created_account']['account_uuid']
        db_a = storage.account_db_path(auid, base_root=self.root, allow_missing=False)
        tl = Timeline(db_a, account_id=auid)
        try:
            tl.ingest('客户WAL', [['w-1', 'other', '客户WAL', 'WAL模式消息正文', '14:00']], 'history')
        finally:
            tl.db.close()

        # Switch to WAL mode and close cleanly so -wal/-shm are deleted while header stays WAL
        wcon = sqlite3.connect(str(db_a))
        wcon.execute('PRAGMA journal_mode=WAL')
        wcon.close()
        self.assertFalse(Path(str(db_a) + '-shm').exists())

        rcon = storage.open_account_db(auid, readonly=True, base_root=self.root)
        try:
            self.assertEqual(rcon.execute('SELECT count(*) FROM context_events WHERE position IS NOT NULL').fetchone()[0], 1)
        finally:
            rcon.close()

        info = mig.inspect_legacy_db(db_a)
        self.assertEqual(info['counts']['events'], 1)
        self.assertEqual(info['integrity_check'], 'ok')

        import subprocess, sys
        v4_dir = Path(__file__).resolve().parent
        cp = subprocess.run(
            [sys.executable, '-B', str(v4_dir / 'contacts.py'), '--db', str(db_a), 'list'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(cp.returncode, 0, cp.stderr)
        cdata = json.loads(cp.stdout)
        self.assertTrue(cdata['ok'])
        self.assertTrue(any(c.get('kind') != 'self' and '客户WAL' in (c.get('name') or '') for c in cdata['contacts']))

    def test_46_p1_02_p1_03_global_stop_failure_honesty_and_product_version_4_1(self):
        """P1-02 & P1-03: Global stop against unavailable storage MUST report ok=False and
        global_stop_active=False; product version is unified at 4.1 across build_version."""
        import account_ui_bridge as bridge
        import build_version as bv

        missing_root = self.root / 'unmounted_for_gstop'
        res = bridge.handle_action({'action': 'global-stop', 'reason': '断盘急停测试'}, base_root=missing_root)
        self.assertFalse(res['ok'])
        self.assertFalse(bool(res.get('global_stop_active')))
        self.assertFalse(missing_root.exists())

        self.assertEqual(getattr(bv, 'PRODUCT_VERSION', ''), '4.1')
        self.assertTrue(int(bv.CODE_BUILD_VERSION) >= 4083)
        self.assertTrue(int(bv.LOGIC_BUILD_VERSION) >= 4083)

    def test_47_p0_01_offline_queue_strictly_isolated_across_accounts_and_drops_untagged(self):
        """P0 #1: Offline spooled messages from Account A MUST NEVER replay into Account B,
        untagged/default entries MUST be dropped, and unbound/unverified states refuse spooling."""
        import account_switch as asw
        import background_sync as BGS
        from unified import Store

        rec_a = self._make_account('离线隔离账号A', platform_ref='dt-off-A')
        rec_b = self._make_account('离线隔离账号B', platform_ref='dt-off-B')
        auid_a, auid_b = rec_a['account_uuid'], rec_b['account_uuid']

        orig_q = BGS.OFFLINE_QUEUE
        BGS.OFFLINE_QUEUE = self.root / '.test-offline-queue.jsonl'
        try:
            # 1) Unbound context refuses spooling in multi-account mode
            actx.invalidate_and_clear(reason='test_offline_unbound')
            self.assertFalse(
                BGS.spool_offline('未绑定会话', [['k0', 'other', '甲', '不应入队', '10:00']], base_root=self.root)
            )
            self.assertFalse(BGS.OFFLINE_QUEUE.exists())

            # 2) Switch to verified Account A and spool an offline page
            asw.switch_account(auid_a, platform_evidence=self._ev_for('dt-off-A'), base_root=self.root)
            self.assertTrue(
                BGS.spool_offline('A离线客户', [['ka-1', 'other', 'A离线客户', '账号A离线私密消息', '10:01']], base_root=self.root)
            )
            # Inject a legacy untagged/default poison line into queue
            with BGS.OFFLINE_QUEUE.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'room': '脏会话', 'rows': [['bad', 'other', '脏', '脏消息', '10:02']], 'digest': 'd0'}) + '\n')

            # 3) Switch to verified Account B and drain -> MUST replay 0 into B, drop untagged, keep A's record!
            asw.switch_account(auid_b, platform_evidence=self._ev_for('dt-off-B'), base_root=self.root)
            sb = Store(None, '个人', account_uuid=auid_b, base_root=self.root)
            try:
                rep_b = BGS.drain_offline_queue(sb, return_report=True)
                self.assertEqual(rep_b['replayed'], 0)
                self.assertEqual(rep_b['skipped_foreign_account'], 1)
                self.assertEqual(rep_b['dropped_untagged'], 1)
                self.assertEqual(sb.db.execute('SELECT count(*) FROM events').fetchone()[0], 0)
            finally:
                sb.close()

            # 4) Switch back to verified Account A and drain -> replays ONLY Account A's message cleanly!
            asw.switch_account(auid_a, platform_evidence=self._ev_for('dt-off-A'), base_root=self.root)
            sa = Store(None, '个人', account_uuid=auid_a, base_root=self.root)
            try:
                rep_a = BGS.drain_offline_queue(sa, return_report=True)
                self.assertEqual(rep_a['replayed'], 1)
                self.assertEqual(rep_a['remaining'], 0)
                bodies = [r[0] for r in sa.db.execute('SELECT body FROM events').fetchall()]
                self.assertEqual(bodies, ['账号A离线私密消息'])
            finally:
                sa.close()
        finally:
            BGS.OFFLINE_QUEUE = orig_q

    def test_48_p0_02_background_and_store_refuse_legacy_default_db_in_multi_account_mode(self):
        """P0 #2: Even when legacy DEFAULT_DB_ROOT is explicitly passed (like Store(ROOT, '个人')),
        multi-account mode MUST NEVER open the legacy unified DB when unbound."""
        import background_sync as BGS
        from unified import Store

        self._make_account('多账号防回退A', platform_ref='dt-noleg-A')
        actx.invalidate_and_clear(reason='test_no_legacy_db')

        with self.assertRaises(actx.AccountContextError):
            config.db_path('个人', root=config.DEFAULT_DB_ROOT, base_root=self.root)
        with self.assertRaises(actx.AccountContextError):
            Store(config.DEFAULT_DB_ROOT, '个人', base_root=self.root)
        self.assertIsNone(BGS.count_pending())
        self.assertEqual(BGS.load_persisted_stats(), {})

    def test_49_p0_03_workbench_and_background_registry_sync_on_switch_pause_and_global_stop(self):
        """P0 #3: Cross-process synchronization between Workbench (accounts.sqlite3 mutations)
        and background worker (in-memory account_context) on pause, switch, and global stop."""
        import account_switch as asw
        import account_ui_bridge as bridge

        rec_a = self._make_account('同步账号A', platform_ref='dt-sync-A')
        rec_b = self._make_account('同步账号B', platform_ref='dt-sync-B')
        auid_a, auid_b = rec_a['account_uuid'], rec_b['account_uuid']

        # Worker starts bound to verified Account A
        asw.switch_account(auid_a, platform_evidence=self._ev_for('dt-sync-A'), base_root=self.root)
        s0 = asw.sync_runtime_context_with_registry(base_root=self.root, require_verified=True)
        self.assertTrue(s0['operable'])
        self.assertEqual(s0['active_account_uuid'], auid_a)

        # 1) Simulate external Workbench pausing Account A via registry DB (without touching worker memory!)
        reg.update_account_status(auid_a, 'PAUSED', bump_auth_version=True, bump_context_gen=True, reason='wb_pause', base_root=self.root)
        s1 = asw.sync_runtime_context_with_registry(base_root=self.root, require_verified=True)
        self.assertFalse(s1['operable'])
        self.assertTrue(s1['changed'])
        self.assertIsNone(actx.current_context())

        # 2) Simulate external Workbench switching active account to verified Account B
        reg.update_account_status(auid_b, 'VERIFIED', identity_status='verified', bump_context_gen=True, reason='wb_verify_b', base_root=self.root)
        reg.set_active_account_uuid(auid_b, base_root=self.root)
        s2 = asw.sync_runtime_context_with_registry(base_root=self.root, require_verified=True)
        self.assertTrue(s2['operable'])
        self.assertTrue(s2['changed'])
        self.assertEqual(s2['active_account_uuid'], auid_b)
        self.assertEqual(actx.current_context().account_uuid, auid_b)

        # 3) Simulate external Workbench triggering Global Emergency Stop -> worker immediately stands down!
        gs = bridge.handle_action({'action': 'global-stop', 'reason': 'wb_global_stop'}, base_root=self.root)
        self.assertTrue(gs['global_stop_active'])
        s3 = asw.sync_runtime_context_with_registry(base_root=self.root, require_verified=True)
        self.assertFalse(s3['operable'])
        self.assertEqual(s3['reason'], 'global_emergency_stop_active')
        self.assertIsNone(actx.current_context())

    def test_50_p0_04_platform_identity_rejects_multi_candidate_and_expired_evidence(self):
        """P0 #4: Platform identity verification MUST reject multi-candidate ambiguity,
        duplicate local ref bindings, expired timestamps, and future-dated timestamps."""
        import account_switch as asw

        rec_a = self._make_account('身份核验A', platform_ref='dt-uniq-A')
        auid_a = rec_a['account_uuid']
        now = time.time()

        # 1) Fresh unique evidence succeeds
        ev_fresh = {
            'evidence_kind': 'platform_stable_id',
            'platform_identity_ref': 'dt-uniq-A',
            'platform_authorized': True,
            'observed_at': now - 5.0,
            'candidate_refs': ['dt-uniq-A'],
        }
        r_ok = guard.evaluate_platform_identity_evidence(rec_a, ev_fresh, base_root=self.root, now_ts=now)
        self.assertTrue(r_ok['verified'])

        # 2) Multi-candidate platform evidence rejected (both direct and via switch_account)
        for bad_ev, exp_reason in (
            ({**ev_fresh, 'candidate_refs': ['dt-uniq-A', 'dt-uniq-B']}, 'ambiguous_multiple_platform_candidates'),
            ({**ev_fresh, 'candidate_count': 2}, 'ambiguous_multiple_platform_candidates'),
            ({**ev_fresh, 'ambiguous': True}, 'ambiguous_multiple_platform_candidates'),
            ({**ev_fresh, 'observed_at': now - 600.0}, 'platform_evidence_expired'),
            ({**ev_fresh, 'expires_at': now - 10.0}, 'platform_evidence_expired'),
            ({**ev_fresh, 'evidence_age_sec': 500.0}, 'platform_evidence_expired'),
            ({**ev_fresh, 'expired': True}, 'platform_evidence_expired'),
            ({**ev_fresh, 'observed_at': now + 300.0}, 'platform_evidence_future_timestamp'),
            # P0-03: Missing trusted timestamp & incomplete/truncated collection MUST be rejected!
            ({k: v for k, v in ev_fresh.items() if k != 'observed_at'}, 'platform_evidence_missing_timestamp'),
            ({**ev_fresh, 'observed_at': ''}, 'platform_evidence_missing_timestamp'),
            ({**ev_fresh, 'observed_at': 0}, 'platform_evidence_invalid_timestamp'),
            ({**ev_fresh, 'truncated': True}, 'platform_evidence_incomplete'),
            ({**ev_fresh, 'incomplete': True}, 'platform_evidence_incomplete'),
            ({**ev_fresh, 'partial': True}, 'platform_evidence_incomplete'),
            ({**ev_fresh, 'collection_complete': False}, 'platform_evidence_incomplete'),
            ({**ev_fresh, 'window_readable': False}, 'platform_evidence_incomplete'),
        ):
            r = guard.evaluate_platform_identity_evidence(rec_a, bad_ev, base_root=self.root, now_ts=now)
            self.assertFalse(r['verified'], bad_ev)
            self.assertEqual(r['reason'], exp_reason)
            self.assertEqual(r['account_status'], 'PAUSED')
            with self.assertRaises(asw.AccountSwitchError):
                asw.switch_account(auid_a, platform_evidence=bad_ev, base_root=self.root)

        # 3) Two non-archived local profiles sharing the same platform_identity_ref MUST be rejected!
        self._make_account('重复引用账号A2', platform_ref='dt-uniq-A')
        r_dup = guard.evaluate_platform_identity_evidence(rec_a, ev_fresh, base_root=self.root, now_ts=now)
        self.assertFalse(r_dup['verified'])
        self.assertEqual(r_dup['reason'], 'multiple_local_accounts_match_platform_ref')
        with self.assertRaises(asw.AccountSwitchError):
            asw.switch_account(auid_a, platform_evidence=ev_fresh, base_root=self.root)

    def test_51_p0_05_archive_cleanup_failure_registers_pending_cleanup_and_compensates(self):
        """P0 #5: Archiving an account whose DB is missing/inaccessible MUST persist a
        pending_safety_cleanup record, return ok=False & partial_failure=True, and reconcile cleanly."""
        import account_ui_bridge as bridge

        rec_a = self._make_account('归档清理账号A', platform_ref='dt-arch-A')
        auid = rec_a['account_uuid']
        db_a = storage.account_db_path(auid, base_root=self.root, allow_missing=False)
        moved = self.root / 'temp_hidden_arch_db.sqlite3'
        os.replace(db_a, moved)

        res = bridge.handle_action({'action': 'archive-account', 'account_uuid': auid, 'confirmed': True}, base_root=self.root)
        self.assertFalse(res['ok'])
        self.assertTrue(res['partial_failure'])
        self.assertEqual(res['pending_cleanup_count'], 1)
        self.assertEqual(res['account']['account_status'], 'ARCHIVED')
        self.assertTrue(reg.has_pending_safety_cleanup(auid, base_root=self.root))

        # Restore missing DB and reconcile -> pending cleanup resolves AND account stays ARCHIVED!
        os.replace(moved, db_a)
        comp = bridge.handle_action({'action': 'reconcile-cleanups'}, base_root=self.root)
        self.assertTrue(comp['all_resolved'])
        self.assertEqual(comp['status']['pending_cleanup_count'], 0)
        self.assertEqual(reg.get_account(auid, base_root=self.root)['account_status'], 'ARCHIVED')

    def test_52_p1_06_contacts_cli_enforces_readonly_on_unverified_account_db(self):
        """P1 #6: contacts.py allows read-only panel-state on an UNVERIFIED account DB while
        strictly refusing mutating update/profile writes with AccountReadOnlyError."""
        import subprocess, sys
        import account_ui_bridge as bridge
        from unified import Timeline

        ca = bridge.handle_action({'action': 'create-account', 'display_name': '联系人只读账号A'}, base_root=self.root)
        auid = ca['created_account']['account_uuid']
        db_a = storage.account_db_path(auid, base_root=self.root, allow_missing=False)
        tl = Timeline(db_a, account_id=auid)
        try:
            tl.ingest('客户王五', [['ct-1', 'other', '客户王五', '您好咨询合同', '12:00']], 'history')
        finally:
            tl.db.close()

        v4_dir = Path(__file__).resolve().parent
        p_ro = subprocess.run(
            [sys.executable, '-B', str(v4_dir / 'contacts.py'), '--db', str(db_a), 'panel-state'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(p_ro.returncode, 0, p_ro.stderr)
        ro_data = json.loads(p_ro.stdout)
        self.assertTrue(ro_data['ok'])
        non_self = [c for c in ro_data['contacts'] if c.get('kind') != 'self']
        self.assertGreaterEqual(len(non_self), 1)
        pid = non_self[0]['person_id']

        p_wr = subprocess.run(
            [sys.executable, '-B', str(v4_dir / 'contacts.py'), '--db', str(db_a), 'update', '--person', str(pid), '--remark', '非法写入'],
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(p_wr.returncode, 0)
        wr_data = json.loads(p_wr.stdout)
        self.assertFalse(wr_data['ok'])
        self.assertEqual(wr_data['error_code'], 'AccountReadOnlyError')

    def test_53_p1_07_restore_fault_injection_rolls_back_atomically_at_every_stage(self):
        """P1 #7: Fault-injecting failures at pre_backup, after_swap_before_verify, and
        after_swap_before_registry_update MUST raise BackupRestoreError and preserve live DB byte-for-byte."""
        import account_switch as asw
        from unified import Timeline

        rec_a = self._make_account('回退演练账号A', platform_ref='dt-rb-A')
        auid = rec_a['account_uuid']
        asw.switch_account(auid, platform_evidence=self._ev_for('dt-rb-A'), base_root=self.root)
        db_a = storage.account_db_path(auid, base_root=self.root, allow_missing=False)
        tl = Timeline(db_a, account_id=auid)
        try:
            tl.ingest('客户回退', [['rb-1', 'other', '客户回退', '备份时原始消息', '10:00']], 'history')
        finally:
            tl.db.close()
        bak = storage.backup_account_db(auid, label='good_v1', base_root=self.root)

        # Mutate live DB to a newer state so we can verify rollback restores live DB (NOT backup!)
        con = storage.open_account_db(auid, readonly=False, base_root=self.root)
        try:
            with con:
                con.execute("UPDATE events SET body='当前活库最新消息'")
        finally:
            con.close()
        live_sha = _sha256_file(db_a)

        for fail_stage in ('pre_backup', 'after_swap_before_verify', 'after_swap_before_registry_update'):
            def _hook(stage, _target=fail_stage):
                if stage == _target:
                    raise RuntimeError(f'injected_failure_at_{stage}')
            with self.assertRaises(guard.BackupRestoreError, msg=fail_stage):
                storage.restore_account_db(auid, bak['backup_path'], base_root=self.root, _fault_hook=_hook)
            if fail_stage == 'pre_backup':
                self.assertEqual(_sha256_file(db_a), live_sha, 'pre_backup failure MUST NOT touch live DB bytes!')
            c = storage.open_account_db(auid, readonly=True, base_root=self.root)
            try:
                self.assertEqual(c.execute('SELECT body FROM events').fetchone()[0], '当前活库最新消息')
                self.assertEqual(c.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
                self.assertEqual(len(c.execute('PRAGMA foreign_key_check').fetchall()), 0)
            finally:
                c.close()

    def test_54_p1_08_formal_runtime_bundle_self_contained_verification(self):
        """P1 #8: Verify deploy_formal_app.sync_formal_runtime_bundle deploys a self-contained
        runtime directory with manifest SHA-256 verification and zero test/dev clutter."""
        import deploy_formal_app as dfa

        fake_bundle = self.root / 'FormalTest.app'
        (fake_bundle / 'Contents' / 'Resources').mkdir(parents=True)
        info = dfa.sync_formal_runtime_bundle(fake_bundle)
        rdir = Path(info['runtime_dir'])
        man = json.loads((rdir / 'runtime_manifest.json').read_text(encoding='utf-8'))
        self.assertGreaterEqual(man['file_count'], 30)
        for req_mod in ('account_ui_bridge.py', 'account_switch.py', 'account_storage.py', 'contacts.py', 'background_sync.py'):
            self.assertIn(req_mod, man['files_sha256'])
            self.assertEqual(_sha256_file(rdir / req_mod), man['files_sha256'][req_mod])
        # Verify dev tests are NOT bundled into formal runtime
        self.assertFalse(any(p.name.startswith('verify_') for p in rdir.glob('*.py')))


if __name__ == '__main__':
    unittest.main(verbosity=2)

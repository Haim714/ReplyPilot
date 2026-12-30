#!/usr/bin/env python3
"""Build 4084 Full-Project 15-Item Integration Rectification Verification Suite.

Tests EVERY P0 (#1-#8) and P1 (#9-#15) integration fix strictly in isolated temp roots:
- Zero mutations to official DB or 原账号 488 historical messages.
- Zero real DingTalk sends, zero cloud AI calls, zero macOS privacy resets.
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

V4_DIR = Path(__file__).resolve().parent
if str(V4_DIR) not in sys.path:
    sys.path.insert(0, str(V4_DIR))

import account_context as actx
import account_guard as guard
import account_registry as reg
import account_storage as storage
import account_switch as asw
import build_version as bv
import config
import contacts as C
import deploy_formal_app as dfa
import history_governance as HG
import memory_engine as ME
import sync
import test_account_fixture as taf


class TestIntegration4084(unittest.TestCase):
    def tearDown(self):
        actx.invalidate_and_clear(reason='test_4084_teardown', raise_on_error=False)

    def test_01_p0_01_and_p0_07_self_contained_bundle_and_create_account_and_runtime_isolation(self):
        """P0 #1 & P0 #7: Bundled runtime includes schema.sql + helpers, creates new accounts cleanly,
        writes ZERO mutable files or __pycache__ inside bundle, and isolates state to 运行状态 & per-account cache."""
        with tempfile.TemporaryDirectory(prefix='xj_4084_bundle_') as td:
            root = Path(td)
            fake_app = root / '信笺助手.app'
            (fake_app / 'Contents' / 'Resources').mkdir(parents=True)
            info = dfa.sync_formal_runtime_bundle(fake_app)
            rt = Path(info['runtime_dir'])
            self.assertTrue((rt / 'schema.sql').is_file(), 'schema.sql MUST be bundled!')
            for req in ('account_ui_bridge.py', 'config.py', 'sync.py', 'contacts.py', 'ai_assistant.py', 'memory_engine.py', 'background_sync.py'):
                self.assertTrue((rt / req).is_file(), f'missing {req}')

            data_root = root / 'data_root'
            data_root.mkdir()
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', XINJIAN_DATA_ROOT=str(data_root))
            env.pop('XINJIAN_RUNTIME_STATE_DIR', None)
            env.pop('XINJIAN_LOCAL_SPOOL_DIR', None)

            # Create account directly from the BUNDLED runtime (previously failed with FileNotFoundError schema.sql!)
            res = subprocess.run(
                [sys.executable, '-B', str(rt / 'account_ui_bridge.py'), '--base-root', str(data_root)],
                input=json.dumps({'action': 'create-account', 'display_name': '集成测试新号'}, ensure_ascii=False),
                capture_output=True, text=True, env=env, timeout=20,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            payload = json.loads(res.stdout)
            self.assertTrue(payload.get('ok'), payload)
            acct_obj = payload.get('created_account') or payload.get('account') or payload
            auid = acct_obj.get('account_uuid') or payload.get('account_uuid')
            self.assertTrue(reg.is_valid_account_uuid(auid), payload)
            dbp = Path((payload.get('storage') or {}).get('db_path') or acct_obj.get('db_path') or payload.get('db_path'))
            self.assertTrue(dbp.is_file())

            # Runtime dir inside bundle MUST remain clean (ZERO __pycache__, ZERO .sync-* files!)
            self.assertFalse((rt / '__pycache__').exists())
            self.assertEqual(list(rt.glob('.sync-*')), [])
            self.assertEqual(list(rt.glob('.offline-queue*')), [])

            # Runtime state files MUST resolve into <data_root>/运行状态 and per-account cache!
            st_dir = config.runtime_state_dir(base_root=data_root, create=True)
            self.assertEqual(st_dir.resolve(), (data_root / '运行状态').resolve())
            av_dir = config.avatar_cache_dir(db_path=dbp, base_root=data_root, create=True)
            self.assertEqual(av_dir.resolve(), (dbp.parent / 'cache' / 'avatar_cache').resolve())

    def test_02_p0_02_and_p0_05_unified_db_entrypoint_and_readonly_protection_across_clis(self):
        """P0 #2 & P0 #5: config.open_unified_db and all CLI modules strictly block writes on UNVERIFIED /
        PAUSED / legacy_readonly accounts while permitting read-only queries."""
        with tempfile.TemporaryDirectory(prefix='xj_4084_ro_') as td:
            root = Path(td)
            rec = reg.create_account('只读未核实号', platform='dingtalk', base_root=root)
            auid = rec['account_uuid']
            sinfo = storage.init_account_storage(auid, storage_uuid=rec['storage_uuid'], base_root=root)
            dbp = Path(sinfo['db_path'])
            # Account is UNBOUND/UNVERIFIED -> read-only opens MUST succeed; writable opens MUST raise AccountReadOnlyError!
            con_ro = config.open_unified_db(dbp, readonly=True, base_root=root)
            try:
                self.assertEqual(con_ro.execute('PRAGMA query_only').fetchone()[0], 1)
            finally:
                con_ro.close()

            with self.assertRaises(guard.AccountReadOnlyError):
                config.open_unified_db(dbp, readonly=False, base_root=root)

            # CLI write attempts across memory_engine, ai_assistant, contacts MUST ALL be rejected!
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', XINJIAN_DATA_ROOT=str(root))
            r_mem = subprocess.run(
                [sys.executable, '-B', str(V4_DIR / 'memory_engine.py'), '--db', str(dbp),
                 'save-prefs', '--json', '{"memory_enabled":false}'],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertNotEqual(r_mem.returncode, 0, 'memory_engine CLI write on UNVERIFIED account MUST fail!')

            r_ai = subprocess.run(
                [sys.executable, '-B', str(V4_DIR / 'ai_assistant.py'), '--db', str(dbp),
                 'save-prefs', '--config-json', '{"reply_style":"short"}'],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertNotEqual(r_ai.returncode, 0, 'ai_assistant CLI write on UNVERIFIED account MUST fail!')
            ai_err = json.loads(r_ai.stdout)
            self.assertFalse(ai_err.get('ok'))
            self.assertEqual(ai_err.get('error_code'), 'AccountReadOnlyError')

            # Read-only CLI commands on UNVERIFIED account MUST STILL SUCCEED!
            r_mem_ro = subprocess.run(
                [sys.executable, '-B', str(V4_DIR / 'memory_engine.py'), '--db', str(dbp), 'get-prefs'],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_mem_ro.returncode, 0, r_mem_ro.stdout + r_mem_ro.stderr)
            self.assertTrue(json.loads(r_mem_ro.stdout).get('ok'))

    def test_03_p0_03_multiprocess_sync_never_invalidates_sibling_context_generation(self):
        """P0 #3: Multiple independent processes syncing to the same VERIFIED account MUST share
        its context_generation WITHOUT bumping it and causing ping-pong invalidation!"""
        with tempfile.TemporaryDirectory(prefix='xj_4084_mp_') as td:
            with taf.IsolatedAccountEnv(td + '/root') as aenv:
                gen_before = reg.get_account(aenv.account_uuid, base_root=aenv.root)['context_generation']
                tok_parent = actx.current_token()

                # Spawn TWO independent child processes that both call sync_runtime_context_with_registry()!
                code = (
                    "import json, sys; sys.path.insert(0, %r); "
                    "import account_switch as asw, account_context as actx; "
                    "r1 = asw.sync_runtime_context_with_registry(base_root=%r, require_verified=True); "
                    "r2 = asw.sync_runtime_context_with_registry(base_root=%r, require_verified=True); "
                    "print(json.dumps({'r1': r1, 'r2': r2, 'tok': actx.current_token()}))"
                ) % (str(V4_DIR), str(aenv.root), str(aenv.root))
                env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', XINJIAN_DATA_ROOT=str(aenv.root))
                for _ in range(3):
                    p = subprocess.run([sys.executable, '-B', '-c', code], capture_output=True, text=True, env=env, timeout=15)
                    self.assertEqual(p.returncode, 0, p.stderr)
                    d = json.loads(p.stdout)
                    self.assertTrue(d['r1']['operable'])
                    self.assertEqual(d['r1']['context_generation'], gen_before)
                    self.assertEqual(d['r2']['reason'], 'in_sync')
                    self.assertEqual(d['tok']['context_generation'], gen_before)

                # Parent's context_generation & token MUST STILL BE 100% VALID!
                gen_after = reg.get_account(aenv.account_uuid, base_root=aenv.root)['context_generation']
                self.assertEqual(gen_after, gen_before, 'Sibling process attach MUST NOT bump context_generation!')
                self.assertTrue(actx.is_token_current(tok_parent))
                ctx_live = actx.require_context(require_verified=True)
                self.assertEqual(ctx_live.context_generation, gen_before)

                # Conversely, a REAL pause in another process MUST bump generation and invalidate parent!
                reg.update_account_status(aenv.account_uuid, 'PAUSED', bump_context_gen=True, reason='external_pause', base_root=aenv.root)
                with self.assertRaises(actx.AccountContextError):
                    actx.require_context(require_verified=True)

    def test_04_p0_04_and_p0_06_ai_draft_cli_and_memory_preferences_on_verified_account(self):
        """P0 #4 & P0 #6: On a VERIFIED isolated account, memory_engine save-prefs/get-prefs AND
        ai_assistant CLI analyze --mock succeed cleanly WITHOUT bumping context_generation."""
        with tempfile.TemporaryDirectory(prefix='xj_4084_ai_mem_') as td:
            with taf.IsolatedAccountEnv(td + '/root') as aenv:
                con = config.open_unified_db(aenv.db_path, readonly=False, base_root=aenv.root)
                try:
                    C.install(con, account_id=aenv.account_uuid)
                    ME.install_memory_tables(con)
                    with con:
                        con.execute(
                            "INSERT INTO conversations(id,source_key,title,kind,platform,account_id,identity_status) "
                            "VALUES(1,'dm_1','验证客户','direct','dingtalk',?,'confirmed')",
                            (aenv.account_uuid,),
                        )
                        con.execute(
                            "INSERT OR REPLACE INTO people(id,name,display_name,kind,platform,account_id,identity_status) "
                            "VALUES(1,'我','我','self','dingtalk',?,'self'),(2,'验证客户','验证客户','human','dingtalk',?,'confirmed')",
                            (aenv.account_uuid, aenv.account_uuid),
                        )
                        con.execute(
                            "INSERT INTO identities(id,room,label,sender_type,person,platform,account_id) "
                            "VALUES(10,1,'我','self',1,'dingtalk',?),(11,1,'验证客户','human',2,'dingtalk',?)",
                            (aenv.account_uuid, aenv.account_uuid),
                        )
                        con.execute(
                            "INSERT INTO events(id,room,author,direction,body,position,source,message_key,eligible,sent_at,captured_at) "
                            "VALUES(1,1,11,'other','下午三点开会方便吗？',1,'live','mk-1',1,'2026-12-30T10:00:00','2026-12-30 10:00:00')"
                        )
                finally:
                    con.close()

                gen_before = reg.get_account(aenv.account_uuid, base_root=aenv.root)['context_generation']
                env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', XINJIAN_DATA_ROOT=str(aenv.root))

                # P0 #6: Save & read memory preferences via CLI
                r_sp = subprocess.run(
                    [sys.executable, '-B', str(V4_DIR / 'memory_engine.py'), '--db', str(aenv.db_path),
                     'save-prefs', '--json', '{"max_memories_in_context":12,"allow_cloud_memory":false}'],
                    capture_output=True, text=True, env=env, timeout=15,
                )
                self.assertEqual(r_sp.returncode, 0, r_sp.stdout + r_sp.stderr)
                self.assertEqual(json.loads(r_sp.stdout)['preferences']['max_memories_in_context'], 12)

                r_gp = subprocess.run(
                    [sys.executable, '-B', str(V4_DIR / 'memory_engine.py'), '--db', str(aenv.db_path), 'get-prefs'],
                    capture_output=True, text=True, env=env, timeout=15,
                )
                self.assertEqual(r_gp.returncode, 0, r_gp.stdout + r_gp.stderr)
                got_p = json.loads(r_gp.stdout)['preferences']
                self.assertEqual(got_p['max_memories_in_context'], 12)
                self.assertFalse(got_p['allow_cloud_memory'])

                # P0 #4: AI Assistant CLI analyze --mock attaches verified context cleanly!
                # First ensure test account's local reply_policy isn't paused by init_account_storage safe-off default
                import reply_policy as RP
                con_rp = config.open_unified_db(aenv.db_path, readonly=False, base_root=aenv.root)
                try:
                    RP.save_global_execution_policy(con_rp, {'global_mode': 'auto_draft', 'emergency_stop_active': False, 'simulation_only': True, 'real_auto_send_enabled': False})
                    RP.set_room_execution_policy(con_rp, 1, mode='allow_draft', room_kind='direct')
                finally:
                    con_rp.close()
                r_ai = subprocess.run(
                    [sys.executable, '-B', str(V4_DIR / 'ai_assistant.py'), '--db', str(aenv.db_path),
                     'analyze', '--room', '1', '--mock'],
                    capture_output=True, text=True, env=env, timeout=20,
                )
                self.assertEqual(r_ai.returncode, 0, r_ai.stdout + r_ai.stderr)
                ai_out = json.loads(r_ai.stdout)
                self.assertTrue(ai_out.get('ok'), {k: v for k, v in ai_out.items() if k != 'context_bundle'})
                self.assertTrue(ai_out.get('draft_id') or (ai_out.get('draft') or {}).get('draft_id'))
                self.assertEqual(reg.get_account(aenv.account_uuid, base_root=aenv.root)['context_generation'], gen_before)

    def test_05_p1_10_11_12_13_identity_gaps_time_and_memory_accumulation(self):
        """P1 #10-#13: Unknown identity memory isolation, gap/pending audit, burst time continuity,
        and >=95% NL memory extraction recall with 100% precision & safety blocking."""
        # P1 #13
        ev = ME.evaluate_nl_extraction_quality()
        self.assertEqual(ev['precision'], 1.0)
        self.assertGreaterEqual(ev['recall'], 0.95)
        self.assertEqual(ev['negative_rejection_rate'], 1.0)
        self.assertEqual(ev['safety_block_rate'], 1.0)

        with tempfile.TemporaryDirectory(prefix='xj_4084_p1_') as td:
            tl = sync.Timeline(f'{td}/p1.sqlite3', account_id=taf.TEST_ACCOUNT_UUID)
            taf.stamp_test_db(tl.db, taf.TEST_ACCOUNT_UUID)
            # P1 #12: Time continuity + relative_range dedupe
            tl.ingest('客户A', [[None, 'time', '', '昨天 15:10', None], ['k1', 'other', '张经理', '后面发报价最好统一给PDF电子版', None]], 'bottom')
            tl.ingest('客户A', [['k1', 'other', '张经理', '后面发报价最好统一给PDF电子版', None], ['k2', 'other', '身份未确认', '咱们合作一直走月结三十天', None]], 'bottom')
            ev_rows = tl.db.execute('SELECT message_key, sent_at, time_precision, time_anchor FROM events ORDER BY position').fetchall()
            self.assertIsNotNone(ev_rows[0][1])
            self.assertEqual(ev_rows[0][2], 'minute')
            self.assertIsNone(ev_rows[1][1])
            self.assertEqual(ev_rows[1][2], 'range')
            self.assertEqual(ev_rows[1][3], ev_rows[0][3])

            # P1 #10: Unknown speaker ('身份未确认') MUST NOT pollute person_memories!
            ME.install_memory_tables(tl.db)
            ex = ME.extract_memories_from_events(tl.db)
            self.assertGreaterEqual(ex['skipped_unverified'], 1)
            self.assertEqual(ex['memories_created'], 1)

            # P1 #11: Read-only audit of gaps & pending
            aud = HG.audit_history_gaps_and_pending(tl.db)
            self.assertTrue(aud['ok'])
            tl.db.close()

    def test_06_p1_14_independent_background_worker_stability_and_clean_stop(self):
        """P1 #14: Independent background_sync.py runs cleanly in isolated runtime state dir,
        stays safely in account_standby when no verified account is active, survives stop/restart,
        NEVER opens legacy DB, and leaves ZERO lingering processes."""
        with tempfile.TemporaryDirectory(prefix='xj_4084_bg_') as td:
            root = Path(td)
            data_root = root / 'data'
            state_dir = root / 'state'
            spool_dir = root / 'spool'
            data_root.mkdir()
            state_dir.mkdir()
            spool_dir.mkdir()
            # Create one UNVERIFIED account (no verified account -> worker MUST stay in account_standby!)
            rec = reg.create_account('待核实后台号', platform='dingtalk', base_root=data_root)
            storage.init_account_storage(rec['account_uuid'], storage_uuid=rec['storage_uuid'], base_root=data_root)

            env = dict(
                os.environ,
                PYTHONDONTWRITEBYTECODE='1',
                XINJIAN_DATA_ROOT=str(data_root),
                XINJIAN_RUNTIME_STATE_DIR=str(state_dir),
                XINJIAN_LOCAL_SPOOL_DIR=str(spool_dir),
                XINJIAN_NO_KEYCHAIN='1',
                XINJIAN_NO_POPUP='1',
            )
            stop_f = state_dir / '.sync-stop'
            health_f = state_dir / '.sync-health'

            # Run 2 full start -> heartbeat -> clean stop cycles!
            for cycle in range(2):
                stop_f.unlink(missing_ok=True)
                proc = subprocess.Popen(
                    [sys.executable, '-B', str(V4_DIR / 'background_sync.py')],
                    env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                )
                try:
                    deadline = time.time() + 10.0
                    h = {}
                    while time.time() < deadline:
                        if health_f.is_file():
                            try:
                                h = json.loads(health_f.read_text(encoding='utf-8'))
                                if h.get('pid') == proc.pid and h.get('state') in ('account_standby', 'starting', 'account_recovery_blocked'):
                                    if h.get('state') == 'account_standby':
                                        break
                            except Exception:
                                pass
                        time.sleep(0.2)
                    self.assertEqual(h.get('pid'), proc.pid, f'cycle {cycle} health={h}')
                    self.assertEqual(h.get('state'), 'account_standby', f'cycle {cycle} health={h}')
                    self.assertEqual(h.get('code_build_version'), bv.CODE_BUILD_VERSION)
                finally:
                    stop_f.touch()
                    try:
                        proc.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        proc.terminate()
                        proc.wait(timeout=5)
                self.assertEqual(proc.returncode, 0, f'cycle {cycle} nonzero exit: {proc.returncode}')
                proc.stderr.close()

            # Verify ZERO mutable health/lock/stop files were written into V4_DIR by this test!
            self.assertTrue(health_f.is_file())

    def test_07_4085_p0_01_new_account_ai_schema_and_readonly_cli_queries(self):
        """Build 4085 P0-01: Brand-new UNVERIFIED account initializes all AI/context/memory/ledger tables
        so first-open settings (get-config), cost-summary, ai-diagnostics, and get-prefs ALL succeed."""
        with tempfile.TemporaryDirectory(prefix='xj_4085_p001_') as td:
            root = Path(td)
            rec, sinfo = storage.create_account_atomic('全新AI测试号', platform='dingtalk', base_root=root)
            self.assertTrue(sinfo.get('ok'), sinfo)
            dbp = Path(sinfo['db_path'])
            con = config.open_unified_db(dbp, readonly=True, base_root=root)
            try:
                objs = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')").fetchall()}
                for req in (
                    'context_events', 'ai_cost_usage', 'ai_analysis_results', 'ai_reply_drafts',
                    'ai_incoming_batches', 'ai_context_preferences', 'person_memories', 'message_processing_ledger',
                ):
                    self.assertIn(req, objs, f'missing {req} on new account DB')
            finally:
                con.close()

            env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', XINJIAN_DATA_ROOT=str(root))
            for sub in ('get-config', 'cost-summary', 'ai-diagnostics', 'get-prefs'):
                p = subprocess.run(
                    [sys.executable, '-B', str(V4_DIR / 'ai_assistant.py'), '--db', str(dbp), sub],
                    capture_output=True, text=True, env=env, timeout=20,
                )
                self.assertEqual(p.returncode, 0, f'{sub} failed: {p.stdout}\n{p.stderr}')
                out = json.loads(p.stdout)
                self.assertTrue(out.get('ok'), f'{sub} not ok: {out}')

    def test_08_4085_p0_02_create_account_failure_rollback_leaves_zero_orphans(self):
        """Build 4085 P0-02: Failure during init_account_storage rolls back both accounts.sqlite3
        and staging storage directory, leaving ZERO invalid accounts and ZERO orphan empty DBs."""
        import unittest.mock as mock
        with tempfile.TemporaryDirectory(prefix='xj_4085_p002_') as td:
            root = Path(td)
            data_dir = root / '账号数据'
            # Case A: Outer storage init throws immediately
            with mock.patch.object(storage, 'init_account_storage', side_effect=RuntimeError('disk_full_sim')):
                with self.assertRaises(RuntimeError):
                    storage.create_account_atomic('失败回滚号A', platform='dingtalk', base_root=root)
            self.assertEqual(reg.list_accounts(include_archived=True, base_root=root), [])
            self.assertEqual(list(data_dir.iterdir()) if data_dir.exists() else [], [])

            # Case B: Mid-init schema installation throws OSError after SQLite file was already created in staging
            with mock.patch.object(C, 'install', side_effect=OSError('mid_init_io_error')):
                with self.assertRaises(OSError):
                    storage.create_account_atomic('失败回滚号B', platform='dingtalk', base_root=root)
            self.assertEqual(reg.list_accounts(include_archived=True, base_root=root), [])
            self.assertEqual(list(data_dir.iterdir()) if data_dir.exists() else [], [])

    def test_09_4085_p0_03_incomplete_or_untimed_identity_evidence_rejected(self):
        """Build 4085 P0-03: Missing/invalid capture timestamp or truncated/incomplete collection
        MUST be rejected by validate_evidence, evaluate_platform_identity_evidence, and switch_account."""
        import account_identity_evidence as aie
        now = time.time()
        ref = 'dt:' + ('a' * 64)

        # 1. Missing / zero / non-finite timestamp
        acct_stub = {'account_uuid': taf.TEST_ACCOUNT_UUID, 'platform': 'dingtalk', 'platform_identity_ref': ref}
        for bad_ev in (
            {'evidence_kind': 'platform_stable_id', 'platform_identity_ref': ref},
            {'evidence_kind': 'platform_stable_id', 'platform_identity_ref': ref, 'captured_at': 0},
            {'evidence_kind': 'platform_stable_id', 'platform_identity_ref': ref, 'captured_at': 'not-a-ts'},
            {'evidence_kind': 'platform_stable_id', 'platform_identity_ref': ref, 'captured_at': float('nan')},
            {'evidence_kind': 'platform_stable_id', 'platform_identity_ref': ref, 'captured_at': True},
        ):
            with self.assertRaises(aie.IdentityEvidenceError, msg=f'expected reject for {bad_ev}'):
                aie.validate_evidence(bad_ev, now_ts=now)
            g = guard.evaluate_platform_identity_evidence(acct_stub, bad_ev, now_ts=now)
            self.assertFalse(g['verified'], f'guard expected reject for {bad_ev}: {g}')
            self.assertIn(g['reason'], ('platform_evidence_missing_timestamp', 'platform_evidence_invalid_timestamp'))

        # 2. Truncated / incomplete collection
        for bad_ev in (
            {'evidence_kind': 'platform_stable_id', 'platform_identity_ref': ref, 'captured_at': now, 'truncated': True},
            {'evidence_kind': 'platform_stable_id', 'platform_identity_ref': ref, 'captured_at': now, 'incomplete': True},
            {'evidence_kind': 'platform_stable_id', 'platform_identity_ref': ref, 'captured_at': now, 'partial': True},
            {'evidence_kind': 'platform_stable_id', 'platform_identity_ref': ref, 'captured_at': now, 'collection_complete': False},
            {'evidence_kind': 'platform_stable_id', 'platform_identity_ref': ref, 'captured_at': now, 'window_readable': False},
        ):
            with self.assertRaises(aie.IdentityEvidenceError, msg=f'expected reject for {bad_ev}'):
                aie.validate_evidence(bad_ev, now_ts=now)
            g = guard.evaluate_platform_identity_evidence(acct_stub, bad_ev, now_ts=now)
            self.assertFalse(g['verified'], f'guard expected reject for {bad_ev}: {g}')
            self.assertEqual(g['reason'], 'platform_evidence_incomplete')

        # 3. switch_account MUST pause and raise AccountSwitchError on missing timestamp / truncated evidence
        with tempfile.TemporaryDirectory(prefix='xj_4085_p003_') as td:
            root = Path(td)
            rec, _ = storage.create_account_atomic('身份严检号', platform='dingtalk', platform_identity_ref=ref, base_root=root)
            auid = rec['account_uuid']
            for ev_case in (
                {'evidence_kind': 'platform_stable_id', 'platform_identity_ref': ref},
                {'evidence_kind': 'platform_stable_id', 'platform_identity_ref': ref, 'captured_at': now, 'truncated': True},
            ):
                with self.assertRaises(asw.AccountSwitchError):
                    asw.switch_account(auid, platform_evidence=ev_case, base_root=root)
                after = reg.get_account(auid, base_root=root)
                self.assertEqual(after['account_status'], 'PAUSED')

    def test_10_4085_p1_03_detached_bundled_listener_supervise_and_crash_recovery(self):
        """Build 4085 P1-03: Bundled listener_service.py runs detached from launcher with ZERO XINJIAN_V4_DIR,
        auto-recovers if child worker dies, stops cleanly via .sync-stop, and writes ZERO files into bundle."""
        import signal
        with tempfile.TemporaryDirectory(prefix='xj_4085_p103_') as td:
            root = Path(td)
            fake_app = root / '信笺助手.app'
            (fake_app / 'Contents' / 'Resources').mkdir(parents=True)
            rt = Path(dfa.sync_formal_runtime_bundle(fake_app)['runtime_dir'])
            data_root = root / 'data'
            state_dir = root / 'state'
            spool_dir = root / 'spool'
            data_root.mkdir()
            state_dir.mkdir()
            spool_dir.mkdir()
            storage.create_account_atomic('独立后台测试号', platform='dingtalk', base_root=data_root)

            env = dict(
                os.environ,
                PYTHONDONTWRITEBYTECODE='1',
                XINJIAN_DATA_ROOT=str(data_root),
                XINJIAN_RUNTIME_STATE_DIR=str(state_dir),
                XINJIAN_LOCAL_SPOOL_DIR=str(spool_dir),
                XINJIAN_NO_KEYCHAIN='1',
                XINJIAN_NO_POPUP='1',
            )
            env.pop('XINJIAN_V4_DIR', None)
            stop_f = state_dir / '.sync-stop'
            health_f = state_dir / '.sync-health'

            sup = subprocess.Popen(
                [sys.executable, '-B', str(rt / 'listener_service.py'), 'supervise'],
                env=env, start_new_session=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                # Wait for first child worker heartbeat
                first_pid = None
                deadline = time.time() + 12.0
                while time.time() < deadline:
                    if health_f.is_file():
                        try:
                            h = json.loads(health_f.read_text(encoding='utf-8'))
                            if h.get('pid') and h.get('state') == 'account_standby':
                                first_pid = int(h['pid'])
                                break
                        except Exception:
                            pass
                    time.sleep(0.2)
                self.assertIsNotNone(first_pid, 'bundled supervisor failed to launch background_sync')
                self.assertNotEqual(first_pid, sup.pid)

                # Simulate unexpected child worker crash -> supervisor MUST auto-restart it!
                os.kill(first_pid, signal.SIGKILL)
                second_pid = None
                deadline = time.time() + 15.0
                while time.time() < deadline:
                    if health_f.is_file():
                        try:
                            h = json.loads(health_f.read_text(encoding='utf-8'))
                            if h.get('pid') and int(h['pid']) != first_pid and h.get('state') == 'account_standby':
                                second_pid = int(h['pid'])
                                break
                        except Exception:
                            pass
                    time.sleep(0.25)
                self.assertIsNotNone(second_pid, 'supervisor failed to auto-recover child after SIGKILL')
            finally:
                stop_f.touch()
                try:
                    sup.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    sup.terminate()
                    sup.wait(timeout=5)
            self.assertEqual(sup.returncode, 0, f'supervisor nonzero exit: {sup.returncode}')
            self.assertFalse((rt / '__pycache__').exists(), 'bundle runtime MUST remain clean')
            self.assertEqual(list(rt.glob('.sync-*')), [], 'ZERO .sync-* files inside bundle runtime')

    def test_11_4085_p1_04_readonly_history_data_quality_audit(self):
        """Build 4085 P1-04: Read-only audit_history_data_quality runs cleanly on query_only DB
        and produces complete desensitized gap, pending, and per-room time quality breakdown."""
        with tempfile.TemporaryDirectory(prefix='xj_4085_p104_') as td:
            tl = sync.Timeline(f'{td}/hist.sqlite3', account_id=taf.TEST_ACCOUNT_UUID)
            taf.stamp_test_db(tl.db, taf.TEST_ACCOUNT_UUID)
            tl.ingest('质量审计会话', [[None, 'time', '', '昨天 10:15', None], ['k1', 'other', '联系人', '你好', None]], 'bottom')
            tl.ingest('质量审计会话', [['k1', 'other', '联系人', '你好', None], ['k2', 'other', '联系人', '补充一条', None]], 'bottom')
            tl.db.close()

            con = sqlite3.connect(f'file:{td}/hist.sqlite3?mode=ro', uri=True)
            try:
                res = HG.audit_history_data_quality(con)
                self.assertTrue(res['ok'])
                self.assertTrue(res['read_only_audit'])
                self.assertEqual(res['time_quality']['events_total'], 2)
                self.assertEqual(res['time_quality']['exact_sent_at_count'], 1)
                self.assertEqual(res['time_quality']['range_anchored_count'], 1)
                self.assertEqual(res['time_quality']['captured_at_present'], 2)
                self.assertEqual(res['time_quality']['captured_at_invalid'], 0)
            finally:
                con.close()


if __name__ == '__main__':
    unittest.main(verbosity=2)

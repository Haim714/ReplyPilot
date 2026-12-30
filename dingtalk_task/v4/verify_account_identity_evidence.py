#!/usr/bin/env python3
"""4083 offline verification: platform identity ref binding & live evidence collection.

All DB/registry operations use isolated temp directories; NEVER touches the real
`<data_root>/账号管理/accounts.sqlite3`, NEVER sends messages.
"""
import json
import time
import subprocess
import sys
import tempfile
import unittest
from synthetic_examples import phone
from pathlib import Path
from unittest import mock

import account_context as actx
import account_guard as guard
import account_identity_evidence as ident
import account_registry as reg
import account_storage as storage
import account_switch as asw
import account_ui_bridge as bridge
import build_version as bv

V4 = Path(__file__).resolve().parent
RAW_A = 'DingTalkUserA_928374'
RAW_B = 'DingTalkUserB_571029'


class TestPlatformIdentityEvidence(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix='xinjian_identity_4083_')
        self.root = Path(self._td.name)
        asw.release_app_run_session_lease()
        actx.invalidate_and_clear(reason='identity_setup', raise_on_error=False)

    def tearDown(self):
        asw.release_app_run_session_lease()
        actx.invalidate_and_clear(reason='identity_teardown', raise_on_error=False)
        self._td.cleanup()

    def _make_account(self, name, *, status='UNVERIFIED', id_status='unconfirmed', ref=None,
                      legacy=False, root=None):
        rec = reg.create_account(
            name, platform='dingtalk', platform_identity_ref=ref,
            identity_status=id_status, account_status=status,
            is_legacy_readonly=legacy, base_root=root or self.root,
        )
        storage.init_account_storage(rec['account_uuid'], storage_uuid=rec['storage_uuid'],
                                     base_root=root or self.root)
        return rec

    def _evidence(self, raw=RAW_A, label='钉钉号', **kw):
        ev = {
            'evidence_kind': 'platform_stable_id',
            'platform_identity_ref': ident.normalize_ref(raw),
            'platform_authorized': True,
            'source': 'ax_readonly',
            'label': label,
            'raw_masked': ident.mask_raw_value(raw),
            'captured_at_ts': time.time(),
            'window_title_hash': 'a1b2c3d4e5f60718',
            'dingtalk_pid': 45371,
        }
        ev.update(kw)
        return ev

    def _probe_json(self, raw=RAW_A, label='钉钉号', ok=True, code='ok'):
        return {
            'ok': ok, 'code': code, 'source': 'ax_readonly',
            'evidence_kind': 'platform_stable_id', 'platform_authorized': True,
            'dingtalk_pid': 45371, 'captured_at_ts': time.time(),
            'window_title_hash': 'a1b2c3d4e5f60718',
            'candidates': [] if not ok or code != 'ok' else [{
                'evidence_kind': 'platform_stable_id', 'label': label,
                'label_hash': ident.hash_label(label),
                'platform_identity_ref': ident.normalize_ref(raw),
                'raw_masked': ident.mask_raw_value(raw),
                'platform_authorized': True,
            }],
        }

    def test_01_build_and_source_contract(self):
        self.assertTrue(int(bv.CODE_BUILD_VERSION) >= 4083)
        self.assertTrue(int(bv.LOGIC_BUILD_VERSION) >= 4083)
        self.assertIn('account_identity_evidence.py', bv.CORE_RUNTIME_FILES)
        self.assertIn('4083', bv.INCREMENT_LABELS)
        panel = (V4 / 'account_panel.inc').read_text(encoding='utf-8')
        self.assertIn('onBindIdentity:', panel)
        self.assertIn('collect-identity-evidence', panel)
        self.assertIn('bind-platform-identity-ref', panel)
        self.assertIn('expected_ref', panel)
        src = (V4 / 'platform_identity_probe.m').read_text(encoding='utf-8')
        self.assertIn('AXUIElementCopyAttributeValue', src)
        for forbidden in ('CGEventCreateKeyboardEvent', 'CGEventPost', 'AXPress',
                          'activateWithOptions', 'setActivationPolicy:NSApplicationActivationPolicyRegular',
                          'NSPasteboard'):
            self.assertNotIn(forbidden, src)

    def test_02_probe_binary_signature_and_readonly_self_check(self):
        binp = V4 / 'platform_identity_probe'
        self.assertTrue(binp.is_file())
        sig = subprocess.run(['codesign', '-dvv', str(binp)], capture_output=True, text=True, timeout=10)
        self.assertEqual(sig.returncode, 0)
        self.assertIn('Identifier=platform_identity_probe', sig.stdout + sig.stderr)
        self.assertIn('Signature=adhoc', sig.stdout + sig.stderr)
        p = subprocess.run([str(binp)], capture_output=True, text=True, timeout=10)
        self.assertEqual(p.returncode, 0)
        payload = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertTrue(payload.get('ok'))
        self.assertEqual(payload.get('source'), 'ax_readonly')
        self.assertEqual(payload.get('evidence_kind'), 'platform_stable_id')
        self.assertEqual(payload.get('platform_authorized'), True)
        # No raw window text may be printed, only desensitized candidates.
        self.assertNotIn('body.senderOpenDingTalkId', p.stdout)

    def test_03_parser_whitelist_and_desensitization(self):
        texts = [
            '钉钉号：DingTalkUserA_928374',
            '用户ID: dt_user_88990011',
            'UID\nU_92837465AB',
            'body.senderOpenDingTalkId（openDingtalkId 类型）通过钉钉通讯录查询',
            f'钉钉号：{phone(1)}',
            '昵称：测试本人',
            '公司：示例测试组织',
            '钉钉号：default',
            'PID: 45371',
        ]
        cands = ident.parse_candidates_from_texts(texts)
        self.assertEqual(len(cands), 3)
        refs = [c['platform_identity_ref'] for c in cands]
        self.assertEqual(refs, [ident.normalize_ref(RAW_A),
                                ident.normalize_ref('dt_user_88990011'),
                                ident.normalize_ref('U_92837465AB')])
        for c in cands:
            self.assertEqual(c['evidence_kind'], 'platform_stable_id')
            self.assertRegex(c['platform_identity_ref'], r'^dt:[0-9a-f]{24}$')
            self.assertNotIn('DingTalkUserA_928374', json.dumps(c, ensure_ascii=False))
        self.assertEqual(ident.normalize_ref('  ' + RAW_A.lower() + ' '), ident.normalize_ref(RAW_A))
        self.assertEqual(ident.canonical_value(phone(1)), '')

    def test_04_evidence_validation_rejects_weak_and_credentials(self):
        ev = self._evidence()
        self.assertEqual(ident.validate_evidence(ev)['platform_identity_ref'], ev['platform_identity_ref'])
        for cred in ('password', 'sms_code', 'verification_code', 'cookie', 'auth_token'):
            bad = dict(ev, **{cred: 'secret'})
            with self.assertRaises(ident.IdentityEvidenceError):
                ident.validate_evidence(bad)
        for kind in ('nickname', 'avatar', 'company', 'manual_profile_pick', 'pid', 'unknown_kind'):
            with self.assertRaises(ident.IdentityEvidenceError):
                ident.validate_evidence(dict(ev, evidence_kind=kind))
        for bad_ref in ('', 'dt-ref-A', 'DingTalkUserA_928374', 'dt:ZZZZZZZZZZZZZZZZZZZZZZZZ'):
            with self.assertRaises(ident.IdentityEvidenceError):
                ident.validate_evidence(dict(ev, platform_identity_ref=bad_ref))
        with self.assertRaises(ident.IdentityEvidenceError):
            ident.validate_evidence(dict(ev, platform_authorized=False))
        with self.assertRaises(ident.IdentityEvidenceError):
            ident.validate_evidence(dict(ev, source='manual_profile_pick'))

    def test_05_collect_evidence_runner_contract(self):
        ok_json = json.dumps(self._probe_json(), ensure_ascii=False)
        res = ident.collect_evidence(runner=lambda: (0, ok_json, ''))
        self.assertTrue(res['ok'])
        self.assertEqual(res['evidence']['platform_identity_ref'], ident.normalize_ref(RAW_A))
        self.assertEqual(res['source'], 'ax_readonly')
        self.assertIn('…', res['ref_masked'])
        for rc, out, code in ((0, json.dumps(self._probe_json(ok=False, code='platform_identity_unavailable')),
                               'platform_identity_unavailable'),
                              (2, json.dumps({'ok': False, 'code': 'ax_not_trusted'}), 'ax_not_trusted'),
                              (0, 'not-json', 'probe_exit_0')):
            r = ident.collect_evidence(runner=lambda rc=rc, out=out: (rc, out, ''))
            self.assertFalse(r['ok'])
            self.assertEqual(r['code'], code)
        r_bad = ident.collect_evidence(runner=lambda: (0, json.dumps({
            'ok': True, 'captured_at_ts': time.time(),
            'candidates': [{'evidence_kind': 'nickname',
                            'platform_identity_ref': 'dt:' + 'a' * 24}]
        }), ''))
        self.assertFalse(r_bad['ok'])
        # P0-03: Missing timestamp or truncated/incomplete collection MUST be rejected!
        r_no_ts = ident.collect_evidence(runner=lambda: (0, json.dumps({
            'ok': True,
            'candidates': [{'evidence_kind': 'platform_stable_id', 'platform_identity_ref': ident.normalize_ref(RAW_A), 'platform_authorized': True}],
        }), ''))
        self.assertFalse(r_no_ts['ok'])
        self.assertEqual(r_no_ts['code'], 'platform_evidence_missing_timestamp')
        r_trunc = ident.collect_evidence(runner=lambda: (0, json.dumps({
            'ok': True, 'captured_at_ts': time.time(), 'truncated': True,
            'candidates': [{'evidence_kind': 'platform_stable_id', 'platform_identity_ref': ident.normalize_ref(RAW_A), 'platform_authorized': True}],
        }), ''))
        self.assertFalse(r_trunc['ok'])
        self.assertEqual(r_trunc['code'], 'platform_evidence_incomplete')
        r_incomp = ident.collect_evidence(runner=lambda: (0, json.dumps({
            'ok': True, 'captured_at_ts': time.time(), 'collection_complete': False,
            'candidates': [{'evidence_kind': 'platform_stable_id', 'platform_identity_ref': ident.normalize_ref(RAW_A), 'platform_authorized': True}],
        }), ''))
        self.assertFalse(r_incomp['ok'])
        self.assertEqual(r_incomp['code'], 'platform_evidence_incomplete')
        # P0 #4: Multiple distinct candidates MUST be rejected as ambiguous!
        r_multi = ident.collect_evidence(runner=lambda: (0, json.dumps({
            'ok': True, 'captured_at_ts': time.time(),
            'candidates': [
                {'evidence_kind': 'platform_stable_id', 'platform_identity_ref': ident.normalize_ref(RAW_A), 'platform_authorized': True},
                {'evidence_kind': 'platform_stable_id', 'platform_identity_ref': ident.normalize_ref(RAW_B), 'platform_authorized': True},
            ],
        }), ''))
        self.assertFalse(r_multi['ok'])
        self.assertEqual(r_multi['code'], 'ambiguous_multiple_platform_candidates')
        # P0 #4: Expired captured_at_ts MUST be rejected!
        r_exp = ident.collect_evidence(runner=lambda: (0, json.dumps({
            'ok': True, 'captured_at_ts': time.time() - 600.0,
            'candidates': [
                {'evidence_kind': 'platform_stable_id', 'platform_identity_ref': ident.normalize_ref(RAW_A), 'platform_authorized': True},
            ],
        }), ''))
        self.assertFalse(r_exp['ok'])
        self.assertEqual(r_exp['code'], 'invalid_evidence')
        self.assertEqual(r_bad['code'], 'invalid_evidence')

    def test_06_bind_requires_confirmation_and_live_evidence(self):
        rec = self._make_account('账号A')
        with self.assertRaises(ident.IdentityEvidenceError):
            ident.bind_platform_identity_ref(rec['account_uuid'], evidence=self._evidence(),
                                             confirmed=False, base_root=self.root)
        with self.assertRaises(ident.IdentityEvidenceError):
            ident.bind_platform_identity_ref(rec['account_uuid'], evidence={},
                                             confirmed=True, base_root=self.root)

    def test_07_bind_success_and_desensitized_audit(self):
        rec = self._make_account('账号A', status='PAUSED')
        out = ident.bind_platform_identity_ref(
            rec['account_uuid'], evidence=self._evidence(), confirmed=True, base_root=self.root)
        self.assertTrue(out['ok'])
        self.assertEqual(out['identity_status'], 'pending_verification')
        self.assertEqual(out['account_status'], 'UNVERIFIED')
        self.assertFalse(out['real_send_enabled'])
        got = reg.get_account(rec['account_uuid'], base_root=self.root)
        self.assertEqual(got['platform_identity_ref'], ident.normalize_ref(RAW_A))
        self.assertEqual(got['identity_status'], 'pending_verification')
        con = reg.open_registry(base_root=self.root)
        try:
            audits = con.execute(
                "SELECT detail_json FROM account_audit_log WHERE action='bind_platform_identity_ref'"
            ).fetchall()
            self.assertEqual(len(audits), 1)
            self.assertNotIn(RAW_A, audits[0][0])
            self.assertIn(ident.normalize_ref(RAW_A), audits[0][0])
        finally:
            con.close()
        st = bridge.get_workbench_account_status(base_root=self.root)
        acc = next(a for a in st['accounts'] if a['account_uuid'] == rec['account_uuid'])
        self.assertEqual(acc['identity_binding_state'], 'pending_verification')
        self.assertNotIn(RAW_A, json.dumps(acc, ensure_ascii=False))
        self.assertIn('…', acc['platform_identity_ref_masked'])

    def test_08_bind_cross_check_and_uniqueness(self):
        a = self._make_account('账号A')
        b = self._make_account('账号B')
        with self.assertRaises(ident.IdentityEvidenceError):
            ident.bind_platform_identity_ref(a['account_uuid'], evidence=self._evidence(),
                                             expected_ref=RAW_B, confirmed=True, base_root=self.root)
        ident.bind_platform_identity_ref(a['account_uuid'], evidence=self._evidence(),
                                         expected_ref=RAW_A, confirmed=True, base_root=self.root)
        with self.assertRaisesRegex(ident.IdentityEvidenceError, '已绑定其他平台身份引用'):
            ident.bind_platform_identity_ref(a['account_uuid'], evidence=self._evidence(RAW_B),
                                             confirmed=True, base_root=self.root)
        with self.assertRaisesRegex(ident.IdentityEvidenceError, '已绑定至其他账号'):
            ident.bind_platform_identity_ref(b['account_uuid'], evidence=self._evidence(),
                                             confirmed=True, base_root=self.root)
        restricted = self._make_account('受限账号', status='RESTRICTED')
        with self.assertRaises(ident.IdentityEvidenceError):
            ident.bind_platform_identity_ref(restricted['account_uuid'], evidence=self._evidence(RAW_B),
                                             confirmed=True, base_root=self.root)

    def test_09_switch_verifies_live_evidence(self):
        rec = self._make_account('账号A', status='PAUSED')
        ident.bind_platform_identity_ref(rec['account_uuid'], evidence=self._evidence(),
                                         confirmed=True, base_root=self.root)
        sw = asw.switch_account(
            rec['account_uuid'], platform_evidence=self._evidence(),
            base_root=self.root,
        )
        self.assertTrue(sw['ok'], sw)
        self.assertEqual(sw['account_status'], 'VERIFIED')
        self.assertEqual(sw['identity_status'], 'verified')
        self.assertFalse(sw['real_send_enabled'])
        actx.invalidate_and_clear(reason='test_reset', raise_on_error=False)
        asw.release_app_run_session_lease()
        with self.assertRaises(asw.AccountSwitchError):
            asw.switch_account(
                rec['account_uuid'], platform_evidence=self._evidence(RAW_B),
                base_root=self.root,
            )
        self.assertEqual(reg.get_account(rec['account_uuid'], base_root=self.root)['identity_status'], 'mismatch')

    def test_10_bridge_actions_end_to_end(self):
        ok_json = json.dumps(self._probe_json(), ensure_ascii=False)
        rec = self._make_account('账号A', status='PAUSED')
        with mock.patch.object(ident, 'collect_evidence',
                               return_value=ident.collect_evidence(runner=lambda: (0, ok_json, ''))):
            col = bridge.handle_action({'action': 'collect-identity-evidence'}, base_root=self.root)
            self.assertTrue(col['ok'])
            bind = bridge.handle_action({
                'action': 'bind-platform-identity-ref',
                'account_uuid': rec['account_uuid'],
                'evidence': col['evidence'],
                'expected_ref': RAW_A,
                'confirmed': True,
            }, base_root=self.root)
            self.assertTrue(bind['ok'], bind)
            bound_acc = next(a for a in bind['status']['accounts']
                             if a['account_uuid'] == rec['account_uuid'])
            self.assertEqual(bound_acc['identity_binding_state'], 'pending_verification')
            sw = bridge.handle_action({
                'action': 'switch-account',
                'account_uuid': rec['account_uuid'],
                'confirmed': True,
                'allow_unverified_readonly': True,
            }, base_root=self.root)
            self.assertTrue(sw['ok'], sw)
            self.assertTrue(sw['identity_probe_ok'])
            self.assertEqual(sw['account_status'], 'VERIFIED')
        bad_create = bridge.handle_action({
            'action': 'create-account', 'display_name': '伪造账号',
            'platform_identity_ref': RAW_B,
        }, base_root=self.root)
        self.assertFalse(bad_create['ok'])
        self.assertEqual(bad_create['error_code'], 'invalid_platform_identity_ref')

    def test_11_guard_evidence_whitelist(self):
        rec = self._make_account('账号A', status='PAUSED', ref=ident.normalize_ref(RAW_A))
        for kind in ('nickname', 'avatar', 'company', 'pid', 'manual_profile_pick', 'custom_guess'):
            ev = {'evidence_kind': kind, 'platform_identity_ref': ident.normalize_ref(RAW_A),
                  'platform_authorized': True}
            out = guard.evaluate_platform_identity_evidence(rec, ev)
            self.assertFalse(out['verified'])
            self.assertEqual(out['account_status'], 'UNVERIFIED')
        good = guard.evaluate_platform_identity_evidence(rec, self._evidence())
        self.assertTrue(good['verified'])
        self.assertEqual(good['account_status'], 'VERIFIED')

    def test_12_ui_panel_contract(self):
        panel = (V4 / 'account_panel.inc').read_text(encoding='utf-8')
        self.assertIn('采集/绑定平台身份', panel)
        self.assertIn('bindIdentityBtn', panel)
        self.assertIn('bindIdentityBtn!=nil', panel)
        self.assertIn('交叉核验', panel)
        self.assertIn('identity_probe_error', panel)
        self.assertIn('已绑身份·待核验', panel)


if __name__ == '__main__':
    unittest.main(verbosity=2)

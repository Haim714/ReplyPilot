#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
./scripts/build.sh
cd dingtalk_task/v4
python3 -B sample_check.py
python3 -B -m unittest verify_phase6 verify_inbox_pipeline verify_continuous \
  verify_draft_session verify_dm_modes verify_role_rules verify_review_handoff \
  verify_personal_rules verify_scoped_reply verify_desk_rules verify_passive_inbox \
  verify_build4047.P102AndP103ReviewLifecycleAndNaturalDraftsTests.test_intent_and_role_aware_natural_risk_drafts \
  verify_build4047.P102AndP103ReviewLifecycleAndNaturalDraftsTests.test_25_evening_greeting_r1_and_post_write_no_self_typing_abort
python3 -B -m unittest verify_receipt_terminal verify_native_recheck verify_native_turn \
  verify_native_reply verify_native_table verify_phase9_acceptance verify_phase8_rework \
  verify_phase7_governance verify_phase6_p0 verify_tail_anchor

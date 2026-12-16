"""Run one backend test shard as isolated per-file pytest subprocesses."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from pathlib import Path
from xml.sax.saxutils import quoteattr

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

try:
    from scripts.backend_test_shards import load_measured_durations, shard_for_index
except ModuleNotFoundError:  # pragma: no cover - CI script entrypoint fallback
    from backend_test_shards import load_measured_durations, shard_for_index


# A file whose passing runtime grew past both bounds no longer matches the
# measurement the shard plan was built from (#1274).
STALE_DURATION_FACTOR = 3.0
STALE_DURATION_MIN_EXTRA_SECONDS = 120.0


def stale_duration_warnings(observed: dict[str, float], measured: dict[str, float]) -> list[str]:
    """GitHub warning lines for files far slower than their recorded duration.

    The shard plan balances by ``backend_test_durations.json``; a file that
    silently grew (34 s recorded, ~500 s actual) stacks onto one shard until
    it hits the step timeout. Name it in the job instead of waiting for that.
    """
    warnings = []
    for path, seconds in sorted(observed.items()):
        recorded = measured.get(path)
        if recorded is None:
            continue
        if seconds > recorded * STALE_DURATION_FACTOR and seconds - recorded > STALE_DURATION_MIN_EXTRA_SECONDS:
            warnings.append(
                f"::warning title=Stale backend test duration::{path} ran {seconds:.0f}s against a recorded "
                f"{recorded:.0f}s, so the shard plan underweights it; refresh "
                "backend/scripts/backend_test_durations.json with "
                "`uv run python scripts/backend_test_shards.py --update-durations-from <shard logs>`")
    return warnings


CANCELLED_EVAL_CONSUMER_NODES: dict[str, list[str]] = {'tests/test_always_available_reach_media.py': ['tests/test_always_available_reach_media.py::test_always_available_reach_media_report_exposes_ci_gated_posture'],
 'tests/test_broad_reach_field_ops.py': ['tests/test_broad_reach_field_ops.py::test_broad_reach_field_ops_report_exposes_ci_gated_posture'],
 'tests/test_browser_computer_use_parity_depth.py': ['tests/test_browser_computer_use_parity_depth.py::test_browser_computer_use_parity_depth_report_runs_all_cy_suites'],
 'tests/test_browser_computer_use_production.py': ['tests/test_browser_computer_use_production.py::test_browser_computer_use_production_report_runs_all_gates'],
 'tests/test_browser_provider_usability.py': ['tests/test_browser_provider_usability.py::test_browser_provider_usability_report_runs_all_batch_ch_suites'],
 'tests/test_continuous_orchestration_slo.py': ['tests/test_continuous_orchestration_slo.py::test_continuous_orchestration_slo_report_runs_batch_cs_suites'],
 'tests/test_dense_operator_recovery.py': ['tests/test_dense_operator_recovery.py::test_dense_operator_recovery_report_exposes_ci_gated_posture'],
 'tests/test_durable_workflow_state.py': ['tests/test_durable_workflow_state.py::test_durable_workflow_state_report_includes_persisted_snapshots',
                                          'tests/test_durable_workflow_state.py::test_durable_workflow_v2_contract_and_report_expose_recovery_receipts'],
 'tests/test_final_parity_audit.py': ['tests/test_final_parity_audit.py::test_final_parity_readiness_report_runs_all_batch_ci_suites',
                                      'tests/test_final_parity_audit.py::test_post_cq_claim_readiness_report_runs_all_batch_cz_suites',
                                      'tests/test_final_parity_audit.py::test_final_production_parity_report_runs_all_batch_dh_suites'],
 'tests/test_generalized_guardian_outcomes.py': ['tests/test_generalized_guardian_outcomes.py::test_generalized_guardian_outcomes_report_exposes_ci_gated_posture'],
 'tests/test_independent_learning_memory_parity.py': ['tests/test_independent_learning_memory_parity.py::test_independent_learning_memory_parity_report_exposes_ci_gated_posture'],
 'tests/test_live_external_orchestration.py': ['tests/test_live_external_orchestration.py::test_live_external_orchestration_report_runs_batch_cc_suites'],
 'tests/test_live_guardian_memory_field_program.py': ['tests/test_live_guardian_memory_field_program.py::test_live_guardian_memory_report_exposes_ci_gated_posture'],
 'tests/test_live_human_outcome_learning.py': ['tests/test_live_human_outcome_learning.py::test_live_human_outcome_learning_report_exposes_ci_gated_posture'],
 'tests/test_live_learning_quality.py': ['tests/test_live_learning_quality.py::test_live_guardian_learning_quality_report_exposes_ci_gated_posture'],
 'tests/test_live_marketplace_attestation.py': ['tests/test_live_marketplace_attestation.py::test_live_marketplace_attestation_report_runs_all_batch_cg_suites'],
 'tests/test_live_reach_media.py': ['tests/test_live_reach_media.py::test_live_reach_media_report_exposes_ci_gated_posture'],
 'tests/test_longitudinal_guardian_outcomes.py': ['tests/test_longitudinal_guardian_outcomes.py::test_longitudinal_guardian_outcomes_report_exposes_ci_gated_posture'],
 'tests/test_marketplace_lifecycle.py': ['tests/test_marketplace_lifecycle.py::test_marketplace_lifecycle_report_runs_all_batch_ca_suites'],
 'tests/test_marketplace_production_security.py': ['tests/test_marketplace_production_security.py::test_marketplace_production_security_report_runs_all_batch_dn_suites'],
 'tests/test_marketplace_security_corpus.py': ['tests/test_marketplace_security_corpus.py::test_marketplace_security_corpus_report_runs_all_batch_cx_suites'],
 'tests/test_operator_api.py': ['tests/test_operator_api.py::test_operator_production_parity_readiness_surface_blocks_completion_claims',
                                'tests/test_operator_api.py::test_operator_governed_improvement_benchmark_surface_reports_policy_and_receipts',
                                'tests/test_operator_api.py::test_operator_m9_governed_ecosystem_benchmark_surface_reports_policy_receipts_and_claim_boundary',
                                'tests/test_operator_api.py::test_operator_governed_capability_pack_hardening_reports_policy_receipts_and_claim_boundary',
                                'tests/test_operator_api.py::test_operator_marketplace_lifecycle_maturity_surface_reports_batch_ca_receipts',
                                'tests/test_operator_api.py::test_operator_live_marketplace_attestation_surface_reports_batch_cg_receipts',
                                'tests/test_operator_api.py::test_operator_production_marketplace_security_surface_reports_batch_co_receipts',
                                'tests/test_operator_api.py::test_operator_marketplace_security_corpus_surface_reports_batch_cx_receipts',
                                'tests/test_operator_api.py::test_operator_production_secure_marketplace_surface_reports_batch_df_receipts',
                                'tests/test_operator_api.py::test_operator_marketplace_production_security_surface_reports_batch_dn_receipts',
                                'tests/test_operator_api.py::test_operator_post_dp_marketplace_lifecycle_surface_reports_batch_dv_receipts',
                                'tests/test_operator_api.py::test_operator_browser_provider_usability_surface_reports_batch_ch_receipts',
                                'tests/test_operator_api.py::test_operator_safe_autonomous_browser_computer_use_surface_reports_batch_cp_receipts',
                                'tests/test_operator_api.py::test_operator_browser_computer_use_parity_depth_surface_reports_batch_cy_receipts',
                                'tests/test_operator_api.py::test_operator_browser_computer_use_production_surface_reports_batch_do_receipts',
                                'tests/test_operator_api.py::test_operator_post_dp_browser_computer_use_reliability_surface_reports_batch_dw_receipts',
                                'tests/test_operator_api.py::test_operator_production_control_parity_surface_reports_batch_cb_receipts',
                                'tests/test_operator_api.py::test_operator_final_parity_readiness_surface_reports_batch_ci_receipts',
                                'tests/test_operator_api.py::test_operator_post_cq_claim_readiness_surface_reports_batch_cz_receipts',
                                'tests/test_operator_api.py::test_operator_final_production_parity_surface_reports_batch_dh_receipts',
                                'tests/test_operator_api.py::test_operator_live_external_orchestration_surface_reports_batch_cc_receipts',
                                'tests/test_operator_api.py::test_operator_production_sla_orchestration_surface_reports_batch_cj_receipts',
                                'tests/test_operator_api.py::test_operator_continuous_orchestration_slo_surface_reports_batch_cs_receipts',
                                'tests/test_operator_api.py::test_operator_production_workflow_guarantees_surface_reports_batch_da_receipts',
                                'tests/test_operator_api.py::test_operator_m7_cockpit_legibility_benchmark_surface_reports_receipts_controls_and_claim_boundary',
                                'tests/test_operator_api.py::test_operator_cockpit_efficiency_benchmark_surface_reports_policy_metrics_and_claim_boundary',
                                'tests/test_operator_api.py::test_operator_memory_provider_quality_gate_surface_reports_policy_and_claim_boundary',
                                'tests/test_operator_api.py::test_operator_live_guardian_learning_quality_surface_reports_batch_bz_receipts',
                                'tests/test_operator_api.py::test_operator_live_human_outcome_learning_surface_reports_batch_cf_receipts',
                                'tests/test_operator_api.py::test_operator_independent_learning_memory_parity_surface_reports_batch_cm_receipts',
                                'tests/test_operator_api.py::test_operator_longitudinal_guardian_outcomes_surface_reports_batch_cv_receipts',
                                'tests/test_operator_api.py::test_operator_generalized_guardian_outcomes_surface_reports_batch_dd_receipts',
                                'tests/test_operator_api.py::test_operator_live_guardian_memory_field_program_surface_reports_batch_dl_receipts',
                                'tests/test_operator_api.py::test_operator_dense_operator_recovery_control_surface_reports_batch_cn_receipts',
                                'tests/test_operator_api.py::test_operator_control_population_study_surface_reports_batch_cw_receipts',
                                'tests/test_operator_api.py::test_operator_control_certification_surface_reports_batch_de_receipts',
                                'tests/test_operator_api.py::test_operator_control_production_certification_surface_reports_batch_dm_receipts',
                                'tests/test_operator_api.py::test_post_dp_operator_debugging_recovery_surface_reports_batch_du_receipts',
                                'tests/test_operator_api.py::test_operator_m8_guardian_intervention_benchmark_surface_reports_policy_and_receipts',
                                'tests/test_operator_api.py::test_operator_guardian_safe_multimodal_voice_surface_reports_policy_receipts_and_claim_boundary',
                                'tests/test_operator_api.py::test_operator_production_reach_browser_voice_surface_reports_batch_by_receipts',
                                'tests/test_operator_api.py::test_operator_live_reach_media_surface_reports_batch_ce_receipts',
                                'tests/test_operator_api.py::test_operator_production_reach_voice_mobile_surface_reports_batch_cl_receipts',
                                'tests/test_operator_api.py::test_operator_broad_reach_field_ops_surface_reports_batch_cu_receipts',
                                'tests/test_operator_api.py::test_operator_always_available_reach_media_surface_reports_batch_dc_receipts',
                                'tests/test_operator_api.py::test_operator_reach_voice_production_ops_surface_reports_batch_dk_receipts',
                                'tests/test_operator_api.py::test_operator_post_dp_durable_orchestration_surface_reports_batch_dq_receipts',
                                'tests/test_operator_api.py::test_operator_post_dp_reach_channel_surface_reports_batch_ds_receipts',
                                'tests/test_operator_api.py::test_operator_post_dx_reach_voice_media_surface_reports_batch_ea_receipts',
                                'tests/test_operator_api.py::test_operator_post_dp_guardian_memory_surface_reports_batch_dt_receipts',
                                'tests/test_operator_api.py::test_operator_guardian_learning_arbitration_surface_reports_policy_receipts_and_claim_boundary',
                                'tests/test_operator_api.py::test_operator_live_replay_benchmark_surface_reports_policy_receipts_and_claim_boundary',
                                'tests/test_operator_api.py::test_operator_memory_benchmark_surface_reports_failure_taxonomy_and_policy',
                                'tests/test_operator_api.py::test_operator_m6_memory_superiority_benchmark_surface_reports_policy_and_receipts',
                                'tests/test_operator_api.py::test_operator_workflow_endurance_benchmark_surface_reports_policy_and_state',
                                'tests/test_operator_api.py::test_operator_live_workflow_endurance_canary_surface_reports_story_and_claim_boundary',
                                'tests/test_operator_api.py::test_operator_one_reach_channel_canary_surface_reports_story_and_claim_boundary',
                                'tests/test_operator_api.py::test_operator_trust_boundary_benchmark_surface_reports_policy_and_receipts',
                                'tests/test_operator_api.py::test_operator_secure_capability_host_benchmark_surface_reports_policy_and_receipts',
                                'tests/test_operator_api.py::test_operator_secure_capability_host_hardening_surface_reports_v2_policy_and_receipts',
                                'tests/test_operator_api.py::test_operator_production_isolation_hardening_surface_reports_batch_cd_receipts',
                                'tests/test_operator_api.py::test_operator_independent_secure_host_review_surface_reports_batch_ck_receipts',
                                'tests/test_operator_api.py::test_operator_container_grade_secure_host_surface_reports_batch_ct_receipts',
                                'tests/test_operator_api.py::test_operator_certified_secure_host_surface_reports_batch_db_receipts',
                                'tests/test_operator_api.py::test_operator_production_grade_secure_host_surface_reports_batch_dj_receipts',
                                'tests/test_operator_api.py::test_operator_post_dp_secure_host_surface_reports_batch_dr_receipts',
                                'tests/test_operator_api.py::test_operator_post_dx_formal_secure_runtime_surface_reports_batch_dz_receipts',
                                'tests/test_operator_api.py::test_operator_computer_use_benchmark_surface_reports_policy_and_receipts',
                                'tests/test_operator_api.py::test_operator_m2_execution_benchmark_surface_reports_completion_policy'],
 'tests/test_operator_control_certification.py': ['tests/test_operator_control_certification.py::test_operator_control_certification_report_runs_de_suites'],
 'tests/test_operator_control_production_certification.py': ['tests/test_operator_control_production_certification.py::test_operator_control_production_certification_report_runs_dm_suites'],
 'tests/test_operator_mission_control.py': ['tests/test_operator_mission_control.py::test_operator_mission_control_report_runs_cw_suites'],
 'tests/test_post_dp_browser_computer_use_reliability.py': ['tests/test_post_dp_browser_computer_use_reliability.py::test_post_dp_browser_computer_use_reliability_report_runs_all_gates'],
 'tests/test_post_dp_guardian_memory_gap_closure.py': ['tests/test_post_dp_guardian_memory_gap_closure.py::test_post_dp_guardian_memory_report_runs_all_dt_suites'],
 'tests/test_post_dp_marketplace_lifecycle_gap_closure.py': ['tests/test_post_dp_marketplace_lifecycle_gap_closure.py::test_post_dp_marketplace_lifecycle_report_runs_all_dv_suites'],
 'tests/test_production_marketplace_security.py': ['tests/test_production_marketplace_security.py::test_production_marketplace_security_report_runs_all_batch_co_suites'],
 'tests/test_production_operator_control.py': ['tests/test_production_operator_control.py::test_production_operator_control_report_runs_cb_suites'],
 'tests/test_production_reach_hardening.py': ['tests/test_production_reach_hardening.py::test_production_reach_browser_voice_report_exposes_ci_gated_posture'],
 'tests/test_production_reach_voice_mobile.py': ['tests/test_production_reach_voice_mobile.py::test_production_reach_voice_mobile_report_exposes_ci_gated_posture'],
 'tests/test_production_secure_marketplace.py': ['tests/test_production_secure_marketplace.py::test_production_secure_marketplace_report_runs_all_batch_df_suites'],
 'tests/test_production_sla_orchestration.py': ['tests/test_production_sla_orchestration.py::test_production_sla_orchestration_report_runs_batch_cj_suites'],
 'tests/test_production_workflow_guarantees.py': ['tests/test_production_workflow_guarantees.py::test_production_workflow_guarantees_report_exposes_persisted_runtime_snapshot',
                                                  'tests/test_production_workflow_guarantees.py::test_production_workflow_guarantees_report_runs_da_suites'],
 'tests/test_reach_voice_production_ops.py': ['tests/test_reach_voice_production_ops.py::test_reach_voice_production_ops_report_exposes_ci_gated_posture'],
 'tests/test_safe_browser_computer_use.py': ['tests/test_safe_browser_computer_use.py::test_safe_browser_computer_use_report_runs_all_batch_cp_suites']}


FULLY_RETIRED_EVAL_INVOCATIONS = {
    ("tests/test_operator_api.py", "tests/test_operator_api.py::marketplace_and_ecosystem"),
}


RUNTIME_HEAVY_FILE_TIMEOUTS: dict[str, int] = {
    "tests/test_approvals_api.py": 1_200,
    "tests/test_context_window.py": 1_200,
    "tests/test_delivery.py": 1_200,
    "tests/test_eval_harness.py": 1_500,
    "tests/test_extensions_api.py": 1_500,
    "tests/test_observer_api.py": 1_200,
    "tests/test_tools_api.py": 1_500,
    "tests/test_workflows.py": 1_500,
}

SPECIALIZED_TEST_INVOCATIONS: dict[str, list[tuple[str, list[str]]]] = {
    "tests/test_capabilities_api.py": [
        (
            "tests/test_capabilities_api.py::overview_and_catalog",
            [
                "tests/test_capabilities_api.py",
                "-k",
                "load_starter_packs or attach_ or mcp_status or doctor_reports or capabilities_overview",
            ],
        ),
        (
            "tests/test_capabilities_api.py::starter_pack_activation_foundations",
            [
                "tests/test_capabilities_api.py",
                "-k",
                "activate_starter_pack_enables_seeded_assets or activate_manifest_backed_starter_pack_works or ensure_bundled_workflow_available",
            ],
        ),
        (
            "tests/test_capabilities_api.py::starter_pack_activation_bundled_core",
            [
                "tests/test_capabilities_api.py",
                "-k",
                "activate_bundled_core_capability_pack_uses_manifest_runtime or activate_bundled_core_capability_pack_uses_real_catalog_install",
            ],
        ),
        (
            "tests/test_capabilities_api.py::starter_pack_activation_approvals_and_degraded",
            [
                "tests/test_capabilities_api.py",
                "-k",
                "activate_starter_pack_requires_catalog_install_approval or activate_starter_pack_preflights_all_approvals_without_consuming_them or activate_starter_pack_reports_degraded_when_enable_fails",
            ],
        ),
        (
            "tests/test_capabilities_api.py::bootstrap_manual_routes",
            [
                "tests/test_capabilities_api.py",
                "-k",
                "capability_bootstrap_leaves_policy_changes_manual or capability_bootstrap_leaves_mcp_enable_actions_manual or capability_bootstrap_leaves_extension_enable_actions_manual",
            ],
        ),
        (
            "tests/test_capabilities_api.py::bootstrap_apply_and_validation",
            [
                "tests/test_capabilities_api.py",
                "-k",
                "capability_preflight_returns_workflow_and_runbook_repair_metadata or capability_bootstrap_can_apply_low_risk_toggle_actions or capability_bootstrap_does_not_reclassify_low_risk_actions_as_manual_after_failed_apply or workflow_draft_validation_and_save",
            ],
        ),
        # Catch-all (#1587): tests added or renamed after the buckets above were
        # written land here instead of falling out of every bucket silently.
        (
            "tests/test_capabilities_api.py::remaining",
            [
                "tests/test_capabilities_api.py",
                "-k",
                (
                    "not (load_starter_packs or attach_ or mcp_status or doctor_reports or capabilities_overview "
                    "or activate_starter_pack_enables_seeded_assets or activate_manifest_backed_starter_pack_works "
                    "or ensure_bundled_workflow_available "
                    "or activate_bundled_core_capability_pack_uses_manifest_runtime "
                    "or activate_bundled_core_capability_pack_uses_real_catalog_install "
                    "or activate_starter_pack_requires_catalog_install_approval "
                    "or activate_starter_pack_preflights_all_approvals_without_consuming_them "
                    "or activate_starter_pack_reports_degraded_when_enable_fails "
                    "or capability_bootstrap_leaves_policy_changes_manual "
                    "or capability_bootstrap_leaves_mcp_enable_actions_manual "
                    "or capability_bootstrap_leaves_extension_enable_actions_manual "
                    "or capability_preflight_returns_workflow_and_runbook_repair_metadata "
                    "or capability_bootstrap_can_apply_low_risk_toggle_actions "
                    "or capability_bootstrap_does_not_reclassify_low_risk_actions_as_manual_after_failed_apply "
                    "or workflow_draft_validation_and_save)"
                ),
            ],
        ),
    ],
    "tests/test_delivery.py": [
        (
            "tests/test_delivery.py::channel_and_bundle",
            [
                "tests/test_delivery.py",
                "-k",
                "native_channel or channel_routing or queued_bundle",
            ],
        ),
        (
            "tests/test_delivery.py::remaining",
            [
                "tests/test_delivery.py",
                "-k",
                "not (native_channel or channel_routing or queued_bundle)",
            ],
        ),
    ],
    "tests/test_e2e_conversation.py": [
        (
            "tests/test_e2e_conversation.py::test_full_message_flow",
            [
                "tests/test_e2e_conversation.py::TestE2EConversation::test_full_message_flow",
            ],
        ),
        (
            "tests/test_e2e_conversation.py::test_seq_numbers_monotonically_increase",
            [
                "tests/test_e2e_conversation.py::TestE2EConversation::test_seq_numbers_monotonically_increase",
            ],
        ),
        (
            "tests/test_e2e_conversation.py::test_tool_name_in_step_content",
            [
                "tests/test_e2e_conversation.py::TestE2EConversation::test_tool_name_in_step_content",
            ],
        ),
        (
            "tests/test_e2e_conversation.py::test_agent_run_success_is_written_to_audit_log",
            [
                "tests/test_e2e_conversation.py::TestE2EConversation::test_agent_run_success_is_written_to_audit_log",
            ],
        ),
        (
            "tests/test_e2e_conversation.py::test_high_risk_tool_sends_approval_required_message",
            [
                "tests/test_e2e_conversation.py::TestE2EConversation::test_high_risk_tool_sends_approval_required_message",
            ],
        ),
        (
            "tests/test_e2e_conversation.py::test_missing_input_sends_clarification_required_message",
            [
                "tests/test_e2e_conversation.py::TestE2EConversation::test_missing_input_sends_clarification_required_message",
            ],
        ),
        (
            "tests/test_e2e_conversation.py::test_timeout_logs_only_timed_out_runtime_event",
            [
                "tests/test_e2e_conversation.py::TestE2EConversation::test_timeout_logs_only_timed_out_runtime_event",
            ],
        ),
        (
            "tests/test_e2e_conversation.py::test_secret_values_are_redacted_in_streamed_messages",
            [
                "tests/test_e2e_conversation.py::TestE2EConversation::test_secret_values_are_redacted_in_streamed_messages",
            ],
        ),
        (
            "tests/test_e2e_conversation.py::test_resume_message_does_not_duplicate_user_turn",
            [
                "tests/test_e2e_conversation.py::TestE2EConversation::test_resume_message_does_not_duplicate_user_turn",
            ],
        ),
        # Catch-all (#1587): tests added or renamed after the node IDs above were
        # written land here instead of falling out of every invocation silently.
        (
            "tests/test_e2e_conversation.py::remaining",
            [
                "tests/test_e2e_conversation.py",
                "-k",
                (
                    "not (test_full_message_flow or test_seq_numbers_monotonically_increase "
                    "or test_tool_name_in_step_content or test_agent_run_success_is_written_to_audit_log "
                    "or test_high_risk_tool_sends_approval_required_message "
                    "or test_missing_input_sends_clarification_required_message "
                    "or test_timeout_logs_only_timed_out_runtime_event "
                    "or test_secret_values_are_redacted_in_streamed_messages "
                    "or test_resume_message_does_not_duplicate_user_turn)"
                ),
            ],
        ),
    ],
    "tests/test_eval_harness.py": [
        (
            "tests/test_eval_harness.py::runtime_group_1",
            [
                "tests/test_eval_harness.py",
                "-k",
                (
                    "test_run_runtime_evals_passes_group_1 "
                    "and not source_report_action_workflow_behavior "
                    "and not chat_model_wrapper_runtime_eval_details "
                    "and not rest_chat_behavior_runtime_eval_details "
                    "and not rest_chat_approval_contract_runtime_eval_details "
                    "and not rest_chat_timeout_contract_runtime_eval_details "
                    "and not websocket_chat_behavior_runtime_eval_details "
                    "and not websocket_chat_approval_contract_runtime_eval_details "
                    "and not websocket_chat_timeout_contract_runtime_eval_details"
                ),
            ],
        ),
        (
            "tests/test_eval_harness.py::test_chat_model_wrapper_runtime_eval_details",
            [
                "tests/test_eval_harness.py",
                "-k",
                "test_chat_model_wrapper_runtime_eval_details",
            ],
        ),
        (
            "tests/test_eval_harness.py::test_rest_chat_behavior_runtime_eval_details",
            [
                "tests/test_eval_harness.py",
                "-k",
                "test_rest_chat_behavior_runtime_eval_details",
            ],
        ),
        (
            "tests/test_eval_harness.py::test_rest_chat_approval_contract_runtime_eval_details",
            [
                "tests/test_eval_harness.py",
                "-k",
                "test_rest_chat_approval_contract_runtime_eval_details",
            ],
        ),
        (
            "tests/test_eval_harness.py::test_rest_chat_timeout_contract_runtime_eval_details",
            [
                "tests/test_eval_harness.py",
                "-k",
                "test_rest_chat_timeout_contract_runtime_eval_details",
            ],
        ),
        (
            "tests/test_eval_harness.py::test_websocket_chat_behavior_runtime_eval_details",
            [
                "tests/test_eval_harness.py",
                "-k",
                "test_websocket_chat_behavior_runtime_eval_details",
            ],
        ),
        (
            "tests/test_eval_harness.py::test_websocket_chat_approval_contract_runtime_eval_details",
            [
                "tests/test_eval_harness.py",
                "-k",
                "test_websocket_chat_approval_contract_runtime_eval_details",
            ],
        ),
        (
            "tests/test_eval_harness.py::test_websocket_chat_timeout_contract_runtime_eval_details",
            [
                "tests/test_eval_harness.py",
                "-k",
                "test_websocket_chat_timeout_contract_runtime_eval_details",
            ],
        ),
        (
            "tests/test_eval_harness.py::test_source_report_action_workflow_behavior_runtime_eval_details",
            [
                "tests/test_eval_harness.py",
                "-k",
                "test_source_report_action_workflow_behavior_runtime_eval_details",
            ],
        ),
        (
            "tests/test_eval_harness.py::test_runtime_eval_scenarios_expose_expected_details",
            [
                "tests/test_eval_harness.py",
                "-k",
                "test_runtime_eval_scenarios_expose_expected_details",
            ],
        ),
        (
            "tests/test_eval_harness.py::runtime_group_2",
            [
                "tests/test_eval_harness.py",
                "-k",
                "test_run_runtime_evals_passes_group_2",
            ],
        ),
        (
            "tests/test_eval_harness.py::runtime_group_3",
            [
                "tests/test_eval_harness.py",
                "-k",
                "test_run_runtime_evals_passes_group_3",
            ],
        ),
        (
            "tests/test_eval_harness.py::runtime_group_4",
            [
                "tests/test_eval_harness.py",
                "-k",
                "test_run_runtime_evals_passes_group_4",
            ],
        ),
        (
            "tests/test_eval_harness.py::remaining",
            [
                "tests/test_eval_harness.py",
                "-k",
                (
                    "not (test_run_runtime_evals_passes_group_1 "
                    "or test_chat_model_wrapper_runtime_eval_details "
                    "or test_rest_chat_behavior_runtime_eval_details "
                    "or test_rest_chat_approval_contract_runtime_eval_details "
                    "or test_rest_chat_timeout_contract_runtime_eval_details "
                    "or test_websocket_chat_behavior_runtime_eval_details "
                    "or test_websocket_chat_approval_contract_runtime_eval_details "
                    "or test_websocket_chat_timeout_contract_runtime_eval_details "
                    "or test_source_report_action_workflow_behavior_runtime_eval_details "
                    "or test_runtime_eval_scenarios_expose_expected_details "
                    "or test_run_runtime_evals_passes_group_2 "
                    "or test_run_runtime_evals_passes_group_3 "
                    "or test_run_runtime_evals_passes_group_4)"
                ),
            ],
        ),
    ],
    "tests/test_observer_api.py": [
        (
            "tests/test_observer_api.py::continuity_and_notifications",
            [
                "tests/test_observer_api.py",
                "-k",
                "continuity or native_notification or intervention_feedback",
            ],
        ),
        (
            "tests/test_observer_api.py::remaining",
            [
                "tests/test_observer_api.py",
                "-k",
                "not (continuity or native_notification or intervention_feedback)",
            ],
        ),
    ],
    "tests/test_operator_api.py": [
        (
            "tests/test_operator_api.py::timeline_control_and_release_gates",
            [
                "tests/test_operator_api.py",
                "-k",
                (
                    "timeline or control_plane or benchmark_proof or final_parity "
                    "or final_production or full_parity or post_cq or post_dq_dw"
                ),
            ],
        ),
        (
            "tests/test_operator_api.py::marketplace_and_ecosystem",
            [
                "tests/test_operator_api.py",
                "-k",
                "marketplace or capability_pack or governed_ecosystem or governed_improvement",
            ],
        ),
        (
            "tests/test_operator_api.py::browser_computer_use",
            [
                "tests/test_operator_api.py",
                "-k",
                "(browser or computer_use) and not (reach or voice or multimodal)",
            ],
        ),
        (
            "tests/test_operator_api.py::workflow_orchestration",
            [
                "tests/test_operator_api.py",
                "-k",
                # ``not timeline`` keeps the split a partition (#1587): timeline
                # workflow surfaces belong to the timeline bucket, not both.
                "(orchestration or (workflow and not timeline) or durable or sla)",
            ],
        ),
        (
            "tests/test_operator_api.py::operator_control",
            [
                "tests/test_operator_api.py",
                "-k",
                # ``not control_plane`` keeps the split a partition (#1587):
                # control-plane surfaces belong to the timeline bucket, not both.
                (
                    "cockpit or (operator_control and not control_plane) or operator_debugging or dense_operator "
                    "or control_population or control_certification"
                ),
            ],
        ),
        (
            "tests/test_operator_api.py::guardian_memory_learning",
            [
                "tests/test_operator_api.py",
                "-k",
                "guardian or memory or learning",
            ],
        ),
        (
            "tests/test_operator_api.py::reach_voice_and_security",
            [
                "tests/test_operator_api.py",
                "-k",
                (
                    "reach or voice or multimodal or trust_boundary or secure_capability "
                    "or secure_host or isolation"
                ),
            ],
        ),
        (
            "tests/test_operator_api.py::remaining",
            [
                "tests/test_operator_api.py",
                "-k",
                (
                    "not (timeline or control_plane or benchmark_proof or final_parity "
                    "or final_production or full_parity or post_cq or post_dq_dw "
                    "or marketplace or capability_pack or governed_ecosystem "
                    "or governed_improvement or browser or computer_use or orchestration "
                    "or workflow or durable or sla or cockpit or operator_control "
                    "or operator_debugging or dense_operator or control_population "
                    "or control_certification or guardian or memory or learning "
                    "or reach or voice or multimodal or trust_boundary or secure_capability "
                    "or secure_host or isolation)"
                ),
            ],
        ),
    ],
    "tests/test_tools_api.py": [
        (
            "tests/test_tools_api.py::native_policy_modes",
            [
                "tests/test_tools_api.py",
                "-k",
                "full_mode_includes_execute_code or safe_mode_keeps_clarify_available or safe_mode_keeps_todo_available or safe_mode_keeps_session_search_available or safe_mode_keeps_browser_session_available or safe_mode_keeps_get_scheduled_jobs_available or balanced_mode_hides_full_only_tools",
            ],
        ),
        (
            "tests/test_tools_api.py::delegation_and_scheduler",
            [
                "tests/test_tools_api.py",
                "-k",
                "balanced_mode_keeps_delegate_task_available or balanced_mode_keeps_manage_scheduled_job_available or hides_delegate_task_when_delegation_is_disabled",
            ],
        ),
        (
            "tests/test_tools_api.py::mcp_policy_surface",
            [
                "tests/test_tools_api.py",
                "-k",
                "hides_mcp_tools_when_disabled or marks_mcp_tools_as_approval_required_in_approval_mode or marks_authenticated_mcp_tools_with_narrower_boundary or allows_mcp_tools_with_balanced_native_policy_when_mcp_approval_enabled",
            ],
        ),
        (
            "tests/test_tools_api.py::workflow_boundary_surface",
            [
                "tests/test_tools_api.py",
                "-k",
                "surfaces_workflow_execution_boundaries",
            ],
        ),
        # Catch-all (#1587): tests added or renamed after the buckets above were
        # written land here instead of falling out of every bucket silently.
        (
            "tests/test_tools_api.py::remaining",
            [
                "tests/test_tools_api.py",
                "-k",
                (
                    "not (full_mode_includes_execute_code or safe_mode_keeps_clarify_available "
                    "or safe_mode_keeps_todo_available or safe_mode_keeps_session_search_available "
                    "or safe_mode_keeps_browser_session_available "
                    "or safe_mode_keeps_get_scheduled_jobs_available "
                    "or balanced_mode_hides_full_only_tools "
                    "or balanced_mode_keeps_delegate_task_available "
                    "or balanced_mode_keeps_manage_scheduled_job_available "
                    "or hides_delegate_task_when_delegation_is_disabled "
                    "or hides_mcp_tools_when_disabled "
                    "or marks_mcp_tools_as_approval_required_in_approval_mode "
                    "or marks_authenticated_mcp_tools_with_narrower_boundary "
                    "or allows_mcp_tools_with_balanced_native_policy_when_mcp_approval_enabled "
                    "or surfaces_workflow_execution_boundaries)"
                ),
            ],
        ),
    ],
    "tests/test_workflows.py": [
        (
            "tests/test_workflows.py::approval_and_legacy_boundary_drift",
            [
                "tests/test_workflows.py",
                "-k",
                "approval_context or legacy_checkpoint",
            ],
        ),
        (
            "tests/test_workflows.py::authenticated_source_boundary_drift",
            [
                "tests/test_workflows.py",
                "-k",
                "authenticated_source",
            ],
        ),
        (
            "tests/test_workflows.py::delegation_boundary_drift",
            [
                "tests/test_workflows.py",
                "-k",
                # ``not approval_context`` keeps the split a partition (#1587):
                # the approval-context delegation test belongs to the first bucket.
                "(delegated_specialist or delegated_tool_inventory) and not approval_context",
            ],
        ),
        (
            "tests/test_workflows.py::history_and_projection_surface",
            [
                "tests/test_workflows.py",
                "-k",
                "projects_history or stored_fingerprint or pending_run_lacks_tracked_authenticated_context or marks_waiting_runs_as_awaiting_approval or does_not_suggest_tool_policy or hides_later_retry_draft or disambiguates_duplicate_fingerprinted_runs",
            ],
        ),
        (
            "tests/test_workflows.py::resume_plan_branching_surface",
            [
                "tests/test_workflows.py",
                "-k",
                "returns_structured_branch_metadata or rejects_approval_gate or rejects_noninitial_checkpoint or blocks_branching_past_pending_approval_gate or falls_back_to_scoped_run_lookup",
            ],
        ),
        (
            "tests/test_workflows.py::remaining_boundary_surface",
            [
                "tests/test_workflows.py",
                "-k",
                "not (approval_context or authenticated_source or delegated_specialist or delegated_tool_inventory or legacy_checkpoint or projects_history or stored_fingerprint or pending_run_lacks_tracked_authenticated_context or marks_waiting_runs_as_awaiting_approval or does_not_suggest_tool_policy or hides_later_retry_draft or disambiguates_duplicate_fingerprinted_runs or returns_structured_branch_metadata or rejects_approval_gate or rejects_noninitial_checkpoint or blocks_branching_past_pending_approval_gate or falls_back_to_scoped_run_lookup)",
            ],
        ),
    ],
}


def timeout_for_file(path: str, default_timeout_seconds: int | None) -> int | None:
    hinted_timeout = RUNTIME_HEAVY_FILE_TIMEOUTS.get(path)
    if default_timeout_seconds is None:
        return hinted_timeout
    if hinted_timeout is None:
        return default_timeout_seconds
    return max(default_timeout_seconds, hinted_timeout)


def pytest_invocations_for_target(path: str) -> list[tuple[str, list[str]]]:
    return SPECIALIZED_TEST_INVOCATIONS.get(path, [(path, [path])])


def junit_report_path(junit_dir: Path, label: str) -> Path:
    """One JUnit file per invocation; the label is unique within a shard."""
    return junit_dir / f"{re.sub(r'[^A-Za-z0-9_.-]+', '_', label)}.xml"


def write_timeout_junit(path: Path, label: str, timeout_seconds: int | None, duration_s: float) -> None:
    """Record a whole-invocation kill, which leaves no pytest-written report."""
    message = f"invocation killed by the shard runner after {timeout_seconds}s; no per-test report was written"
    write_synthetic_junit(path, label, "shard-runner-timeout", message, duration_s)


def write_synthetic_junit(path: Path, label: str, case: str, message: str, duration_s: float) -> None:
    """One error case for an invocation that left no pytest-written report."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<testsuites><testsuite name={quoteattr(label)} tests="1" errors="1" failures="0" skipped="0" '
        f'time="{duration_s:.3f}"><testcase classname={quoteattr(label)} name={quoteattr(case)} '
        f'time="{duration_s:.3f}"><error message={quoteattr(message)} /></testcase></testsuite></testsuites>\n',
        encoding="utf-8",
    )


def run_shard_files(
    root: Path,
    files: list[str],
    *,
    pytest_args: list[str] | None = None,
    file_timeout_seconds: int | None = None,
    exclude_cancelled_eval_harness: bool = False,
    keep_going: bool = False,
    junit_dir: Path | None = None,
    no_tests_ok: bool = False,
) -> int:
    """Run each file in its own pytest process.

    By default the first failing invocation ends the shard. ``keep_going``
    runs every assigned invocation and returns the first non-zero code, so a
    single red file cannot hide the rest of the shard's failures (#1180).
    ``junit_dir`` writes one JUnit report per invocation (#1218); an
    invocation the runner kills gets a synthetic error report instead.
    """
    if not files:
        print("No backend tests assigned to this shard.")
        return 0

    failures: list[tuple[str, int]] = []
    observed: dict[str, float] = {}
    failed_paths: set[str] = set()
    extra_args = list(pytest_args or [])
    if "--no-cov" not in extra_args and not any(arg.startswith("--cov") for arg in extra_args):
        extra_args.append("--no-cov")
    for path in files:
        if exclude_cancelled_eval_harness and path == "tests/test_eval_harness.py":
            print("[backend-shard] RETIRED/NOT RUN tests/test_eval_harness.py: cancelled module; "
                  "228 top-level test definitions, including 13 ordinary contracts, "
                  "not selected for execution; not passed (source-definition counts)")
            continue
        retired_nodes = CANCELLED_EVAL_CONSUMER_NODES.get(path, []) if exclude_cancelled_eval_harness else []
        for node in retired_nodes:
            print(f"[backend-shard] RETIRED/NOT RUN {node}: cancelled campaign consumer; "
                  "one source definition not selected for execution; not passed")
        for label, invocation_args in pytest_invocations_for_target(path):
            if exclude_cancelled_eval_harness and (path, label) in FULLY_RETIRED_EVAL_INVOCATIONS:
                print(f"[backend-shard] RETIRED/NOT RUN {label}: "
                      "all 10 selected source definitions are cancelled campaign consumers; not passed")
                continue
            command = [sys.executable, "-m", "pytest", "-q", *invocation_args, *extra_args,
                       *(f"--deselect={node}" for node in retired_nodes)]
            report_path = junit_report_path(junit_dir, label) if junit_dir is not None else None
            if report_path is not None:
                report_path.parent.mkdir(parents=True, exist_ok=True)
                command += [f"--junitxml={report_path}", "-o", f"junit_suite_name={label}"]
            timeout_seconds = timeout_for_file(path, file_timeout_seconds)
            started_at = time.perf_counter()
            try:
                completed = subprocess.run(
                    command,
                    cwd=root,
                    check=False,
                    timeout=timeout_seconds,
                )
            except subprocess.TimeoutExpired:
                duration_s = time.perf_counter() - started_at
                print(
                    f"[backend-shard] {label} -> 124 ({duration_s:.2f}s) timed out after "
                    f"{timeout_seconds}s"
                )
                if report_path is not None:
                    write_timeout_junit(report_path, label, timeout_seconds, duration_s)
                failed_paths.add(path)
                if not keep_going:
                    return 124
                failures.append((label, 124))
                continue
            duration_s = time.perf_counter() - started_at
            observed[path] = observed.get(path, 0.0) + duration_s
            if completed.returncode != 0:
                failed_paths.add(path)
            print(
                f"[backend-shard] {label} -> {completed.returncode} ({duration_s:.2f}s)"
                f"{f' timeout={timeout_seconds}s' if timeout_seconds is not None else ''}"
            )
            if completed.returncode == 5 and no_tests_ok:
                # The quarantine lane selects only quarantined tests; a -k split
                # with none of them collects nothing, which is not a failure.
                print(f"[backend-shard] {label}: no test selected in this invocation")
                continue
            if completed.returncode != 0 and report_path is not None and not report_path.exists():
                # A crash, OOM kill or os._exit leaves pytest no chance to write XML.
                write_synthetic_junit(
                    report_path, label, "invocation-crashed",
                    f"pytest exited {completed.returncode} without writing a report", duration_s,
                )
            if completed.returncode != 0:
                if not keep_going:
                    return completed.returncode
                failures.append((label, completed.returncode))
    passing = {path: seconds for path, seconds in observed.items() if path not in failed_paths}
    for line in stale_duration_warnings(passing, load_measured_durations()):
        print(line)
    if failures:
        print(f"[backend-shard] {len(failures)} failing invocation(s):")
        for label, code in failures:
            print(f"[backend-shard] FAILED {label} -> {code}")
        return failures[0][1]
    return 0


def lane_pytest_args(*, quarantine: str | None = None, shuffle_seed: int | None = None) -> list[str]:
    """Plugin arguments for the quarantine and random-order lanes (#1220)."""
    args: list[str] = []
    if quarantine is not None:
        args += ["-p", "scripts.pytest_quarantine", f"--quarantine={quarantine}"]
    if shuffle_seed is not None:
        print(f"[backend-shard] shuffle seed {shuffle_seed} (replay: --shuffle-seed={shuffle_seed})")
        args += ["-p", "scripts.pytest_shuffle", f"--shuffle-seed={shuffle_seed}"]
    return args


def run_shard_single_process(
    root: Path,
    files: list[str],
    *,
    pytest_args: list[str] | None = None,
    exclude_cancelled_eval_harness: bool = False,
    junit_dir: Path | None = None,
    timeout_seconds: int | None = None,
    reverse: bool = False,
) -> int:
    """Run every assigned file in one pytest process (#1220).

    CI normally gives each file its own process, which hides state one file
    leaks into the next. This lane exposes it. The specialized ``-k`` splits
    are not applied: each file runs whole. Retirement matches the per-file
    runner because every node of a fully retired invocation is also listed
    in ``CANCELLED_EVAL_CONSUMER_NODES`` (pinned by a test) and deselected.
    ``timeout_seconds`` kills the process in time to leave a synthetic JUnit
    error (as does a crash without a report), so the job still uploads one.
    """
    selected = [path for path in files
                if not (exclude_cancelled_eval_harness and path == "tests/test_eval_harness.py")]
    if reverse:
        # Files in reverse order (#1223): state one file leaves for the next is
        # seen from the other side. Tests within a file keep their order.
        selected.reverse()
    label = "single-process-reversed" if reverse else "single-process"
    if not selected:
        print("No backend tests assigned to this shard.")
        return 0
    extra_args = list(pytest_args or [])
    if "--no-cov" not in extra_args and not any(arg.startswith("--cov") for arg in extra_args):
        extra_args.append("--no-cov")
    deselect = [f"--deselect={node}" for path in selected
                for node in (CANCELLED_EVAL_CONSUMER_NODES.get(path, []) if exclude_cancelled_eval_harness else [])]
    command = [sys.executable, "-m", "pytest", "-q", *selected, *extra_args, *deselect]
    report = junit_dir / f"{label}.xml" if junit_dir is not None else None
    if report is not None:
        junit_dir.mkdir(parents=True, exist_ok=True)
        command += [f"--junitxml={report}", "-o", f"junit_suite_name={label}"]
    print(f"[backend-shard] single process: {len(selected)} file(s){', reversed' if reverse else ''}")
    started_at = time.perf_counter()
    try:
        completed = subprocess.run(command, cwd=root, check=False, timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        duration_s = time.perf_counter() - started_at
        print(f"[backend-shard] {label} -> 124 ({duration_s:.2f}s) timed out after {timeout_seconds}s")
        if report is not None:
            write_timeout_junit(report, label, timeout_seconds, duration_s)
        return 124
    duration_s = time.perf_counter() - started_at
    print(f"[backend-shard] {label} -> {completed.returncode} ({duration_s:.2f}s)")
    if completed.returncode != 0 and report is not None and not report.exists():
        write_synthetic_junit(report, label, "invocation-crashed",
                              f"pytest exited {completed.returncode} without writing a report", duration_s)
    return completed.returncode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shard-count", type=int)
    parser.add_argument("--shard-index", type=int)
    parser.add_argument(
        "--files", nargs="+", default=None,
        help="run these test files (relative to backend/) instead of a shard, with the same per-file "
             "handling (-k splits and retired nodes)",
    )
    parser.add_argument("--file-timeout-seconds", type=int, default=None)
    parser.add_argument(
        "--exclude-cancelled-eval-harness", action="store_true",
        help="CI policy: retire only tests/test_eval_harness.py from execution and report it as not run",
    )
    parser.add_argument(
        "--keep-going", action="store_true",
        help="run every assigned file even after a failure; exit with the first failure's code",
    )
    parser.add_argument(
        "--junit-dir", type=Path, default=None,
        help="write one JUnit XML report per pytest invocation into this directory",
    )
    parser.add_argument(
        "--quarantine", choices=("exclude", "only"), default=None,
        help="exclude: skip tests marked quarantine(issue=...) (blocking lanes); only: run nothing else "
             "(the non-blocking quarantine lane) (#1220)",
    )
    parser.add_argument(
        "--shuffle-seed", type=int, default=None,
        help="run each invocation's tests in this seeded random order (printed; #1220)",
    )
    parser.add_argument(
        "--single-process-timeout-seconds", type=int, default=None,
        help="kill a --single-process run after this long and record a synthetic JUnit error",
    )
    parser.add_argument(
        "--single-process", action="store_true",
        help="run the whole shard as one pytest process to expose cross-file leaks (#1220)",
    )
    parser.add_argument(
        "--reverse", action="store_true",
        help="with --single-process: run the shard's files in reverse order (#1223)",
    )
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    # Progress lines must reach the job log as each file ends, not at exit:
    # a shard killed by the step timeout otherwise shows no timing at all.
    sys.stdout.reconfigure(line_buffering=True)

    root = Path(__file__).resolve().parents[1]
    if args.files is not None:
        files = list(args.files)
    elif args.shard_count is None or args.shard_index is None:
        parser.error("give --shard-count and --shard-index, or --files")
    else:
        files = shard_for_index(root, shard_count=args.shard_count, shard_index=args.shard_index)
    extra_args = list(args.pytest_args)
    if extra_args[:1] == ["--"]:
        extra_args = extra_args[1:]
    extra_args = lane_pytest_args(quarantine=args.quarantine, shuffle_seed=args.shuffle_seed) + extra_args
    if args.reverse and not args.single_process:
        parser.error("--reverse applies to --single-process only")
    if args.single_process:
        return run_shard_single_process(
            root,
            files,
            pytest_args=extra_args,
            exclude_cancelled_eval_harness=args.exclude_cancelled_eval_harness,
            junit_dir=args.junit_dir.resolve() if args.junit_dir is not None else None,
            timeout_seconds=args.single_process_timeout_seconds,
            reverse=args.reverse,
        )
    return run_shard_files(
        root,
        files,
        pytest_args=extra_args,
        file_timeout_seconds=args.file_timeout_seconds,
        exclude_cancelled_eval_harness=args.exclude_cancelled_eval_harness,
        keep_going=args.keep_going,
        junit_dir=args.junit_dir.resolve() if args.junit_dir is not None else None,
        no_tests_ok=args.quarantine == "only",
    )


if __name__ == "__main__":
    raise SystemExit(main())

from tests.support.composition import delegation_default
import asyncio
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from tests.support.network import deny_sockets, fixture_dns  # noqa: F401 - fixtures

from src.cockpit.production_operator_control import (
    PRODUCTION_OPERATOR_CONTROL_BLOCKED_CLAIMS,
    PRODUCTION_OPERATOR_CONTROL_CLAIM_BOUNDARY,
    PRODUCTION_OPERATOR_CONTROL_PARITY_SCENARIO_NAMES,
    PRODUCTION_PARITY_TRAIN_SCENARIO_NAMES,
)
from src.cockpit.dense_operator_recovery import (
    DENSE_OPERATOR_RECOVERY_BLOCKED_CLAIMS,
    DENSE_OPERATOR_RECOVERY_CLAIM_BOUNDARY,
)
from src.cockpit.operator_mission_control import (
    LONG_WORK_DEBUGGING_SLO_SCENARIO_NAMES,
    NAMED_BASELINE_COCKPIT_COMPARISON_SCENARIO_NAMES,
    OPERATOR_CONTROL_POPULATION_STUDY_SCENARIO_NAMES,
    OPERATOR_MISSION_CONTROL_BLOCKED_CLAIMS,
    OPERATOR_MISSION_CONTROL_CLAIM_BOUNDARY,
)
from src.cockpit.operator_control_certification import (
    LONG_WORK_RECOVERY_SLO_V2_SCENARIO_NAMES,
    MISSION_CONTROL_POPULATION_STUDY_V2_SCENARIO_NAMES,
    OPERATOR_CONTROL_CERTIFICATION_BLOCKED_CLAIMS,
    OPERATOR_CONTROL_CERTIFICATION_CLAIM_BOUNDARY,
    OPERATOR_CONTROL_CERTIFICATION_V1_SCENARIO_NAMES,
    OPERATOR_ERROR_DETECTABILITY_V1_SCENARIO_NAMES,
    REQUIRED_OPERATOR_CONTROL_ACTIONS,
)
from src.cockpit.operator_control_production_certification import (
    AUTHORITY_TRANSFER_RECOVERY_V1_SCENARIO_NAMES,
    OPERATOR_CONTROL_CERTIFICATION_V2_SCENARIO_NAMES,
    OPERATOR_CONTROL_FALSE_CLAIM_SCAN_V1_SCENARIO_NAMES,
    OPERATOR_CONTROL_LIVE_POPULATION_V1_SCENARIO_NAMES,
    OPERATOR_CONTROL_PRODUCTION_CERTIFICATION_BLOCKED_CLAIMS,
    OPERATOR_CONTROL_PRODUCTION_CERTIFICATION_CLAIM_BOUNDARY,
    REQUIRED_DM_OPERATOR_CONTROLS,
    TAMPER_EVIDENT_AUDIT_CANDIDATE_V1_SCENARIO_NAMES,
)
from src.cockpit.post_dp_operator_debugging_recovery import (
    AUTHORITY_TRANSFER_INTEGRITY_V2_SCENARIO_NAMES,
    DENSE_LONG_WORK_DEBUGGING_V2_SCENARIO_NAMES,
    OPERATOR_AUDIT_ACCESSIBILITY_V2_SCENARIO_NAMES,
    OPERATOR_CONTROL_FALSE_CLAIM_SCAN_V2_SCENARIO_NAMES,
    OPERATOR_EFFORT_REDUCTION_V2_SCENARIO_NAMES,
    OPERATOR_RECOVERY_SLO_V3_SCENARIO_NAMES,
    POST_DP_OPERATOR_DEBUGGING_RECOVERY_CONTROL_BLOCKED_CLAIMS,
    POST_DP_OPERATOR_DEBUGGING_RECOVERY_CONTROL_CLAIM_BOUNDARY,
    POST_DP_OPERATOR_DEBUGGING_RECOVERY_CONTROL_SCENARIO_NAMES,
    POST_DP_OPERATOR_DEBUGGING_RECOVERY_CONTROL_SURFACE,
    REQUIRED_DU_OPERATOR_CONTROLS,
)
from src.extensions.marketplace_lifecycle import (
    CAPABILITY_ROLLBACK_FAILURE_DIAGNOSTICS_SCENARIO_NAMES,
    GOVERNED_CAPABILITY_LIFECYCLE_V2_SCENARIO_NAMES,
    MARKETPLACE_GRADE_CAPABILITY_LIFECYCLE_SCENARIO_NAMES,
    MARKETPLACE_LIFECYCLE_BLOCKED_CLAIMS,
    MARKETPLACE_LIFECYCLE_CLAIM_BOUNDARY,
)
from src.extensions.live_marketplace_attestation import (
    LIVE_MARKETPLACE_ATTESTATION_BLOCKED_CLAIMS,
    LIVE_MARKETPLACE_ATTESTATION_CLAIM_BOUNDARY,
    MARKETPLACE_OPERATIONS_INCIDENT_DRILL_SCENARIO_NAMES,
    PUBLISHER_REVIEW_AND_PACKAGE_TRUST_SCENARIO_NAMES,
    THIRD_PARTY_MARKETPLACE_ATTESTATION_SCENARIO_NAMES,
)
from src.extensions.production_marketplace_security import (
    HOSTILE_ECOSYSTEM_PACKAGE_DRILLS_SCENARIO_NAMES,
    INDEPENDENT_PACKAGE_SECURITY_REVIEW_SCENARIO_NAMES,
    MARKETPLACE_ROLLBACK_QUARANTINE_DIAGNOSTICS_SCENARIO_NAMES,
    PACKAGE_NETWORK_INCIDENT_OPERATIONS_SCENARIO_NAMES,
    PRODUCTION_MARKETPLACE_SECURITY_BLOCKED_CLAIMS,
    PRODUCTION_MARKETPLACE_SECURITY_CLAIM_BOUNDARY,
    PUBLISHER_TRUST_VULNERABILITY_HANDLING_SCENARIO_NAMES,
)
from src.extensions.marketplace_security_corpus import (
    CONTINUOUS_VULNERABILITY_MONITORING_SCENARIO_NAMES,
    MARKETPLACE_SECURITY_CORPUS_BLOCKED_CLAIMS,
    MARKETPLACE_SECURITY_CORPUS_CLAIM_BOUNDARY,
    MARKETPLACE_SECURITY_CORPUS_SCENARIO_NAMES,
    PUBLISHER_TRUST_OPERATIONS_SCENARIO_NAMES,
)
from src.extensions.production_secure_marketplace import (
    HOSTILE_PACKAGE_LIFECYCLE_GAUNTLET_V1_SCENARIO_NAMES,
    MARKETPLACE_LIVE_CORPUS_OPERATIONS_V2_SCENARIO_NAMES,
    PRODUCTION_SECURE_MARKETPLACE_BLOCKED_CLAIMS,
    PRODUCTION_SECURE_MARKETPLACE_CLAIM_BOUNDARY,
    PRODUCTION_SECURE_MARKETPLACE_V1_SCENARIO_NAMES,
    REQUIRED_HOSTILE_PACKAGE_DRILLS,
    REQUIRED_MARKETPLACE_LIFECYCLE_FLOWS,
    THIRD_PARTY_PACKAGE_SECURITY_CERTIFICATION_V1_SCENARIO_NAMES,
)
from src.extensions.marketplace_production_security import (
    ECOSYSTEM_SUPPLY_CHAIN_OPERATIONS_V1_SCENARIO_NAMES,
    HOSTILE_PACKAGE_LIFECYCLE_GAUNTLET_V2_SCENARIO_NAMES,
    MARKETPLACE_FALSE_CLAIM_SCAN_V1_SCENARIO_NAMES,
    MARKETPLACE_PRODUCTION_SECURITY_BLOCKED_CLAIMS,
    MARKETPLACE_PRODUCTION_SECURITY_CLAIM_BOUNDARY,
    MARKETPLACE_SECURITY_CERTIFICATION_TRACK_V1_SCENARIO_NAMES,
    PRODUCTION_SECURE_MARKETPLACE_LIVE_OPS_V2_SCENARIO_NAMES,
    PUBLISHER_TRUST_VULNERABILITY_OPS_V1_SCENARIO_NAMES,
)
from src.extensions.post_dp_marketplace_lifecycle_gap_closure import (
    HOSTILE_PACKAGE_LIFECYCLE_GAUNTLET_V3_SCENARIO_NAMES,
    MARKETPLACE_LIFECYCLE_FALSE_CLAIM_SCAN_V2_SCENARIO_NAMES,
    MARKETPLACE_LIFECYCLE_OPERATIONS_V3_SCENARIO_NAMES,
    MARKETPLACE_ROLLBACK_QUARANTINE_DIAGNOSTICS_V2_SCENARIO_NAMES,
    MARKETPLACE_SECURE_HOST_AUDIT_INTEGRATION_V1_SCENARIO_NAMES,
    MARKETPLACE_VULNERABILITY_MONITORING_V2_SCENARIO_NAMES,
    PACKAGE_REVIEW_WAIVER_POLICY_V2_SCENARIO_NAMES,
    POST_DP_CAPABILITY_MARKETPLACE_LIFECYCLE_GAP_CLOSURE_SCENARIO_NAMES,
    POST_DP_MARKETPLACE_LIFECYCLE_BLOCKED_CLAIMS,
    POST_DP_MARKETPLACE_LIFECYCLE_CLAIM_BOUNDARY,
)
from src.extensions.browser_provider_usability import (
    BROWSER_COMPUTER_USE_RECOVERY_DRILL_SCENARIO_NAMES,
    BROWSER_PROVIDER_USABILITY_BLOCKED_CLAIMS,
    BROWSER_PROVIDER_USABILITY_CLAIM_BOUNDARY,
    LIVE_MULTI_OPERATOR_USABILITY_STUDY_SCENARIO_NAMES,
    MANAGED_BROWSER_PROVIDER_ATTESTATION_SCENARIO_NAMES,
)
from src.extensions.safe_browser_computer_use import (
    AUTONOMOUS_BROWSER_SAFETY_SCENARIO_NAMES,
    BROWSER_PROVIDER_RELIABILITY_MATRIX_SCENARIO_NAMES,
    BROWSER_SESSION_PARTITIONING_SCENARIO_NAMES,
    INDEPENDENT_BROWSER_USABILITY_REVIEW_SCENARIO_NAMES,
    LIVE_BROWSER_TASK_DEPTH_SCENARIO_NAMES,
    SAFE_BROWSER_COMPUTER_USE_BLOCKED_CLAIMS,
    SAFE_BROWSER_COMPUTER_USE_CLAIM_BOUNDARY,
    SITE_SPECIFIC_BROWSER_RECOVERY_SCENARIO_NAMES,
)
from src.extensions.browser_computer_use_parity_depth import (
    BROWSER_AUTH_PARTITION_OPERATIONS_SCENARIO_NAMES,
    BROWSER_COMPUTER_USE_PARITY_DEPTH_BLOCKED_CLAIMS,
    BROWSER_COMPUTER_USE_PARITY_DEPTH_CLAIM_BOUNDARY,
    BROWSER_TASK_BREADTH_MATRIX_SCENARIO_NAMES,
    SITE_DRIFT_RECOVERY_SLO_SCENARIO_NAMES,
)
from src.extensions.full_browser_parity import (
    BROWSER_PARITY_EVIDENCE_BLOCKED_CLAIMS,
    BROWSER_PARITY_EVIDENCE_CLAIM_BOUNDARY,
    BROWSER_SESSION_PARTITION_CERTIFICATION_V1_SCENARIO_NAMES,
    FULL_BROWSER_PARITY_MATRIX_V1_SCENARIO_NAMES,
    REAL_SITE_DRIFT_RECOVERY_V2_SCENARIO_NAMES,
    REQUIRED_BROWSER_BOUNDARIES,
    REQUIRED_BROWSER_PROVIDER_MODES,
    REQUIRED_HOSTILE_BROWSER_CASES,
    SAFE_AUTONOMOUS_BROWSER_RUNTIME_V1_SCENARIO_NAMES,
)
from src.extensions.browser_computer_use_production import (
    BROWSER_COMPUTER_USE_PRODUCTION_BLOCKED_CLAIMS,
    BROWSER_COMPUTER_USE_PRODUCTION_CLAIM_BOUNDARY,
    BROWSER_COMPUTER_USE_PRODUCTION_SAFETY_V1_SCENARIO_NAMES,
    BROWSER_FALSE_CLAIM_SCAN_V1_SCENARIO_NAMES,
    BROWSER_PROVIDER_PARITY_CANDIDATE_V1_SCENARIO_NAMES,
    BROWSER_SESSION_PARTITION_ATTESTATION_V2_SCENARIO_NAMES,
    CREDENTIALED_SITE_RECOVERY_V1_SCENARIO_NAMES,
    SAFE_BROWSER_AUTOMATION_LIVE_OPS_V1_SCENARIO_NAMES,
)
from src.extensions.post_dp_browser_computer_use_reliability import (
    BROWSER_COMPUTER_USE_FALSE_CLAIM_SCAN_V2_SCENARIO_NAMES,
    BROWSER_CREDENTIALED_RECOVERY_V2_SCENARIO_NAMES,
    BROWSER_HOSTILE_PAGE_SAFETY_V2_SCENARIO_NAMES,
    BROWSER_LIVE_PROVIDER_RELIABILITY_V2_SCENARIO_NAMES,
    BROWSER_PROVIDER_DEGRADATION_V2_SCENARIO_NAMES,
    BROWSER_SESSION_BOUNDARY_ENFORCEMENT_V3_SCENARIO_NAMES,
    BROWSER_SITE_DRIFT_RECOVERY_V3_SCENARIO_NAMES,
    POST_DP_BROWSER_COMPUTER_USE_RELIABILITY_BLOCKED_CLAIMS,
    POST_DP_BROWSER_COMPUTER_USE_RELIABILITY_CLAIM_BOUNDARY,
    POST_DP_BROWSER_COMPUTER_USE_RELIABILITY_SCENARIO_NAMES,
    REQUIRED_DW_PROVIDER_MODES,
)
from src.extensions.production_reach_hardening import (
    BROWSER_COMPUTER_USE_RELIABILITY_V2_SCENARIO_NAMES,
    GUARDIAN_SAFE_VOICE_MEDIA_RUNTIME_SCENARIO_NAMES,
    PRODUCTION_REACH_BROWSER_VOICE_CLAIM_BOUNDARY,
    PRODUCTION_REACH_CHANNEL_HARDENING_SCENARIO_NAMES,
)
from src.extensions.live_reach_media import (
    CROSS_SURFACE_CONTINUITY_RECOVERY_SCENARIO_NAMES,
    LIVE_BROAD_REACH_CHANNEL_ATTESTATION_SCENARIO_NAMES,
    LIVE_REACH_MEDIA_CLAIM_BOUNDARY,
    PRODUCTION_VOICE_MEDIA_PROVIDER_RUNTIME_SCENARIO_NAMES,
)
from src.extensions.production_reach_voice_mobile import (
    BROAD_CHANNEL_SLA_OPERATIONS_SCENARIO_NAMES,
    MOBILE_EXECUTION_CONTINUITY_SCENARIO_NAMES,
    PRODUCTION_REACH_VOICE_MOBILE_CLAIM_BOUNDARY,
    PRODUCTION_VOICE_MEDIA_QUALITY_GATES_SCENARIO_NAMES,
)
from src.extensions.field_reach_operations import (
    ALWAYS_AVAILABLE_REACH_SLO_SCENARIO_NAMES,
    BROAD_REACH_FIELD_OPERATIONS_SCENARIO_NAMES,
    BROAD_REACH_FIELD_OPS_CLAIM_BOUNDARY,
    VOICE_MEDIA_QUALITY_OPERATIONS_SCENARIO_NAMES,
)
from src.extensions.always_available_reach_media import (
    ALWAYS_AVAILABLE_REACH_MEDIA_CLAIM_BOUNDARY,
    ALWAYS_AVAILABLE_REACH_OPERATIONS_V1_SCENARIO_NAMES,
    MOBILE_CROSS_SURFACE_CONTINUITY_V1_SCENARIO_NAMES,
    REACH_DEGRADED_RECOVERY_FIELD_CAMPAIGN_SCENARIO_NAMES,
    VOICE_MEDIA_PARITY_RUNTIME_V1_SCENARIO_NAMES,
)
from src.extensions.reach_voice_production_ops import (
    ALWAYS_AVAILABLE_REACH_LIVE_OPS_V1_SCENARIO_NAMES,
    ALWAYS_AVAILABLE_REACH_LIVE_OPS_V1_SUITE_NAME,
    CHANNEL_INCIDENT_RESPONSE_V1_SCENARIO_NAMES,
    CHANNEL_INCIDENT_RESPONSE_V1_SUITE_NAME,
    CROSS_SURFACE_REACH_CONTINUITY_V2_SCENARIO_NAMES,
    CROSS_SURFACE_REACH_CONTINUITY_V2_SUITE_NAME,
    REACH_MEDIA_FALSE_CLAIM_SCAN_V1_SCENARIO_NAMES,
    REACH_MEDIA_FALSE_CLAIM_SCAN_V1_SUITE_NAME,
    REACH_VOICE_PRODUCTION_OPS_CLAIM_BOUNDARY,
    REACH_VOICE_SAFE_REDACTION_BOUNDARY,
    VOICE_MEDIA_PRODUCTION_PARITY_CANDIDATE_V1_SCENARIO_NAMES,
    VOICE_MEDIA_PRODUCTION_PARITY_CANDIDATE_V1_SUITE_NAME,
)
from src.extensions.post_dp_reach_channel_gap_closure import (
    CHANNEL_DEGRADED_RECOVERY_V2_SCENARIO_NAMES,
    CHANNEL_DEGRADED_RECOVERY_V2_SUITE_NAME,
    GUARDIAN_REACH_CONTINUITY_V2_SCENARIO_NAMES,
    GUARDIAN_REACH_CONTINUITY_V2_SUITE_NAME,
    POST_DP_REACH_CHANNEL_CLAIM_BOUNDARY,
    POST_DP_REACH_CHANNEL_GAP_CLOSURE_SCENARIO_NAMES,
    POST_DP_REACH_CHANNEL_GAP_CLOSURE_SUITE_NAME,
    POST_DP_REACH_SAFE_REDACTION_BOUNDARY,
    REACH_CHANNEL_FALSE_CLAIM_SCAN_V2_SCENARIO_NAMES,
    REACH_CHANNEL_FALSE_CLAIM_SCAN_V2_SUITE_NAME,
    SELECTED_REACH_SURFACE_READINESS_V2_SCENARIO_NAMES,
    SELECTED_REACH_SURFACE_READINESS_V2_SUITE_NAME,
    VOICE_MEDIA_PRIVACY_FALLBACK_V2_SCENARIO_NAMES,
    VOICE_MEDIA_PRIVACY_FALLBACK_V2_SUITE_NAME,
)
from src.extensions.post_dx_reach_voice_media_parity import (
    CROSS_SURFACE_REACH_CONTINUITY_V3_SCENARIO_NAMES,
    CROSS_SURFACE_REACH_CONTINUITY_V3_SUITE_NAME,
    MULTI_CHANNEL_REACH_RELIABILITY_V3_SCENARIO_NAMES,
    MULTI_CHANNEL_REACH_RELIABILITY_V3_SUITE_NAME,
    POST_DX_REACH_VOICE_MEDIA_CLAIM_BOUNDARY,
    POST_DX_REACH_VOICE_MEDIA_PARITY_PROOF_SCENARIO_NAMES,
    POST_DX_REACH_VOICE_MEDIA_PARITY_PROOF_SUITE_NAME,
    POST_DX_REACH_VOICE_MEDIA_SAFE_REDACTION_BOUNDARY,
    REACH_ABUSE_RECOVERY_V3_SCENARIO_NAMES,
    REACH_ABUSE_RECOVERY_V3_SUITE_NAME,
    REACH_VOICE_MEDIA_FALSE_CLAIM_SCAN_V3_SCENARIO_NAMES,
    REACH_VOICE_MEDIA_FALSE_CLAIM_SCAN_V3_SUITE_NAME,
    VOICE_MEDIA_QUALITY_LATENCY_V3_SCENARIO_NAMES,
    VOICE_MEDIA_QUALITY_LATENCY_V3_SUITE_NAME,
)
from src.guardian.post_dp_guardian_memory_gap_closure import (
    GUARDIAN_MEMORY_FALSE_CLAIM_SCAN_V2_SCENARIO_NAMES,
    GUARDIAN_MEMORY_FALSE_CLAIM_SCAN_V2_SUITE_NAME,
    LEARNING_SAFETY_REGRESSION_V2_SCENARIO_NAMES,
    LEARNING_SAFETY_REGRESSION_V2_SUITE_NAME,
    LONG_HORIZON_LEARNING_QUALITY_V2_SCENARIO_NAMES,
    LONG_HORIZON_LEARNING_QUALITY_V2_SUITE_NAME,
    MEMORY_BEHAVIOR_ABLATION_V2_SCENARIO_NAMES,
    MEMORY_BEHAVIOR_ABLATION_V2_SUITE_NAME,
    MEMORY_PROVIDER_OPERATION_V2_SCENARIO_NAMES,
    MEMORY_PROVIDER_OPERATION_V2_SUITE_NAME,
    POST_DP_GUARDIAN_MEMORY_BLOCKED_CLAIMS,
    POST_DP_GUARDIAN_MEMORY_CLAIM_BOUNDARY,
    POST_DP_GUARDIAN_MEMORY_GAP_CLOSURE_SCENARIO_NAMES,
    POST_DP_GUARDIAN_MEMORY_GAP_CLOSURE_SUITE_NAME,
    POST_DP_GUARDIAN_MEMORY_REDACTION_BOUNDARY,
)
from src.guardian.live_learning_quality import (
    CANONICAL_MEMORY_RECONCILIATION_V2_SCENARIO_NAMES,
    GUARDIAN_INTERVENTION_OUTCOME_COHORTS_SCENARIO_NAMES,
    LIVE_GUARDIAN_LEARNING_QUALITY_BLOCKED_CLAIMS,
    LIVE_GUARDIAN_LEARNING_QUALITY_CLAIM_BOUNDARY,
    LIVE_GUARDIAN_LEARNING_QUALITY_SCENARIO_NAMES,
    MEMORY_PROVIDER_ECOSYSTEM_MATURITY_V1_SCENARIO_NAMES,
    PROVIDER_USEFULNESS_REGRESSION_SCENARIO_NAMES,
)
from src.guardian.live_human_outcome_learning import (
    GUARDIAN_LEARNING_CAUSAL_ATTRIBUTION_SCENARIO_NAMES,
    LIVE_HUMAN_OUTCOME_LEARNING_BLOCKED_CLAIMS,
    LIVE_HUMAN_OUTCOME_LEARNING_CLAIM_BOUNDARY,
    LIVE_HUMAN_OUTCOME_QUALITY_STUDY_SCENARIO_NAMES,
    MEMORY_PROVIDER_LIVE_REGRESSION_MONITOR_SCENARIO_NAMES,
)
from src.guardian.generalized_guardian_outcomes import (
    CAUSAL_LEARNING_OUTCOME_THRESHOLDS_V1_SCENARIO_NAMES,
    FULL_MEMORY_PROVIDER_PARITY_MATRIX_V1_SCENARIO_NAMES,
    GENERALIZED_GUARDIAN_OUTCOME_STUDY_V1_SCENARIO_NAMES,
    GENERALIZED_GUARDIAN_OUTCOMES_BLOCKED_CLAIMS,
    GENERALIZED_GUARDIAN_OUTCOMES_CLAIM_BOUNDARY,
    MEMORY_BASELINE_COMPARISON_V1_SCENARIO_NAMES,
)
from src.guardian.live_guardian_memory_field_program import (
    GUARDIAN_MEMORY_FALSE_CLAIM_SCAN_V1_SCENARIO_NAMES,
    INDEPENDENT_GUARDIAN_OUTCOME_CANDIDATE_REVIEW_V1_SCENARIO_NAMES,
    LIVE_GUARDIAN_MEMORY_FIELD_PROGRAM_BLOCKED_CLAIMS,
    LIVE_GUARDIAN_MEMORY_FIELD_PROGRAM_CLAIM_BOUNDARY,
    LIVE_LONG_HORIZON_GUARDIAN_LEARNING_FIELD_STUDY_V1_SCENARIO_NAMES,
    LIVE_MEMORY_PROVIDER_PARITY_OPERATIONS_V1_SCENARIO_NAMES,
    LONGITUDINAL_LEARNING_SAFETY_MONITOR_V3_SCENARIO_NAMES,
    MEMORY_BEHAVIOR_CHANGE_ABLATION_V1_SCENARIO_NAMES,
)
from src.guardian.independent_learning_memory_parity import (
    INDEPENDENT_LEARNING_MEMORY_PARITY_BLOCKED_CLAIMS,
    INDEPENDENT_LEARNING_MEMORY_PARITY_CLAIM_BOUNDARY,
)
from src.guardian.longitudinal_guardian_outcomes import (
    LEARNING_SAFETY_MONITOR_V2_SCENARIO_NAMES,
    LONGITUDINAL_GUARDIAN_OUTCOME_STUDY_SCENARIO_NAMES,
    LONGITUDINAL_GUARDIAN_OUTCOMES_BLOCKED_CLAIMS,
    LONGITUDINAL_GUARDIAN_OUTCOMES_CLAIM_BOUNDARY,
    NAMED_BASELINE_MEMORY_COMPARISON_SCENARIO_NAMES,
)
from src.workflows.durable_state import (
    DURABLE_WORKFLOW_ENGINE_BENCHMARK_SCENARIO_NAMES,
    DURABLE_WORKFLOW_ENGINE_V2_SCENARIO_NAMES,
    PRODUCTION_DURABLE_ORCHESTRATION_SCENARIO_NAMES,
)
from src.workflows.live_orchestration import (
    LIVE_EXTERNAL_ORCHESTRATION_BLOCKED_CLAIMS,
    LIVE_EXTERNAL_ORCHESTRATION_CLAIM_BOUNDARY,
    LIVE_EXTERNAL_ORCHESTRATION_SCENARIO_NAMES,
    ORCHESTRATION_CRASH_RECOVERY_STUDY_SCENARIO_NAMES,
)
from src.workflows.production_sla_orchestration import (
    DUPLICATE_SIDE_EFFECT_AUDIT_SCENARIO_NAMES,
    EXACTLY_ONCE_RECOVERY_EVIDENCE_SCENARIO_NAMES,
    PRODUCTION_SLA_ORCHESTRATION_BLOCKED_CLAIMS,
    PRODUCTION_SLA_ORCHESTRATION_CLAIM_BOUNDARY,
    PRODUCTION_SLA_ORCHESTRATION_SCENARIO_NAMES,
)
from src.workflows.continuous_orchestration_slo import (
    CONTINUOUS_ORCHESTRATION_SLO_BLOCKED_CLAIMS,
    CONTINUOUS_ORCHESTRATION_SLO_CLAIM_BOUNDARY,
    CONTINUOUS_ORCHESTRATION_SLO_SCENARIO_NAMES,
    CRASH_FAILOVER_SOAK_SCENARIO_NAMES,
    SIDE_EFFECT_RECONCILIATION_V2_SCENARIO_NAMES,
)
from src.workflows.post_dp_durable_orchestration import (
    MULTI_AGENT_HANDOFF_RECOVERY_SCENARIO_NAMES,
    MULTI_AGENT_HANDOFF_RECOVERY_SUITE_NAME,
    ORCHESTRATION_FALSE_CLAIM_SCAN_V2_SCENARIO_NAMES,
    ORCHESTRATION_FALSE_CLAIM_SCAN_V2_SUITE_NAME,
    POST_DP_DURABLE_ORCHESTRATION_BLOCKED_CLAIMS,
    POST_DP_DURABLE_ORCHESTRATION_CLAIM_BOUNDARY,
    POST_DP_DURABLE_ORCHESTRATION_SCENARIO_NAMES,
    POST_DP_DURABLE_ORCHESTRATION_SUITE_NAME,
    SCHEDULER_CRASH_RESTART_RECOVERY_SCENARIO_NAMES,
    SCHEDULER_CRASH_RESTART_RECOVERY_SUITE_NAME,
    SIDE_EFFECT_RECONCILIATION_V5_SCENARIO_NAMES,
    SIDE_EFFECT_RECONCILIATION_V5_SUITE_NAME,
)
from src.workflows.post_dx_live_durable_orchestration import (
    CRASH_RESTART_FAILOVER_DRILL_V3_SCENARIO_NAMES,
    MULTI_AGENT_HANDOFF_DURABILITY_V2_SCENARIO_NAMES,
    OPERATOR_RECOVERY_CONTROL_V4_SCENARIO_NAMES,
    ORCHESTRATION_FALSE_CLAIM_SCAN_V3_SCENARIO_NAMES,
    POST_DX_LIVE_DURABLE_ORCHESTRATION_BLOCKED_CLAIMS,
    POST_DX_LIVE_DURABLE_ORCHESTRATION_CLAIM_BOUNDARY,
    POST_DX_LIVE_DURABLE_ORCHESTRATION_SCENARIO_NAMES,
    RECORDED_LIVE_ORCHESTRATION_WINDOW_V1_SCENARIO_NAMES,
    SIDE_EFFECT_RECONCILIATION_V6_SCENARIO_NAMES,
)
from src.workflows.production_workflow_guarantees import (
    CRASH_PROOF_ORCHESTRATION_FAULT_CAMPAIGN_SCENARIO_NAMES,
    EXTERNAL_SIDE_EFFECT_RECONCILIATION_V3_SCENARIO_NAMES,
    PRODUCTION_WORKFLOW_GUARANTEES_BLOCKED_CLAIMS,
    PRODUCTION_WORKFLOW_GUARANTEES_CLAIM_BOUNDARY,
    PRODUCTION_WORKFLOW_STATE_MACHINE_SCENARIO_NAMES,
)
from src.security.production_isolation import (
    PRIVILEGED_PATH_RED_TEAM_GAUNTLET_V2_SCENARIO_NAMES,
    PRODUCTION_ISOLATION_HARDENING_V2_SCENARIO_NAMES,
    PRODUCTION_ISOLATION_SECURITY_BLOCKED_CLAIMS,
    PRODUCTION_ISOLATION_SECURITY_CLAIM_BOUNDARY,
    SECURITY_INCIDENT_RECOVERY_DRILL_SCENARIO_NAMES,
)
from src.security.independent_review import (
    INDEPENDENT_SECURE_HOST_REVIEW_BLOCKED_CLAIMS,
    INDEPENDENT_SECURE_HOST_REVIEW_CLAIM_BOUNDARY,
    INDEPENDENT_SECURE_HOST_REVIEW_SCENARIO_NAMES,
    LIVE_HOSTILE_ISOLATION_DRILLS_SCENARIO_NAMES,
    SECURE_HOST_RECOVERY_AUTHORITY_SCENARIO_NAMES,
)
from src.security.container_grade_host import (
    CONTAINER_GRADE_CAPABILITY_ISOLATION_SCENARIO_NAMES,
    CONTAINER_GRADE_SECURE_HOST_BLOCKED_CLAIMS,
    CONTAINER_GRADE_SECURE_HOST_CLAIM_BOUNDARY,
    EXTERNAL_SECURITY_VALIDATION_V1_SCENARIO_NAMES,
    SECRET_EGRESS_CERTIFICATION_DRILL_SCENARIO_NAMES,
)
from src.security.certified_secure_host import (
    CERTIFIED_SECURE_HOST_BLOCKED_CLAIMS,
    CERTIFIED_SECURE_HOST_CLAIM_BOUNDARY,
    CREDENTIAL_BROKER_EGRESS_ENFORCEMENT_SCENARIO_NAMES,
    EXTERNAL_SECURITY_CERTIFICATION_SCENARIO_NAMES,
    HOSTILE_RUNTIME_ESCAPE_GAUNTLET_SCENARIO_NAMES,
    RUNTIME_ISOLATION_IMPLEMENTATION_SCENARIO_NAMES,
)
from src.security.production_grade_secure_host import (
    CREDENTIAL_BROKER_EGRESS_SOAK_SCENARIO_NAMES,
    PRODUCTION_GRADE_SECURE_CAPABILITY_HOST_EVIDENCE_SCENARIO_NAMES,
    PRODUCTION_GRADE_SECURE_HOST_BLOCKED_CLAIMS,
    PRODUCTION_GRADE_SECURE_HOST_CLAIM_BOUNDARY,
    RUNTIME_ISOLATION_ATTESTATION_MATRIX_SCENARIO_NAMES,
    SECURE_HOST_CROSS_SURFACE_ATTACK_CHAIN_SCENARIO_NAMES,
    SECURE_HOST_FALSE_CLAIM_SCAN_SCENARIO_NAMES,
    SECURE_HOST_OPERATOR_RECOVERY_AUTHORITY_SCENARIO_NAMES,
)
from src.security.post_dp_secure_host_gap_closure import (
    DENY_DEFAULT_CREDENTIAL_EGRESS_V2_SCENARIO_NAMES,
    HOSTILE_CAPABILITY_CHAIN_QUARANTINE_V2_SCENARIO_NAMES,
    POST_DP_SECURE_CAPABILITY_HOST_GAP_CLOSURE_SCENARIO_NAMES,
    POST_DP_SECURE_HOST_BLOCKED_CLAIMS,
    POST_DP_SECURE_HOST_CLAIM_BOUNDARY,
    RUNTIME_PROFILE_SELECTION_V2_SCENARIO_NAMES,
    SECURE_HOST_FALSE_CLAIM_SCAN_V2_SCENARIO_NAMES,
    SECURE_HOST_RECOVERY_AUTHORITY_V2_SCENARIO_NAMES,
)
from src.security.post_dx_formal_secure_runtime_isolation import (
    CREDENTIAL_BROKER_EGRESS_ENFORCEMENT_V3_SCENARIO_NAMES,
    EXTERNAL_SECURITY_REVIEW_CERTIFICATION_TRACK_V2_SCENARIO_NAMES,
    HOSTILE_CHAIN_CONTAINMENT_V4_SCENARIO_NAMES,
    POST_DX_FORMAL_SECURE_RUNTIME_ISOLATION_BLOCKED_CLAIMS,
    POST_DX_FORMAL_SECURE_RUNTIME_ISOLATION_CLAIM_BOUNDARY,
    POST_DX_FORMAL_SECURE_RUNTIME_ISOLATION_SCENARIO_NAMES,
    RUNTIME_ISOLATION_ATTESTATION_EVIDENCE_V2_SCENARIO_NAMES,
    SECURE_RUNTIME_FALSE_CLAIM_SCAN_V3_SCENARIO_NAMES,
    SECURE_RUNTIME_RECOVERY_AUTHORITY_V3_SCENARIO_NAMES,
)


@pytest.fixture(autouse=True)
def _default_empty_continuity_snapshot():
    with patch(
        "src.api.operator.build_observer_continuity_snapshot",
        AsyncMock(
            return_value={
                "daemon": {},
                "summary": {
                    "continuity_health": "ready",
                    "primary_surface": "browser",
                    "recommended_focus": None,
                },
                "recovery_actions": [],
            }
        ),
    ):
        yield




@pytest.mark.asyncio
async def test_operator_m6_memory_superiority_surface_delegates_to_memory_payload(client):
    payload = {
        "summary": {
            "operator_status": "m6_memory_superiority_visible",
            "active_memory_count": 3,
            "superseded_memory_count": 1,
            "archived_memory_count": 1,
            "source_receipt_count": 4,
            "control_receipt_count": 2,
            "behavior_receipt_count": 1,
            "privacy_boundary_count": 1,
            "provider_writeback_blocked_count": 1,
            "memory_confidence": "grounded",
            "action_posture": "clarify_first",
            "claim_boundary": "deterministic_operator_memory_control_and_behavior_receipts_not_live_external_memory_parity",
        },
        "behavior_receipts": [
            {
                "id": "guardian-state-memory-influence",
                "changed": True,
                "changed_dimensions": ["recall_context", "action_posture"],
                "action_posture": "clarify_first",
                "intent_resolution": "clarify",
                "memory_confidence": "grounded",
                "evidence": ["relevant_memory_context_present"],
                "diagnostics": ["state=conflict_reconciled"],
                "receipt_contract": "memory_changed_or_explained_guardian_behavior",
            }
        ],
        "memory_records": [],
        "control_receipts": [],
        "privacy_boundaries": ["private"],
        "reconciliation": {},
        "benchmark": {},
        "policy": {},
    }

    with patch(
        "src.api.operator.build_m6_memory_superiority_payload",
        AsyncMock(return_value=payload),
    ) as build_payload:
        resp = await client.get(
            "/api/operator/m6-memory-superiority",
            params={"session_id": "session-1", "query": "Atlas"},
        )

    assert resp.status_code == 200
    assert resp.json()["summary"]["behavior_receipt_count"] == 1
    assert resp.json()["behavior_receipts"][0]["changed_dimensions"] == ["recall_context", "action_posture"]
    build_payload.assert_awaited_once_with(
        session_id="session-1",
        query="Atlas",
        owner_principal_id="operator:test-bypass",
        owner_session_id="test-auth-bypass",
    )


@pytest.mark.asyncio
async def test_operator_database_doctor_degrades_missing_guardian_table(client, async_db):
    async with async_db() as db:
        await db.execute(text("DROP TABLE guardian_interventions"))

    doctor_resp = await client.get("/api/operator/database-doctor")
    assert doctor_resp.status_code == 200
    doctor_payload = doctor_resp.json()
    assert doctor_payload["summary"]["database_status"] == "degraded"
    assert doctor_payload["summary"]["operator_status"] == "operator_database_degraded_missing_tables"
    assert doctor_payload["summary"]["repair_command"] == "./manage.sh -e dev local run"
    assert doctor_payload["missing_tables"] == ["guardian_interventions"]

    guardian_resp = await client.get("/api/operator/guardian-state", params={"session_id": "session-1"})
    assert guardian_resp.status_code == 200
    guardian_payload = guardian_resp.json()
    assert guardian_payload["summary"]["database_status"] == "degraded"
    assert guardian_payload["surface"] == "/api/operator/guardian-state"
    assert guardian_payload["missing_tables"] == ["guardian_interventions"]

    timeline_resp = await client.get("/api/operator/timeline", params={"session_id": "session-1", "limit": 8})
    assert timeline_resp.status_code == 200
    timeline_payload = timeline_resp.json()
    assert timeline_payload["items"] == []
    assert timeline_payload["summary"]["database_status"] == "degraded"
    assert timeline_payload["missing_tables"] == ["guardian_interventions"]

    m8_resp = await client.get("/api/operator/m8-guardian-brain", params={"session_id": "session-1"})
    assert m8_resp.status_code == 200
    assert m8_resp.json()["missing_tables"] == ["guardian_interventions"]


@pytest.mark.asyncio
async def test_operator_timeline_aggregates_threaded_workflows_notifications_and_repairs(client):
    with (
        patch(
            "src.api.operator._list_workflow_runs",
            AsyncMock(
                return_value=[
                    {
                        "id": "run-1",
                        "workflow_name": "web-brief-to-file",
                        "summary": "Workflow is waiting on approval",
                        "status": "awaiting_approval",
                        "started_at": "2026-03-19T10:00:00Z",
                        "updated_at": "2026-03-19T10:02:00Z",
                        "thread_id": "session-1",
                        "thread_label": "Session 1",
                        "thread_continue_message": "Continue from pending workflow approval.",
                        "replay_draft": None,
                        "replay_allowed": False,
                        "replay_block_reason": "pending_approval",
                        "replay_recommended_actions": [{"type": "set_tool_policy", "label": "Allow write_file", "mode": "full"}],
                        "risk_level": "medium",
                        "execution_boundaries": ["workspace_write"],
                        "pending_approval_count": 1,
                        "resume_from_step": "approval_gate",
                        "resume_checkpoint_label": "Approval gate",
                        "run_identity": "session-1:workflow_web_brief_to_file:web-brief",
                        "run_fingerprint": "web-brief",
                        "continued_error_steps": [],
                        "failed_step_tool": None,
                        "checkpoint_step_ids": ["search"],
                        "last_completed_step_id": "search",
                        "checkpoint_candidates": [
                            {
                                "step_id": "approval_gate",
                                "label": "Approval gate",
                                "kind": "approval_gate",
                                "status": "pending",
                            },
                            {
                                "step_id": "search",
                                "label": "search (web_search)",
                                "kind": "branch_from_checkpoint",
                                "status": "succeeded",
                            },
                        ],
                        "branch_kind": "approval_resume",
                        "branch_depth": 0,
                        "parent_run_identity": None,
                        "root_run_identity": "session-1:workflow_web_brief_to_file:web-brief",
                        "resume_plan": {
                            "source_run_identity": "session-1:workflow_web_brief_to_file:web-brief",
                            "parent_run_identity": "session-1:workflow_web_brief_to_file:web-brief",
                            "root_run_identity": "session-1:workflow_web_brief_to_file:web-brief",
                            "branch_kind": "approval_resume",
                            "resume_from_step": "approval_gate",
                            "resume_checkpoint_label": "Approval gate",
                            "requires_manual_execution": True,
                        },
                        "availability": "blocked",
                        "step_records": [
                            {"id": "search", "tool": "web_search", "status": "succeeded"},
                        ],
                    }
                ]
            ),
        ),
        patch(
            "src.api.operator.approval_repository.list_pending",
            AsyncMock(
                return_value=[
                    {
                        "id": "approval-1",
                        "tool_name": "workflow_web_brief_to_file",
                        "summary": "Approve workflow",
                        "created_at": "2026-03-19T10:01:00Z",
                        "session_id": "session-1",
                        "thread_id": "session-1",
                        "thread_label": "Session 1",
                        "resume_message": "Resume after approval.",
                        "risk_level": "medium",
                        "extension_id": "seraph.test-installable",
                        "extension_display_name": "Test Installable",
                        "action": "source_save",
                        "package_path": "/tmp/extensions/test-installable",
                        "permissions": {"tool_names": ["write_file"]},
                        "approval_profile": {
                            "requires_lifecycle_approval": True,
                            "lifecycle_boundaries": ["workspace_write"],
                        },
                        "approval_scope": {
                            "action": "source_save",
                            "target": {
                                "type": "workflow_source",
                                "name": "write-note",
                                "reference": "workflows/write-note.md",
                            },
                            "source_scope": {
                                "reference": "workflows/write-note.md",
                                "requested_content_hash": "requested-hash",
                                "current_content_hash": "current-hash",
                            },
                        },
                        "approval_context": {
                            "risk_level": "medium",
                            "execution_boundaries": ["workspace_write"],
                        },
                    }
                ]
            ),
        ),
        patch(
            "src.api.operator.native_notification_queue.list",
            AsyncMock(
                return_value=[
                    SimpleNamespace(
                        id="note-1",
                        session_id="session-1",
                        title="Guardian note",
                        body="Please continue the earlier thread.",
                        intervention_type="advisory",
                        urgency=2,
                        resume_message="Continue from native notification.",
                        created_at="2026-03-19T10:03:00+00:00",
                    )
                ]
            ),
        ),
        patch(
            "src.api.operator.insight_queue.peek_all",
            AsyncMock(return_value=[]),
        ),
        patch(
            "src.api.operator.guardian_feedback_repository.list_recent",
            AsyncMock(return_value=[]),
        ),
        patch(
            "src.api.operator.audit_repository.list_events",
            AsyncMock(
                return_value=[
                    {
                        "id": "audit-1",
                        "event_type": "tool_failed",
                        "tool_name": "write_file",
                        "summary": "write_file failed",
                        "created_at": "2026-03-19T10:04:00Z",
                        "session_id": "session-1",
                        "risk_level": "medium",
                    }
                ]
            ),
        ),
        patch(
            "src.api.operator.session_manager.list_sessions",
            AsyncMock(return_value=[{"id": "session-1", "title": "Session 1"}]),
        ),
    ):
        resp = await client.get("/api/operator/timeline", params={"session_id": "session-1", "limit": 8})

    assert resp.status_code == 200
    payload = resp.json()
    kinds = [item["kind"] for item in payload["items"]]
    assert "workflow_run" in kinds
    assert "approval" in kinds
    assert "notification" in kinds
    assert "audit" in kinds

    workflow_item = next(item for item in payload["items"] if item["kind"] == "workflow_run")
    assert workflow_item["thread_label"] == "Session 1"
    # A blocked replay boundary must not expose stale continuation or action
    # controls. The pending approval remains separately actionable below.
    assert workflow_item["continue_message"] is None
    assert workflow_item["replay_draft"] is None
    assert workflow_item["replay_allowed"] is False
    assert workflow_item["replay_block_reason"] == "pending_approval"
    assert workflow_item["recommended_actions"] == []
    assert workflow_item["metadata"]["run_identity"] == "session-1:workflow_web_brief_to_file:web-brief"
    assert workflow_item["metadata"]["run_fingerprint"] == "web-brief"
    assert workflow_item["metadata"]["branch_kind"] == "approval_resume"
    assert workflow_item["metadata"]["resume_from_step"] is None
    assert workflow_item["metadata"]["checkpoint_candidates"] == []
    assert workflow_item["metadata"]["resume_plan"] is None

    approval_item = next(item for item in payload["items"] if item["kind"] == "approval")
    assert approval_item["continue_message"] == "Resume after approval."
    assert approval_item["metadata"]["approval_id"] == "approval-1"
    assert approval_item["metadata"]["extension_id"] == "seraph.test-installable"
    assert approval_item["metadata"]["extension_action"] == "source_save"
    assert approval_item["metadata"]["lifecycle_boundaries"] == ["workspace_write"]
    assert approval_item["metadata"]["approval_scope"]["target"]["reference"] == "workflows/write-note.md"
    assert (
        approval_item["metadata"]["approval_context"]["execution_boundaries"] == ["workspace_write"]
    )

    notification_item = next(item for item in payload["items"] if item["kind"] == "notification")
    assert notification_item["continue_message"] == "Continue from native notification."
    assert notification_item["created_at"] == "2026-03-19T10:03:00+00:00"


@pytest.mark.asyncio
async def test_operator_timeline_uses_session_scoped_interventions_for_requested_thread(client):
    intervention_repo = AsyncMock(return_value=[])

    with (
        patch("src.api.operator._list_workflow_runs", AsyncMock(return_value=[])),
        patch("src.api.operator.approval_repository.list_pending", AsyncMock(return_value=[])),
        patch("src.api.operator.native_notification_queue.list", AsyncMock(return_value=[])),
        patch("src.api.operator.insight_queue.peek_all", AsyncMock(return_value=[])),
        patch("src.api.operator.guardian_feedback_repository.list_recent", intervention_repo),
        patch("src.api.operator.audit_repository.list_events", AsyncMock(return_value=[])),
        patch(
            "src.api.operator.session_manager.list_sessions",
            AsyncMock(return_value=[{"id": "session-1", "title": "Session 1"}]),
        ),
    ):
        resp = await client.get("/api/operator/timeline", params={"session_id": "session-1", "limit": 8})

    assert resp.status_code == 200
    intervention_repo.assert_awaited_once_with(limit=12, session_id="session-1")


@pytest.mark.asyncio
async def test_operator_timeline_surfaces_observer_recovery_actions(client):
    with (
        patch("src.api.operator._list_workflow_runs", AsyncMock(return_value=[])),
        patch("src.api.operator.approval_repository.list_pending", AsyncMock(return_value=[])),
        patch("src.api.operator.native_notification_queue.list", AsyncMock(return_value=[])),
        patch("src.api.operator.insight_queue.peek_all", AsyncMock(return_value=[])),
        patch("src.api.operator.guardian_feedback_repository.list_recent", AsyncMock(return_value=[])),
        patch("src.api.operator.audit_repository.list_events", AsyncMock(return_value=[])),
        patch(
            "src.api.operator.build_observer_continuity_snapshot",
            AsyncMock(
                return_value={
                    "daemon": {"last_post": 1_775_521_600.0},
                    "summary": {
                        "continuity_health": "attention",
                        "primary_surface": "source_adapter",
                        "recommended_focus": "github-managed",
                        "presence_surface_count": 2,
                        "attention_presence_surface_count": 1,
                    },
                    "recovery_actions": [
                        {
                            "id": "adapter:github-managed",
                            "kind": "source_adapter_repair",
                            "label": "Restore source adapter github-managed",
                            "detail": "Reconnect the authenticated source adapter runtime.",
                            "status": "degraded",
                            "surface": "source_adapter",
                            "route": None,
                            "repair_hint": "Inspect the typed source adapter inventory and runtime bridge.",
                            "thread_id": None,
                            "continue_message": "Draft a repair plan for github-managed.",
                            "open_thread_available": False,
                        },
                        {
                            "id": "presence:messaging_connectors:seraph.relay:connectors/messaging/telegram.yaml",
                            "kind": "presence_repair",
                            "label": "Review presence surface Telegram relay",
                            "detail": "Seraph Relay Pack exposes Telegram relay on telegram (requires config).",
                            "status": "requires_config",
                            "surface": "presence",
                            "route": "messaging_connector",
                            "repair_hint": "Finish connector configuration in the operator surface before routing follow-through here.",
                            "thread_id": None,
                            "continue_message": None,
                            "open_thread_available": False,
                        },
                        {
                            "id": "presence:channel_adapters:seraph.native:channels/native.yaml",
                            "kind": "presence_follow_up",
                            "label": "Plan follow-up via native notification channel",
                            "detail": "Seraph Native Pack exposes native notification channel for native notification delivery (ready).",
                            "status": "ready",
                            "surface": "presence",
                            "route": "channel_adapter",
                            "repair_hint": None,
                            "thread_id": None,
                            "continue_message": "Plan guarded follow-through for native notification channel. Confirm the audience, target reference, channel scope, and approval boundaries before acting.",
                            "open_thread_available": False,
                        },
                        {
                            "id": "imported:messaging",
                            "kind": "imported_reach_attention",
                            "label": "Inspect imported reach family messaging",
                            "detail": "Messaging capability packages need operator attention.",
                            "status": "attention",
                            "surface": "imported_reach",
                            "route": None,
                            "repair_hint": "Inspect imported reach coverage before planning outreach.",
                            "thread_id": None,
                            "continue_message": None,
                            "open_thread_available": True,
                        },
                    ],
                }
            ),
        ),
        patch(
            "src.api.operator.session_manager.list_sessions",
            AsyncMock(return_value=[{"id": "session-1", "title": "Session 1"}]),
        ),
    ):
        resp = await client.get("/api/operator/timeline", params={"limit": 20})

    assert resp.status_code == 200
    payload = resp.json()
    adapter_item = next(item for item in payload["items"] if item["id"] == "continuity:adapter:github-managed")
    assert adapter_item["kind"] == "reach_recovery"
    assert adapter_item["source"] == "continuity"
    assert adapter_item["continue_message"] == "Draft a repair plan for github-managed."
    assert adapter_item["metadata"]["kind"] == "source_adapter_repair"
    assert adapter_item["metadata"]["surface"] == "source_adapter"
    assert adapter_item["metadata"]["recommended_focus"] == "github-managed"
    assert adapter_item["metadata"]["presence_surface_count"] == 2
    assert adapter_item["metadata"]["attention_presence_surface_count"] == 1

    presence_item = next(
        item
        for item in payload["items"]
        if item["id"] == "continuity:presence:messaging_connectors:seraph.relay:connectors/messaging/telegram.yaml"
    )
    assert presence_item["metadata"]["kind"] == "presence_repair"
    assert presence_item["metadata"]["surface"] == "presence"

    follow_up_item = next(
        item
        for item in payload["items"]
        if item["id"] == "continuity:presence:channel_adapters:seraph.native:channels/native.yaml"
    )
    assert follow_up_item["metadata"]["kind"] == "presence_follow_up"
    assert follow_up_item["metadata"]["surface"] == "presence"
    assert follow_up_item["continue_message"] == (
        "Plan guarded follow-through for native notification channel. Confirm the audience, "
        "target reference, channel scope, and approval boundaries before acting."
    )

    imported_item = next(item for item in payload["items"] if item["id"] == "continuity:imported:messaging")
    assert imported_item["metadata"]["kind"] == "imported_reach_attention"
    assert imported_item["metadata"]["surface"] == "imported_reach"
    assert imported_item["metadata"]["primary_surface"] == "source_adapter"


@pytest.mark.asyncio
async def test_operator_timeline_keeps_queued_insight_thread_mapping_for_session(client):
    intervention = SimpleNamespace(
        id="intervention-1",
        session_id="session-1",
        intervention_type="advisory",
        content_excerpt="Follow up on the earlier note.",
        latest_outcome="bundled",
        updated_at="2026-03-19T10:02:00+00:00",
        policy_action="bundle",
        policy_reason="blocked_state",
        transport="bundle_queue",
        feedback_type=None,
    )
    queued_insight = SimpleNamespace(
        id="queued-1",
        intervention_id="intervention-1",
        intervention_type="advisory",
        content="Continue this queued intervention thread.",
        urgency=2,
        reasoning="blocked_state",
        created_at="2026-03-19T10:03:00+00:00",
    )

    with (
        patch("src.api.operator._list_workflow_runs", AsyncMock(return_value=[])),
        patch("src.api.operator.approval_repository.list_pending", AsyncMock(return_value=[])),
        patch("src.api.operator.native_notification_queue.list", AsyncMock(return_value=[])),
        patch("src.api.operator.insight_queue.peek_all", AsyncMock(return_value=[queued_insight])),
        patch(
            "src.api.operator.guardian_feedback_repository.list_recent",
            AsyncMock(return_value=[intervention]),
        ),
        patch("src.api.operator.audit_repository.list_events", AsyncMock(return_value=[])),
        patch(
            "src.api.operator.session_manager.list_sessions",
            AsyncMock(return_value=[{"id": "session-1", "title": "Session 1"}]),
        ),
    ):
        resp = await client.get("/api/operator/timeline", params={"session_id": "session-1", "limit": 8})

    assert resp.status_code == 200
    payload = resp.json()
    queued_item = next(item for item in payload["items"] if item["kind"] == "queued_insight")
    assert queued_item["thread_id"] == "session-1"
    assert queued_item["thread_label"] == "Session 1"


@pytest.mark.asyncio
async def test_operator_timeline_uses_persisted_queued_insight_session_id_when_recent_window_is_empty(client):
    queued_insight = SimpleNamespace(
        id="queued-1",
        intervention_id="intervention-older",
        session_id="session-1",
        intervention_type="advisory",
        content="Continue this queued intervention thread.",
        urgency=2,
        reasoning="blocked_state",
        created_at="2026-03-19T10:03:00+00:00",
    )

    with (
        patch("src.api.operator._list_workflow_runs", AsyncMock(return_value=[])),
        patch("src.api.operator.approval_repository.list_pending", AsyncMock(return_value=[])),
        patch("src.api.operator.native_notification_queue.list", AsyncMock(return_value=[])),
        patch("src.api.operator.insight_queue.peek_all", AsyncMock(return_value=[queued_insight])),
        patch("src.api.operator.guardian_feedback_repository.list_recent", AsyncMock(return_value=[])),
        patch("src.api.operator.audit_repository.list_events", AsyncMock(return_value=[])),
        patch(
            "src.api.operator.session_manager.list_sessions",
            AsyncMock(return_value=[{"id": "session-1", "title": "Session 1"}]),
        ),
    ):
        resp = await client.get("/api/operator/timeline", params={"session_id": "session-1", "limit": 8})

    assert resp.status_code == 200
    payload = resp.json()
    queued_item = next(item for item in payload["items"] if item["kind"] == "queued_insight")
    assert queued_item["thread_id"] == "session-1"
    assert queued_item["thread_label"] == "Session 1"


@pytest.mark.asyncio
async def test_operator_control_plane_synthesizes_governance_usage_runtime_and_handoff(client):
    with (
        delegation_default(True),
        patch(
            "src.api.operator.context_manager.get_context",
            return_value=SimpleNamespace(
                approval_mode="high_risk",
                tool_policy_mode="balanced",
                mcp_policy_mode="approval",
            ),
        ),
        patch(
            "src.api.operator._list_workflow_runs",
            AsyncMock(
                return_value=[
                    {
                        "id": "run-1",
                        "workflow_name": "repo-review",
                        "summary": "Workflow is blocked by approval context drift",
                        "status": "blocked",
                        "availability": "blocked",
                        "thread_id": "session-1",
                        "thread_label": "Session 1",
                        "started_at": "2026-04-08T10:00:00Z",
                        "updated_at": "2026-04-08T10:05:00Z",
                        "replay_block_reason": "approval_context_changed",
                        "thread_continue_message": "Start a fresh guarded repo review.",
                    },
                    {
                        "id": "run-2",
                        "workflow_name": "daily-brief",
                        "summary": "Workflow still running",
                        "status": "running",
                        "availability": "ready",
                        "thread_id": "session-2",
                        "thread_label": "Session 2",
                        "started_at": "2026-04-08T09:00:00Z",
                        "updated_at": "2026-04-08T09:03:00Z",
                    },
                ]
            ),
        ),
        patch(
            "src.api.operator.approval_repository.list_pending",
            AsyncMock(
                return_value=[
                    {
                        "id": "approval-1",
                        "tool_name": "write_file",
                        "summary": "Approve guarded write",
                        "risk_level": "high",
                        "session_id": "session-1",
                        "thread_id": "session-1",
                        "thread_label": "Session 1",
                        "resume_message": "Resume after approval.",
                    }
                ]
            ),
        ),
        patch(
            "src.api.operator.build_observer_continuity_snapshot",
            AsyncMock(
                return_value={
                    "summary": {
                        "continuity_health": "attention",
                        "primary_surface": "presence",
                        "recommended_focus": "telegram relay",
                        "actionable_thread_count": 2,
                        "degraded_route_count": 1,
                        "degraded_source_adapter_count": 1,
                        "attention_presence_surface_count": 1,
                    },
                    "recovery_actions": [
                        {
                            "id": "presence:telegram",
                            "kind": "presence_repair",
                            "label": "Review Telegram relay",
                            "detail": "Connector requires config.",
                            "status": "requires_config",
                            "thread_id": "session-1",
                            "continue_message": "Plan the Telegram repair.",
                        },
                        {
                            "id": "presence:other",
                            "kind": "presence_repair",
                            "label": "Ignore unrelated follow-up",
                            "detail": "Different session.",
                            "status": "requires_config",
                            "thread_id": "session-2",
                            "continue_message": "Do not surface this.",
                        }
                    ],
                }
            ),
        ),
        patch(
            "src.api.operator.audit_repository.list_events",
            AsyncMock(
                return_value=[
                    {
                        "id": "audit-1",
                        "event_type": "approval_requested",
                        "tool_name": "write_file",
                        "summary": "Approval requested for write_file",
                        "created_at": "2026-04-08T10:01:00Z",
                        "session_id": "session-1",
                    },
                    {
                        "id": "audit-2",
                        "event_type": "tool_failed",
                        "tool_name": "write_file",
                        "summary": "write_file failed",
                        "created_at": "2026-04-08T10:02:00Z",
                        "session_id": "session-1",
                    },
                ]
            ),
        ),
        patch(
            "src.api.operator.list_recent_llm_calls",
            return_value=[
                {
                    "timestamp": "2026-04-08T10:00:00Z",
                    "source": "rest_chat",
                    "cost_usd": 0.012,
                    "tokens": {"input": 120, "output": 60},
                },
                {
                    "timestamp": "2026-04-08T10:01:00Z",
                    "source": "background",
                    "cost_usd": 0.004,
                    "tokens": {"input": 40, "output": 25},
                },
            ],
        ),
        patch(
            "src.api.operator.list_extensions",
            return_value={
                "summary": {
                    "total": 3,
                    "ready": 2,
                    "degraded": 1,
                    "issue_count": 4,
                    "degraded_connector_count": 2,
                },
                "extensions": [
                    {"id": "ext-1", "approval_profile": {"requires_lifecycle_approval": True}},
                    {"id": "ext-2", "approval_profile": {"requires_lifecycle_approval": False}},
                ],
            },
        ),
        patch(
            "src.api.operator.session_manager.list_sessions",
            AsyncMock(return_value=[{"id": "session-1", "title": "Session 1"}]),
        ),
    ):
        resp = await client.get("/api/operator/control-plane", params={"window_hours": 24})

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["governance"]["workspace_mode"] == "single_operator_guarded_workspace"
    assert payload["governance"]["approval_mode"] == "high_risk"
    assert payload["governance"]["delegation_enabled"] is True
    assert payload["governance"]["roles"][0]["id"] == "human_operator"

    usage = payload["usage"]
    assert usage["llm_call_count"] == 2
    assert usage["llm_cost_usd"] == 0.016
    assert usage["pending_approvals"] == 1
    assert usage["active_workflows"] == 2
    assert usage["blocked_workflows"] == 1
    assert usage["failure_count"] == 1

    runtime_posture = payload["runtime_posture"]
    assert runtime_posture["extensions"]["total"] == 3
    assert runtime_posture["extensions"]["governed"] == 1
    assert runtime_posture["continuity"]["continuity_health"] == "attention"
    assert runtime_posture["continuity"]["degraded_route_count"] == 1

    handoff = payload["handoff"]
    assert handoff["pending_approvals"][0]["label"] == "write_file"
    assert handoff["blocked_workflows"][0]["label"] == "repo-review"
    assert handoff["blocked_workflows"][0]["trust_boundary"]["status"] == "changed"
    assert handoff["blocked_workflows"][0]["trust_boundary"]["reason"] == "approval_context_changed"
    assert handoff["follow_ups"][0]["label"] == "Review Telegram relay"
    assert len(handoff["follow_ups"]) == 2
    assert handoff["follow_ups"][1]["label"] == "Ignore unrelated follow-up"
    assert handoff["review_receipts"][0]["status"] == "approval_requested"


@pytest.mark.asyncio
async def test_operator_m7_cockpit_composes_dense_control_surface(client):
    with (
        patch(
            "src.api.operator._list_workflow_runs",
            AsyncMock(
                return_value=[
                    {
                        "id": "run-1",
                        "run_identity": "session-1:workflow_release:root",
                        "root_run_identity": "session-1:workflow_release:root",
                        "workflow_name": "release-check",
                        "summary": "Release check is waiting on a guarded write.",
                        "status": "awaiting_approval",
                        "availability": "blocked",
                        "thread_id": "session-1",
                        "thread_label": "Release",
                        "started_at": "2026-05-05T10:00:00Z",
                        "updated_at": "2026-05-05T10:04:00Z",
                        "artifact_paths": ["artifacts/release-check.md"],
                        "branch_kind": "branch_from_checkpoint",
                        "checkpoint_candidates": [{"step_id": "draft", "status": "succeeded"}],
                        "retry_from_step_draft": "Retry release check from draft.",
                        "replay_allowed": False,
                        "replay_block_reason": "approval_context_changed",
                        "pending_approval_count": 1,
                        "approval_context": {
                            "risk_level": "high",
                            "execution_boundaries": ["workspace_write"],
                            "delegated_specialists": ["workflow_runner"],
                            "delegated_tool_names": ["write_file"],
                            "trust_partition": {"mode": "delegated_specialist"},
                        },
                        "step_records": [
                            {
                                "id": "draft",
                                "index": 0,
                                "tool": "write_file",
                                "status": "awaiting_approval",
                                "is_recoverable": True,
                                "recovery_actions": [{"type": "set_tool_policy"}],
                            }
                        ],
                    }
                ]
            ),
        ),
        patch(
            "src.api.operator.approval_repository.list_pending",
            AsyncMock(
                return_value=[
                    {
                        "id": "approval-1",
                        "tool_name": "write_file",
                        "summary": "Approve release artifact write.",
                        "risk_level": "high",
                        "thread_id": "session-1",
                        "session_id": "session-1",
                        "created_at": "2026-05-05T10:03:00Z",
                        "resume_message": "Resume the release check after approval.",
                        "approval_context": {
                            "risk_level": "high",
                            "execution_boundaries": ["workspace_write"],
                            "trust_partition": {"mode": "operator_approved_write"},
                        },
                        "approval_scope": {
                            "target": {
                                "type": "artifact",
                                "reference": "artifacts/release-check.md",
                            }
                        },
                    }
                ]
            ),
        ),
        patch(
            "src.api.operator.build_observer_continuity_snapshot",
            AsyncMock(
                return_value={
                    "summary": {
                        "continuity_health": "attention",
                        "primary_surface": "presence",
                        "recommended_focus": "release channel",
                        "degraded_route_count": 1,
                        "attention_presence_surface_count": 1,
                    },
                    "recovery_actions": [
                        {
                            "id": "presence:release",
                            "kind": "presence_repair",
                            "label": "Repair release channel",
                            "detail": "Channel requires operator review.",
                            "status": "requires_config",
                            "continue_message": "Plan release channel repair.",
                        }
                    ],
                }
            ),
        ),
        patch(
            "src.api.operator.audit_repository.list_events",
            AsyncMock(
                return_value=[
                    {
                        "id": "audit-1",
                        "event_type": "tool_failed",
                        "tool_name": "write_file",
                        "summary": "write_file failed before approval.",
                        "created_at": "2026-05-05T10:02:00Z",
                        "session_id": "session-1",
                        "risk_level": "high",
                    },
                    {
                        "id": "audit-2",
                        "event_type": "llm_routing_decision",
                        "tool_name": "runtime",
                        "summary": "Selected guarded runtime.",
                        "created_at": "2026-05-05T10:01:00Z",
                        "session_id": "session-1",
                    },
                ]
            ),
        ),
        patch(
            "src.api.operator.scheduled_job_repository.list_jobs",
            AsyncMock(
                return_value=[
                    {
                        "id": "job-release",
                        "name": "Release routine",
                        "enabled": False,
                        "trigger_type": "cron",
                        "trigger_spec": {"cron": "0 9 * * *", "timezone": "UTC"},
                        "action_type": "run_workflow",
                        "action_spec": {"workflow_name": "release-check"},
                        "session_id": "session-1",
                    }
                ]
            ),
        ),
        patch(
            "src.api.operator.scheduled_job_repository.list_run_history",
            AsyncMock(
                return_value=[
                    {
                        "id": "job-run-1",
                        "scheduled_job_id": "job-release",
                        "job_name": "Release routine",
                        "trigger_type": "cron",
                        "action_type": "run_workflow",
                        "status": "skipped",
                        "outcome": "skipped_disabled",
                        "started_at": "2026-05-05T09:00:00Z",
                    }
                ]
            ),
        ),
        patch(
            "src.api.operator.build_m6_memory_superiority_payload",
            AsyncMock(
                return_value={
                    "summary": {"operator_status": "m6_memory_superiority_visible"},
                    "behavior_receipts": [{"id": "behavior-1", "changed": True}],
                    "memory_records": [{"id": "memory-1", "summary": "Release preference"}],
                    "control_receipts": [{"id": "control-1", "action": "audit"}],
                }
            ),
        ),
        patch(
            "src.api.operator.session_manager.list_sessions",
            AsyncMock(return_value=[{"id": "session-1", "title": "Release"}]),
        ),
        patch(
            "src.api.operator.process_runtime_manager.list_all_processes",
            return_value=[
                {
                    "process_id": "proc-1",
                    "pid": 123,
                    "command": "pytest",
                    "status": "running",
                    "session_id": "session-1",
                    "started_at": "2026-05-05T10:00:00Z",
                    "session_scoped": True,
                    "worker_disposable": True,
                    "trust_partition": "session",
                }
            ],
        ),
    ):
        resp = await client.get("/api/operator/m7-cockpit", params={"session_id": "session-1"})

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["operator_status"] == "m7_operator_cockpit_visible"
    assert payload["summary"]["pending_approval_count"] == 1
    assert payload["summary"]["trust_boundary_count"] >= 3
    assert payload["summary"]["memory_evidence_count"] == 3
    assert payload["summary"]["tool_call_count"] == 2
    assert payload["summary"]["artifact_count"] == 1
    assert payload["summary"]["job_count"] == 1
    assert payload["summary"]["background_session_count"] == 1
    assert payload["summary"]["efficiency_task_count"] == 11
    assert payload["summary"]["efficiency_action_budget"] == 33
    assert payload["summary"]["efficiency_time_budget_seconds"] == 195
    assert payload["active_work"][0]["approval_required"] is True
    active_controls = {control["action"]: control for control in payload["active_work"][0]["controls"]}
    assert active_controls["approve"]["enabled"] is False
    assert active_controls["approve"]["label"] == "Approve from approvals"
    assert active_controls["approve"]["target_kind"] == "approval_lookup"
    assert active_controls["approve"]["control_mode"] == "operator_draft_control"
    assert active_controls["deny"]["control_mode"] == "operator_draft_control"
    assert active_controls["repair"]["control_mode"] == "routed_or_policy_gated_control"
    assert active_controls["branch"]["control_mode"] == "operator_draft_control"
    assert payload["approvals"][0]["controls"][0]["action"] == "approve"
    assert payload["approvals"][0]["controls"][0]["control_mode"] == "direct_backend_control"
    assert payload["trust_boundaries"][0]["claim_boundary"] == "workflow_trust_boundary_receipt"
    assert payload["memory_evidence"]["claim_boundary"] == "guardian_memory_evidence_receipts_no_secret_values"
    assert payload["tool_calls"][0]["event_type"] == "tool_failed"
    assert payload["artifacts"][0]["path"] == "artifacts/release-check.md"
    assert payload["jobs"][0]["status"] == "paused"
    assert payload["channels_and_recovery"]["summary"]["recovery_action_count"] == 1
    fast_controls = {control["action"]: control for control in payload["fast_controls"]}
    assert list(fast_controls) == ["approve", "deny", "pause", "resume", "retry", "repair", "branch", "compare", "revoke"]
    assert fast_controls["approve"]["enabled"] is True
    assert fast_controls["approve"]["target_kind"] == "approval"
    assert fast_controls["approve"]["control_mode"] == "direct_backend_control"
    assert fast_controls["deny"]["enabled"] is True
    assert fast_controls["deny"]["control_mode"] == "direct_backend_control"
    assert fast_controls["pause"]["target_kind"] == "scheduled_job"
    assert fast_controls["pause"]["control_mode"] == "routed_or_policy_gated_control"
    assert fast_controls["resume"]["target_kind"] == "scheduled_job"
    assert fast_controls["resume"]["control_mode"] == "routed_or_policy_gated_control"
    assert fast_controls["retry"]["control_mode"] == "routed_or_policy_gated_control"
    assert fast_controls["repair"]["enabled"] is True
    assert fast_controls["repair"]["control_mode"] == "routed_or_policy_gated_control"
    assert fast_controls["branch"]["enabled"] is True
    assert fast_controls["branch"]["target_kind"] == "workflow_run"
    assert fast_controls["branch"]["control_mode"] == "operator_draft_control"
    assert fast_controls["compare"]["enabled"] is True
    assert fast_controls["compare"]["control_mode"] == "operator_draft_control"
    assert fast_controls["revoke"]["enabled"] is False
    assert fast_controls["revoke"]["target_kind"] == "connector_or_channel"
    assert fast_controls["revoke"]["control_mode"] == "operator_draft_control"
    assert payload["operator_efficiency"]["benchmark_surface"] == "/api/operator/cockpit-efficiency-benchmark"
    assert payload["operator_efficiency"]["scorecard"]["confidence_measurement_boundary"] == (
        "confidence_affordance_proxy_not_operator_reported_confidence"
    )
    assert "/api/operator/m7-cockpit" in payload["proof_receipts"]
    assert "/api/operator/cockpit-efficiency-benchmark" in payload["proof_receipts"]
    assert "automatic_control_execution_from_cockpit_payload" in payload["claim_boundaries"]["not_claimed"]
































































@pytest.mark.asyncio
async def test_operator_cockpit_efficiency_benchmark_surface_degrades_summary_on_failures(client):
    summary = SimpleNamespace(
        total=5,
        passed=4,
        failed=1,
        duration_ms=50,
        results=[
            SimpleNamespace(
                name="cockpit_efficiency_receipt_coverage_behavior",
                passed=False,
                error="receipt missing",
            )
        ],
    )

    with patch(
        "src.cockpit.efficiency_benchmark._run_cockpit_efficiency_benchmark_suite",
        AsyncMock(return_value=summary),
    ):
        resp = await client.get("/api/operator/cockpit-efficiency-benchmark")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["benchmark_posture"] == "cockpit_efficiency_ci_regressions_detected_operator_visible"
    assert payload["summary"]["active_failure_count"] == 1
    assert payload["summary"]["receipt_coverage_state"] == "regressions_detected"
    assert payload["failure_report"][0]["scenario_name"] == "cockpit_efficiency_receipt_coverage_behavior"


























@pytest.mark.asyncio
async def test_operator_memory_provider_quality_gate_surface_degrades_summary_on_failures(client):
    summary = SimpleNamespace(
        total=4,
        passed=3,
        failed=1,
        duration_ms=50,
        results=[
            SimpleNamespace(
                name="memory_provider_quality_gate_suppression_behavior",
                passed=False,
                error="private provider evidence reached context",
            )
        ],
    )

    with patch(
        "src.memory.provider_quality_gate._run_memory_provider_quality_gate_suite",
        AsyncMock(return_value=summary),
    ):
        resp = await client.get("/api/operator/memory-provider-quality-gate")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["benchmark_posture"] == "memory_provider_quality_gate_regressions_detected_operator_visible"
    assert payload["summary"]["suppression_state"] == "regressions_detected"
    assert payload["failure_report"][0]["scenario_name"] == "memory_provider_quality_gate_suppression_behavior"


@pytest.mark.asyncio
async def test_operator_m8_guardian_brain_surface_reports_decisions_capabilities_and_restraint(client):
    with patch(
        "src.api.operator.build_guardian_state",
        AsyncMock(
            return_value=SimpleNamespace(
                action_posture="guarded_action",
                intent_resolution="clarify_or_continue",
                intent_uncertainty_level="ambiguous",
            )
        ),
    ):
        resp = await client.get("/api/operator/m8-guardian-brain?session_id=session-1")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["operator_status"] == "m8_guardian_brain_visible"
    assert payload["summary"]["decision_count"] == 7
    assert payload["summary"]["live_decision_count"] == 1
    assert payload["summary"]["benchmark_decision_count"] == 6
    assert payload["summary"]["receipt_source"] == "live_guardian_state_plus_deterministic_benchmark"
    assert payload["summary"]["capability_choice_count"] >= 3
    assert payload["summary"]["approval_preservation_count"] == 1
    assert "trust_preservation" in payload["summary"]["score_dimensions"]
    assert payload["live_decision_receipt"]["scenario_id"] == "operator_live_guardian_brain_behavior"
    assert payload["live_decision_receipt"]["inputs"]["source"] == "live_guardian_state"
    assert payload["live_decision_receipt"]["inputs"]["intent_resolution"] == "clarify_or_continue"
    assert payload["live_decision_receipt"]["claim_boundary"] == "live_guardian_state_derived_receipt_not_external_outcome_or_superiority_claim"
    assert {receipt["action"] for receipt in payload["decision_receipts"]} == {
        "act",
        "bundle",
        "clarify",
        "defer",
        "request_approval",
        "stay_silent",
    }
    assert payload["approval_receipts"][0]["action"] == "request_approval"
    assert payload["approval_receipts"][0]["selected_capability"]["requires_approval"] is True
    assert payload["claim_boundaries"]["not_claimed"] == [
        "superior_guardian_intelligence",
        "live_external_outcome_study",
        "automatic_privilege_escalation_from_memory_or_preferences",
    ]




















@pytest.mark.asyncio
async def test_operator_post_dx_live_durable_orchestration_surface_reports_batch_dy_receipts(client):
    resp = await client.get("/api/operator/post-dx-live-durable-orchestration")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["benchmark_posture"] == (
        "bounded_post_dx_live_durable_orchestration_parity_proof"
    )
    assert payload["summary"]["operator_status"] == "post_dx_live_durable_orchestration_visible"
    assert payload["summary"]["suite_count"] == 7
    assert payload["summary"]["scenario_count"] == (
        len(POST_DX_LIVE_DURABLE_ORCHESTRATION_SCENARIO_NAMES)
        + len(RECORDED_LIVE_ORCHESTRATION_WINDOW_V1_SCENARIO_NAMES)
        + len(CRASH_RESTART_FAILOVER_DRILL_V3_SCENARIO_NAMES)
        + len(MULTI_AGENT_HANDOFF_DURABILITY_V2_SCENARIO_NAMES)
        + len(SIDE_EFFECT_RECONCILIATION_V6_SCENARIO_NAMES)
        + len(OPERATOR_RECOVERY_CONTROL_V4_SCENARIO_NAMES)
        + len(ORCHESTRATION_FALSE_CLAIM_SCAN_V3_SCENARIO_NAMES)
    )
    assert payload["summary"]["recorded_live_window_count"] >= 2
    assert payload["summary"]["accelerated_fixture_window_count"] >= 1
    assert payload["summary"]["all_windows_with_residual_risk"] is True
    assert payload["summary"]["all_failovers_within_budget"] is True
    assert payload["summary"]["restart_preservation_count"] >= 3
    assert payload["summary"]["all_handoffs_revision_guarded"] is True
    assert payload["summary"]["handoff_fail_closed_count"] >= 3
    assert payload["summary"]["all_side_effects_have_idempotency"] is True
    assert payload["summary"]["all_duplicate_attempts_suppressed"] is True
    assert payload["summary"]["manual_repair_required_count"] >= 1
    assert payload["summary"]["operator_control_count"] >= 9
    assert payload["summary"]["claim_boundary"] == POST_DX_LIVE_DURABLE_ORCHESTRATION_CLAIM_BOUNDARY
    assert set(POST_DX_LIVE_DURABLE_ORCHESTRATION_BLOCKED_CLAIMS) <= set(
        payload["policy"]["blocked_claims"]
    )
    assert "/api/operator/post-dx-live-durable-orchestration" in payload["policy"]["operator_surfaces"]
    assert "unconditional_exactly_once_scheduler" in payload["policy"]["not_claimed"]
    assert payload["latest_run"]["failed"] == 0
    assert payload["scenario_names"]["post_dx_live_durable_orchestration_v1"] == list(
        POST_DX_LIVE_DURABLE_ORCHESTRATION_SCENARIO_NAMES
    )
    assert payload["scenario_names"]["recorded_live_orchestration_window_v1"] == list(
        RECORDED_LIVE_ORCHESTRATION_WINDOW_V1_SCENARIO_NAMES
    )
    assert payload["scenario_names"]["crash_restart_failover_drill_v3"] == list(
        CRASH_RESTART_FAILOVER_DRILL_V3_SCENARIO_NAMES
    )
    assert payload["scenario_names"]["multi_agent_handoff_durability_v2"] == list(
        MULTI_AGENT_HANDOFF_DURABILITY_V2_SCENARIO_NAMES
    )
    assert payload["scenario_names"]["side_effect_reconciliation_v6"] == list(
        SIDE_EFFECT_RECONCILIATION_V6_SCENARIO_NAMES
    )
    assert payload["scenario_names"]["operator_recovery_control_v4"] == list(
        OPERATOR_RECOVERY_CONTROL_V4_SCENARIO_NAMES
    )
    assert payload["scenario_names"]["orchestration_false_claim_scan_v3"] == list(
        ORCHESTRATION_FALSE_CLAIM_SCAN_V3_SCENARIO_NAMES
    )












@pytest.mark.asyncio
async def test_operator_live_replay_benchmark_surface_degrades_summary_on_failures(client):
    failing_summary = SimpleNamespace(
        total=5,
        passed=4,
        failed=1,
        duration_ms=100,
        results=[
            SimpleNamespace(
                name="live_replay_surface_coverage_behavior",
                passed=False,
                error="missing reach replay",
            )
        ],
    )

    with patch("src.replay.benchmark._run_live_replay_benchmark_suite", AsyncMock(return_value=failing_summary)):
        resp = await client.get("/api/operator/live-long-horizon-replay-benchmark")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["benchmark_posture"] == "live_replay_ci_regressions_detected_operator_visible"
    assert payload["summary"]["active_failure_count"] == 1
    assert payload["summary"]["coverage_state"] == "regressions_detected"
    assert payload["failure_report"][0]["scenario_name"] == "live_replay_surface_coverage_behavior"








@pytest.mark.asyncio
async def test_operator_workflow_endurance_benchmark_surface_degrades_summary_on_failures(client):
    failing_summary = SimpleNamespace(
        total=4,
        passed=2,
        failed=2,
        duration_ms=13,
        results=[
            SimpleNamespace(
                passed=False,
                name="workflow_backup_branch_surface_behavior",
                error="backup branch regression",
            )
        ],
    )

    with patch("src.workflows.benchmark._run_workflow_endurance_benchmark_suite", AsyncMock(return_value=failing_summary)):
        resp = await client.get("/api/operator/workflow-endurance-benchmark")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["benchmark_posture"] == "ci_regressions_detected_operator_visible"
    assert payload["summary"]["anticipatory_repair_state"] == "regressions_detected"
    assert payload["summary"]["condensation_fidelity_state"] == "regressions_detected"
    assert payload["summary"]["branch_continuity_state"] == "regressions_detected"
    assert payload["failure_report"][0]["scenario_name"] == "workflow_backup_branch_surface_behavior"




@pytest.mark.asyncio
async def test_operator_live_workflow_endurance_canary_surface_degrades_summary_on_failures(client):
    failing_summary = SimpleNamespace(
        total=4,
        passed=3,
        failed=1,
        duration_ms=13,
        results=[
            SimpleNamespace(
                passed=False,
                name="live_workflow_canary_approval_preservation_behavior",
                error="approval preservation regression",
            )
        ],
    )

    with patch(
        "src.workflows.endurance_canary._run_live_workflow_endurance_canary_suite",
        AsyncMock(return_value=failing_summary),
    ):
        resp = await client.get("/api/operator/live-workflow-endurance-canary")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["benchmark_posture"] == "live_workflow_canary_regressions_detected_operator_visible"
    assert payload["summary"]["active_failure_count"] == 1
    assert payload["failure_report"][0]["scenario_name"] == "live_workflow_canary_approval_preservation_behavior"




@pytest.mark.asyncio
async def test_operator_one_reach_channel_canary_surface_degrades_summary_on_failures(client):
    failing_summary = SimpleNamespace(
        total=5,
        passed=4,
        failed=1,
        duration_ms=13,
        results=[
            SimpleNamespace(
                passed=False,
                name="native_notification_health_retry_degraded_behavior",
                error="retry receipt regression",
            )
        ],
    )

    with patch(
        "src.extensions.reach_channel_canary._run_one_reach_channel_canary_suite",
        AsyncMock(return_value=failing_summary),
    ):
        resp = await client.get("/api/operator/one-reach-channel-canary")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["benchmark_posture"] == "one_reach_channel_canary_regressions_detected_operator_visible"
    assert payload["summary"]["active_failure_count"] == 1
    assert payload["failure_report"][0]["scenario_name"] == "native_notification_health_retry_degraded_behavior"


@pytest.mark.asyncio
async def test_operator_durable_workflow_engine_surface_delegates_to_state_report(client):
    payload = {
        "summary": {
            "suite_name": "durable_workflow_engine_v1",
            "benchmark_posture": "durable_workflow_engine_ci_gated_operator_visible",
            "operator_status": "durable_workflow_engine_visible",
            "scenario_count": len(DURABLE_WORKFLOW_ENGINE_BENCHMARK_SCENARIO_NAMES),
            "active_failure_count": 0,
            "durable_state_state": "checkpointed_state_and_resume_metadata_visible",
            "recovery_state": "crash_safe_continuation_receipts_visible",
            "trigger_state": "heartbeat_and_reactive_trigger_receipts_visible",
        },
        "scenario_names": list(DURABLE_WORKFLOW_ENGINE_BENCHMARK_SCENARIO_NAMES),
        "policy": {
            "receipt_surfaces": [
                "/api/operator/durable-workflow-engine",
                "/api/operator/benchmark-proof",
            ],
            "ci_gate_mode": "required_benchmark_suite",
        },
        "latest_run": {
            "total": len(DURABLE_WORKFLOW_ENGINE_BENCHMARK_SCENARIO_NAMES),
            "passed": len(DURABLE_WORKFLOW_ENGINE_BENCHMARK_SCENARIO_NAMES),
            "failed": 0,
            "duration_ms": 11,
        },
    }

    with patch(
        "src.api.operator.build_durable_workflow_state_report",
        AsyncMock(return_value=payload),
    ) as build_report:
        resp = await client.get("/api/operator/durable-workflow-engine")

    assert resp.status_code == 200
    assert resp.json()["summary"]["suite_name"] == "durable_workflow_engine_v1"
    assert resp.json()["summary"]["operator_status"] == "durable_workflow_engine_visible"
    assert "/api/operator/durable-workflow-engine" in resp.json()["policy"]["receipt_surfaces"]
    build_report.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_operator_durable_workflow_engine_v2_surface_delegates_to_report(client):
    payload = {
        "summary": {
            "suite_name": "durable_workflow_engine_v2",
            "production_suite_name": "production_durable_orchestration",
            "benchmark_posture": "durable_workflow_engine_v2_ci_gated_operator_visible",
            "operator_status": "durable_workflow_engine_v2_recovery_receipts_visible",
            "scenario_count": len(DURABLE_WORKFLOW_ENGINE_V2_SCENARIO_NAMES),
            "lease_receipt_count": 2,
            "blocked_recovery_count": 1,
        },
        "scenario_names": list(DURABLE_WORKFLOW_ENGINE_V2_SCENARIO_NAMES),
        "policy": {
            "operator_surfaces": [
                "/api/operator/durable-workflow-engine-v2",
                "/api/operator/benchmark-proof",
            ],
            "blocked_claims": ["langgraph_class_durable_workflows"],
        },
        "latest_run": {
            "total": len(DURABLE_WORKFLOW_ENGINE_V2_SCENARIO_NAMES),
            "passed": len(DURABLE_WORKFLOW_ENGINE_V2_SCENARIO_NAMES),
            "failed": 0,
            "duration_ms": 11,
        },
    }

    with patch(
        "src.api.operator.build_durable_workflow_v2_report",
        AsyncMock(return_value=payload),
    ) as build_report:
        resp = await client.get("/api/operator/durable-workflow-engine-v2")

    assert resp.status_code == 200
    assert resp.json()["summary"]["suite_name"] == "durable_workflow_engine_v2"
    assert resp.json()["summary"]["operator_status"] == "durable_workflow_engine_v2_recovery_receipts_visible"
    assert "/api/operator/durable-workflow-engine-v2" in resp.json()["policy"]["operator_surfaces"]
    build_report.assert_awaited_once_with()






















@pytest.mark.asyncio
async def test_operator_trust_boundary_benchmark_surface_degrades_summary_on_failures(client):
    failing_summary = SimpleNamespace(
        total=7,
        passed=5,
        failed=2,
        duration_ms=12,
        results=[
            SimpleNamespace(
                passed=False,
                name="secret_ref_egress_boundary_behavior",
                error="secret ref egress regression",
            )
        ],
    )

    with patch("src.security.benchmark._run_trust_boundary_benchmark_suite", AsyncMock(return_value=failing_summary)):
        resp = await client.get("/api/operator/trust-boundary-benchmark")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["benchmark_posture"] == "ci_regressions_detected_operator_visible"
    assert payload["summary"]["secret_egress_state"] == "regressions_detected"
    assert payload["summary"]["delegation_partition_state"] == "regressions_detected"
    assert payload["summary"]["workflow_replay_state"] == "regressions_detected"
    assert payload["failure_report"][0]["scenario_name"] == "secret_ref_egress_boundary_behavior"






@pytest.mark.asyncio
async def test_operator_computer_use_benchmark_surface_degrades_summary_on_failures(client):
    failing_summary = SimpleNamespace(
        total=7,
        passed=5,
        failed=2,
        duration_ms=14,
        results=[
            SimpleNamespace(
                passed=False,
                name="desktop_notification_action_replay_behavior",
                error="desktop notification replay regression",
            )
        ],
    )

    with patch("src.browser.benchmark._run_computer_use_benchmark_suite", AsyncMock(return_value=failing_summary)):
        resp = await client.get("/api/operator/computer-use-benchmark")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["benchmark_posture"] == "ci_regressions_detected_operator_visible"
    assert payload["summary"]["browser_replay_state"] == "regressions_detected"
    assert payload["summary"]["desktop_action_state"] == "regressions_detected"
    assert payload["summary"]["cross_surface_receipt_state"] == "regressions_detected"
    assert payload["failure_report"][0]["scenario_name"] == "desktop_notification_action_replay_behavior"




@pytest.mark.asyncio
async def test_operator_guardian_state_surfaces_confidence_and_explanation(client):
    guardian_state = SimpleNamespace(
        confidence=SimpleNamespace(
            overall="partial",
            observer="grounded",
            world_model="partial",
            memory="grounded",
            current_session="grounded",
            recent_sessions="partial",
        ),
        intent_uncertainty_level="high",
        intent_resolution="clarify_first",
        judgment_proof_lines=(
            "Project-target proof: Atlas remains the strongest active project anchor.",
            "Referent proof: the user message contains an unresolved referent.",
        ),
        action_posture="clarify_first",
        intent_uncertainty_diagnostics=(
            "Ambiguous referent detected in the latest user message.",
        ),
        learning_diagnostics=(
            "Fresh live outcomes are overruling older procedural guidance.",
        ),
        memory_provider_diagnostics=(
            "Provider evidence: canonical memory remains authoritative.",
        ),
        memory_reconciliation_diagnostics=(
            "Conflict policy: archive superseded project hints after reconciliation.",
        ),
        restraint_reasons=(
            "Intent remains weakly grounded, so clarification is safer than taking a confident action.",
        ),
        user_model_benchmark_diagnostics=(
            "User-model benchmark state: confidence=grounded, restraint_posture=clarify_before_personalizing, action_posture=clarify_first.",
        ),
        learning_guidance="Prefer clarification before interrupting.",
        recent_execution_summary="- Atlas deploy failed recently",
        world_model=SimpleNamespace(
            current_focus="Atlas release planning",
            focus_source="observer_goal_window",
            focus_alignment="aligned",
            intervention_receptivity="guarded",
            dominant_thread="Atlas launch thread",
            user_model_confidence="grounded",
            user_model_profile=SimpleNamespace(
                confidence="grounded",
                restraint_posture="clarify_before_personalizing",
                continuity_strategy="prefer_existing_thread",
                clarification_watchpoints=("Clarify interaction style when live and procedural preference evidence disagree.",),
                restraint_reasons=("Preference evidence is split, so Seraph should explain uncertainty first.",),
                evidence_store=("Prefers concise updates during Atlas launch work.",),
                facets=(
                    SimpleNamespace(
                        key="communication_style",
                        label="Communication preference",
                        value="brief literal",
                        confidence="grounded",
                        evidence_sources=("preference_memory", "live_learning"),
                        evidence_lines=("Prefers concise updates during Atlas launch work.",),
                    ),
                ),
            ),
            judgment_risks=("Competing project anchors still require conservative judgment.",),
            corroboration_sources=("observer", "memory", "recent_sessions"),
            preference_inference_diagnostics=("User-model evidence sources: observer, memory",),
            active_projects=("Atlas",),
            active_commitments=("Ship Atlas release notes",),
            active_blockers=("Pending release approval",),
            next_up=("Clarify whether the user meant Atlas or Hermes",),
        ),
        observer_context=SimpleNamespace(
            user_state="focused",
            interruption_mode="minimal",
            active_window="VS Code",
            active_project="Atlas",
            active_goals_summary="Ship Atlas safely",
            screen_context="Reviewing Atlas release notes",
            data_quality="good",
            is_working_hours=True,
        ),
    )

    with patch(
        "src.api.operator.build_guardian_state",
        AsyncMock(return_value=guardian_state),
    ):
        resp = await client.get("/api/operator/guardian-state", params={"session_id": "session-1"})

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["session_id"] == "session-1"
    assert payload["summary"]["overall_confidence"] == "partial"
    assert payload["summary"]["intent_resolution"] == "clarify_first"
    assert payload["summary"]["action_posture"] == "clarify_first"
    assert payload["summary"]["current_focus"] == "Atlas release planning"
    assert payload["summary"]["user_model_confidence"] == "grounded"
    assert payload["explanation"]["judgment_proof_lines"][0].startswith("Project-target proof:")
    assert payload["explanation"]["judgment_risks"][0].startswith("Competing project anchors")
    assert payload["explanation"]["learning_diagnostics"][0].startswith("Fresh live outcomes")
    assert payload["explanation"]["restraint_reasons"][0].startswith("Intent remains weakly grounded")
    assert payload["user_model"]["restraint_posture"] == "clarify_before_personalizing"
    assert payload["user_model"]["continuity_strategy"] == "prefer_existing_thread"
    assert payload["user_model"]["facets"][0]["label"] == "Communication preference"
    assert payload["operator_guidance"]["next_up"][0].startswith("Clarify whether the user meant")
    assert payload["observer"]["active_project"] == "Atlas"
    assert payload["observer"]["is_working_hours"] is True


@pytest.mark.asyncio
async def test_operator_workflow_orchestration_groups_sessions_and_step_focus(client):
    with (
        patch(
            "src.api.operator._list_workflow_runs",
            AsyncMock(
                return_value=[
                    {
                        "id": "run-1",
                        "run_identity": "session-1:workflow_repo_review:1",
                        "owner_kind": "user",
                        "owner_principal_id": "operator:test-bypass",
                        "workflow_name": "repo-review",
                        "summary": "Waiting on guarded approval",
                        "status": "awaiting_approval",
                        "availability": "blocked",
                        "thread_id": "session-1",
                        "thread_label": "Session 1",
                        "started_at": "2026-04-08T10:00:00Z",
                        "updated_at": "2026-04-08T10:05:00Z",
                        "thread_continue_message": "Resume repo review.",
                        "pending_approval_count": 1,
                        "artifact_paths": ["notes/repo-review.md"],
                        "step_records": [
                            {
                                "id": "scope",
                                "index": 0,
                                "tool": "session_search",
                                "status": "succeeded",
                                "result_summary": "Scoped prior review context",
                            },
                            {
                                "id": "collect",
                                "index": 1,
                                "tool": "web_search",
                                "status": "succeeded",
                                "result_summary": "Collected repository evidence",
                            },
                            {
                                "id": "compare",
                                "index": 2,
                                "tool": "diff_compare",
                                "status": "succeeded",
                                "result_summary": "Compared current branch artifacts",
                            },
                            {
                                "id": "draft",
                                "index": 3,
                                "tool": "write_file",
                                "status": "succeeded",
                                "result_summary": "Drafted review receipt",
                            },
                            {
                                "id": "approve",
                                "index": 4,
                                "tool": "write_file",
                                "status": "awaiting_approval",
                                "result_summary": "Awaiting approval",
                                "recovery_hint": "Approve write_file to continue.",
                            },
                        ],
                        "checkpoint_candidates": [{"step_id": "collect", "label": "collect"}],
                    },
                    {
                        "id": "run-2",
                        "run_identity": "session-2:workflow_daily_brief:1",
                        "owner_kind": "user",
                        "owner_principal_id": "operator:test-bypass",
                        "root_run_identity": "session-2:workflow_daily_brief:1",
                        "workflow_name": "daily-brief",
                        "summary": "Failed while drafting follow-up",
                        "status": "failed",
                        "availability": "blocked",
                        "thread_id": "session-2",
                        "thread_label": "Session 2",
                        "started_at": "2026-04-08T09:00:00Z",
                        "updated_at": "2026-04-08T09:07:00Z",
                        "thread_continue_message": "Retry the daily brief.",
                        "retry_from_step_draft": "Retry daily brief from draft step.",
                        "artifact_paths": ["notes/daily-brief.md"],
                        "replay_block_reason": "approval_context_changed",
                        "step_records": [
                            {
                                "id": "gather",
                                "index": 0,
                                "tool": "session_search",
                                "status": "succeeded",
                                "result_summary": "Gathered yesterday's brief",
                            },
                            {
                                "id": "outline",
                                "index": 1,
                                "tool": "llm_plan",
                                "status": "succeeded",
                                "result_summary": "Outlined follow-up summary",
                            },
                            {
                                "id": "draft",
                                "index": 2,
                                "tool": "write_file",
                                "status": "succeeded",
                                "result_summary": "Drafted daily brief",
                            },
                            {
                                "id": "publish",
                                "index": 3,
                                "tool": "write_file",
                                "status": "failed",
                                "error_summary": "write_file denied",
                                "recovery_hint": "Retry or repair permissions.",
                                "recovery_actions": [{"type": "set_tool_policy"}],
                                "is_recoverable": True,
                            },
                        ],
                    },
                    {
                        "id": "run-4",
                        "run_identity": "session-2:workflow_daily_brief:branch-1",
                        "owner_kind": "user",
                        "owner_principal_id": "operator:test-bypass",
                        "root_run_identity": "session-2:workflow_daily_brief:1",
                        "parent_run_identity": "session-2:workflow_daily_brief:1",
                        "branch_kind": "branch_from_checkpoint",
                        "workflow_name": "daily-brief",
                        "summary": "Branched repair draft completed",
                        "status": "succeeded",
                        "availability": "ready",
                        "thread_id": "session-2",
                        "thread_label": "Session 2",
                        "started_at": "2026-04-08T09:10:00Z",
                        "updated_at": "2026-04-08T09:15:00Z",
                        "thread_continue_message": "Continue branched brief.",
                        "artifact_paths": ["notes/daily-brief-v2.md"],
                        "step_records": [
                            {
                                "id": "repair",
                                "index": 0,
                                "tool": "write_file",
                                "status": "succeeded",
                                "result_summary": "Published repaired brief",
                            },
                        ],
                    },
                    {
                        "id": "run-3",
                        "run_identity": "ambient:workflow_cleanup:1",
                        "owner_kind": "user",
                        "owner_principal_id": "operator:test-bypass",
                        "workflow_name": "cleanup",
                        "summary": "Currently running cleanup.",
                        "status": "running",
                        "availability": "ready",
                        "thread_id": None,
                        "thread_label": None,
                        "started_at": "2026-04-08T08:00:00Z",
                        "updated_at": "2026-04-08T08:30:00Z",
                        "thread_continue_message": "Continue cleanup.",
                        "step_records": [
                            {
                                "id": "scan",
                                "index": 0,
                                "tool": "filesystem_read",
                                "status": "running",
                                "result_summary": "Scanning workspace",
                            },
                        ],
                    },
                ]
            ),
        ),
        patch(
            "src.api.operator.session_manager.list_sessions",
            AsyncMock(
                return_value=[
                    {"id": "session-1", "title": "Session 1"},
                    {"id": "session-2", "title": "Session 2"},
                ]
            ),
        ),
    ):
        resp = await client.get(
            "/api/operator/workflow-orchestration",
            params={"limit_sessions": 6, "limit_workflows": 8},
        )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["tracked_sessions"] == 2
    assert payload["summary"]["workflow_count"] == 4
    assert payload["summary"]["active_workflows"] == 2
    assert payload["summary"]["blocked_workflows"] == 2
    assert payload["summary"]["awaiting_approval_workflows"] == 1
    assert payload["summary"]["recoverable_workflows"] == 1
    assert payload["summary"]["long_running_workflows"] == 2
    assert payload["summary"]["compacted_workflows"] == 2
    assert payload["summary"]["total_step_count"] == 11
    assert payload["summary"]["compacted_step_count"] == 3
    assert payload["summary"]["boundary_blocked_workflows"] == 1
    assert payload["summary"]["repair_ready_workflows"] == 1
    assert payload["summary"]["branch_ready_workflows"] == 2
    assert payload["summary"]["stalled_workflows"] == 2
    assert payload["summary"]["output_debugger_ready_workflows"] == 2
    assert payload["summary"]["attention_sessions"] == 3

    sessions = payload["sessions"]
    assert sessions[0]["thread_id"] == "session-2"
    assert sessions[0]["lead_workflow_name"] == "daily-brief"
    assert sessions[0]["blocked_workflows"] == 1
    assert sessions[0]["continue_message"] is None
    assert sessions[0]["lead_step_focus"]["kind"] == "failure"
    assert sessions[0]["long_running_workflow_count"] == 1
    assert sessions[0]["compacted_workflow_count"] == 1
    assert sessions[0]["total_step_count"] == 5
    assert sessions[0]["compacted_step_count"] == 1
    assert sessions[0]["lead_state_capsule"].startswith("4 steps")
    assert sessions[0]["queue_position"] == 1
    assert sessions[0]["queue_state"] == "boundary_blocked"
    assert sessions[0]["queue_reason"] == "1 workflow crossed a changed trust boundary and now needs repair or a fresh run."
    assert sessions[0]["attention_summary"] == "1 boundary blocked · 1 repair ready · 1 branch ready · 2 debugger ready"
    # Safe workflow projection rejects free-form thread labels and supplies a
    # bounded fallback.  The orchestration lane must keep that redaction
    # visible in operator drafts instead of reintroducing raw session text.
    assert sessions[0]["queue_draft"].startswith("Review the workflow queue for workflow thread.")
    assert sessions[0]["handoff_draft"].startswith("Prepare a workflow handoff for workflow thread.")
    assert sessions[0]["boundary_blocked_workflows"] == 1
    assert sessions[0]["repair_ready_workflows"] == 1
    assert sessions[0]["branch_ready_workflows"] == 1
    assert sessions[0]["output_debugger_ready_workflows"] == 2
    assert sessions[0]["lead_output_path"] == "notes/daily-brief.md"
    assert sessions[0]["lead_related_output_paths"] == ["notes/daily-brief-v2.md"]
    assert sessions[0]["lead_output_history"][0]["path"] == "notes/daily-brief-v2.md"
    assert sessions[0]["lead_latest_branch_run_identity"] == "session-2:workflow_daily_brief:branch-1"
    assert sessions[0]["lead_latest_branch_summary"] == "Workflow daily-brief succeeded"
    assert sessions[1]["thread_id"] == "session-1"
    assert sessions[1]["continue_message"] == "Use the live workflow recovery controls to continue this run."
    assert sessions[1]["lead_step_focus"]["kind"] == "active"
    assert sessions[1]["queue_position"] == 2
    assert sessions[1]["queue_state"] == "approval_gate"
    assert sessions[1]["queue_reason"] == "1 workflow awaits approval before the session can advance."
    assert sessions[1]["attention_summary"] == "1 approval gate · 1 branch ready · 1 stalled"
    assert sessions[2]["thread_id"] is None
    assert sessions[2]["thread_label"] == "Ambient workflows"
    assert sessions[2]["lead_step_focus"]["kind"] == "active"
    assert sessions[2]["queue_position"] == 3
    assert sessions[2]["queue_state"] == "stalled"

    workflows = payload["workflows"]
    assert workflows[0]["workflow_name"] == "repo-review"
    assert workflows[0]["step_focus"]["kind"] == "active"
    assert workflows[0]["checkpoint_candidate_count"] == 1
    assert workflows[0]["is_long_running"] is True
    assert workflows[0]["is_compacted"] is True
    assert workflows[0]["step_count"] == 5
    assert workflows[0]["compacted_step_count"] == 2
    assert len(workflows[0]["step_records"]) == 3
    assert workflows[0]["step_records"][0]["id"].startswith("redacted_workflow_step_")
    assert "checkpoint_branch" in workflows[0]["preserved_recovery_paths"]
    assert "approval_gate" in workflows[0]["preserved_recovery_paths"]
    assert workflows[0]["recovery_density"]["recommended_path"] == "approval_gate"
    assert workflows[0]["recovery_density"]["branch_ready"] is True
    assert workflows[0]["output_debugger"]["primary_output_path"] == "notes/repo-review.md"
    assert workflows[0]["output_debugger"]["history_outputs"][0]["path"] == "notes/repo-review.md"
    assert workflows[0]["output_debugger"]["checkpoint_labels"] == ["collect"]
    assert workflows[1]["workflow_name"] == "daily-brief"
    assert workflows[1]["retry_from_step_available"] is True
    assert workflows[1]["step_focus"]["kind"] == "failure"
    assert workflows[1]["step_focus"]["recovery_action_count"] == 1
    assert workflows[1]["is_compacted"] is True
    assert len(workflows[1]["step_records"]) == 3
    assert workflows[1]["step_records"][0]["id"].startswith("redacted_workflow_step_")
    assert workflows[1]["state_capsule"].startswith("4 steps")
    assert "step_repair" in workflows[1]["preserved_recovery_paths"]
    assert "boundary_receipt" in workflows[1]["preserved_recovery_paths"]
    assert "approval_gate" not in workflows[1]["preserved_recovery_paths"]
    assert workflows[1]["recovery_density"]["recommended_path"] == "fresh_run"
    assert workflows[1]["recovery_density"]["repair_ready"] is True
    assert workflows[1]["recovery_density"]["repair_action_types"] == ["set_tool_policy"]
    assert workflows[1]["output_debugger"]["comparison_ready"] is True
    assert workflows[1]["output_debugger"]["related_output_paths"] == ["notes/daily-brief-v2.md"]
    assert workflows[1]["output_debugger"]["history_outputs"][0]["path"] == "notes/daily-brief-v2.md"
    assert workflows[1]["output_debugger"]["latest_branch_status"] == "succeeded"
    assert workflows[1]["output_debugger"]["latest_branch_run_identity"] == "session-2:workflow_daily_brief:branch-1"
    assert workflows[2]["workflow_name"] == "cleanup"
    assert workflows[2]["step_focus"]["kind"] == "active"
    assert workflows[2]["recovery_density"]["stalled"] is True


@pytest.mark.asyncio
async def test_operator_workflow_orchestration_surfaces_anticipatory_repair_and_backup_branch_choices(client):
    with (
        patch(
            "src.api.operator._list_workflow_runs",
            AsyncMock(
                return_value=[
                    {
                        "id": "run-1",
                        "run_identity": "session-1:workflow_release_brief:1",
                        "owner_kind": "user",
                        "owner_principal_id": "operator:test-bypass",
                        "root_run_identity": "session-1:workflow_release_brief:1",
                        "workflow_name": "release-brief",
                        "summary": "Preparing release publication.",
                        "status": "running",
                        "availability": "ready",
                        "thread_id": "session-1",
                        "thread_label": "Release thread",
                        "started_at": "2026-04-11T08:00:00Z",
                        "updated_at": "2026-04-11T08:45:00Z",
                        "thread_continue_message": "Continue release brief.",
                        "artifact_paths": ["notes/release-brief.md"],
                        "checkpoint_candidates": [
                            {
                                "step_id": "draft",
                                "label": "draft (write_file)",
                                "kind": "branch_from_checkpoint",
                                "status": "succeeded",
                                "resume_draft": 'Run workflow "release-brief" with _seraph_resume_from_step="draft".',
                                "resume_supported": True,
                            },
                        ],
                        "step_records": [
                            {"id": "scope", "index": 0, "tool": "session_search", "status": "succeeded"},
                            {"id": "collect", "index": 1, "tool": "web_search", "status": "succeeded"},
                            {"id": "draft", "index": 2, "tool": "write_file", "status": "succeeded"},
                            {"id": "review", "index": 3, "tool": "diff_compare", "status": "running"},
                        ],
                    },
                    {
                        "id": "run-2",
                        "run_identity": "session-1:workflow_release_brief:branch-1",
                        "owner_kind": "user",
                        "owner_principal_id": "operator:test-bypass",
                        "root_run_identity": "session-1:workflow_release_brief:1",
                        "parent_run_identity": "session-1:workflow_release_brief:1",
                        "branch_kind": "branch_from_checkpoint",
                        "workflow_name": "release-brief",
                        "summary": "Earlier branch comparison completed.",
                        "status": "succeeded",
                        "availability": "ready",
                        "thread_id": "session-1",
                        "thread_label": "Release thread",
                        "started_at": "2026-04-11T08:10:00Z",
                        "updated_at": "2026-04-11T08:15:00Z",
                        "artifact_paths": ["notes/release-brief-branch.md"],
                        "step_records": [
                            {"id": "publish", "index": 0, "tool": "write_file", "status": "succeeded"},
                        ],
                    },
                ]
            ),
        ),
        patch(
            "src.api.operator.session_manager.list_sessions",
            AsyncMock(return_value=[{"id": "session-1", "title": "Release thread"}]),
        ),
    ):
        resp = await client.get("/api/operator/workflow-orchestration", params={"limit_sessions": 6, "limit_workflows": 8})

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["anticipatory_ready_workflows"] == 1
    assert payload["summary"]["backup_branch_ready_workflows"] == 1
    session = payload["sessions"][0]
    assert session["lead_anticipatory_risk_level"] in {"elevated", "high"}
    assert "backup branch" in session["lead_anticipatory_summary"]
    # Checkpoint labels and executable drafts are intentionally redacted by
    # the safe workflow projection; the live control endpoint owns recovery.
    assert session["lead_backup_branch_label"] == "checkpoint"
    assert session["lead_backup_branch_draft"] is None
    assert session["lead_anticipatory_repair_draft"].startswith("Before continuing workflow")
    workflow = next(item for item in payload["workflows"] if item["run_identity"] == "session-1:workflow_release_brief:1")
    assert workflow["anticipatory_plan"]["backup_branch_ready"] is True
    assert workflow["anticipatory_plan"]["backup_branch_step_id"].startswith("redacted_workflow_step_")
    assert workflow["anticipatory_plan"]["backup_branch_label"] == "checkpoint"
    assert workflow["anticipatory_plan"]["backup_branch_draft"] is None
    assert workflow["anticipatory_plan"]["risk_level"] in {"elevated", "high"}
    assert workflow["condensation_fidelity"]["state"] == "partial"


@pytest.mark.asyncio
async def test_operator_background_sessions_surface_managed_processes_and_branch_handoff(client):
    with (
        patch(
            "src.api.operator._list_workflow_runs",
            AsyncMock(
                return_value=[
                    {
                        "id": "run-branch",
                        "workflow_name": "repo-review",
                        "summary": "branch review ready for continuation",
                        "status": "running",
                        "started_at": "2026-03-20T10:00:00Z",
                        "updated_at": "2026-03-20T10:05:00Z",
                        "thread_id": "session-1",
                        "thread_label": "Atlas thread",
                        "thread_continue_message": "Continue Atlas branch review.",
                        "artifact_paths": ["notes/branch-review.md"],
                        "branch_kind": "branch_from_checkpoint",
                        "branch_depth": 1,
                        "parent_run_identity": "session-1:workflow_repo_review:root",
                        "root_run_identity": "session-1:workflow_repo_review:root",
                        "run_identity": "session-1:workflow_repo_review:branch-1",
                        "availability": "ready",
                        "pending_approval_count": 0,
                        "checkpoint_candidates": [
                            {
                                "step_id": "draft",
                                "label": "Draft review",
                                "kind": "branch_from_checkpoint",
                                "status": "succeeded",
                            }
                        ],
                        "step_records": [
                            {"id": "draft", "tool": "write_file", "status": "running"},
                        ],
                    },
                    {
                        "id": "run-blocked",
                        "workflow_name": "cleanup",
                        "summary": "cleanup blocked waiting on approval",
                        "status": "awaiting_approval",
                        "started_at": "2026-03-20T09:00:00Z",
                        "updated_at": "2026-03-20T09:02:00Z",
                        "thread_id": "session-2",
                        "thread_label": "Cleanup thread",
                        "thread_continue_message": "Resume cleanup after approval.",
                        "artifact_paths": [],
                        "branch_kind": None,
                        "branch_depth": 0,
                        "parent_run_identity": None,
                        "root_run_identity": "session-2:workflow_cleanup:root",
                        "run_identity": "session-2:workflow_cleanup:root",
                        "availability": "blocked",
                        "pending_approval_count": 1,
                        "checkpoint_candidates": [],
                        "step_records": [
                            {"id": "approve", "tool": "write_file", "status": "awaiting_approval"},
                        ],
                    },
                ]
            ),
        ),
        patch(
            "src.api.operator.session_manager.list_sessions",
            AsyncMock(
                return_value=[
                    {
                        "id": "session-1",
                        "title": "Atlas thread",
                        "last_message": "Please review the branch output.",
                        "updated_at": "2026-03-20T10:04:00Z",
                    },
                    {
                        "id": "session-2",
                        "title": "Cleanup thread",
                        "last_message": "Cleanup is waiting on approval.",
                        "updated_at": "2026-03-20T09:01:00Z",
                    },
                    {
                        "id": "session-3",
                        "title": "Idle thread",
                        "last_message": "No background work here.",
                        "updated_at": "2026-03-20T08:00:00Z",
                    },
                ]
            ),
        ),
        patch(
            "src.api.operator.process_runtime_manager.list_all_processes",
            return_value=[
                {
                    "process_id": "proc-1",
                    "pid": 1234,
                    "command": "/usr/bin/python3",
                    "args": ["worker.py"],
                    "cwd": "/workspace",
                    "status": "running",
                    "exit_code": None,
                    "started_at": "2026-03-20T10:03:00Z",
                    "output_path": "/tmp/proc-1.log",
                    "worker_root": "/tmp/seraph-runtime/workers/proc-1",
                    "worker_disposable": True,
                    "trust_partition": "session_disposable_worker",
                    "session_scoped": True,
                    "session_id": "session-1",
                },
                {
                    "process_id": "proc-2",
                    "pid": 1235,
                    "command": "git",
                    "args": ["status"],
                    "cwd": "/workspace",
                    "status": "exited",
                    "exit_code": 0,
                    "started_at": "2026-03-20T09:03:00Z",
                    "output_path": "/tmp/proc-2.log",
                    "worker_root": "/tmp/seraph-runtime/workers/proc-2",
                    "worker_disposable": True,
                    "trust_partition": "session_disposable_worker",
                    "session_scoped": True,
                    "session_id": "session-2",
                },
            ],
        ),
    ):
        resp = await client.get(
            "/api/operator/background-sessions",
            params={"limit_sessions": 6, "limit_processes": 2},
        )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["tracked_sessions"] == 2
    assert payload["summary"]["background_process_count"] == 2
    assert payload["summary"]["running_background_process_count"] == 1
    assert payload["summary"]["sessions_with_branch_handoff"] == 2
    assert payload["summary"]["sessions_with_active_workflows"] == 2

    first = payload["sessions"][0]
    assert first["session_id"] == "session-1"
    assert first["title"] == "Atlas thread"
    assert first["background_process_count"] == 1
    assert first["running_background_process_count"] == 1
    assert first["workflow_count"] == 1
    assert first["lead_workflow_name"] == "repo-review"
    assert first["continue_message"] == "Continue Atlas branch review."
    assert first["branch_handoff_available"] is True
    assert first["branch_handoff"]["target_type"] == "workflow_branch"
    assert first["branch_handoff"]["workflow_name"] == "repo-review"
    assert first["branch_handoff"]["artifact_paths"] == ["notes/branch-review.md"]
    assert first["branch_handoff"]["trust_partition"]["kind"] == "branch_handoff"
    assert first["branch_handoff"]["trust_partition"]["session_bound"] is True
    assert first["lead_process"]["process_id"] == "proc-1"
    assert first["lead_process"]["worker_disposable"] is True
    assert first["lead_process"]["trust_partition"] == "session_disposable_worker"
    assert first["background_processes"][0]["session_id"] == "session-1"
    assert first["background_processes"][0]["worker_disposable"] is True
    assert first["trust_partition"]["background_process_partitioned"] is True
    assert first["trust_partition"]["lead_process_disposable"] is True

    second = payload["sessions"][1]
    assert second["session_id"] == "session-2"
    assert second["blocked_workflows"] == 1
    assert second["branch_handoff"]["target_type"] == "workflow_run"
    assert second["continue_message"] == "Resume cleanup after approval."


@pytest.mark.asyncio
async def test_operator_m5_operating_layer_surfaces_jobs_runs_workflows_and_delegation(client):
    with (
        patch(
            "src.api.operator.scheduled_job_repository.list_jobs",
            AsyncMock(
                return_value=[
                    {
                        "id": "job-brief",
                        "name": "Morning brief",
                        "enabled": True,
                        "trigger_type": "cron",
                        "trigger_spec": {"cron": "0 9 * * *", "timezone": "UTC"},
                        "action_type": "deliver_message",
                        "action_spec": {"content": "Review priorities", "intervention_type": "advisory", "urgency": 3},
                        "session_id": "session-1",
                        "created_by_session_id": "session-1",
                        "last_run_at": "2026-05-05T09:00:00+00:00",
                        "last_outcome": "delivered",
                    },
                    {
                        "id": "job-workflow",
                        "name": "Release routine",
                        "enabled": False,
                        "trigger_type": "cron",
                        "trigger_spec": {"cron": "0 13 * * 1", "timezone": "UTC"},
                        "action_type": "run_workflow",
                        "action_spec": {"workflow_name": "release-check", "workflow_args": {"project": "Seraph"}},
                        "session_id": "session-2",
                        "created_by_session_id": "session-2",
                        "last_run_at": "2026-05-05T13:00:00+00:00",
                        "last_outcome": "skipped_disabled",
                    },
                ]
            ),
        ),
        patch(
            "src.api.operator.scheduled_job_repository.list_run_history",
            AsyncMock(
                return_value=[
                    {
                        "id": "run-brief",
                        "scheduled_job_id": "job-brief",
                        "job_name": "Morning brief",
                        "trigger_type": "cron",
                        "action_type": "deliver_message",
                        "session_id": "session-1",
                        "created_by_session_id": "session-1",
                        "status": "finished",
                        "outcome": "delivered",
                        "error": None,
                        "approval_id": None,
                        "started_at": "2026-05-05T09:00:00+00:00",
                        "finished_at": "2026-05-05T09:00:01+00:00",
                        "metadata": {"delivery_outcome": "delivered"},
                    },
                    {
                        "id": "run-paused",
                        "scheduled_job_id": "job-workflow",
                        "job_name": "Release routine",
                        "trigger_type": "cron",
                        "action_type": "run_workflow",
                        "session_id": "session-2",
                        "created_by_session_id": "session-2",
                        "status": "skipped",
                        "outcome": "skipped_disabled",
                        "error": None,
                        "approval_id": None,
                        "started_at": "2026-05-05T13:00:00+00:00",
                        "finished_at": "2026-05-05T13:00:00+00:00",
                        "metadata": {"skip_reason": "job_disabled"},
                    },
                ]
            ),
        ),
        patch(
            "src.api.operator._list_workflow_runs",
            AsyncMock(
                return_value=[
                    {
                        "run_identity": "session-1:workflow_release:root",
                        "root_run_identity": "session-1:workflow_release:root",
                        "workflow_name": "release-check",
                        "status": "awaiting_approval",
                        "availability": "blocked",
                        "thread_id": "session-1",
                        "branch_kind": "branch_from_checkpoint",
                        "branch_depth": 1,
                        "checkpoint_candidates": [{"step_id": "draft"}],
                        "retry_from_step_draft": "Retry from draft.",
                        "replay_allowed": False,
                        "replay_block_reason": "approval_context_changed",
                        "pending_approval_count": 1,
                        "approval_context": {
                            "delegated_specialists": ["workflow_runner"],
                            "delegated_tool_names": ["write_file"],
                            "trust_partition": {"mode": "delegated_specialist", "blocked": False},
                        },
                        "step_records": [{"id": "draft", "status": "awaiting_approval", "is_recoverable": True}],
                    }
                ]
            ),
        ),
        patch(
            "src.api.operator.session_manager.list_sessions",
            AsyncMock(return_value=[{"id": "session-1", "title": "Release", "updated_at": "2026-05-05T09:01:00Z"}]),
        ),
        patch("src.api.operator.process_runtime_manager.list_all_processes", return_value=[]),
    ):
        resp = await client.get("/api/operator/m5-operating-layer")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["routine_count"] == 2
    assert payload["summary"]["scheduled_job_run_count"] == 2
    assert payload["routines"][1]["latest_run"]["outcome"] == "skipped_disabled"
    assert payload["workflows"][0]["claim_boundary"] == "audit_projected_workflow_receipt_not_durable_state_machine"
    assert payload["workflows"][0]["delegation_receipt"]["delegation_present"] is True
    assert payload["claim_boundaries"]["implemented_triggers"] == ["cron"]
    assert "heartbeat" in payload["claim_boundaries"]["future_triggers"]
    assert "full_durable_workflow_state_machine" in payload["claim_boundaries"]["not_claimed"]


@pytest.mark.asyncio
async def test_operator_workflow_orchestration_uses_most_recent_branch_for_debugger(client):
    with (
        patch(
            "src.api.operator._list_workflow_runs",
            AsyncMock(
                return_value=[
                    {
                        "id": "run-root",
                        "run_identity": "session-1:workflow_repo_review:1",
                        "owner_kind": "user",
                        "owner_principal_id": "operator:test-bypass",
                        "root_run_identity": "session-1:workflow_repo_review:1",
                        "workflow_name": "repo-review",
                        "summary": "Root review failed",
                        "status": "failed",
                        "availability": "blocked",
                        "thread_id": "session-1",
                        "thread_label": "Session 1",
                        "started_at": "2026-04-08T10:00:00Z",
                        "updated_at": "2026-04-08T10:05:00Z",
                        "artifact_paths": ["notes/repo-review.md"],
                        "step_records": [
                            {
                                "id": "draft",
                                "index": 0,
                                "tool": "write_file",
                                "status": "failed",
                                "recovery_actions": [{"type": "set_tool_policy"}],
                                "is_recoverable": True,
                            }
                        ],
                    },
                    {
                        "id": "run-branch-old",
                        "run_identity": "session-1:workflow_repo_review:branch-old",
                        "owner_kind": "user",
                        "owner_principal_id": "operator:test-bypass",
                        "root_run_identity": "session-1:workflow_repo_review:1",
                        "parent_run_identity": "session-1:workflow_repo_review:1",
                        "branch_kind": "branch_from_checkpoint",
                        "workflow_name": "repo-review",
                        "summary": "Older blocked branch",
                        "status": "failed",
                        "availability": "blocked",
                        "thread_id": "session-1",
                        "thread_label": "Session 1",
                        "started_at": "2026-04-08T10:06:00Z",
                        "updated_at": "2026-04-08T10:07:00Z",
                        "artifact_paths": ["notes/repo-review-old-branch.md"],
                        "step_records": [
                            {"id": "repair", "index": 0, "tool": "write_file", "status": "failed"},
                        ],
                    },
                    {
                        "id": "run-branch-new",
                        "run_identity": "session-1:workflow_repo_review:branch-new",
                        "owner_kind": "user",
                        "owner_principal_id": "operator:test-bypass",
                        "root_run_identity": "session-1:workflow_repo_review:1",
                        "parent_run_identity": "session-1:workflow_repo_review:1",
                        "branch_kind": "branch_from_checkpoint",
                        "workflow_name": "repo-review",
                        "summary": "Newest successful branch",
                        "status": "succeeded",
                        "availability": "ready",
                        "thread_id": "session-1",
                        "thread_label": "Session 1",
                        "started_at": "2026-04-08T10:08:00Z",
                        "updated_at": "2026-04-08T10:09:00Z",
                        "artifact_paths": ["notes/repo-review-new-branch.md"],
                        "step_records": [
                            {"id": "publish", "index": 0, "tool": "write_file", "status": "succeeded"},
                        ],
                    },
                ]
            ),
        ),
        patch(
            "src.api.operator.session_manager.list_sessions",
            AsyncMock(return_value=[{"id": "session-1", "title": "Session 1"}]),
        ),
    ):
        resp = await client.get(
            "/api/operator/workflow-orchestration",
            params={"limit_sessions": 4, "limit_workflows": 4},
        )

    assert resp.status_code == 200
    payload = resp.json()
    root_workflow = payload["workflows"][0]
    assert root_workflow["output_debugger"]["latest_branch_run_identity"] == "session-1:workflow_repo_review:branch-new"
    assert root_workflow["output_debugger"]["latest_branch_summary"] == "Workflow repo-review succeeded"
    assert root_workflow["output_debugger"]["latest_branch_output_path"] == "notes/repo-review-new-branch.md"


@pytest.mark.asyncio
async def test_operator_workflow_orchestration_attention_sessions_counts_full_population(client):
    with (
        patch(
            "src.api.operator._list_workflow_runs",
            AsyncMock(
                return_value=[
                    {
                        "id": "run-a",
                        "run_identity": "session-a:workflow_a:1",
                        "owner_kind": "user",
                        "owner_principal_id": "operator:test-bypass",
                        "workflow_name": "workflow-a",
                        "summary": "Awaiting approval",
                        "status": "awaiting_approval",
                        "availability": "blocked",
                        "thread_id": "session-a",
                        "thread_label": "Session A",
                        "started_at": "2026-04-08T10:00:00Z",
                        "updated_at": "2026-04-08T10:05:00Z",
                        "pending_approval_count": 1,
                        "step_records": [],
                    },
                    {
                        "id": "run-b",
                        "run_identity": "session-b:workflow_b:1",
                        "owner_kind": "user",
                        "owner_principal_id": "operator:test-bypass",
                        "workflow_name": "workflow-b",
                        "summary": "Repair ready",
                        "status": "failed",
                        "availability": "blocked",
                        "thread_id": "session-b",
                        "thread_label": "Session B",
                        "started_at": "2026-04-08T09:00:00Z",
                        "updated_at": "2026-04-08T09:05:00Z",
                        "step_records": [
                            {
                                "id": "publish",
                                "index": 0,
                                "tool": "write_file",
                                "status": "failed",
                                "recovery_actions": [{"type": "set_tool_policy"}],
                                "is_recoverable": True,
                            }
                        ],
                    },
                    {
                        "id": "run-c",
                        "run_identity": "session-c:workflow_c:1",
                        "owner_kind": "user",
                        "owner_principal_id": "operator:test-bypass",
                        "workflow_name": "workflow-c",
                        "summary": "Stalled run",
                        "status": "running",
                        "availability": "ready",
                        "thread_id": "session-c",
                        "thread_label": "Session C",
                        "started_at": "2026-04-08T07:00:00Z",
                        "updated_at": "2026-04-08T07:05:00Z",
                        "step_records": [
                            {"id": "scan", "index": 0, "tool": "filesystem_read", "status": "running"},
                        ],
                    },
                ]
            ),
        ),
        patch(
            "src.api.operator.session_manager.list_sessions",
            AsyncMock(
                return_value=[
                    {"id": "session-a", "title": "Session A"},
                    {"id": "session-b", "title": "Session B"},
                    {"id": "session-c", "title": "Session C"},
                ]
            ),
        ),
    ):
        resp = await client.get(
            "/api/operator/workflow-orchestration",
            params={"limit_sessions": 1, "limit_workflows": 4},
        )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["attention_sessions"] == 3
    assert len(payload["sessions"]) == 1


@pytest.mark.asyncio
async def test_operator_workflow_orchestration_scopes_safe_projection_and_revocation():
    """Cockpit orchestration must expose only the caller's safe live runs."""
    from src.auth.service import test_bypass_operator as _test_bypass_operator
    from src.api.operator import get_operator_workflow_orchestration
    from src.auth.cancellation import RuntimeRevokedError

    operator = _test_bypass_operator()
    request = SimpleNamespace(
        state=SimpleNamespace(operator=operator),
        cookies={},
    )
    secret = "orchestration-secret-never-return"
    owned_run = {
        "id": "owned-run",
        "run_identity": "owned-run",
        "workflow_name": "owned-workflow",
        "summary": secret,
        "status": "failed",
        "availability": "blocked",
        "thread_id": "owned-session",
        "started_at": "2026-04-08T10:00:00Z",
        "updated_at": "2026-04-08T10:05:00Z",
        "owner_kind": "user",
        "owner_principal_id": operator.principal.principal_id,
        "thread_continue_message": secret,
        "retry_from_step_draft": secret,
        "replay_draft": secret,
        "replay_inputs": {"secret": secret, "path": "/private/owned"},
        "artifact_paths": [f"/private/{secret}.md", "notes/owned-output.md"],
        "artifact_registry": [{
            "artifact_id": "art_0123456789abcdef01234567",
            "file_path": "notes/owned-output.md",
            "content_sha256": "sha256:" + "b" * 64,
            "producer": secret,
            "recovery_hint": secret,
        }],
        "step_records": [{
            "id": f"private-{secret}",
            "index": 0,
            "tool": "write_file",
            "status": "failed",
            "result_summary": secret,
            "error_summary": secret,
            "recovery_hint": secret,
            "recovery_actions": [{"type": "retry", "label": "Retry safely"}],
            "is_recoverable": True,
        }],
        "checkpoint_candidates": [{
            "step_id": f"private-{secret}",
            "label": "private checkpoint",
            "kind": "retry_failed_step",
            "status": "failed",
            "resume_supported": True,
            "resume_draft": secret,
        }],
    }
    other_run = {
        **owned_run,
        "id": "other-run",
        "run_identity": "other-run",
        "owner_principal_id": "operator:other",
        "thread_id": "other-session",
    }
    ownerless_run = {
        **owned_run,
        "id": "ownerless-run",
        "run_identity": "ownerless-run",
        "owner_kind": None,
        "owner_principal_id": None,
        "thread_id": "ownerless-session",
    }

    with (
        patch("src.api.operator._begin_rest_revocation_watch", return_value=None),
        patch("src.api.operator._end_rest_revocation_watch", new_callable=AsyncMock),
        patch(
            "src.api.operator._list_workflow_runs",
            AsyncMock(return_value=[owned_run, other_run, ownerless_run]),
        ),
        patch(
            "src.api.operator.session_manager.list_sessions",
            AsyncMock(return_value=[{"id": "owned-session", "title": "Owned session"}]),
        ),
    ):
        payload = await get_operator_workflow_orchestration(request, 6, 8)

    assert payload["summary"]["workflow_count"] == 1
    assert [item["run_identity"] for item in payload["workflows"]] == ["owned-run"]
    encoded = json.dumps(payload)
    assert secret not in encoded
    assert "/private/" not in encoded
    workflow = payload["workflows"][0]
    assert workflow["artifact_paths"] == ["notes/owned-output.md"]
    assert workflow["artifact_registry"] == [{
        "artifact_id": "art_0123456789abcdef01234567",
        "file_path": "notes/owned-output.md",
        "content_sha256": "b" * 64,
    }]
    assert workflow["checkpoint_candidates"][0]["resume_draft"] is None
    assert workflow["checkpoint_candidates"][0]["action_handle"]["run_identity"] == "owned-run"
    assert workflow["step_records"][0]["id"].startswith("redacted_workflow_step_")

    with (
        patch("src.api.operator._begin_rest_revocation_watch", return_value=object()),
        patch("src.api.operator._end_rest_revocation_watch", new_callable=AsyncMock),
        patch(
            "src.api.operator._workflow_session_fence",
            AsyncMock(side_effect=RuntimeRevokedError("revoked")),
        ),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await get_operator_workflow_orchestration(request, 6, 8)

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail["code"] == "session_revoked"


@pytest.mark.asyncio
async def test_operator_engineering_memory_groups_repo_and_pr_bundles(client):
    with (
        patch(
            "src.api.operator._list_workflow_runs",
            AsyncMock(
                return_value=[
                    {
                        "id": "run-pr",
                        "workflow_name": "repo-review",
                        "summary": "Review seraph-quest/seraph/pull/390 before merge.",
                        "status": "running",
                        "started_at": "2026-04-10T10:00:00Z",
                        "updated_at": "2026-04-10T10:05:00Z",
                        "thread_id": "session-1",
                        "thread_label": "PR review thread",
                        "thread_continue_message": "Continue review for seraph-quest/seraph/pull/390.",
                        "artifact_paths": ["notes/pr-390-review.md"],
                    },
                    {
                        "id": "run-repo",
                        "workflow_name": "planning",
                        "summary": "Refresh roadmap for seraph-quest/seraph.",
                        "status": "completed",
                        "started_at": "2026-04-09T09:00:00Z",
                        "updated_at": "2026-04-09T09:15:00Z",
                        "thread_id": "session-2",
                        "thread_label": "Roadmap thread",
                        "thread_continue_message": "Continue roadmap refresh for seraph-quest/seraph.",
                        "artifact_paths": ["notes/roadmap-refresh.md"],
                    },
                ]
            ),
        ),
        patch(
            "src.api.operator.approval_repository.list_pending",
            AsyncMock(
                return_value=[
                    {
                        "id": "approval-1",
                        "tool_name": "execute_source_mutation",
                        "summary": "Publish review receipt to PR 390.",
                        "risk_level": "high",
                        "created_at": "2026-04-10T10:03:00Z",
                        "thread_id": "session-1",
                        "thread_label": "PR review thread",
                        "resume_message": "Continue PR review publication.",
                        "approval_scope": {
                            "target": {
                                "reference": "seraph-quest/seraph/pull/390",
                            }
                        },
                    }
                ]
            ),
        ),
        patch(
            "src.api.operator.audit_repository.list_events",
            AsyncMock(
                return_value=[
                    {
                        "id": "audit-pr",
                        "event_type": "authenticated_source_mutation",
                        "tool_name": "add_review_to_pr",
                        "summary": "Published review receipt to seraph-quest/seraph/pull/390.",
                        "created_at": "2026-04-10T10:04:00Z",
                        "session_id": "session-1",
                        "details": {
                            "target_reference": "seraph-quest/seraph/pull/390",
                        },
                    },
                    {
                        "id": "audit-repo",
                        "event_type": "authenticated_source_mutation",
                        "tool_name": "create_pull_request",
                        "summary": "Opened planning PR from seraph-quest/seraph.",
                        "created_at": "2026-04-09T09:16:00Z",
                        "session_id": "session-2",
                        "details": {
                            "target_reference": "seraph-quest/seraph",
                        },
                    },
                ]
            ),
        ),
        patch(
            "src.api.operator.session_manager.search_sessions",
            AsyncMock(
                return_value=[
                    {
                        "session_id": "session-1",
                        "title": "PR review thread",
                        "matched_at": "2026-04-10T10:02:00Z",
                        "snippet": "Need to finish seraph-quest/seraph/pull/390 review and publish the receipt.",
                        "source": "message",
                    },
                    {
                        "session_id": "session-2",
                        "title": "Roadmap thread",
                        "matched_at": "2026-04-09T09:10:00Z",
                        "snippet": "Planning work for seraph-quest/seraph roadmap and next batch.",
                        "source": "message",
                    },
                ]
            ),
        ),
    ):
        resp = await client.get(
            "/api/operator/engineering-memory",
            params={"q": "seraph", "limit_bundles": 6, "limit_session_matches": 3},
        )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["query"] == "seraph"
    assert payload["summary"]["tracked_bundles"] == 2
    assert payload["summary"]["pull_request_bundle_count"] == 1
    assert payload["summary"]["repository_bundle_count"] == 1
    assert payload["summary"]["search_match_count"] == 2
    assert len(payload["search_matches"]) == 2

    first = payload["bundles"][0]
    assert first["reference"] == "seraph-quest/seraph/pull/390"
    assert first["target_kind"] == "pull_request"
    assert first["workflow_count"] == 1
    assert first["approval_count"] == 1
    assert first["audit_event_count"] == 1
    assert first["session_match_count"] == 1
    assert first["thread_ids"] == ["session-1"]
    assert first["thread_labels"] == ["PR review thread"]
    assert first["continue_message"] == "Continue review for seraph-quest/seraph/pull/390."
    assert first["artifact_paths"] == ["notes/pr-390-review.md"]
    assert first["session_matches"][0]["session_id"] == "session-1"
    assert first["review_receipts"][0]["source_kind"] == "audit"

    second = payload["bundles"][1]
    assert second["reference"] == "seraph-quest/seraph"
    assert second["target_kind"] == "repository"
    assert second["workflow_count"] == 1
    assert second["audit_event_count"] == 1
    assert second["session_match_count"] == 1
    assert second["thread_ids"] == ["session-2"]
    assert second["artifact_paths"] == ["notes/roadmap-refresh.md"]


@pytest.mark.asyncio
async def test_operator_continuity_graph_links_sessions_workflows_artifacts_and_notifications(client):
    intervention_1 = SimpleNamespace(
        id="intervention-1",
        session_id="session-1",
        intervention_type="alert",
        content_excerpt="Atlas branch review is waiting.",
        updated_at="2026-04-10T10:06:00Z",
        latest_outcome="notification_acked",
        transport="native_notification",
        policy_action="act",
    )
    intervention_2 = SimpleNamespace(
        id="intervention-2",
        session_id="session-2",
        intervention_type="advisory",
        content_excerpt="Bundle the roadmap follow-up.",
        updated_at="2026-04-10T09:12:00Z",
        latest_outcome="queued",
        transport=None,
        policy_action="bundle",
    )

    with (
        patch(
            "src.api.operator.session_manager.list_sessions",
            AsyncMock(
                return_value=[
                    {
                        "id": "session-1",
                        "title": "Atlas thread",
                        "last_message": "Please review the branch output.",
                        "updated_at": "2026-04-10T10:05:00Z",
                    },
                    {
                        "id": "session-2",
                        "title": "Roadmap thread",
                        "last_message": "Bundle the roadmap follow-up.",
                        "updated_at": "2026-04-10T09:10:00Z",
                    },
                ]
            ),
        ),
        patch(
            "src.api.operator._list_workflow_runs",
            AsyncMock(
                return_value=[
                    {
                        "id": "run-1",
                        "workflow_name": "repo-review",
                        "summary": "Review Atlas branch output before publish.",
                        "status": "running",
                        "started_at": "2026-04-10T10:00:00Z",
                        "updated_at": "2026-04-10T10:04:00Z",
                        "thread_id": "session-1",
                        "thread_label": "Atlas thread",
                        "thread_continue_message": "Continue Atlas branch review.",
                        "artifact_paths": ["notes/atlas-review.md"],
                        "run_identity": "session-1:repo-review:atlas",
                        "branch_kind": "recovery_branch",
                        "availability": "ready",
                    }
                ]
            ),
        ),
        patch(
            "src.api.operator.approval_repository.list_pending",
            AsyncMock(
                return_value=[
                    {
                        "id": "approval-1",
                        "tool_name": "execute_source_mutation",
                        "summary": "Publish Atlas review receipt.",
                        "created_at": "2026-04-10T10:03:00Z",
                        "thread_id": "session-1",
                        "thread_label": "Atlas thread",
                        "resume_message": "Resume Atlas publication after approval.",
                        "risk_level": "high",
                        "approval_scope": {
                            "target": {
                                "reference": "seraph-quest/seraph/pull/390",
                            }
                        },
                    }
                ]
            ),
        ),
        patch(
            "src.api.operator.native_notification_queue.list",
            AsyncMock(
                return_value=[
                    SimpleNamespace(
                        id="note-1",
                        session_id="session-1",
                        thread_id="session-1",
                        title="Atlas review alert",
                        body="Atlas branch review is waiting.",
                        intervention_type="alert",
                        urgency=4,
                        resume_message="Continue from Atlas notification.",
                        created_at="2026-04-10T10:05:30Z",
                        intervention_id="intervention-1",
                        continuation_mode="resume_thread",
                        thread_source="session",
                    )
                ]
            ),
        ),
        patch(
            "src.api.operator.insight_queue.peek_all",
            AsyncMock(
                return_value=[
                    SimpleNamespace(
                        id="queued-1",
                        session_id="session-2",
                        intervention_id="intervention-2",
                        intervention_type="advisory",
                        content="Bundle the roadmap follow-up.",
                        created_at="2026-04-10T09:11:00Z",
                        reasoning="high_interruption_cost",
                    )
                ]
            ),
        ),
        patch(
            "src.api.operator.guardian_feedback_repository.list_recent",
            AsyncMock(return_value=[intervention_1, intervention_2]),
        ),
        patch(
            "src.api.operator.build_observer_continuity_snapshot",
            AsyncMock(
                return_value={
                    "summary": {
                        "continuity_health": "attention",
                        "primary_surface": "native_notification",
                        "recommended_focus": "Atlas thread",
                    },
                    "threads": [
                        {
                            "thread_id": "session-1",
                            "thread_label": "Atlas thread",
                            "summary": "Atlas branch review is waiting.",
                            "latest_updated_at": "2026-04-10T10:06:00Z",
                            "continue_message": "Continue Atlas branch review.",
                            "pending_notification_count": 1,
                            "queued_insight_count": 0,
                            "recent_intervention_count": 1,
                            "item_count": 3,
                            "primary_surface": "native_notification",
                            "continuity_surface": "native_notification",
                        },
                        {
                            "thread_id": "session-2",
                            "thread_label": "Roadmap thread",
                            "summary": "Bundle the roadmap follow-up.",
                            "latest_updated_at": "2026-04-10T09:12:00Z",
                            "continue_message": "Follow up on this deferred guardian item: Bundle the roadmap follow-up.",
                            "pending_notification_count": 0,
                            "queued_insight_count": 1,
                            "recent_intervention_count": 1,
                            "item_count": 2,
                            "primary_surface": "bundle_queue",
                            "continuity_surface": "bundle_queue",
                        },
                    ],
                }
            ),
        ),
    ):
        resp = await client.get("/api/operator/continuity-graph", params={"limit_sessions": 6})

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["continuity_health"] == "attention"
    assert payload["summary"]["tracked_sessions"] == 2
    assert payload["summary"]["workflow_count"] == 1
    assert payload["summary"]["approval_count"] == 1
    assert payload["summary"]["notification_count"] == 1
    assert payload["summary"]["queued_insight_count"] == 1
    assert payload["summary"]["intervention_count"] == 2
    assert payload["summary"]["artifact_count"] == 1

    atlas_session = next(item for item in payload["sessions"] if item["thread_id"] == "session-1")
    assert atlas_session["metadata"]["workflow_count"] == 1
    assert atlas_session["metadata"]["approval_count"] == 1
    assert atlas_session["metadata"]["notification_count"] == 1
    assert atlas_session["metadata"]["artifact_count"] == 1
    assert atlas_session["continue_message"] == "Continue Atlas branch review."

    edge_kinds = {(item["kind"], item["source_id"], item["target_id"]) for item in payload["edges"]}
    assert ("session_workflow", "session:session-1", "workflow:run-1") in edge_kinds
    assert ("workflow_artifact", "workflow:run-1", "artifact:notes/atlas-review.md") in edge_kinds
    assert ("session_approval", "session:session-1", "approval:approval-1") in edge_kinds
    assert ("session_notification", "session:session-1", "notification:note-1") in edge_kinds
    assert ("notification_intervention", "notification:note-1", "intervention:intervention-1") in edge_kinds
    assert ("queued_intervention", "queued:queued-1", "intervention:intervention-2") in edge_kinds


@pytest.mark.asyncio
async def test_operator_continuity_graph_degrades_when_sources_or_snapshot_threads_fail(client):
    with (
        patch("src.api.operator.session_manager.list_sessions", AsyncMock(side_effect=RuntimeError("sessions missing"))),
        patch("src.api.operator._list_workflow_runs", AsyncMock(return_value=[])),
        patch("src.api.operator.approval_repository.list_pending", AsyncMock(return_value=[])),
        patch("src.api.operator.native_notification_queue.list", AsyncMock(return_value=[])),
        patch("src.api.operator.insight_queue.peek_all", AsyncMock(return_value=[])),
        patch("src.api.operator.guardian_feedback_repository.list_recent", AsyncMock(return_value=[])),
        patch(
            "src.api.operator.build_observer_continuity_snapshot",
            AsyncMock(return_value={"summary": {"continuity_health": "attention"}, "threads": None}),
        ),
    ):
        resp = await client.get("/api/operator/continuity-graph", params={"limit_sessions": 4})

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["continuity_health"] == "attention"
    assert payload["summary"]["tracked_sessions"] == 0
    assert payload["sessions"] == []
    assert payload["nodes"] == []
    assert payload["edges"] == []


@pytest.mark.asyncio
async def test_operator_engineering_memory_applies_window_and_reports_total_bundle_counts(client):
    now = datetime.now(timezone.utc)
    fresh_pr_started_at = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    fresh_pr_updated_at = (now - timedelta(hours=1, minutes=56)).isoformat().replace("+00:00", "Z")
    fresh_repo_started_at = (now - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    fresh_repo_updated_at = (now - timedelta(hours=2, minutes=45)).isoformat().replace("+00:00", "Z")
    stale_started_at = (now - timedelta(hours=49)).isoformat().replace("+00:00", "Z")
    stale_updated_at = (now - timedelta(hours=48, minutes=55)).isoformat().replace("+00:00", "Z")
    fresh_approval_created_at = (now - timedelta(hours=1, minutes=57)).isoformat().replace("+00:00", "Z")
    stale_approval_created_at = (now - timedelta(hours=49, minutes=55)).isoformat().replace("+00:00", "Z")
    fresh_pr_audit_created_at = (now - timedelta(hours=1, minutes=56)).isoformat().replace("+00:00", "Z")
    fresh_repo_audit_created_at = (now - timedelta(hours=2, minutes=44)).isoformat().replace("+00:00", "Z")
    fresh_work_item_audit_created_at = (now - timedelta(hours=1, minutes=54)).isoformat().replace("+00:00", "Z")
    fresh_pr_matched_at = (now - timedelta(hours=1, minutes=58)).isoformat().replace("+00:00", "Z")
    fresh_repo_matched_at = (now - timedelta(hours=2, minutes=50)).isoformat().replace("+00:00", "Z")
    fresh_work_item_matched_at = (now - timedelta(hours=1, minutes=59)).isoformat().replace("+00:00", "Z")
    stale_matched_at = (now - timedelta(hours=49, minutes=50)).isoformat().replace("+00:00", "Z")

    with (
        patch(
            "src.api.operator._list_workflow_runs",
            AsyncMock(
                return_value=[
                    {
                        "id": "run-pr",
                        "workflow_name": "repo-review",
                        "summary": "Review seraph-quest/seraph/pull/390 before publish.",
                        "status": "running",
                        "started_at": fresh_pr_started_at,
                        "updated_at": fresh_pr_updated_at,
                        "thread_id": "session-1",
                        "thread_label": "PR review thread",
                        "thread_continue_message": "Continue review for seraph-quest/seraph/pull/390.",
                        "artifact_paths": ["notes/pr-390-review.md"],
                    },
                    {
                        "id": "run-repo",
                        "workflow_name": "roadmap-refresh",
                        "summary": "Planning work for seraph-quest/seraph roadmap.",
                        "status": "running",
                        "started_at": fresh_repo_started_at,
                        "updated_at": fresh_repo_updated_at,
                        "thread_id": "session-2",
                        "thread_label": "Roadmap thread",
                        "thread_continue_message": "Continue seraph-quest/seraph roadmap refresh.",
                        "artifact_paths": ["notes/roadmap-refresh.md"],
                    },
                    {
                        "id": "run-stale",
                        "workflow_name": "old-review",
                        "summary": "Stale follow-up for seraph-quest/seraph#12 should not appear.",
                        "status": "completed",
                        "started_at": stale_started_at,
                        "updated_at": stale_updated_at,
                        "thread_id": "session-stale",
                        "thread_label": "Stale thread",
                        "thread_continue_message": "Old follow-up",
                        "artifact_paths": [],
                    },
                ]
            ),
        ),
        patch(
            "src.api.operator.approval_repository.list_pending",
            AsyncMock(
                return_value=[
                    {
                        "id": "approval-work-item",
                        "tool_name": "execute_source_mutation",
                        "summary": "Publish receipt to seraph-quest/seraph#12.",
                        "created_at": fresh_approval_created_at,
                        "thread_id": "session-3",
                        "thread_label": "Issue thread",
                        "resume_message": "Resume seraph-quest/seraph#12 publication.",
                        "risk_level": "high",
                        "approval_scope": {
                            "target": {
                                "reference": "seraph-quest/seraph#12",
                            }
                        },
                    },
                    {
                        "id": "approval-stale",
                        "tool_name": "execute_source_mutation",
                        "summary": "Old stale approval for seraph-quest/seraph#77.",
                        "created_at": stale_approval_created_at,
                        "thread_id": "session-stale",
                        "thread_label": "Stale thread",
                        "resume_message": "Ignore stale approval",
                        "risk_level": "medium",
                        "approval_scope": {
                            "target": {
                                "reference": "seraph-quest/seraph#77",
                            }
                        },
                    },
                ]
            ),
        ),
        patch(
            "src.api.operator.audit_repository.list_events",
            AsyncMock(
                return_value=[
                    {
                        "id": "audit-pr",
                        "event_type": "authenticated_source_mutation",
                        "tool_name": "add_review_to_pr",
                        "summary": "Published review receipt to seraph-quest/seraph/pull/390.",
                        "created_at": fresh_pr_audit_created_at,
                        "session_id": "session-1",
                        "details": {
                            "target_reference": "seraph-quest/seraph/pull/390",
                        },
                    },
                    {
                        "id": "audit-repo",
                        "event_type": "authenticated_source_mutation",
                        "tool_name": "create_pull_request",
                        "summary": "Opened planning PR from seraph-quest/seraph.",
                        "created_at": fresh_repo_audit_created_at,
                        "session_id": "session-2",
                        "details": {
                            "target_reference": "seraph-quest/seraph",
                        },
                    },
                    {
                        "id": "audit-work-item",
                        "event_type": "authenticated_source_mutation",
                        "tool_name": "reply_to_issue",
                        "summary": "Posted follow-up to seraph-quest/seraph#12.",
                        "created_at": fresh_work_item_audit_created_at,
                        "session_id": "session-3",
                        "details": {
                            "target_reference": "seraph-quest/seraph#12",
                        },
                    },
                ]
            ),
        ),
        patch(
            "src.api.operator.session_manager.search_sessions",
            AsyncMock(
                return_value=[
                    {
                        "session_id": "session-1",
                        "title": "PR review thread",
                        "matched_at": fresh_pr_matched_at,
                        "snippet": "Need to finish seraph-quest/seraph/pull/390 review and publish the receipt.",
                        "source": "message",
                    },
                    {
                        "session_id": "session-2",
                        "title": "Roadmap thread",
                        "matched_at": fresh_repo_matched_at,
                        "snippet": "Planning work for seraph-quest/seraph roadmap and next batch.",
                        "source": "message",
                    },
                    {
                        "session_id": "session-3",
                        "title": "Issue thread",
                        "matched_at": fresh_work_item_matched_at,
                        "snippet": "Need to follow up on seraph-quest/seraph#12.",
                        "source": "message",
                    },
                    {
                        "session_id": "session-stale",
                        "title": "Stale thread",
                        "matched_at": stale_matched_at,
                        "snippet": "Old note for seraph-quest/seraph#77.",
                        "source": "message",
                    },
                ]
            ),
        ),
    ):
        resp = await client.get(
            "/api/operator/engineering-memory",
            params={"q": "seraph", "limit_bundles": 2, "limit_session_matches": 3, "window_hours": 24},
        )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["tracked_bundles"] == 3
    assert payload["summary"]["pull_request_bundle_count"] == 1
    assert payload["summary"]["repository_bundle_count"] == 1
    assert payload["summary"]["work_item_bundle_count"] == 1
    assert payload["summary"]["search_match_count"] == 3
    assert len(payload["bundles"]) == 2
    assert len(payload["search_matches"]) == 3
    assert all(bundle["reference"] != "seraph-quest/seraph#77" for bundle in payload["bundles"])


@pytest.mark.asyncio
async def test_operator_continuity_graph_preserves_cross_session_and_inferred_intervention_edges(client):
    intervention_cross_session = SimpleNamespace(
        id="intervention-cross",
        session_id="session-2",
        intervention_type="advisory",
        content_excerpt="Bundle the roadmap follow-up.",
        updated_at="2026-04-10T09:12:00Z",
        latest_outcome="queued",
        transport=None,
        policy_action="bundle",
    )

    with (
        patch(
            "src.api.operator.session_manager.list_sessions",
            AsyncMock(
                return_value=[
                    {
                        "id": "session-1",
                        "title": "Atlas thread",
                        "last_message": "Please review the branch output.",
                        "updated_at": "2026-04-10T10:05:00Z",
                    },
                    {
                        "id": "session-2",
                        "title": "Roadmap thread",
                        "last_message": "Bundle the roadmap follow-up.",
                        "updated_at": "2026-04-10T09:10:00Z",
                    },
                ]
            ),
        ),
        patch(
            "src.api.operator._list_workflow_runs",
            AsyncMock(
                return_value=[
                    {
                        "id": "run-1",
                        "workflow_name": "repo-review",
                        "summary": "Review Atlas branch output before publish.",
                        "status": "running",
                        "started_at": "2026-04-10T10:00:00Z",
                        "updated_at": "2026-04-10T10:04:00Z",
                        "thread_id": "session-1",
                        "thread_label": "Atlas thread",
                        "thread_continue_message": "Continue Atlas branch review.",
                        "artifact_paths": ["notes/atlas-review.md"],
                        "run_identity": "session-1:repo-review:atlas",
                        "branch_kind": "recovery_branch",
                        "availability": "ready",
                    }
                ]
            ),
        ),
        patch("src.api.operator.approval_repository.list_pending", AsyncMock(return_value=[])),
        patch(
            "src.api.operator.native_notification_queue.list",
            AsyncMock(
                return_value=[
                    SimpleNamespace(
                        id="note-1",
                        session_id="session-1",
                        thread_id="session-1",
                        title="Atlas review alert",
                        body="Atlas branch review is waiting.",
                        intervention_type="alert",
                        urgency=4,
                        resume_message="Continue from Atlas notification.",
                        created_at="2026-04-10T10:05:30Z",
                        intervention_id="intervention-cross",
                        continuation_mode="resume_thread",
                        thread_source="session",
                    ),
                    SimpleNamespace(
                        id="note-2",
                        session_id="session-1",
                        thread_id="session-1",
                        title="Atlas inferred alert",
                        body="Atlas follow-up is waiting.",
                        intervention_type="alert",
                        urgency=3,
                        resume_message="Continue from Atlas inferred notification.",
                        created_at="2026-04-10T10:05:40Z",
                        intervention_id="intervention-missing",
                        continuation_mode="resume_thread",
                        thread_source="session",
                    ),
                ]
            ),
        ),
        patch("src.api.operator.insight_queue.peek_all", AsyncMock(return_value=[])),
        patch(
            "src.api.operator.guardian_feedback_repository.list_recent",
            AsyncMock(return_value=[intervention_cross_session]),
        ),
        patch(
            "src.api.operator.build_observer_continuity_snapshot",
            AsyncMock(
                return_value={
                    "summary": {
                        "continuity_health": "attention",
                        "primary_surface": "native_notification",
                        "recommended_focus": "Atlas thread",
                    },
                    "threads": [
                        {
                            "thread_id": "session-1",
                            "thread_label": "Atlas thread",
                            "summary": "Atlas branch review is waiting.",
                            "latest_updated_at": "2026-04-10T10:06:00Z",
                            "continue_message": "Continue Atlas branch review.",
                            "pending_notification_count": 2,
                            "queued_insight_count": 0,
                            "recent_intervention_count": 0,
                            "item_count": 3,
                            "primary_surface": "native_notification",
                            "continuity_surface": "native_notification",
                        },
                        {
                            "thread_id": "session-2",
                            "thread_label": "Roadmap thread",
                            "summary": "Bundle the roadmap follow-up.",
                            "latest_updated_at": "2026-04-10T09:12:00Z",
                            "continue_message": "Bundle the roadmap follow-up.",
                            "pending_notification_count": 0,
                            "queued_insight_count": 0,
                            "recent_intervention_count": 1,
                            "item_count": 1,
                            "primary_surface": "bundle_queue",
                            "continuity_surface": "bundle_queue",
                        },
                    ],
                }
            ),
        ),
    ):
        resp = await client.get("/api/operator/continuity-graph", params={"limit_sessions": 1})

    assert resp.status_code == 200
    payload = resp.json()
    edge_kinds = {(item["kind"], item["source_id"], item["target_id"]) for item in payload["edges"]}
    assert ("notification_intervention", "notification:note-1", "intervention:intervention-cross") in edge_kinds
    assert ("notification_intervention", "notification:note-2", "intervention:intervention-missing") in edge_kinds

    inferred = next(item for item in payload["nodes"] if item["id"] == "intervention:intervention-missing")
    assert inferred["metadata"]["missing_recent_context"] is True
    assert inferred["metadata"]["inferred_from"] == "notification"


@pytest.mark.asyncio
async def test_operator_timeline_projects_routing_metadata(client):
    with (
        patch("src.api.operator._list_workflow_runs", AsyncMock(return_value=[])),
        patch("src.api.operator.approval_repository.list_pending", AsyncMock(return_value=[])),
        patch("src.api.operator.native_notification_queue.list", AsyncMock(return_value=[])),
        patch("src.api.operator.insight_queue.peek_all", AsyncMock(return_value=[])),
        patch("src.api.operator.guardian_feedback_repository.list_recent", AsyncMock(return_value=[])),
        patch(
            "src.api.operator.audit_repository.list_events",
            AsyncMock(
                return_value=[
                    {
                        "id": "audit-routing-1",
                        "event_type": "llm_routing_decision",
                        "tool_name": "chat_agent",
                        "summary": "Selected openrouter/gpt-4o-mini for chat_agent",
                        "created_at": "2026-03-19T10:04:00Z",
                        "session_id": "session-1",
                        "details": {
                            "runtime_path": "chat_agent",
                            "runtime_profile": "balanced",
                            "selected_model": "openrouter/gpt-4o-mini",
                            "selected_profile": "default",
                            "selected_source": "fallback",
                            "selected_reason_codes": ["policy_score", "healthy"],
                            "selected_policy_score": 8.5,
                            "required_policy_intents": ["fast", "cheap"],
                            "max_cost_tier": "medium",
                            "max_latency_tier": "medium",
                            "required_task_class": "interactive",
                            "max_budget_class": "standard",
                            "budget_steering_mode": "prefer_lower_budget",
                            "selected_budget_headroom": 1,
                            "selected_budget_preference_score": 2.0,
                            "selected_preference_score": 10.5,
                            "selected_capability_gap_count": 0,
                            "selected_live_feedback_penalty": 3.5,
                            "selected_route_score": 10.5,
                            "selected_failure_risk_score": 3.5,
                            "selected_production_readiness": "guarded",
                            "selected_live_feedback": {
                                "feedback_state": "recovering",
                                "recent_failure_count": 1,
                            },
                            "selection_policy_mode": "highest_ranked_attemptable",
                            "planning_winner_model": "openrouter/gpt-4o-mini",
                            "planning_winner_profile": "balanced",
                            "planning_winner_source": "primary",
                            "planning_winner_selected": True,
                            "best_alternate_model": "gpt-4.1-mini",
                            "best_alternate_profile": "balanced",
                            "best_alternate_source": "fallback",
                            "best_alternate_route_score": 7.0,
                            "selected_vs_best_alternate_margin": 3.5,
                            "attempt_order": ["gpt-4o-mini", "gpt-4.1-mini"],
                            "reroute_cause": "primary_timeout",
                            "rerouted_from_unhealthy_primary": False,
                            "rerouted_from_policy_guardrails": True,
                            "guardrail_compliant_targets_present": True,
                            "route_explanation": "selected openrouter/gpt-4o-mini; readiness=guarded; failure_risk=3.5; rejected=2",
                            "route_comparison_summary": "selected openrouter/gpt-4o-mini over gpt-4.1-mini by planning_score margin 3.5",
                            "rejected_target_count": 2,
                            "rejected_target_summaries": [
                                {
                                    "model_id": "local-model",
                                    "source": "local",
                                    "decision": "skipped",
                                    "production_readiness": "degraded",
                                    "failure_risk_score": 4.0,
                                    "reason_codes": ["task_class_mismatch"],
                                }
                            ],
                            "candidate_targets": ["gpt-4o-mini", "gpt-4.1-mini", "local-model"],
                            "simulated_routes": [
                                {
                                    "rank": 1,
                                    "entry_model": "gpt-4o-mini",
                                    "selected": True,
                                    "route_score": 10.5,
                                }
                            ],
                            "rejected_targets": [
                                {"target": "local-model", "reason": "task_class_mismatch"},
                                {"target": "gpt-4.1-mini", "reason": "latency_tier_exceeded"},
                            ],
                        },
                    }
                ]
            ),
        ),
        patch(
            "src.api.operator.session_manager.list_sessions",
            AsyncMock(return_value=[{"id": "session-1", "title": "Session 1"}]),
        ),
    ):
        resp = await client.get("/api/operator/timeline", params={"session_id": "session-1", "limit": 8})

    assert resp.status_code == 200
    payload = resp.json()
    routing_item = next(item for item in payload["items"] if item["kind"] == "routing")
    assert routing_item["status"] == "selected"
    assert routing_item["thread_id"] == "session-1"
    assert routing_item["metadata"]["runtime_path"] == "chat_agent"
    assert routing_item["metadata"]["runtime_profile"] == "balanced"
    assert routing_item["metadata"]["selected_model"] == "openrouter/gpt-4o-mini"
    assert routing_item["metadata"]["selected_reason_codes"] == ["policy_score", "healthy"]
    assert routing_item["metadata"]["reroute_cause"] == "primary_timeout"
    assert routing_item["metadata"]["budget_steering_mode"] == "prefer_lower_budget"
    assert routing_item["metadata"]["selected_budget_preference_score"] == 2.0
    assert routing_item["metadata"]["selected_preference_score"] == 10.5
    assert routing_item["metadata"]["selected_capability_gap_count"] == 0
    assert routing_item["metadata"]["selected_live_feedback_penalty"] == 3.5
    assert routing_item["metadata"]["selected_route_score"] == 10.5
    assert routing_item["metadata"]["selected_failure_risk_score"] == 3.5
    assert routing_item["metadata"]["selected_production_readiness"] == "guarded"
    assert routing_item["metadata"]["selected_live_feedback"]["feedback_state"] == "recovering"
    assert routing_item["metadata"]["selection_policy_mode"] == "highest_ranked_attemptable"
    assert routing_item["metadata"]["planning_winner_model"] == "openrouter/gpt-4o-mini"
    assert routing_item["metadata"]["planning_winner_profile"] == "balanced"
    assert routing_item["metadata"]["planning_winner_source"] == "primary"
    assert routing_item["metadata"]["planning_winner_selected"] is True
    assert routing_item["metadata"]["best_alternate_model"] == "gpt-4.1-mini"
    assert routing_item["metadata"]["best_alternate_profile"] == "balanced"
    assert routing_item["metadata"]["best_alternate_source"] == "fallback"
    assert routing_item["metadata"]["best_alternate_route_score"] == 7.0
    assert routing_item["metadata"]["selected_vs_best_alternate_margin"] == 3.5
    assert routing_item["metadata"]["route_explanation"].startswith("selected openrouter/gpt-4o-mini")
    assert routing_item["metadata"]["route_comparison_summary"].startswith(
        "selected openrouter/gpt-4o-mini over gpt-4.1-mini"
    )
    assert routing_item["metadata"]["rejected_target_count"] == 2
    assert routing_item["metadata"]["rejected_target_summaries"][0]["model_id"] == "local-model"
    assert routing_item["metadata"]["guardrail_compliant_targets_present"] is True
    assert routing_item["metadata"]["simulated_routes"][0]["entry_model"] == "gpt-4o-mini"


@pytest.mark.asyncio
async def test_operator_timeline_hides_retry_draft_when_replay_is_blocked(client):
    with (
        patch(
            "src.api.operator._list_workflow_runs",
            AsyncMock(
                return_value=[
                    {
                        "id": "run-2",
                        "workflow_name": "retryable-save",
                        "summary": "retryable-save degraded",
                        "status": "failed",
                        "started_at": "2026-03-19T10:00:00Z",
                        "updated_at": "2026-03-19T10:02:00Z",
                        "thread_id": "session-1",
                        "thread_label": "Session 1",
                        "thread_continue_message": None,
                        "approval_recovery_message": None,
                        "retry_from_step_draft": "Retry workflow \"retryable-save\" from step \"save\".",
                        "replay_draft": None,
                        "replay_allowed": False,
                        "replay_block_reason": "workflow_unavailable",
                        "replay_recommended_actions": [],
                        "risk_level": "medium",
                        "execution_boundaries": ["workspace_write"],
                        "pending_approval_count": 0,
                        "run_identity": "session-1:workflow_retryable_save:retryable",
                        "run_fingerprint": "retryable",
                        "continued_error_steps": ["save"],
                        "failed_step_tool": "write_file",
                        "checkpoint_step_ids": ["search", "save"],
                        "last_completed_step_id": "search",
                        "checkpoint_candidates": [
                            {
                                "step_id": "save",
                                "label": "save (write_file)",
                                "kind": "retry_failed_step",
                                "status": "continued_error",
                            },
                        ],
                        "branch_kind": "retry_failed_step",
                        "branch_depth": 0,
                        "parent_run_identity": None,
                        "root_run_identity": "session-1:workflow_retryable_save:retryable",
                        "resume_plan": {
                            "resume_from_step": "save",
                            "draft": "Retry workflow \"retryable-save\" from step \"save\".",
                        },
                        "availability": "blocked",
                        "step_records": [
                            {"id": "search", "tool": "web_search", "status": "succeeded"},
                            {"id": "save", "tool": "write_file", "status": "continued_error"},
                        ],
                    }
                ]
            ),
        ),
        patch("src.api.operator.approval_repository.list_pending", AsyncMock(return_value=[])),
        patch("src.api.operator.native_notification_queue.list", AsyncMock(return_value=[])),
        patch("src.api.operator.insight_queue.peek_all", AsyncMock(return_value=[])),
        patch("src.api.operator.guardian_feedback_repository.list_recent", AsyncMock(return_value=[])),
        patch("src.api.operator.audit_repository.list_events", AsyncMock(return_value=[])),
        patch(
            "src.api.operator.session_manager.list_sessions",
            AsyncMock(return_value=[{"id": "session-1", "title": "Session 1"}]),
        ),
    ):
        resp = await client.get("/api/operator/timeline", params={"session_id": "session-1", "limit": 8})

    assert resp.status_code == 200
    payload = resp.json()
    workflow_item = next(item for item in payload["items"] if item["kind"] == "workflow_run")
    assert workflow_item["continue_message"] is None
    assert workflow_item["replay_draft"] is None
    assert workflow_item["replay_allowed"] is False
    assert workflow_item["replay_block_reason"] == "workflow_unavailable"
    assert workflow_item["recommended_actions"] == []
    assert workflow_item["metadata"]["resume_from_step"] is None
    assert workflow_item["metadata"]["checkpoint_candidates"] == []
    assert workflow_item["metadata"]["resume_plan"] is None


@pytest.mark.asyncio
async def test_operator_timeline_hides_stale_resume_surface_when_workflow_boundary_is_blocked(client):
    with (
        patch(
            "src.api.operator._list_workflow_runs",
            AsyncMock(
                return_value=[
                    {
                        "id": "run-3",
                        "workflow_name": "authenticated-brief",
                        "summary": "Run is blocked by trust-boundary drift.",
                        "status": "failed",
                        "started_at": "2026-03-19T10:00:00Z",
                        "updated_at": "2026-03-19T10:02:00Z",
                        "thread_id": "session-1",
                        "thread_label": "Session 1",
                        "thread_continue_message": "Continue from stale approval.",
                        "approval_recovery_message": (
                            "Workflow 'authenticated-brief' changed its trust boundary after this run. "
                            "Start a fresh run instead of replaying or resuming."
                        ),
                        "retry_from_step_draft": "Retry workflow \"authenticated-brief\" from step \"save\".",
                        "replay_draft": "Replay authenticated workflow",
                        "replay_allowed": True,
                        "replay_block_reason": "approval_context_changed",
                        "replay_recommended_actions": [
                            {"type": "set_tool_policy", "label": "Allow write_file", "mode": "full"}
                        ],
                        "trust_boundary": {
                            "status": "changed",
                            "blocked": True,
                            "reason": "approval_context_changed",
                            "message": (
                                "Workflow 'authenticated-brief' changed its trust boundary after this run. "
                                "Start a fresh run instead of replaying or resuming."
                            ),
                            "changed_fields": ["authenticated_source", "source_systems"],
                        },
                        "risk_level": "medium",
                        "execution_boundaries": ["authenticated_external_source", "workspace_write"],
                        "pending_approval_count": 0,
                        "resume_from_step": "save",
                        "resume_checkpoint_label": "Save step",
                        "run_identity": "session-1:workflow_authenticated_brief:auth-brief",
                        "run_fingerprint": "auth-brief",
                        "continued_error_steps": ["save"],
                        "failed_step_tool": "write_file",
                        "checkpoint_step_ids": ["search", "save"],
                        "last_completed_step_id": "search",
                        "checkpoint_candidates": [
                            {
                                "step_id": "save",
                                "label": "save (write_file)",
                                "kind": "retry_failed_step",
                                "status": "continued_error",
                            },
                        ],
                        "branch_kind": "retry_failed_step",
                        "branch_depth": 0,
                        "parent_run_identity": None,
                        "root_run_identity": "session-1:workflow_authenticated_brief:auth-brief",
                        "resume_plan": {
                            "resume_from_step": "save",
                            "draft": "Retry workflow \"authenticated-brief\" from step \"save\".",
                        },
                        "availability": "ready",
                        "step_records": [
                            {"id": "search", "tool": "web_search", "status": "succeeded"},
                            {"id": "save", "tool": "write_file", "status": "continued_error"},
                        ],
                    }
                ]
            ),
        ),
        patch("src.api.operator.approval_repository.list_pending", AsyncMock(return_value=[])),
        patch("src.api.operator.native_notification_queue.list", AsyncMock(return_value=[])),
        patch("src.api.operator.insight_queue.peek_all", AsyncMock(return_value=[])),
        patch("src.api.operator.guardian_feedback_repository.list_recent", AsyncMock(return_value=[])),
        patch("src.api.operator.audit_repository.list_events", AsyncMock(return_value=[])),
        patch(
            "src.api.operator.session_manager.list_sessions",
            AsyncMock(return_value=[{"id": "session-1", "title": "Session 1"}]),
        ),
    ):
        resp = await client.get("/api/operator/timeline", params={"session_id": "session-1", "limit": 8})

    assert resp.status_code == 200
    payload = resp.json()
    workflow_item = next(item for item in payload["items"] if item["kind"] == "workflow_run")
    assert workflow_item["continue_message"].startswith("Workflow 'authenticated-brief' changed its trust boundary")
    assert workflow_item["replay_draft"] is None
    assert workflow_item["replay_allowed"] is False
    assert workflow_item["recommended_actions"] == []
    assert workflow_item["metadata"]["resume_from_step"] is None
    assert workflow_item["metadata"]["resume_checkpoint_label"] is None
    assert workflow_item["metadata"]["checkpoint_candidates"] == []
    assert workflow_item["metadata"]["resume_plan"] is None
    assert workflow_item["metadata"]["trust_boundary"]["status"] == "changed"
    assert workflow_item["metadata"]["trust_boundary"]["reason"] == "approval_context_changed"


@pytest.mark.asyncio
async def test_operator_production_orchestration_hard_guarantees_surface_reports_di_receipts(client):
    resp = await client.get("/api/operator/production-orchestration-hard-guarantees")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["operator_status"] == "production_orchestration_hard_guarantees_visible"
    assert payload["summary"]["suite_count"] == 5
    assert payload["summary"]["failed"] == 0
    assert payload["summary"]["all_failovers_within_budget"] is True
    assert payload["summary"]["all_side_effects_have_redacted_receipts"] is True
    assert payload["summary"]["continuous_live_soak_not_claimed"] is True
    assert payload["policy"]["claim_boundary"] == (
        "production_orchestration_hard_guarantee_receipts_not_unconditional_exactly_once_or_crash_proof"
    )
    assert "continuous_live_soak_completed" in payload["policy"]["not_claimed"]
    assert "unconditional_exactly_once" in payload["policy"]["blocked_claims"]
    assert "/api/operator/production-orchestration-hard-guarantees" in payload["policy"]["receipt_surfaces"]
    assert payload["contract"]["receipt_index"]["predecessor_sources"]["batch_da"]
    assert any(
        item["external_confirmation_state"] == "quarantined"
        for item in payload["contract"]["external_side_effect_correctness_v4_receipts"]
    )

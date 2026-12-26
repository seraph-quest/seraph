"""Pydantic request schemas and filename regex for the Workflows API."""

import re
from typing import (
    Any,
    Literal,
)
from pydantic import (
    BaseModel,
    Field,
    StrictInt,
    model_validator,
)

_WORKFLOW_FILENAME_RE = re.compile(r"[^a-zA-Z0-9_-]+")



class UpdateWorkflowRequest(BaseModel):
    enabled: bool



class WorkflowResumePlanRequest(BaseModel):
    step_id: str | None = None
    operator_context: dict[str, Any] | None = None



class WorkflowRunControlRequest(BaseModel):
    action: str
    target: str | None = None
    step_id: str | None = None
    owner: str | None = None
    operator_context: dict[str, Any] | None = None
    action_handle: dict[str, Any] | None = None



class WorkflowDraftRequest(BaseModel):
    content: str
    file_name: str | None = None



class RepoChangePreviewRequest(BaseModel):
    """Operator request for the fixed repository change capability.

    The request contains references and bounded intent only.  The backend
    resolves the candidate, patch bytes, execution owner, image, and runtime
    limits from canonical state before admitting a durable job.
    """

    model_config = {"extra": "forbid"}

    goal_id: str = Field(min_length=1, max_length=160)
    goal_revision: int = Field(ge=1)
    candidate_id: str = Field(min_length=1, max_length=160)
    idempotency_key: str = Field(min_length=1, max_length=160)
    evidence_refs: list[str] = Field(default_factory=list, max_length=32)
    repository_path: str = Field(min_length=1, max_length=512)
    patch_artifact_id: str = Field(min_length=1, max_length=160)
    patch_sha256: str = Field(min_length=64, max_length=64)
    allowed_paths: list[str] = Field(min_length=1, max_length=64)
    test_args: list[str] = Field(min_length=1, max_length=16)
    priority: int = Field(default=50, ge=0, le=100)
    deadline_seconds: int = Field(default=180, ge=30, le=180)



class RepoChangeResumeRequest(BaseModel):
    model_config = {"extra": "forbid"}

    approval_id: str = Field(min_length=1, max_length=160)



class RepoChangeCancelRequest(BaseModel):
    model_config = {"extra": "forbid"}

    reason: str = Field(default="operator_requested_stop", min_length=1, max_length=160)



class RepoChangeRetryRequest(BaseModel):
    model_config = {"extra": "forbid"}

    reconciliation_receipt: dict[str, Any]



class RepoRepairEgressConsentRequest(BaseModel):
    """Explicit acknowledgement for one private source packet or iteration.

    The legacy six-field packet acknowledgement remains accepted for older
    roots.  A protected original repository root must use the closed
    iteration variant, which binds the prepared request, route, envelope and
    diagnostics evidence returned by the source owner.
    """

    model_config = {"extra": "forbid", "strict": True}

    expected_job_revision: int | None = Field(default=None, ge=1, strict=True)
    source_packet_digest: str | None = Field(default=None, min_length=64, max_length=64)
    expected_source_manifest_digest: str | None = Field(default=None, min_length=64, max_length=64)
    expected_profile_id: str | None = Field(default=None, min_length=1, max_length=128)
    acknowledged_selected_source: bool | None = None
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=160)
    # Single-shot packets only: the model the operator saw in the preview (#1195).
    # An iteration consent pins the whole request body, model included.
    expected_model_id: str | None = Field(default=None, min_length=1, max_length=256)

    expected_iteration_index: int | None = Field(default=None, ge=1, le=3, strict=True)
    expected_iteration_id: str | None = Field(default=None, min_length=64, max_length=64)
    expected_preparation_digest: str | None = Field(default=None, min_length=64, max_length=64)
    expected_request_body_digest: str | None = Field(default=None, min_length=64, max_length=64)
    expected_request_route_digest: str | None = Field(default=None, min_length=64, max_length=64)
    expected_egress_envelope_digest: str | None = Field(default=None, min_length=64, max_length=64)
    expected_diagnostics_digest: str | None = Field(default=None, min_length=64, max_length=64)
    expected_redaction_version: str | None = Field(default=None, min_length=1, max_length=128)
    acknowledged_diagnostics: bool | None = None

    @model_validator(mode="after")
    def closed_variant(self):
        iteration_field_names = {
            "expected_iteration_index",
            "expected_iteration_id",
            "expected_preparation_digest",
            "expected_request_body_digest",
            "expected_request_route_digest",
            "expected_egress_envelope_digest",
            "expected_diagnostics_digest",
            "expected_redaction_version",
            "acknowledged_diagnostics",
        }
        legacy_fields = (
            self.expected_job_revision,
            self.source_packet_digest,
            self.expected_source_manifest_digest,
            self.expected_profile_id,
            self.acknowledged_selected_source,
            self.idempotency_key,
        )
        iteration_fields = (
            self.expected_iteration_index,
            self.expected_iteration_id,
            self.expected_preparation_digest,
            self.expected_request_body_digest,
            self.expected_request_route_digest,
            self.expected_egress_envelope_digest,
            self.expected_diagnostics_digest,
            self.expected_redaction_version,
            self.acknowledged_diagnostics,
        )
        supplied_iteration_fields = self.model_fields_set.intersection(iteration_field_names)
        has_legacy = all(value is not None for value in legacy_fields)
        has_iteration = all(value is not None for value in iteration_fields)
        if supplied_iteration_fields and supplied_iteration_fields != iteration_field_names:
            raise ValueError("repository iteration consent fields must be supplied as one closed variant")
        if supplied_iteration_fields and not has_iteration:
            raise ValueError("repository iteration consent fields cannot be null")
        if not has_legacy:
            raise ValueError("repository consent requires the complete legacy binding")
        if supplied_iteration_fields and self.expected_model_id is not None:
            raise ValueError("a repository iteration consent names its model in the pinned request body")
        if has_iteration and self.acknowledged_diagnostics is not True:
            raise ValueError("repository diagnostics acknowledgement is required")
        return self

    @property
    def is_repository_iteration_variant(self) -> bool:
        return self.expected_iteration_index is not None



class RepoRepairResumeRequest(BaseModel):
    """Exact patch-approval resume binding for one repair root."""

    model_config = {"extra": "forbid", "strict": True}

    approval_id: str = Field(min_length=1, max_length=160)
    proposal_id: str = Field(min_length=1, max_length=160)
    expected_proposal_revision: int = Field(ge=1)
    expected_job_revision: int = Field(ge=1)
    idempotency_key: str = Field(min_length=1, max_length=160)



class RepoSourceRecoveryRequest(BaseModel):
    """Current original Root revision and one negative cleanup action only."""

    model_config = {"extra": "forbid", "strict": True}

    expected_job_revision: StrictInt = Field(ge=0)
    action: Literal["reconcile_original_cleanup", "settle_original_host_boot_cleanup"]

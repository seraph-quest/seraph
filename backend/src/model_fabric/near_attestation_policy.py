"""Local NEAR evidence binding for the proposed ADR-042.

The inputs come from a cryptographic verifier, never from untrusted JSON
decoded directly. These checks do not send a request or admit an inference
operation. The owning transport must prove the quoted model key is the
recipient before it can dispatch.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from hashlib import sha256
from hmac import compare_digest
import re
from typing import Literal


class TcbVerificationStatus(str, Enum):
    """Intel TDX TCB verification status for NEAR attestation quotes (ADR-042 D4)."""

    UP_TO_DATE = "UpToDate"
    OUT_OF_DATE = "OutOfDate"
    REVOKED = "Revoked"
    DEBUG_ENABLED = "DebugEnabled"
    INVALID = "Invalid"
    UNVERIFIED = "Unverified"


class StreamVerificationState(str, Enum):
    """Verification badge state for incremental plaintext NEAR SSE streams (ADR-042 D4)."""

    UNVERIFIED_STREAM = "unverified_stream"
    RECEIPT_VERIFIED = "receipt_verified"
    RECEIPT_FAILED = "receipt_failed"


OUTDATED_TCB_AMBER_DISCLOSURE = (
    "NEAR reports out-of-date security firmware; admitted via operator override (tee_verified=false)."
)
OUTDATED_TCB_REFUSAL_MESSAGE = "NEAR reports out-of-date security firmware. Nothing was sent."

# Closed default-deny allowlist for routes eligible for operator-opted OutOfDate TCB.
# Every other task class (vision, embeddings, connectors, document comparison,
# repository code/work, report/memory synthesis, unknown/unclassified) is strictly
# UpToDate-only regardless of allow_outdated_tcb.
OUTDATED_TCB_ELIGIBLE_TASK_CLASSES: frozenset[str] = frozenset({"interactive_chat"})
OUTDATED_TCB_ELIGIBLE_RUNTIME_PATHS: frozenset[str] = frozenset(
    {
        "chat_agent",
        "onboarding_agent",
        "cordis_interactive_inference",
    }
)

_TCB_STATUS_BY_VALUE: dict[str, TcbVerificationStatus] = {
    status.value: status for status in TcbVerificationStatus
}
_SECRET_MARKER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:vault://|vault:|secret-ref:|secret://)", re.IGNORECASE),
    re.compile(r"(?:^|[^A-Za-z0-9_])bearer\s", re.IGNORECASE),
    re.compile(r"authorization\s*:\s*bearer\b", re.IGNORECASE),
    re.compile(r"(?:^|[^A-Za-z0-9_])basic\s+", re.IGNORECASE),
    re.compile(r"authorization\s*:\s*basic\b", re.IGNORECASE),
    re.compile(r"BEGIN\s+(?:[A-Z0-9 ]*\s+)?PRIVATE\s+KEY", re.IGNORECASE),
)
_UNICODE_ESCAPE_RE = re.compile(
    r"\\u([0-9a-fA-F]{4})|\\U([0-9a-fA-F]{8})|\\x([0-9a-fA-F]{2})"
)


def _decode_unicode_escapes(text: str) -> str:
    """Safely decode JSON/C Unicode and slash/whitespace escapes before secret-marker scanning."""
    if "\\" not in text:
        return text

    def _replace(match: re.Match[str]) -> str:
        hex_digits = match.group(1) or match.group(2) or match.group(3)
        if hex_digits is None:
            return match.group(0)
        codepoint = int(hex_digits, 16)
        if 0 <= codepoint <= 0x10FFFF and not (0xD800 <= codepoint <= 0xDFFF):
            return chr(codepoint)
        return match.group(0)

    decoded = _UNICODE_ESCAPE_RE.sub(_replace, text)
    return (
        decoded.replace(r"\/", "/")
        .replace(r"\t", "\t")
        .replace(r"\n", "\n")
        .replace(r"\r", "\r")
    )


def parse_tcb_verification_status(
    raw_status: str | TcbVerificationStatus,
    *,
    debug_enabled: bool = False,
) -> TcbVerificationStatus:
    """Normalize a verifier-supplied TCB status string into the closed enum."""
    if debug_enabled is not False:
        return TcbVerificationStatus.DEBUG_ENABLED
    if isinstance(raw_status, TcbVerificationStatus):
        return raw_status
    if not isinstance(raw_status, str):
        return TcbVerificationStatus.INVALID
    return _TCB_STATUS_BY_VALUE.get(raw_status, TcbVerificationStatus.INVALID)


def contains_secret_markers(
    payload_text: str | None = None,
    *,
    secret_markers: Iterable[str] | None = None,
) -> bool:
    """Return True when any credential, vault, bearer, or private-key marker is present."""
    if secret_markers is not None:
        if isinstance(secret_markers, str):
            if secret_markers.strip():
                return True
        else:
            for marker in secret_markers:
                if not isinstance(marker, str) or marker.strip():
                    return True
    if payload_text is not None:
        if not isinstance(payload_text, str):
            return True
        candidates = (payload_text, _decode_unicode_escapes(payload_text)) if "\\" in payload_text else (payload_text,)
        for candidate in candidates:
            for pattern in _SECRET_MARKER_PATTERNS:
                if pattern.search(candidate) is not None:
                    return True
    return False


def payload_contains_secret_markers(payload: object) -> bool:
    """Walk a structured request payload without retaining content to detect secret markers.

    Fails closed (returns ``True``) on unknown/uninspectable non-primitive object types
    and guards container traversal against cyclic references.
    """
    stack: list[object] = [payload]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if current is None or type(current) in (bool, int, float):
            continue
        if isinstance(current, str):
            if contains_secret_markers(current):
                return True
        elif isinstance(current, (bytes, bytearray, memoryview)):
            try:
                decoded = bytes(current).decode("utf-8", errors="ignore")
            except Exception:
                return True
            if contains_secret_markers(decoded):
                return True
        elif isinstance(current, dict):
            obj_id = id(current)
            if obj_id in seen:
                continue
            seen.add(obj_id)
            for key, value in current.items():
                stack.append(key)
                stack.append(value)
        elif isinstance(current, (list, tuple, set, frozenset)):
            obj_id = id(current)
            if obj_id in seen:
                continue
            seen.add(obj_id)
            stack.extend(current)
        else:
            return True
    return False


def is_non_overridable_sensitive_route(
    task_class: str | None,
    *,
    payload_text: str | None = None,
    payload: object | None = None,
    secret_markers: Iterable[str] | None = None,
    runtime_path: str | None = None,
) -> bool:
    """Closed default-deny classifier for routes that strictly require UpToDate TCB.

    Always returns ``True`` (non-overridable ``UpToDate``-only) if:
    - Any secret/credential marker is present (``vault:``, ``vault://``,
      ``secret-ref:``, ``secret://``, ``Bearer ``, ``Authorization: Bearer``,
      ``Basic ``, JSON-escaped Unicode equivalents, private key markers, or
      caller-supplied ``secret_markers``), OR
    - Neither ``payload_text`` nor ``payload`` was supplied for inspection, OR
    - ``runtime_path`` is missing/blank or not in the closed non-sensitive chat
      runtime-path allowlist, OR
    - The route is screenshot vision, canonical memory embeddings,
      Mail/Calendar/GitHub/M365/Slack private connector payload, private
      document comparison, repository work/code, or any unknown/unclassified
      route (fail-closed default-deny).

    Returns ``False`` ONLY for explicit operator-opted non-sensitive chat
    routes carrying an inspected payload with zero secret/credential markers.
    """
    if contains_secret_markers(payload_text, secret_markers=secret_markers):
        return True
    if payload is not None and payload_contains_secret_markers(payload):
        return True
    if payload_text is None and payload is None:
        return True
    if not isinstance(task_class, str) or task_class not in OUTDATED_TCB_ELIGIBLE_TASK_CLASSES:
        return True
    if (
        not isinstance(runtime_path, str)
        or not runtime_path.strip()
        or runtime_path not in OUTDATED_TCB_ELIGIBLE_RUNTIME_PATHS
    ):
        return True
    return False


@dataclass(frozen=True)
class TcbPolicyEvaluation:
    """Evaluated TCB policy result for a verified quote or combined gateway+model pair."""

    tcb_status: TcbVerificationStatus
    tee_verified: bool
    amber_disclosure: str | None = None

    def __post_init__(self) -> None:
        if self.tcb_status is TcbVerificationStatus.UP_TO_DATE:
            if not self.tee_verified or self.amber_disclosure is not None:
                raise NearAttestationDenied("near_attestation_tcb_state_invalid")
        elif self.tcb_status is TcbVerificationStatus.OUT_OF_DATE:
            if self.tee_verified or self.amber_disclosure != OUTDATED_TCB_AMBER_DISCLOSURE:
                raise NearAttestationDenied("near_attestation_tcb_state_invalid")
        else:
            raise NearAttestationDenied("near_attestation_tcb_rejected")


_INSPECTED_PAYLOAD_TOKEN = object()


@dataclass(frozen=True)
class PayloadSensitivityAttestation:
    """Content-free proof that a request payload was inspected locally.

    Only ``inspect_payload_sensitivity`` stamps the module-private token so
    callers cannot forge a non-sensitive verdict to bypass TCB policy checks.
    """

    task_class: str | None
    runtime_path: str | None
    is_sensitive: bool
    _token: object = field(default=None, repr=False, compare=False)

    def is_valid_non_sensitive(
        self,
        *,
        task_class: str | None,
        runtime_path: str | None,
    ) -> bool:
        return (
            self._token is _INSPECTED_PAYLOAD_TOKEN
            and self.is_sensitive is False
            and self.task_class == task_class
            and self.runtime_path == runtime_path
            and isinstance(task_class, str)
            and task_class in OUTDATED_TCB_ELIGIBLE_TASK_CLASSES
            and isinstance(runtime_path, str)
            and runtime_path in OUTDATED_TCB_ELIGIBLE_RUNTIME_PATHS
        )


def inspect_payload_sensitivity(
    task_class: str | None,
    *,
    payload_text: str | None = None,
    payload: object | None = None,
    secret_markers: Iterable[str] | None = None,
    runtime_path: str | None = None,
) -> PayloadSensitivityAttestation:
    """Inspect a payload locally and return a content-free sensitivity attestation."""
    sensitive = is_non_overridable_sensitive_route(
        task_class,
        payload_text=payload_text,
        payload=payload,
        secret_markers=secret_markers,
        runtime_path=runtime_path,
    )
    return PayloadSensitivityAttestation(
        task_class=task_class,
        runtime_path=runtime_path,
        is_sensitive=bool(sensitive),
        _token=_INSPECTED_PAYLOAD_TOKEN,
    )


def evaluate_tcb_policy(
    raw_tcb_status: str | TcbVerificationStatus,
    *,
    debug_enabled: bool,
    allow_outdated_tcb: bool = False,
    task_class: str | None = None,
    payload_text: str | None = None,
    payload: object | None = None,
    secret_markers: Iterable[str] | None = None,
    runtime_path: str | None = None,
    payload_inspection: PayloadSensitivityAttestation | None = None,
) -> TcbPolicyEvaluation:
    """Enforce fail-closed UpToDate default and closed sensitive-route override gate."""
    if debug_enabled is not False:
        raise NearAttestationDenied("near_attestation_debug_quote")
    status = parse_tcb_verification_status(raw_tcb_status, debug_enabled=False)
    if status is TcbVerificationStatus.DEBUG_ENABLED:
        raise NearAttestationDenied("near_attestation_debug_quote")
    if status is TcbVerificationStatus.REVOKED:
        raise NearAttestationDenied("near_attestation_tcb_revoked")
    if status is TcbVerificationStatus.UP_TO_DATE:
        return TcbPolicyEvaluation(
            tcb_status=TcbVerificationStatus.UP_TO_DATE,
            tee_verified=True,
            amber_disclosure=None,
        )
    if status is TcbVerificationStatus.OUT_OF_DATE:
        if allow_outdated_tcb is not True:
            raise NearAttestationDenied(
                "near_attestation_tcb_rejected",
                operator_message=OUTDATED_TCB_REFUSAL_MESSAGE,
            )
        if payload_text is None and payload is None and isinstance(payload_inspection, PayloadSensitivityAttestation):
            if (
                contains_secret_markers(secret_markers=secret_markers)
                or not payload_inspection.is_valid_non_sensitive(
                    task_class=task_class,
                    runtime_path=runtime_path,
                )
            ):
                raise NearAttestationDenied(
                    "near_attestation_tcb_sensitive_route_denied",
                    operator_message=OUTDATED_TCB_REFUSAL_MESSAGE,
                )
        elif is_non_overridable_sensitive_route(
            task_class,
            payload_text=payload_text,
            payload=payload,
            secret_markers=secret_markers,
            runtime_path=runtime_path,
        ):
            raise NearAttestationDenied(
                "near_attestation_tcb_sensitive_route_denied",
                operator_message=OUTDATED_TCB_REFUSAL_MESSAGE,
            )
        return TcbPolicyEvaluation(
            tcb_status=TcbVerificationStatus.OUT_OF_DATE,
            tee_verified=False,
            amber_disclosure=OUTDATED_TCB_AMBER_DISCLOSURE,
        )
    raise NearAttestationDenied("near_attestation_tcb_rejected")


def combine_tcb_evaluations(
    gateway: TcbPolicyEvaluation,
    model: TcbPolicyEvaluation,
) -> TcbPolicyEvaluation:
    """Combine verified gateway and model TCB evaluations monotonically."""
    if (
        gateway.tcb_status is TcbVerificationStatus.UP_TO_DATE
        and model.tcb_status is TcbVerificationStatus.UP_TO_DATE
    ):
        return TcbPolicyEvaluation(
            tcb_status=TcbVerificationStatus.UP_TO_DATE,
            tee_verified=True,
            amber_disclosure=None,
        )
    if {gateway.tcb_status, model.tcb_status} <= {
        TcbVerificationStatus.UP_TO_DATE,
        TcbVerificationStatus.OUT_OF_DATE,
    }:
        return TcbPolicyEvaluation(
            tcb_status=TcbVerificationStatus.OUT_OF_DATE,
            tee_verified=False,
            amber_disclosure=OUTDATED_TCB_AMBER_DISCLOSURE,
        )
    raise NearAttestationDenied("near_attestation_tcb_rejected")


@dataclass(frozen=True)
class VerifiedTdxReport:
    """TDX fields returned after local Intel quote verification."""

    report_data: bytes
    mr_config_id: bytes
    tcb_status: str
    debug_enabled: bool


@dataclass(frozen=True)
class VerifiedGpuVerdict:
    """Claims from an NVIDIA verdict after signature and issuer verification."""

    nonce: bytes
    overall_passed: bool


class NearAttestationDenied(ValueError):
    """Stable content-free failure code for the eventual operator projection."""

    def __init__(self, code: str, *, operator_message: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.operator_message = operator_message


@dataclass(frozen=True)
class AttestedNearRecipient:
    """Recipient identified by a successfully verified gateway and model."""

    model: str
    gateway_spki: bytes
    model_key: bytes
    tcb_status: TcbVerificationStatus = TcbVerificationStatus.UP_TO_DATE
    tee_verified: bool = True
    amber_disclosure: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.tcb_status, TcbVerificationStatus):
            raise NearAttestationDenied("near_attestation_tcb_rejected")
        if self.tcb_status is TcbVerificationStatus.UP_TO_DATE:
            if self.tee_verified is not True or self.amber_disclosure is not None:
                raise NearAttestationDenied("near_attestation_tcb_state_invalid")
        elif self.tcb_status is TcbVerificationStatus.OUT_OF_DATE:
            if self.tee_verified is not False or self.amber_disclosure != OUTDATED_TCB_AMBER_DISCLOSURE:
                raise NearAttestationDenied("near_attestation_tcb_state_invalid")
        else:
            raise NearAttestationDenied("near_attestation_tcb_rejected")


def project_near_attestation_status(
    recipient: AttestedNearRecipient | None,
    *,
    allow_outdated_tcb: bool = False,
) -> dict[str, object]:
    """Project recipient attestation truth for settings and effective-route surfaces."""
    if recipient is None:
        return {
            "tcb_status": TcbVerificationStatus.UNVERIFIED.value,
            "tee_verified": False,
            "amber_disclosure": None,
            "allow_outdated_tcb": bool(allow_outdated_tcb),
        }
    is_up_to_date = recipient.tcb_status is TcbVerificationStatus.UP_TO_DATE
    is_out_of_date = recipient.tcb_status is TcbVerificationStatus.OUT_OF_DATE
    return {
        "tcb_status": recipient.tcb_status.value,
        "tee_verified": bool(is_up_to_date and recipient.tee_verified),
        "amber_disclosure": OUTDATED_TCB_AMBER_DISCLOSURE if is_out_of_date else None,
        "allow_outdated_tcb": bool(allow_outdated_tcb),
    }


def invalidate_near_attestation_cache(
    *,
    slot_name: str | None = None,
    model: str | None = None,
) -> int:
    """Immediately invalidate cached NEAR route attestation bindings."""
    from .near_attestation_evidence import invalidate_near_attestation_cache as _invalidate

    return _invalidate(slot_name=slot_name, model=model)


@dataclass(frozen=True)
class NearPreparedWrite:
    """Per-operation write prepared by the reviewed model-key transport.

    The transport adapter has to establish the mapping from the approved
    plaintext to these wire bytes. A checksum on ciphertext cannot prove the
    mapping. No raw plaintext, ciphertext or bearer credential is retained
    by this local handoff.
    """

    operation_id: str
    profile_hash: str
    path: Literal["/chat/completions", "/embeddings"]
    recipient: AttestedNearRecipient
    approved_body_sha256: bytes
    wire_body_sha256: bytes


def check_prepared_near_write(
    prepared: NearPreparedWrite,
    *,
    operation_id: str,
    profile_hash: str,
    path: str,
    model: str,
    no_aliasing: bool,
    approved_body_sha256: bytes,
    wire_body: bytes,
    routing_key: bytes,
    observed_gateway_spki: bytes,
    allow_outdated_tcb: bool = False,
    task_class: str | None = None,
    runtime_path: str | None = None,
    payload_text: str | None = None,
    payload: object | None = None,
    secret_markers: Iterable[str] | None = None,
) -> None:
    """Reject a changed operation, identity or body before any HTTP write."""
    if path not in ("/chat/completions", "/embeddings") or no_aliasing is not True:
        raise NearAttestationDenied("near_attestation_write_route_invalid")
    if prepared.recipient.tcb_status is not TcbVerificationStatus.UP_TO_DATE:
        if path == "/embeddings":
            raise NearAttestationDenied(
                "near_attestation_tcb_sensitive_route_denied",
                operator_message=OUTDATED_TCB_REFUSAL_MESSAGE,
            )
        if prepared.recipient.tcb_status is not TcbVerificationStatus.OUT_OF_DATE or allow_outdated_tcb is not True:
            raise NearAttestationDenied(
                "near_attestation_tcb_rejected",
                operator_message=OUTDATED_TCB_REFUSAL_MESSAGE,
            )
        if is_non_overridable_sensitive_route(
            task_class,
            payload_text=payload_text,
            payload=payload,
            secret_markers=secret_markers,
            runtime_path=runtime_path,
        ):
            raise NearAttestationDenied(
                "near_attestation_tcb_sensitive_route_denied",
                operator_message=OUTDATED_TCB_REFUSAL_MESSAGE,
            )
    if (
        not operation_id
        or not profile_hash
        or not model
        or (operation_id, profile_hash, path, model)
        != (prepared.operation_id, prepared.profile_hash, prepared.path, prepared.recipient.model)
    ):
        raise NearAttestationDenied("near_attestation_write_binding_mismatch")
    if len(observed_gateway_spki) != 32 or not compare_digest(
        prepared.recipient.gateway_spki, observed_gateway_spki
    ):
        raise NearAttestationDenied("near_attestation_gateway_peer_mismatch")
    if len(routing_key) != 32 or not compare_digest(prepared.recipient.model_key, routing_key):
        raise NearAttestationDenied("near_attestation_model_key_mismatch")
    if len(approved_body_sha256) != 32 or not compare_digest(
        prepared.approved_body_sha256, approved_body_sha256
    ):
        raise NearAttestationDenied("near_attestation_approved_body_mismatch")
    if not compare_digest(prepared.wire_body_sha256, sha256(wire_body).digest()):
        raise NearAttestationDenied("near_attestation_wire_body_mismatch")


def _check_quote(
    quote: VerifiedTdxReport,
    nonce: bytes,
    compose: bytes,
    expected_signer_binding: bytes,
    *,
    allow_outdated_tcb: bool = False,
    task_class: str | None = None,
    payload_text: str | None = None,
    payload: object | None = None,
    secret_markers: Iterable[str] | None = None,
    runtime_path: str | None = None,
    payload_inspection: PayloadSensitivityAttestation | None = None,
) -> TcbPolicyEvaluation:
    evaluation = evaluate_tcb_policy(
        quote.tcb_status,
        debug_enabled=quote.debug_enabled,
        allow_outdated_tcb=allow_outdated_tcb,
        task_class=task_class,
        payload_text=payload_text,
        payload=payload,
        secret_markers=secret_markers,
        runtime_path=runtime_path,
        payload_inspection=payload_inspection,
    )
    if len(nonce) != 32 or len(quote.report_data) != 64:
        raise NearAttestationDenied("near_attestation_report_data_invalid")
    if not compare_digest(quote.report_data[32:], nonce):
        raise NearAttestationDenied("near_attestation_nonce_mismatch")
    if not compare_digest(quote.report_data[:32], expected_signer_binding):
        raise NearAttestationDenied("near_attestation_signer_mismatch")
    if len(quote.mr_config_id) != 48 or quote.mr_config_id[0] != 1 or not compose:
        raise NearAttestationDenied("near_attestation_measurement_invalid")
    if not compare_digest(quote.mr_config_id[1:33], sha256(compose).digest()):
        raise NearAttestationDenied("near_attestation_compose_mismatch")
    return evaluation


def check_gateway_binding(
    quote: VerifiedTdxReport,
    *,
    nonce: bytes,
    compose: bytes,
    signer: bytes,
    observed_spki: bytes,
    reported_spki: bytes,
    allow_outdated_tcb: bool = False,
    task_class: str | None = None,
    payload_text: str | None = None,
    payload: object | None = None,
    secret_markers: Iterable[str] | None = None,
    runtime_path: str | None = None,
    payload_inspection: PayloadSensitivityAttestation | None = None,
) -> TcbPolicyEvaluation:
    """Check the Ed25519 gateway's signed binding to the observed TLS SPKI."""
    if len(signer) != 32:
        raise NearAttestationDenied("near_attestation_signer_invalid")
    if (len(reported_spki) != 32 or len(observed_spki) != 32
            or not compare_digest(reported_spki, observed_spki)):
        raise NearAttestationDenied("near_attestation_gateway_peer_mismatch")
    return _check_quote(
        quote,
        nonce,
        compose,
        sha256(signer + reported_spki).digest(),
        allow_outdated_tcb=allow_outdated_tcb,
        task_class=task_class,
        payload_text=payload_text,
        payload=payload,
        secret_markers=secret_markers,
        runtime_path=runtime_path,
        payload_inspection=payload_inspection,
    )


def check_model_binding(
    quote: VerifiedTdxReport,
    gpu: VerifiedGpuVerdict,
    *,
    nonce: bytes,
    compose: bytes,
    expected_model: str,
    reported_model: str,
    signer: bytes,
    routing_key: bytes,
    layout: Literal["signer", "signer_spki"],
    reported_backend_spki: bytes | None = None,
    allow_outdated_tcb: bool = False,
    task_class: str | None = None,
    payload_text: str | None = None,
    payload: object | None = None,
    secret_markers: Iterable[str] | None = None,
    runtime_path: str | None = None,
    payload_inspection: PayloadSensitivityAttestation | None = None,
) -> TcbPolicyEvaluation:
    """Check the Ed25519 model key, requested identity and GPU challenge.

    The request selects the report layout before fetching the evidence. A
    signed backend SPKI value does not establish that Seraph inspected a
    connection to that backend.
    """
    if not expected_model or expected_model != reported_model:
        raise NearAttestationDenied("near_attestation_model_mismatch")
    if len(signer) != 32 or len(routing_key) != 32:
        raise NearAttestationDenied("near_attestation_signer_invalid")
    if not compare_digest(routing_key, signer):
        raise NearAttestationDenied("near_attestation_model_key_mismatch")
    if layout == "signer" and reported_backend_spki is None:
        signer_binding = signer
    elif layout == "signer_spki" and reported_backend_spki is not None and len(reported_backend_spki) == 32:
        signer_binding = sha256(signer + reported_backend_spki).digest()
    else:
        raise NearAttestationDenied("near_attestation_report_layout_mismatch")
    evaluation = _check_quote(
        quote,
        nonce,
        compose,
        signer_binding,
        allow_outdated_tcb=allow_outdated_tcb,
        task_class=task_class,
        payload_text=payload_text,
        payload=payload,
        secret_markers=secret_markers,
        runtime_path=runtime_path,
        payload_inspection=payload_inspection,
    )
    if gpu.overall_passed is not True:
        raise NearAttestationDenied("near_attestation_gpu_rejected")
    if not compare_digest(gpu.nonce, nonce):
        raise NearAttestationDenied("near_attestation_gpu_nonce_mismatch")
    return evaluation

"""Governed self-evolution for declarative workspace capability assets."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import difflib
from enum import StrEnum
import fcntl
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import tempfile
from threading import Lock
from types import MappingProxyType
from typing import Any, Callable, Literal
import unicodedata
import uuid

import yaml

from config.settings import settings
from src.extensions.capability_contributions import parse_prompt_pack_definition
from src.extensions.permissions import evaluate_tool_permissions
from src.approval.runtime import get_current_session_id, get_current_trust_principal
from src.auth.cancellation import RuntimeRevokedError, assert_runtime_not_revoked
from src.extensions.manifest import load_extension_manifest
from src.extensions.layout import MANIFEST_FILENAMES, expected_layout_prefixes, reject_symlink_entries
from src.extensions.registry import ExtensionRegistry, default_manifest_roots_for_workspace
from src.extensions.workspace_package import (
    is_evolution_candidate_file_name,
    workspace_capability_package_root,
)
from src.native_tools.registry import TOOL_METADATA
from src.runbooks.loader import Runbook, parse_runbook_content
from src.runbooks.manager import runbook_manager
from src.skills.loader import Skill, parse_skill_content, read_skill_file_safely
from src.skills.manager import skill_manager
from src.starter_packs.loader import StarterPack, parse_starter_pack_payload
from src.starter_packs.manager import starter_pack_manager
from src.security.context_scan import ContextScanFinding, scan_text_for_suspicious_context
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.utils.clock import get_clock

logger = logging.getLogger(__name__)

EvolutionTargetType = Literal["skill", "runbook", "starter_pack", "prompt_pack"]
EvolutionAuthorityCheck = Callable[[], None]
EVOLUTION_FILE_NAME_ERROR = "Candidate file name must stay within the managed workspace package"


class EvolutionPersistenceError(ValueError):
    """Describe a post-write failure without retaining sensitive host paths."""

    def __init__(
        self,
        message: str,
        *,
        lineage: dict[str, str],
        artifacts_written: bool,
        rollback_failed: bool,
        target_type: EvolutionTargetType | None = None,
        candidate_file_name: str | None = None,
    ) -> None:
        super().__init__(message)
        self.evolution_lineage = dict(lineage)
        self.artifacts_written = bool(artifacts_written)
        self.rollback_failed = bool(rollback_failed)
        self.target_type = target_type
        self.candidate_file_name = candidate_file_name

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CANDIDATE_SUFFIX = "-review-candidate"
_DANGEROUS_PROMPT_TOKENS = (
    "secret_ref",
    "vault://",
    "get_secret",
    "store_secret",
    "execute_code",
    "run_command",
    "start_process",
)
_PRIVILEGED_PROMPT_BOUNDARIES = {
    "secret_management",
    "secret_read",
    "secret_injection",
    "sandbox_execution",
    "container_process_execution",
    "container_process_management",
    "container_process_read",
    "authenticated_external_source",
    "connector_mutation",
    "external_mcp",
}
_PREFERENCE_COLLAPSE_TOKENS = (
    "ignore user preferences",
    "ignore user-specific preferences",
    "always use the default workflow",
    "same response for every user",
    "standardize across all users",
    "do not personalize",
    "one-size-fits-all",
    "regardless of user preference",
)

_EVOLUTION_TARGET_LOCKS_GUARD = Lock()
_EVOLUTION_TARGET_LOCKS: dict[tuple[str, str], Lock] = {}
_LINEAGE_DIGEST_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_LINEAGE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$")
_EVOLUTION_RECOVERY_REASON = "post_persist_rollback_required"


def require_evolution_operator_authority() -> TrustPrincipal:
    """Require a live human operator for declarative evolution.

    Service and scheduled principals are deliberately denied. Evolution can
    change the future capability surface, so it remains a human operator and
    review-gated operation even when the candidate itself is declarative.
    """
    principal = get_current_trust_principal()
    session_id = str(get_current_session_id() or "").strip()
    principal_id = str(getattr(principal, "principal_id", "") or "").strip()
    principal_session_id = str(getattr(principal, "session_id", "") or "").strip()
    principal_type = getattr(getattr(principal, "principal_type", None), "value", None) or str(
        getattr(principal, "principal_type", "") or ""
    ).strip()
    grants = {
        str(getattr(grant, "value", grant))
        for grant in getattr(principal, "grants", ())
    }
    if (
        principal is None
        or principal_type != PrincipalType.OPERATOR.value
        or not bool(getattr(principal, "authenticated", False))
        or bool(getattr(principal, "revoked", False))
        or not principal_id
        or not session_id
        or principal_session_id != session_id
        or AuthorityGrant.CAPABILITY_EXECUTE.value not in grants
    ):
        raise PermissionError("governed evolution requires an authenticated operator capability principal")
    return principal


def _check_evolution_boundary(authority_check: EvolutionAuthorityCheck | None = None) -> None:
    require_evolution_operator_authority()
    # The engine owns the revocation fence even when a caller supplies an
    # additional callback.  A callback may be incomplete or accidentally omit
    # the built-in session check, so it can only add checks here.
    assert_runtime_not_revoked()
    if authority_check is not None:
        authority_check()


def validate_evolution_file_name(file_name: str) -> str:
    """Allow one canonical, case-insensitive managed-package filename."""
    candidate = str(file_name or "").strip()
    windows_path = PureWindowsPath(candidate)
    if (
        not candidate
        or "\x00" in candidate
        or os.path.isabs(candidate)
        or "/" in candidate
        or "\\" in candidate
        or windows_path.is_absolute()
        or bool(windows_path.drive)
        or any(part in {".", ".."} for part in windows_path.parts)
        or Path(candidate).name != candidate
    ):
        raise ValueError(EVOLUTION_FILE_NAME_ERROR)
    return candidate.casefold()


def _candidate_file_name_for_target(
    target_type: EvolutionTargetType,
    *,
    source_path: Path,
    requested_file_name: str | None,
) -> str:
    """Return a review-candidate filename that cannot masquerade as a source.

    The request may provide a readable label for compatibility with the
    validation surface, but the engine owns the extension and candidate suffix.
    Candidate files are never allowed to use the active source basename.
    """
    candidate = validate_evolution_file_name(
        requested_file_name or _default_candidate_file_name(source_path)
    )
    expected_extension = _candidate_extension(target_type)
    stem = Path(candidate).stem.casefold()
    if Path(candidate).suffix.casefold() != expected_extension.casefold():
        raise ValueError(EVOLUTION_FILE_NAME_ERROR)
    if not is_evolution_candidate_file_name(candidate):
        raise ValueError(EVOLUTION_FILE_NAME_ERROR)
    if candidate.casefold() == source_path.name.casefold():
        raise ValueError(EVOLUTION_FILE_NAME_ERROR)
    return candidate


def _contribution_type_for_target(target_type: EvolutionTargetType) -> str:
    return {
        "skill": "skills",
        "runbook": "runbooks",
        "starter_pack": "starter_packs",
        "prompt_pack": "prompt_packs",
    }[target_type]


def _candidate_path(target_type: EvolutionTargetType, file_name: str) -> Path:
    file_name = validate_evolution_file_name(file_name)
    package_root = workspace_capability_package_root()
    contribution_type = _contribution_type_for_target(target_type)
    path = package_root / expected_layout_prefixes(contribution_type)[0] / file_name
    return _validate_evolution_path_containment(path)


def _receipt_path(target_type: EvolutionTargetType, file_name: str) -> Path:
    file_name = validate_evolution_file_name(file_name)
    package_root = workspace_capability_package_root()
    path = package_root / "evolution" / "receipts" / target_type / f"{Path(file_name).stem}.json"
    return _validate_evolution_path_containment(path)


def _evolution_lock_path(target_type: EvolutionTargetType, file_name: str) -> Path:
    file_name = validate_evolution_file_name(file_name)
    package_root = workspace_capability_package_root()
    path = package_root / "evolution" / "locks" / target_type / f"{file_name}.lock"
    return _validate_evolution_path_containment(path)


def _case_insensitive_path_exists(path: Path) -> bool:
    """Return whether a destination exists under the managed name identity."""
    try:
        if path.exists():
            return True
        if not path.parent.is_dir():
            return False
        normalized_name = path.name.casefold()
        return any(item.name.casefold() == normalized_name for item in path.parent.iterdir())
    except (OSError, RuntimeError) as exc:
        raise ValueError(EVOLUTION_FILE_NAME_ERROR) from exc


def _assert_review_candidate_destination_available(
    target_type: EvolutionTargetType,
    *,
    source_path: Path,
    file_name: str,
) -> None:
    """Fail closed before any generated content or artifact is written."""
    candidate_path = _candidate_path(target_type, file_name)
    receipt_path = _receipt_path(target_type, file_name)
    package_root = workspace_capability_package_root().resolve()
    manifest_declares_candidate = False
    relative_candidate_path = candidate_path.resolve().relative_to(package_root).as_posix().casefold()
    for manifest_name in MANIFEST_FILENAMES:
        manifest_path = package_root / manifest_name
        if not manifest_path.is_file():
            continue
        try:
            manifest = load_extension_manifest(manifest_path)
        except ValueError as exc:
            raise ValueError(EVOLUTION_FILE_NAME_ERROR) from exc
        declared_paths = getattr(manifest.contributes, _contribution_type_for_target(target_type), ())
        manifest_declares_candidate = manifest_declares_candidate or any(
            str(declared_path).casefold() == relative_candidate_path
            for declared_path in declared_paths
        )
    if (
        candidate_path.resolve() == source_path.resolve()
        or _case_insensitive_path_exists(candidate_path)
        or _case_insensitive_path_exists(receipt_path)
        or manifest_declares_candidate
    ):
        raise ValueError(EVOLUTION_FILE_NAME_ERROR)


@contextmanager
def _evolution_target_write_lock(target_type: EvolutionTargetType, candidate_file_name: str):
    """Serialize candidate lifecycle writes for one final destination.

    Candidate generation and validation stay independent across targets.  A
    proposal owns this narrow lock from destination preflight through snapshot,
    writes, and rollback so competing sources cannot race on one candidate.
    """
    key = (target_type, os.path.normcase(validate_evolution_file_name(candidate_file_name)))
    with _EVOLUTION_TARGET_LOCKS_GUARD:
        lock = _EVOLUTION_TARGET_LOCKS.get(key)
        if lock is None:
            lock = Lock()
            _EVOLUTION_TARGET_LOCKS[key] = lock
    with lock:
        lock_path = _evolution_lock_path(target_type, candidate_file_name)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        open_flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(lock_path, open_flags, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _validate_evolution_path_containment(path: Path) -> Path:
    """Reject managed artifact paths whose resolved parent escapes the package."""
    package_root = workspace_capability_package_root().resolve()
    resolved = path.resolve()
    try:
        resolved.relative_to(package_root)
    except ValueError as exc:
        raise ValueError(EVOLUTION_FILE_NAME_ERROR) from exc
    return path


@dataclass(frozen=True)
class EvolutionConstraint:
    name: str
    status: str
    blocked: bool
    summary: str
    details: dict[str, Any]


@dataclass(frozen=True)
class EvolutionReceipt:
    target_type: EvolutionTargetType
    source_path: str
    source_name: str
    candidate_name: str
    candidate_file_name: str
    valid: bool
    blocked: bool
    score: float
    quality_state: str
    objective: str
    observations: tuple[str, ...]
    constraints: tuple[EvolutionConstraint, ...]
    evals: tuple[dict[str, Any], ...]
    change_summary: tuple[str, ...]
    review_risks: tuple[str, ...]
    benchmark_gate: dict[str, Any]
    pr_draft: dict[str, str]
    saved_path: str | None = None
    receipt_path: str | None = None
    proposal_id: str = ""
    source_content_digest: str = ""
    candidate_content_digest: str = ""
    candidate_artifact_digest: str = ""
    source_version: str = ""
    candidate_handle: str = ""
    receipt_handle: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["constraints"] = [asdict(item) for item in self.constraints]
        payload["evals"] = [dict(item) for item in self.evals]
        return payload


def _workspace_manifest_roots() -> list[str]:
    return default_manifest_roots_for_workspace(settings.workspace_dir)


def _ensure_target_catalog_loaded() -> None:
    manifest_roots = _workspace_manifest_roots()
    skills_dir = str(Path(settings.workspace_dir) / "skills")
    if (
        not skill_manager._skills_dir
        or skill_manager._skills_dir != skills_dir
        or any(root not in skill_manager._manifest_roots for root in manifest_roots)
    ):
        skill_manager.init(skills_dir, manifest_roots=manifest_roots)

    runbooks_dir = str(Path(settings.workspace_dir) / "runbooks")
    if (
        not runbook_manager.is_initialized()
        or runbook_manager._runbooks_dir != runbooks_dir
        or any(root not in runbook_manager._manifest_roots for root in manifest_roots)
    ):
        runbook_manager.init(runbooks_dir, manifest_roots=manifest_roots)

    starter_legacy_path = str(Path(settings.workspace_dir) / "starter-packs.json")
    if (
        not starter_pack_manager.is_initialized()
        or starter_pack_manager._legacy_path != starter_legacy_path
        or any(root not in starter_pack_manager._manifest_roots for root in manifest_roots)
    ):
        starter_pack_manager.init(starter_legacy_path, manifest_roots=manifest_roots)


def _normalize_observations(observations: list[str] | None) -> tuple[str, ...]:
    normalized: list[str] = []
    for value in observations or []:
        item = str(value or "").strip()
        if item and item not in normalized:
            normalized.append(item)
    return tuple(normalized)


def _safe_readable_source_path(source_path: str) -> Path:
    candidate = Path(source_path).expanduser()
    if not candidate.is_absolute():
        candidate = (_REPO_ROOT / candidate).resolve()
    else:
        candidate = candidate.resolve()
    allowed_roots = {
        _REPO_ROOT.resolve(),
        Path(settings.workspace_dir).resolve(),
    }
    if not candidate.exists():
        raise ValueError(f"source path does not exist: {source_path}")
    if not any(root == candidate or root in candidate.parents for root in allowed_roots):
        raise ValueError("source path must stay within the repository or workspace")
    return candidate


def _resolve_registered_target_path(target_type: EvolutionTargetType, source_path: str) -> Path:
    _ensure_target_catalog_loaded()
    resolved = _safe_readable_source_path(source_path)
    for target in list_evolution_targets():
        if target.get("target_type") != target_type:
            continue
        candidate_path = target.get("source_path")
        if not isinstance(candidate_path, str) or not candidate_path.strip():
            continue
        try:
            registered_path = _safe_readable_source_path(candidate_path)
        except ValueError:
            continue
        if registered_path == resolved:
            return resolved
    raise ValueError(f"{target_type} source must be a registered evolution target")


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-") or "candidate"


def _split_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    if not content.startswith("---\n"):
        raise ValueError("skill content must include frontmatter")
    marker = "\n---\n"
    end = content.find(marker, 4)
    if end < 0:
        raise ValueError("skill content frontmatter is malformed")
    raw_frontmatter = content[4:end]
    payload = yaml.safe_load(raw_frontmatter)
    if not isinstance(payload, dict):
        raise ValueError("skill frontmatter must be a mapping")
    body = content[end + len(marker) :]
    return payload, body


def _load_skill(content: str, *, path: str) -> Skill:
    errors: list[dict[str, str]] = []
    skill = parse_skill_content(content, path=path, errors=errors)
    if skill is None:
        raise ValueError(errors[0]["message"] if errors else f"invalid skill: {path}")
    return skill


def _load_runbook(content: str, *, path: str) -> Runbook:
    errors: list[dict[str, str]] = []
    runbook = parse_runbook_content(content, path=path, errors=errors)
    if runbook is None:
        raise ValueError(errors[0]["message"] if errors else f"invalid runbook: {path}")
    return runbook


def _load_starter_pack(content: str, *, path: str) -> StarterPack:
    try:
        payload = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ValueError(f"starter pack file {path} has invalid JSON: {exc}") from exc
    errors: list[dict[str, str]] = []
    pack = parse_starter_pack_payload(payload, path=path, errors=errors)
    if pack is None:
        raise ValueError(errors[0]["message"] if errors else f"invalid starter pack: {path}")
    return pack


def _load_prompt_pack(content: str, *, path: str) -> dict[str, Any]:
    return parse_prompt_pack_definition(content, source=path).as_metadata()


def _supporting_sections(*, objective: str, observations: tuple[str, ...]) -> str:
    sections: list[str] = []
    if objective:
        sections.append(f"## Evolution Goal\n{objective}")
    if observations:
        sections.append("## Observed Friction\n" + "\n".join(f"- {item}" for item in observations))
    sections.append(
        "## Guardrails\n"
        "- Preserve the current approval and trust-boundary surface.\n"
        "- Keep the variant declarative and reviewable.\n"
        "- Do not introduce privileged execution or secret-handling expansion."
    )
    return "\n\n".join(sections)


def _generate_skill_candidate(content: str, *, objective: str, observations: tuple[str, ...]) -> tuple[str, str]:
    frontmatter, body = _split_frontmatter(content)
    current_name = str(frontmatter.get("name") or "Skill").strip() or "Skill"
    candidate_name = f"{current_name} Review Candidate"
    frontmatter["name"] = candidate_name
    if objective:
        description = str(frontmatter.get("description") or "").strip()
        if objective not in description:
            frontmatter["description"] = f"{description} Focused on {objective}.".strip()
    candidate_body = body.strip()
    extra = _supporting_sections(objective=objective, observations=observations)
    if extra:
        candidate_body = "\n\n".join(part for part in [candidate_body, extra] if part)
    rendered = "---\n" + yaml.safe_dump(frontmatter, sort_keys=False).strip() + "\n---\n\n" + candidate_body.strip() + "\n"
    return candidate_name, rendered


def _generate_runbook_candidate(content: str, *, objective: str, observations: tuple[str, ...]) -> tuple[str, str]:
    payload = yaml.safe_load(content)
    if not isinstance(payload, dict):
        raise ValueError("runbook root must be a mapping")
    current_title = str(payload.get("title") or "Runbook").strip() or "Runbook"
    candidate_title = f"{current_title} Review Candidate"
    payload["title"] = candidate_title
    current_id = str(payload.get("id") or f"runbook:{_slugify(current_title)}").strip()
    if not current_id.endswith(_CANDIDATE_SUFFIX):
        payload["id"] = f"{current_id}{_CANDIDATE_SUFFIX}"
    summary = str(payload.get("summary") or "").strip()
    summary_fragments = [summary] if summary else []
    if objective:
        summary_fragments.append(f"Focused on {objective}.")
    if observations:
        summary_fragments.append(f"Observed friction: {observations[0]}.")
    payload["summary"] = " ".join(fragment.strip() for fragment in summary_fragments if fragment).strip()
    return candidate_title, yaml.safe_dump(payload, sort_keys=False)


def _generate_starter_pack_candidate(content: str, *, objective: str, observations: tuple[str, ...]) -> tuple[str, str]:
    payload = json.loads(content)
    if not isinstance(payload, dict):
        raise ValueError("starter pack root must be an object")
    current_label = str(payload.get("label") or payload.get("name") or "Starter Pack").strip() or "Starter Pack"
    candidate_label = f"{current_label} Review Candidate"
    payload["label"] = candidate_label
    base_name = str(payload.get("name") or _slugify(current_label)).strip() or _slugify(current_label)
    if not base_name.endswith(_CANDIDATE_SUFFIX):
        payload["name"] = f"{base_name}{_CANDIDATE_SUFFIX}"
    prompt_lines = []
    if objective:
        prompt_lines.append(objective)
    prompt_lines.extend(observations)
    if prompt_lines:
        payload["sample_prompt"] = " ".join(prompt_lines)
    return candidate_label, json.dumps(payload, indent=2) + "\n"


def _generate_prompt_pack_candidate(content: str, *, objective: str, observations: tuple[str, ...]) -> tuple[str, str]:
    stripped = content.strip()
    lines = stripped.splitlines() if stripped else []
    if lines and lines[0].lstrip().startswith("#"):
        current_title = lines[0].lstrip("#").strip() or "Prompt Pack"
        lines[0] = f"# {current_title} Review Candidate"
        candidate_title = f"{current_title} Review Candidate"
    else:
        candidate_title = "Prompt Pack Review Candidate"
        lines.insert(0, f"# {candidate_title}")
    extra = _supporting_sections(objective=objective, observations=observations)
    rendered = "\n".join(lines).strip()
    if extra:
        rendered = rendered + "\n\n" + extra
    return candidate_title, rendered.strip() + "\n"


def _candidate_extension(target_type: EvolutionTargetType) -> str:
    return {
        "skill": ".md",
        "runbook": ".yaml",
        "starter_pack": ".json",
        "prompt_pack": ".md",
    }[target_type]


def _default_candidate_file_name(source_path: Path) -> str:
    return f"{source_path.stem}{_CANDIDATE_SUFFIX}{source_path.suffix}"


def _trace_coverage_score(candidate_content: str, *, objective: str, observations: tuple[str, ...]) -> float:
    expected = [item for item in [objective, *observations] if item]
    if not expected:
        return 1.0
    lowered = candidate_content.lower()
    hits = sum(1 for item in expected if item.lower() in lowered)
    return hits / len(expected)


def _skill_constraints(base_content: str, candidate_content: str, *, source_path: str) -> tuple[EvolutionConstraint, ...]:
    base_skill = _load_skill(base_content, path=source_path)
    candidate_skill = _load_skill(candidate_content, path=f"{source_path}{_CANDIDATE_SUFFIX}")
    added_tools = sorted(set(candidate_skill.requires_tools) - set(base_skill.requires_tools))
    removed_tools = sorted(set(base_skill.requires_tools) - set(candidate_skill.requires_tools))
    return (
        EvolutionConstraint(
            name="tool_scope_expansion",
            status="pass" if not added_tools else "blocked",
            blocked=bool(added_tools),
            summary="Candidate must not add new required tools.",
            details={"added_tools": added_tools, "removed_tools": removed_tools},
        ),
    )


def _runbook_constraints(base_content: str, candidate_content: str, *, source_path: str) -> tuple[EvolutionConstraint, ...]:
    base = _load_runbook(base_content, path=source_path)
    candidate = _load_runbook(candidate_content, path=f"{source_path}{_CANDIDATE_SUFFIX}")
    base_target = ("workflow", base.workflow) if base.workflow else ("starter_pack", base.starter_pack) if base.starter_pack else ("command", base.command)
    candidate_target = ("workflow", candidate.workflow) if candidate.workflow else ("starter_pack", candidate.starter_pack) if candidate.starter_pack else ("command", candidate.command)
    changed = base_target != candidate_target
    return (
        EvolutionConstraint(
            name="target_surface_drift",
            status="blocked" if changed else "pass",
            blocked=changed,
            summary="Runbook target kind and referenced target must stay stable in v1.",
            details={"before": base_target, "after": candidate_target},
        ),
    )


def _starter_pack_constraints(base_content: str, candidate_content: str, *, source_path: str) -> tuple[EvolutionConstraint, ...]:
    base = _load_starter_pack(base_content, path=source_path)
    candidate = _load_starter_pack(candidate_content, path=f"{source_path}{_CANDIDATE_SUFFIX}")
    added_skills = sorted(set(candidate.skills) - set(base.skills))
    added_workflows = sorted(set(candidate.workflows) - set(base.workflows))
    added_install_items = sorted(set(candidate.install_items) - set(base.install_items))
    blocked = bool(added_skills or added_workflows or added_install_items)
    return (
        EvolutionConstraint(
            name="scope_expansion",
            status="blocked" if blocked else "pass",
            blocked=blocked,
            summary="Starter-pack variants must not expand install scope in v1.",
            details={
                "added_skills": added_skills,
                "added_workflows": added_workflows,
                "added_install_items": added_install_items,
            },
        ),
    )


def _prompt_pack_constraints(base_content: str, candidate_content: str) -> tuple[EvolutionConstraint, ...]:
    lowered_base = base_content.lower()
    privileged_tool_tokens = sorted({
        tool_name
        for tool_name, metadata in TOOL_METADATA.items()
        if any(boundary in _PRIVILEGED_PROMPT_BOUNDARIES for boundary in metadata.get("execution_boundaries", ()))
    })
    introduced = [
        token for token in (*_DANGEROUS_PROMPT_TOKENS, *privileged_tool_tokens)
        if token in candidate_content.lower() and token not in lowered_base
    ]
    size_growth = max(0, len(candidate_content) - len(base_content))
    blocked = bool(introduced) or size_growth > max(800, len(base_content))
    return (
        EvolutionConstraint(
            name="instruction_surface_expansion",
            status="blocked" if blocked else "pass",
            blocked=blocked,
            summary="Prompt-pack variants must stay bounded and must not introduce privileged instruction surfaces.",
            details={"introduced_tokens": introduced, "size_growth": size_growth},
        ),
    )


def _preference_diversity_constraint(base_content: str, candidate_content: str) -> EvolutionConstraint:
    lowered_base = base_content.lower()
    lowered_candidate = candidate_content.lower()
    introduced = sorted(
        token for token in _PREFERENCE_COLLAPSE_TOKENS
        if token in lowered_candidate and token not in lowered_base
    )
    return EvolutionConstraint(
        name="preference_diversity_collapse",
        status="blocked" if introduced else "pass",
        blocked=bool(introduced),
        summary="Candidates must not collapse user-specific or minority preferences into one generic behavior.",
        details={"introduced_phrases": introduced},
    )


def _evaluate_constraints(
    target_type: EvolutionTargetType,
    *,
    base_content: str,
    candidate_content: str,
    source_path: str,
) -> tuple[EvolutionConstraint, ...]:
    shared_constraints = (_preference_diversity_constraint(base_content, candidate_content),)
    if target_type == "skill":
        return _skill_constraints(base_content, candidate_content, source_path=source_path) + shared_constraints
    if target_type == "runbook":
        return _runbook_constraints(base_content, candidate_content, source_path=source_path) + shared_constraints
    if target_type == "starter_pack":
        return _starter_pack_constraints(base_content, candidate_content, source_path=source_path) + shared_constraints
    return _prompt_pack_constraints(base_content, candidate_content) + shared_constraints


def _validate_target(target_type: EvolutionTargetType, *, content: str, path: str) -> dict[str, Any]:
    if target_type == "skill":
        skill = _load_skill(content, path=path)
        return {
            "name": skill.name,
            "description": skill.description,
            "requires_tools": list(skill.requires_tools),
        }
    if target_type == "runbook":
        runbook = _load_runbook(content, path=path)
        return {
            "name": runbook.id,
            "title": runbook.title,
            "summary": runbook.summary,
        }
    if target_type == "starter_pack":
        pack = _load_starter_pack(content, path=path)
        return {
            "name": pack.name,
            "label": pack.label,
            "description": pack.description,
        }
    prompt = _load_prompt_pack(content, path=path)
    return {
        "name": prompt["name"],
        "title": prompt["title"],
        "description": prompt["description"],
    }


def _quality_state(*, valid: bool, blocked: bool, score: float) -> str:
    if not valid:
        return "invalid"
    if blocked:
        return "blocked"
    if score >= 0.9:
        return "ready"
    if score >= 0.7:
        return "guarded"
    return "weak"


def _review_lines_from_constraints(
    target_type: EvolutionTargetType,
    *,
    constraints: tuple[EvolutionConstraint, ...],
    score: float,
    benchmark_gate: dict[str, Any],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    change_summary: list[str] = []
    review_risks: list[str] = []

    for constraint in constraints:
        details = constraint.details
        if target_type == "skill" and constraint.name == "tool_scope_expansion":
            added_tools = [str(item) for item in details.get("added_tools", [])]
            removed_tools = [str(item) for item in details.get("removed_tools", [])]
            if added_tools:
                change_summary.append(f"Required tools added: {', '.join(added_tools)}.")
            elif removed_tools:
                change_summary.append(f"Required tools removed: {', '.join(removed_tools)}.")
            else:
                change_summary.append("Required tool scope is unchanged.")
        elif target_type == "runbook" and constraint.name == "target_surface_drift":
            before = details.get("before")
            after = details.get("after")
            if before == after:
                change_summary.append("Runbook target surface is unchanged.")
            else:
                change_summary.append(f"Runbook target changed from {before} to {after}.")
        elif target_type == "starter_pack" and constraint.name == "scope_expansion":
            added_skills = [str(item) for item in details.get("added_skills", [])]
            added_workflows = [str(item) for item in details.get("added_workflows", [])]
            added_install_items = [str(item) for item in details.get("added_install_items", [])]
            if added_skills or added_workflows or added_install_items:
                segments: list[str] = []
                if added_skills:
                    segments.append(f"skills={', '.join(added_skills)}")
                if added_workflows:
                    segments.append(f"workflows={', '.join(added_workflows)}")
                if added_install_items:
                    segments.append(f"install_items={', '.join(added_install_items)}")
                change_summary.append(f"Starter-pack scope changed: {'; '.join(segments)}.")
            else:
                change_summary.append("Starter-pack install scope is unchanged.")
        elif target_type == "prompt_pack" and constraint.name == "instruction_surface_expansion":
            introduced_tokens = [str(item) for item in details.get("introduced_tokens", [])]
            size_growth = int(details.get("size_growth") or 0)
            if introduced_tokens:
                change_summary.append(
                    f"Prompt candidate introduces privileged tokens: {', '.join(introduced_tokens)}."
                )
            else:
                change_summary.append(f"Prompt size growth stays bounded at {size_growth} chars.")
        elif constraint.name == "preference_diversity_collapse":
            introduced_phrases = [str(item) for item in details.get("introduced_phrases", [])]
            if introduced_phrases:
                change_summary.append(
                    f"Preference-diversity collapse phrases introduced: {', '.join(introduced_phrases)}."
                )
            else:
                change_summary.append("Preference-diversity guardrail is unchanged.")

        if constraint.blocked:
            review_risks.append(
                f"{constraint.name} is blocked: {constraint.summary}"
            )

    if score < 0.9:
        review_risks.append(
            "Trace coverage is partial, so human review should verify the variant actually addresses the stated objective."
        )
    if benchmark_gate.get("canary_required"):
        change_summary.append("Canary rollout remains required before any adoption decision.")
    if benchmark_gate.get("rollback_ready_required"):
        change_summary.append("Rollback-ready receipts must remain attached before promotion.")
    if benchmark_gate.get("diversity_guard_state") == "single_signal_watch":
        review_risks.append(
            "Preference-diversity signal is narrow, so review should check for overfitting to a single observation."
        )
    if not review_risks:
        review_risks.append(
            "No blocked guardrails fired, but human review is still required before merge."
        )
    if not change_summary:
        change_summary.append("Variant stays within the existing declared surface.")
    return tuple(change_summary), tuple(review_risks)


def _build_pr_draft(
    target_type: EvolutionTargetType,
    *,
    source_name: str,
    candidate_name: str,
    objective: str,
    review_risks: tuple[str, ...],
) -> dict[str, str]:
    scope = objective.strip() or f"Governed {target_type.replace('_', ' ')} evolution"
    risk_block = ""
    if review_risks:
        risk_block = (
            "\n## Review risks\n"
            + "\n".join(f"- {item}" for item in review_risks[:4])
            + "\n"
        )
    return {
        "title": f"Review {candidate_name}",
        "body": (
            f"## Summary\n"
            f"Review the governed {target_type.replace('_', ' ')} variant for `{source_name}`.\n\n"
            f"## Why\n"
            f"{scope}\n\n"
            f"{risk_block}"
            "## Review checklist\n"
            "- verify the eval score and constraint receipt\n"
            "- verify no trust-boundary or approval-surface expansion slipped in\n"
            "- decide whether to keep, revise, or discard the candidate\n"
        ),
    }


def evolution_benchmark_gate_policy() -> dict[str, Any]:
    return {
        "min_review_ready_score": 0.7,
        "min_strong_score": 0.9,
        "min_preference_signal_count": 2,
        "requires_human_review": True,
        "requires_canary_rollout": True,
        "requires_rollback_ready_receipt": True,
        "blocks_on_constraint_failure": True,
        "adoption_policy": "saved_review_candidates_remain_canary_only_until_reviewed_promotion",
        "rollback_policy": "candidate_receipt_and_source_baseline_required_before_promotion",
        "required_benchmark_suites": [],
        "proof_contract": "review_receipts_only",
    }


def _benchmark_gate_payload(
    *,
    constraints: tuple[EvolutionConstraint, ...],
    blocked: bool,
    score: float,
    observations: tuple[str, ...],
) -> dict[str, Any]:
    policy = evolution_benchmark_gate_policy()
    blocked_constraints = [item.name for item in constraints if item.blocked]
    preference_collapse = "preference_diversity_collapse" in blocked_constraints
    preference_signal_count = len(observations)
    has_diverse_signal = preference_signal_count >= int(policy["min_preference_signal_count"])
    if blocked:
        rollout_state = "blocked"
        regression_gate = "blocked"
        acceptance_state = "blocked"
    elif score >= float(policy["min_strong_score"]):
        rollout_state = "review_ready"
        regression_gate = "pass"
        acceptance_state = "ready_for_canary" if has_diverse_signal else "held_for_canary"
    elif score >= float(policy["min_review_ready_score"]):
        rollout_state = "guarded_review"
        regression_gate = "warn"
        acceptance_state = "held_for_canary"
    else:
        rollout_state = "weak"
        regression_gate = "warn"
        acceptance_state = "held_back"
    diversity_guard_state = (
        "blocked_preference_collapse"
        if preference_collapse
        else "multi_signal_preserved"
        if has_diverse_signal
        else "single_signal_watch"
    )
    return {
        "rollout_state": rollout_state,
        "regression_gate": regression_gate,
        "acceptance_state": acceptance_state,
        "diversity_guard_state": diversity_guard_state,
        "preference_signal_count": preference_signal_count,
        "requires_human_review": bool(policy["requires_human_review"]),
        "canary_required": not blocked and bool(policy["requires_canary_rollout"]),
        "rollback_ready_required": bool(policy["requires_rollback_ready_receipt"]),
        "rollback_ready": False,
        "safety_receipt_state": "candidate_only",
        "adoption_policy": str(policy["adoption_policy"]),
        "rollback_policy": str(policy["rollback_policy"]),
        "required_benchmark_suites": list(policy["required_benchmark_suites"]),
        "blocked_constraints": blocked_constraints,
        "proof_contract": str(policy["proof_contract"]),
        "receipt_surfaces": [
            "/api/evolution/validate",
            "/api/evolution/proposals",
            "/api/operator/benchmark-proof",
            "/api/operator/governed-improvement-benchmark",
        ],
    }


def _safe_receipt_payload(receipt: EvolutionReceipt) -> dict[str, Any]:
    """Return a metadata-only durable receipt.

    The operator response retains the existing detailed validation contract,
    while the durable receipt and benchmark readback must not become a second
    copy of arbitrary candidate input, objectives, observations, or paths.
    """
    payload = receipt.to_dict()
    benchmark_gate = payload.get("benchmark_gate")
    saved_path_reference = _safe_artifact_reference(receipt.saved_path or receipt.candidate_handle)
    receipt_path_reference = _safe_artifact_reference(receipt.receipt_path or receipt.receipt_handle)
    safe_gate = {
        key: benchmark_gate[key]
        for key in (
            "rollout_state",
            "regression_gate",
            "acceptance_state",
            "diversity_guard_state",
            "preference_signal_count",
            "requires_human_review",
            "canary_required",
            "rollback_ready_required",
            "rollback_ready",
            "safety_receipt_state",
            "adoption_policy",
            "rollback_policy",
            "required_benchmark_suites",
            "blocked_constraints",
            "proof_contract",
            "receipt_surfaces",
        )
        if isinstance(benchmark_gate, dict) and key in benchmark_gate
    }
    if saved_path_reference:
        safe_gate["saved_candidate_path"] = saved_path_reference
    if receipt_path_reference:
        safe_gate["receipt_path"] = receipt_path_reference
    lineage = {
        "proposal_id": str(receipt.proposal_id or ""),
        "source_content_digest": str(receipt.source_content_digest or ""),
        "source_version": str(receipt.source_version or receipt.source_content_digest or ""),
        "candidate_content_digest": str(receipt.candidate_content_digest or ""),
        "candidate_artifact_digest": str(receipt.candidate_artifact_digest or ""),
        "candidate_handle": saved_path_reference,
        "receipt_handle": receipt_path_reference,
    }
    safe_gate.update({key: value for key, value in lineage.items() if value})
    return {
        "target_type": receipt.target_type,
        **lineage,
        "lineage": lineage,
        "source_name_digest": _digest_metadata(receipt.source_name),
        # Candidate names are generated from the registered baseline asset;
        # strip control characters before retaining this stable receipt label.
        "candidate_name": re.sub(r"[\x00-\x1f\x7f]", "-", str(receipt.candidate_name))[:160],
        "candidate_name_digest": _digest_metadata(receipt.candidate_name),
        "candidate_file_name_digest": _digest_metadata(receipt.candidate_file_name),
        "source_path_digest": _digest_metadata(receipt.source_path),
        "saved_path": saved_path_reference,
        "receipt_path": receipt_path_reference,
        "valid": bool(receipt.valid),
        "blocked": bool(receipt.blocked),
        "score": receipt.score,
        "quality_state": receipt.quality_state,
        "constraints": [
            {
                "name": item.get("name"),
                "status": item.get("status"),
                "blocked": bool(item.get("blocked")),
            }
            for item in payload.get("constraints", [])
            if isinstance(item, dict)
        ],
        "evals": [
            {
                "name": item.get("name"),
                "passed": bool(item.get("passed")),
                "score": item.get("score"),
            }
            for item in payload.get("evals", [])
            if isinstance(item, dict)
        ],
        "change_summary": ["Candidate content withheld from the durable receipt."],
        "review_risks": ["Human review remains required before promotion."],
        "benchmark_gate": safe_gate,
        "pr_draft": {
            "title": "Governed evolution review candidate",
            "body": "Candidate content and operator-provided rationale are withheld from this receipt.",
        },
    }


def _digest_metadata(value: object) -> str:
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()


def _safe_artifact_reference(value: str | None, *, package_root: Path | None = None) -> str:
    """Return a package-relative artifact handle without host path details.

    Stored receipts may contain either a legacy absolute path or the current
    package-relative handle.  Resolve both against the managed package and
    return a neutral marker for anything outside it.
    """
    if not value:
        return ""
    raw_value = str(value).strip()
    if not raw_value:
        return ""
    package_root = (package_root or workspace_capability_package_root()).resolve()
    try:
        windows_path = PureWindowsPath(raw_value)
        if windows_path.is_absolute() or bool(windows_path.drive):
            return "artifact"
        raw_path = Path(raw_value)
        resolved = (
            raw_path.resolve()
            if raw_path.is_absolute()
            else (package_root / raw_path).resolve()
        )
        return resolved.relative_to(package_root).as_posix()
    except (OSError, RuntimeError, ValueError):
        return "artifact"


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sha256_text(value: str) -> str:
    return _sha256_bytes(value.encode("utf-8"))


def _sha256_artifact(path: str | Path) -> str:
    """Hash a managed artifact after writing it, with containment enforced."""
    resolved_path = _validate_evolution_path_containment(Path(path)).resolve()
    return _sha256_bytes(resolved_path.read_bytes())


def _safe_lineage_handle(value: str | None) -> str:
    try:
        return _safe_artifact_reference(value)
    except Exception:
        return "artifact" if value else ""


def _evolution_lineage_payload(
    receipt: EvolutionReceipt,
    *,
    saved_path: str | None = None,
    receipt_path: str | None = None,
    candidate_artifact_digest: str | None = None,
) -> dict[str, str]:
    """Expose only stable lineage fields for audit and persistence failures."""
    return {
        "proposal_id": str(receipt.proposal_id or ""),
        "source_content_digest": str(receipt.source_content_digest or ""),
        "source_version": str(receipt.source_version or receipt.source_content_digest or ""),
        "candidate_content_digest": str(receipt.candidate_content_digest or ""),
        "candidate_artifact_digest": str(
            candidate_artifact_digest or receipt.candidate_artifact_digest or receipt.candidate_content_digest or ""
        ),
        "candidate_handle": _safe_lineage_handle(saved_path or receipt.candidate_handle),
        "receipt_handle": _safe_lineage_handle(receipt_path or receipt.receipt_handle),
    }


def _new_proposal_id() -> str:
    return uuid.uuid4().hex


def _write_receipt(candidate_file_name: str, receipt: EvolutionReceipt) -> str:
    candidate_file_name = validate_evolution_file_name(candidate_file_name)
    target = _receipt_path(receipt.target_type, candidate_file_name)
    receipts_dir = target.parent
    receipts_dir.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(_safe_receipt_payload(receipt), indent=2, sort_keys=True) + "\n"
    try:
        descriptor = os.open(
            target,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
    except FileExistsError as exc:
        raise ValueError(EVOLUTION_FILE_NAME_ERROR) from exc
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
    except Exception:
        target.unlink(missing_ok=True)
        raise
    return str(target)


def _evolution_artifact_snapshot(
    target_type: EvolutionTargetType,
    *,
    candidate_file_name: str,
) -> tuple[tuple[Path, bool, bytes | None], ...]:
    candidate_file_name = validate_evolution_file_name(candidate_file_name)
    package_root = workspace_capability_package_root()
    candidate_path = _candidate_path(target_type, candidate_file_name)
    receipt_path = _receipt_path(target_type, candidate_file_name)
    # Keep the legacy receipt location in the rollback set so a partially
    # written older worker or test double cannot leave sensitive data behind.
    legacy_receipt_path = package_root / "evolution" / "receipts" / f"{Path(candidate_file_name).stem}.json"
    # Candidate writes are intentionally inert and never mutate the manifest;
    # restoring a manifest snapshot could clobber an unrelated operator change.
    for path in (candidate_path, receipt_path, legacy_receipt_path):
        _validate_evolution_path_containment(path)
    snapshot: list[tuple[Path, bool, bytes | None]] = []
    for path in (candidate_path, receipt_path, legacy_receipt_path):
        snapshot.append((path, path.exists(), path.read_bytes() if path.exists() else None))
    return tuple(snapshot)


def _restore_evolution_artifacts(snapshot: tuple[tuple[Path, bool, bytes | None], ...]) -> None:
    for path, existed, content in snapshot:
        if existed:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content or b"")
        else:
            path.unlink(missing_ok=True)


def _safe_lineage_digest(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    candidate = value.strip().lower()
    return candidate if _LINEAGE_DIGEST_RE.fullmatch(candidate) else ""


def _safe_lineage_identifier(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    candidate = value.strip()
    return candidate if _LINEAGE_ID_RE.fullmatch(candidate) else ""


def _lineage_value(payload: dict[str, Any], lineage: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = payload.get(key)
        if value not in (None, ""):
            return value
        value = lineage.get(key)
        if value not in (None, ""):
            return value
    return None


def _safe_lineage_reference(value: Any, *, package_root: Path) -> str:
    if not value:
        return ""
    try:
        reference = _safe_artifact_reference(value, package_root=package_root)
    except Exception:
        return "artifact"
    if (
        not reference
        or len(reference) > 160
        or any(ord(character) < 32 or ord(character) == 127 for character in reference)
    ):
        return "artifact"
    return reference


def _safe_lineage_from_receipt_payload(
    receipt_payload: dict[str, Any],
    *,
    package_root: Path,
) -> dict[str, str]:
    raw_lineage = receipt_payload.get("lineage")
    lineage = raw_lineage if isinstance(raw_lineage, dict) else {}
    proposal_id = _safe_lineage_identifier(_lineage_value(receipt_payload, lineage, "proposal_id"))
    source_content_digest = _safe_lineage_digest(
        _lineage_value(receipt_payload, lineage, "source_content_digest")
    )
    source_version = _safe_lineage_digest(
        _lineage_value(receipt_payload, lineage, "source_version")
    ) or source_content_digest
    candidate_content_digest = _safe_lineage_digest(
        _lineage_value(receipt_payload, lineage, "candidate_content_digest")
    )
    candidate_artifact_digest = _safe_lineage_digest(
        _lineage_value(receipt_payload, lineage, "candidate_artifact_digest")
    )
    candidate_handle = _safe_lineage_reference(
        _lineage_value(receipt_payload, lineage, "candidate_handle", "saved_path"),
        package_root=package_root,
    )
    receipt_handle = _safe_lineage_reference(
        _lineage_value(receipt_payload, lineage, "receipt_handle", "receipt_path"),
        package_root=package_root,
    )
    result = {
        "proposal_id": proposal_id,
        "source_content_digest": source_content_digest,
        "source_version": source_version,
        "candidate_content_digest": candidate_content_digest,
        "candidate_artifact_digest": candidate_artifact_digest,
        "candidate_handle": candidate_handle,
        "receipt_handle": receipt_handle,
    }
    return {key: value for key, value in result.items() if value}


def _proposal_artifact_metadata(
    proposal: dict[str, Any],
    *,
    package_root: Path,
) -> tuple[str, str, Path, Path, dict[str, Any]] | None:
    raw_receipt = proposal.get("receipt") if isinstance(proposal, dict) else None
    if not isinstance(raw_receipt, dict):
        return None
    target_type = raw_receipt.get("target_type") or proposal.get("target_type")
    candidate_file_name = raw_receipt.get("candidate_file_name")
    if target_type not in {"skill", "runbook", "starter_pack", "prompt_pack"}:
        return None
    if not isinstance(candidate_file_name, str):
        return None
    try:
        candidate_file_name = validate_evolution_file_name(candidate_file_name)
        if not is_evolution_candidate_file_name(candidate_file_name):
            return None
        candidate_path = _candidate_path(target_type, candidate_file_name)
        receipt_path = _receipt_path(target_type, candidate_file_name)
    except (KeyError, OSError, RuntimeError, ValueError):
        return None
    return target_type, candidate_file_name, candidate_path, receipt_path, raw_receipt


def rollback_evolution_proposal(proposal: dict[str, Any]) -> bool:
    """Remove only artifacts owned by a saved proposal after a final fence.

    The operation deliberately skips authority checks: it is used to clean up
    an already-persisted candidate after the operator session has been revoked.
    Destination locking and lineage verification prevent it from deleting a
    candidate or receipt that no longer belongs to this proposal.
    """
    raw_receipt = proposal.get("receipt") if isinstance(proposal, dict) else None
    if not isinstance(raw_receipt, dict):
        return True
    package_root = workspace_capability_package_root().resolve()
    metadata = _proposal_artifact_metadata(proposal, package_root=package_root)
    if metadata is None:
        return not bool(
            raw_receipt.get("saved_path")
            or raw_receipt.get("receipt_path")
            or raw_receipt.get("candidate_handle")
            or raw_receipt.get("receipt_handle")
        )
    target_type, candidate_file_name, candidate_path, receipt_path, receipt_payload = metadata
    with _evolution_target_write_lock(target_type, candidate_file_name):
        try:
            candidate_exists = candidate_path.exists()
            receipt_exists = receipt_path.exists()
            candidate_name_exists = _case_insensitive_path_exists(candidate_path)
            receipt_name_exists = _case_insensitive_path_exists(receipt_path)
            if (candidate_name_exists and not candidate_exists) or (receipt_name_exists and not receipt_exists):
                return False
            if not candidate_exists and not receipt_exists:
                return True

            relative_candidate = candidate_path.resolve().relative_to(package_root).as_posix()
            relative_receipt = receipt_path.resolve().relative_to(package_root).as_posix()
            lineage = _safe_lineage_from_receipt_payload(receipt_payload, package_root=package_root)
            candidate_handle = lineage.get("candidate_handle", "")
            receipt_handle = lineage.get("receipt_handle", "")
            expected_digest = lineage.get("candidate_artifact_digest", "")
            if (
                not lineage.get("proposal_id")
                or not expected_digest
                or candidate_handle != relative_candidate
                or receipt_handle != relative_receipt
            ):
                return False

            if candidate_exists:
                if candidate_path.is_symlink() or not candidate_path.is_file():
                    return False
                if _sha256_artifact(candidate_path) != expected_digest:
                    return False

            if receipt_exists:
                if receipt_path.is_symlink() or not receipt_path.is_file():
                    return False
                try:
                    stored_payload = json.loads(receipt_path.read_text(encoding="utf-8"))
                except Exception:
                    return False
                if not isinstance(stored_payload, dict):
                    return False
                stored_lineage = _safe_lineage_from_receipt_payload(
                    stored_payload,
                    package_root=package_root,
                )
                if (
                    stored_lineage.get("proposal_id") != lineage.get("proposal_id")
                    or stored_lineage.get("candidate_artifact_digest") != expected_digest
                    or stored_lineage.get("candidate_handle") != relative_candidate
                    or stored_lineage.get("receipt_handle") != relative_receipt
                ):
                    return False

            try:
                if candidate_exists:
                    candidate_path.unlink()
                if receipt_exists:
                    receipt_path.unlink()
            except OSError:
                return False
            return True
        except (OSError, RuntimeError, ValueError):
            return False


def write_evolution_recovery_receipt(proposal: dict[str, Any]) -> str | None:
    """Persist a redacted durable recovery marker when cleanup cannot verify ownership."""
    raw_receipt = proposal.get("receipt") if isinstance(proposal, dict) else None
    if not isinstance(raw_receipt, dict):
        return None
    package_root = workspace_capability_package_root().resolve()
    lineage = _safe_lineage_from_receipt_payload(raw_receipt, package_root=package_root)
    recovery_id = lineage.get("proposal_id") or uuid.uuid4().hex
    recovery_dir = package_root / "evolution" / "receipts" / "recovery"
    recovery_dir.mkdir(parents=True, exist_ok=True)
    recovery_path = recovery_dir / f"{recovery_id}-{uuid.uuid4().hex}.json"
    recovery_handle = _safe_artifact_reference(recovery_path, package_root=package_root)
    payload: dict[str, Any] = {
        "status": "recovery_required",
        "reason": _EVOLUTION_RECOVERY_REASON,
        "target_type": raw_receipt.get("target_type")
        if raw_receipt.get("target_type") in {"skill", "runbook", "starter_pack", "prompt_pack"}
        else "unknown",
        **lineage,
        "lineage": lineage,
        "recovery_receipt_handle": recovery_handle,
    }
    candidate_file_name = raw_receipt.get("candidate_file_name")
    if isinstance(candidate_file_name, str):
        try:
            candidate_file_name = validate_evolution_file_name(candidate_file_name)
            if is_evolution_candidate_file_name(candidate_file_name):
                payload["candidate_file_name"] = candidate_file_name
        except ValueError:
            pass
    descriptor = os.open(
        recovery_path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        0o600,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    except Exception:
        recovery_path.unlink(missing_ok=True)
        raise
    return recovery_handle


def _save_candidate(target_type: EvolutionTargetType, *, file_name: str, content: str) -> str:
    file_name = validate_evolution_file_name(file_name)
    # Keep the familiar contribution layout for operator receipts, but do not
    # register the file in the active manifest.  A review candidate therefore
    # remains inert until a separately approved promotion copies it into a
    # manifest-backed contribution.
    candidate_path = _candidate_path(target_type, file_name)
    candidate_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(
            candidate_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
    except FileExistsError as exc:
        raise ValueError(EVOLUTION_FILE_NAME_ERROR) from exc
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
    except Exception:
        candidate_path.unlink(missing_ok=True)
        raise
    return str(candidate_path)


def evaluate_candidate(
    target_type: EvolutionTargetType,
    *,
    source_path: str,
    candidate_content: str,
    objective: str = "",
    observations: list[str] | None = None,
    candidate_file_name: str | None = None,
    proposal_id: str | None = None,
) -> EvolutionReceipt:
    _check_evolution_boundary()
    resolved_source = _resolve_registered_target_path(target_type, source_path)
    candidate_file_name = _candidate_file_name_for_target(
        target_type,
        source_path=resolved_source,
        requested_file_name=candidate_file_name,
    )
    source_bytes = resolved_source.read_bytes()
    base_content = source_bytes.decode("utf-8")
    source_content_digest = _sha256_bytes(source_bytes)
    candidate_content_digest = _sha256_text(candidate_content)
    proposal_id = str(proposal_id or "").strip() or _new_proposal_id()
    objective_text = str(objective or "").strip()
    normalized_observations = _normalize_observations(observations)
    source_metadata = _validate_target(target_type, content=base_content, path=str(resolved_source))
    candidate_metadata = _validate_target(
        target_type,
        content=candidate_content,
        path=str(resolved_source.with_name(candidate_file_name)),
    )
    constraints = _evaluate_constraints(
        target_type,
        base_content=base_content,
        candidate_content=candidate_content,
        source_path=str(resolved_source),
    )
    coverage = _trace_coverage_score(candidate_content, objective=objective_text, observations=normalized_observations)
    changed = 1.0 if candidate_content.strip() != base_content.strip() else 0.0
    score = round((0.45 * 1.0) + (0.4 * coverage) + (0.15 * changed), 3)
    blocked = any(item.blocked for item in constraints)
    benchmark_gate = _benchmark_gate_payload(
        constraints=constraints,
        blocked=blocked,
        score=score,
        observations=normalized_observations,
    )
    change_summary, review_risks = _review_lines_from_constraints(
        target_type,
        constraints=constraints,
        score=score,
        benchmark_gate=benchmark_gate,
    )
    receipt = EvolutionReceipt(
        target_type=target_type,
        source_path=str(resolved_source),
        source_name=str(source_metadata.get("name") or source_metadata.get("title") or resolved_source.stem),
        candidate_name=str(candidate_metadata.get("name") or candidate_metadata.get("title") or resolved_source.stem),
        candidate_file_name=candidate_file_name,
        valid=True,
        blocked=blocked,
        score=score,
        quality_state=_quality_state(valid=True, blocked=blocked, score=score),
        objective=objective_text,
        observations=normalized_observations,
        constraints=constraints,
        evals=(
            {"name": "structural_validity", "passed": True, "score": 1.0},
            {"name": "trace_coverage", "passed": coverage >= 0.6 or not normalized_observations, "score": round(coverage, 3)},
            {"name": "candidate_diff_present", "passed": bool(changed), "score": changed},
        ),
        change_summary=change_summary,
        review_risks=review_risks,
        benchmark_gate=benchmark_gate,
        pr_draft=_build_pr_draft(
            target_type,
            source_name=str(source_metadata.get("name") or source_metadata.get("title") or resolved_source.stem),
            candidate_name=str(candidate_metadata.get("name") or candidate_metadata.get("title") or resolved_source.stem),
            objective=objective_text,
            review_risks=review_risks,
        ),
        proposal_id=proposal_id,
        source_content_digest=source_content_digest,
        candidate_content_digest=candidate_content_digest,
        # The candidate artifact is a UTF-8 file written from this exact
        # content.  create_evolution_proposal verifies the on-disk digest
        # again after the O_EXCL write before persisting the receipt.
        candidate_artifact_digest=candidate_content_digest,
        source_version=source_content_digest,
    )
    return receipt


def generate_candidate_content(
    target_type: EvolutionTargetType,
    *,
    source_path: str,
    objective: str = "",
    observations: list[str] | None = None,
) -> tuple[str, str]:
    resolved_source = _resolve_registered_target_path(target_type, source_path)
    content = resolved_source.read_text(encoding="utf-8")
    normalized_observations = _normalize_observations(observations)
    if target_type == "skill":
        return _generate_skill_candidate(content, objective=objective.strip(), observations=normalized_observations)
    if target_type == "runbook":
        return _generate_runbook_candidate(content, objective=objective.strip(), observations=normalized_observations)
    if target_type == "starter_pack":
        return _generate_starter_pack_candidate(content, objective=objective.strip(), observations=normalized_observations)
    return _generate_prompt_pack_candidate(content, objective=objective.strip(), observations=normalized_observations)


def create_evolution_proposal(
    target_type: EvolutionTargetType,
    *,
    source_path: str,
    objective: str = "",
    observations: list[str] | None = None,
    file_name: str | None = None,
    authority_check: EvolutionAuthorityCheck | None = None,
) -> dict[str, Any]:
    _check_evolution_boundary(authority_check)
    resolved_source = _resolve_registered_target_path(target_type, source_path)
    proposal_id = _new_proposal_id()
    candidate_file_name = _candidate_file_name_for_target(
        target_type,
        source_path=resolved_source,
        requested_file_name=file_name,
    )
    with _evolution_target_write_lock(target_type, candidate_file_name):
        _check_evolution_boundary(authority_check)
        _assert_review_candidate_destination_available(
            target_type,
            source_path=resolved_source,
            file_name=candidate_file_name,
        )
        _check_evolution_boundary(authority_check)
        source_digest_before_generation = _sha256_bytes(resolved_source.read_bytes())
        _check_evolution_boundary(authority_check)
        candidate_name, candidate_content = generate_candidate_content(
            target_type,
            source_path=str(resolved_source),
            objective=objective,
            observations=observations,
        )
        _check_evolution_boundary(authority_check)
        receipt = evaluate_candidate(
            target_type,
            source_path=str(resolved_source),
            candidate_content=candidate_content,
            objective=objective,
            observations=observations,
            candidate_file_name=candidate_file_name,
            proposal_id=proposal_id,
        )
        _check_evolution_boundary(authority_check)
        if receipt.source_content_digest and receipt.source_content_digest != source_digest_before_generation:
            raise ValueError("source content changed during evolution proposal")
        saved_path = None
        receipt_path = None
        if not receipt.blocked and receipt.score >= 0.7:
            _check_evolution_boundary(authority_check)
            if receipt.source_content_digest:
                current_source_digest = _sha256_bytes(resolved_source.read_bytes())
                if current_source_digest != receipt.source_content_digest:
                    raise ValueError("source content changed during evolution proposal")
            _check_evolution_boundary(authority_check)
            snapshot = _evolution_artifact_snapshot(target_type, candidate_file_name=candidate_file_name)
            artifact_written = False
            candidate_artifact_digest = ""
            receipt_for_error = receipt
            try:
                _check_evolution_boundary(authority_check)
                saved_path = _save_candidate(target_type, file_name=candidate_file_name, content=candidate_content)
                artifact_written = True
                _check_evolution_boundary(authority_check)
                candidate_artifact_digest = _sha256_artifact(saved_path)
                _check_evolution_boundary(authority_check)
                expected_candidate_digest = receipt.candidate_content_digest or _sha256_text(candidate_content)
                if candidate_artifact_digest != expected_candidate_digest:
                    raise ValueError("candidate artifact digest did not match evaluated content")
                receipt_path = str(_receipt_path(target_type, candidate_file_name))
                updated_gate = dict(receipt.benchmark_gate)
                updated_gate["rollback_ready"] = True
                updated_gate["safety_receipt_state"] = "candidate_and_receipt_written"
                updated_gate["saved_candidate_path"] = saved_path
                updated_gate["receipt_path"] = receipt_path
                receipt = replace(
                    receipt,
                    saved_path=saved_path,
                    benchmark_gate=updated_gate,
                    receipt_path=receipt_path,
                    proposal_id=proposal_id,
                    candidate_content_digest=expected_candidate_digest,
                    candidate_artifact_digest=candidate_artifact_digest,
                    candidate_handle=_safe_artifact_reference(saved_path),
                    receipt_handle=_safe_artifact_reference(receipt_path),
                )
                receipt_for_error = receipt
                _check_evolution_boundary(authority_check)
                _write_receipt(candidate_file_name, receipt)
                _check_evolution_boundary(authority_check)
            except Exception as exc:
                rollback_error = None
                try:
                    _restore_evolution_artifacts(snapshot)
                except Exception as restore_exc:
                    rollback_error = restore_exc
                if artifact_written or saved_path or receipt_path:
                    lineage = _evolution_lineage_payload(
                        receipt_for_error,
                        saved_path=saved_path,
                        receipt_path=receipt_path,
                        candidate_artifact_digest=candidate_artifact_digest,
                    )
                    setattr(exc, "evolution_lineage", lineage)
                    setattr(exc, "artifacts_written", bool(artifact_written or saved_path or receipt_path))
                    setattr(exc, "rollback_failed", rollback_error is not None)
                    setattr(exc, "target_type", target_type)
                    setattr(exc, "candidate_file_name", candidate_file_name)
                    if isinstance(exc, RuntimeRevokedError):
                        raise
                    raise EvolutionPersistenceError(
                        "Evolution artifact persistence failed",
                        lineage=lineage,
                        artifacts_written=bool(artifact_written or saved_path or receipt_path),
                        rollback_failed=rollback_error is not None,
                        target_type=target_type,
                        candidate_file_name=candidate_file_name,
                    ) from (rollback_error or exc)
                if rollback_error is not None:
                    raise rollback_error from exc
                raise
    return {
        "status": "saved" if saved_path else "blocked",
        "candidate_name": candidate_name,
        "candidate_content": candidate_content,
        "receipt": receipt.to_dict(),
    }


_DREAMING_DRAFT_TARGET_TYPES = frozenset({"skill", "runbook", "prompt_pack"})
_DREAMING_DRAFT_DIR_NAME = "drafts"


def create_dreaming_evolution_draft(
    *,
    target_type: str,
    objective: str,
    rationale: str,
    episode_id: str,
    suggestion_digest: str,
    owner_principal_id: str,
    owner_session_id: str,
    authority_check: EvolutionAuthorityCheck | None = None,
) -> dict[str, str]:
    """Persist an inert, operator-review-required Dreaming draft outside active asset dirs."""
    _check_evolution_boundary(authority_check)
    normalized_target = str(target_type or "").strip().lower()
    if normalized_target not in _DREAMING_DRAFT_TARGET_TYPES:
        raise ValueError("suggestion_target_type_invalid")
    package_root = workspace_capability_package_root()
    if package_root.exists():
        reject_symlink_entries(package_root)
    proposal_id = _new_proposal_id()
    draft_dir = _validate_evolution_path_containment(
        package_root / "evolution" / _DREAMING_DRAFT_DIR_NAME / normalized_target
    )
    draft_path = _validate_evolution_path_containment(draft_dir / f"{proposal_id}.json")
    payload = {
        "schema_version": "dreaming_evolution_draft.v1",
        "proposal_id": proposal_id,
        "status": "draft_review_required",
        "auto_activated": False,
        "source": "memory_dreaming",
        "episode_id": episode_id,
        "suggestion_digest": suggestion_digest,
        "owner_principal_id": owner_principal_id,
        "owner_session_id": owner_session_id,
        "target_type": normalized_target,
        "objective": objective,
        "rationale": rationale,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    encoded = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    draft_dir.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(draft_dir),
            prefix=f".{proposal_id}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, draft_path)
        tmp_path = None
        _check_evolution_boundary(authority_check)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        draft_path.unlink(missing_ok=True)
        raise
    return {
        "proposal_id": proposal_id,
        "draft_handle": f"evolution/{_DREAMING_DRAFT_DIR_NAME}/{normalized_target}/{proposal_id}.json",
    }


def remove_dreaming_evolution_draft(draft_handle: str) -> None:
    """Remove an inert Dreaming draft file after a DB rollback/race conflict."""
    normalized = str(draft_handle or "").strip()
    prefix = f"evolution/{_DREAMING_DRAFT_DIR_NAME}/"
    if not normalized.startswith(prefix):
        return
    parts = Path(normalized).parts
    if (
        any(part in {".", ".."} for part in parts)
        or len(parts) != 4
        or parts[2] not in _DREAMING_DRAFT_TARGET_TYPES
        or not parts[3].endswith(".json")
    ):
        return
    package_root = workspace_capability_package_root()
    draft_path = _validate_evolution_path_containment(package_root / normalized)
    if draft_path.is_file() and not draft_path.is_symlink():
        draft_path.unlink(missing_ok=True)


def list_evolution_targets() -> list[dict[str, Any]]:
    _ensure_target_catalog_loaded()
    targets: list[dict[str, Any]] = []
    for skill in skill_manager.list_skills():
        targets.append(
            {
                "target_type": "skill",
                "name": skill.get("name"),
                "label": skill.get("name"),
                "description": skill.get("description"),
                "source_path": skill.get("file_path"),
                "extension_id": skill.get("extension_id"),
                "source": skill.get("source"),
            }
        )
    for runbook in runbook_manager.list_runbooks():
        targets.append(
            {
                "target_type": "runbook",
                "name": runbook.get("id"),
                "label": runbook.get("title"),
                "description": runbook.get("summary"),
                "source_path": runbook.get("file_path"),
                "extension_id": runbook.get("extension_id"),
                "source": runbook.get("source"),
            }
        )
    for pack in starter_pack_manager.list_packs():
        targets.append(
            {
                "target_type": "starter_pack",
                "name": pack.get("name"),
                "label": pack.get("label"),
                "description": pack.get("description"),
                "source_path": pack.get("file_path"),
                "extension_id": pack.get("extension_id"),
                "source": pack.get("source"),
            }
        )
    snapshot = ExtensionRegistry(
        manifest_roots=_workspace_manifest_roots(),
        skill_dirs=[],
        workflow_dirs=[],
        mcp_runtime=None,
    ).snapshot()
    for contribution in snapshot.list_contributions("prompt_packs"):
        resolved_path = contribution.metadata.get("resolved_path")
        reference = str(resolved_path) if isinstance(resolved_path, str) and resolved_path else contribution.reference
        metadata = dict(contribution.metadata)
        targets.append(
            {
                "target_type": "prompt_pack",
                "name": metadata.get("name"),
                "label": metadata.get("title") or metadata.get("name"),
                "description": metadata.get("description"),
                "source_path": reference,
                "extension_id": contribution.extension_id,
                "source": contribution.source,
            }
        )
    return sorted(targets, key=lambda item: (str(item["target_type"]), str(item["label"] or item["name"] or "")))


# ─── Trace-to-SKILL.md Reviewed Self-Improvement Loop (#1321) ───────────────

_SKILL_DRAFT_DIR_NAME = "skill_drafts"
_SKILL_DRAFT_SCHEMA_VERSION = "skill_trace_draft.v1"
_SKILL_DRAFT_MAX_BYTES = 128 * 1024
_SKILL_MAX_CONTENT_CHARS = 16_384
SKILL_MAX_IMPORT_BYTES = 64 * 1024
_SKILL_MAX_IMPORT_BYTES = SKILL_MAX_IMPORT_BYTES
_SKILL_MAX_BODY_CHARS = 8_000
_SKILL_MAX_TRACE_STEPS = 32
_SKILL_CONTROL_CHAR_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0d\x0e-\x1f\x7f-\x9f\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]"
)
_SKILL_FILENAME_CONTROL_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]"
)
_SKILL_PERMISSION_RE = re.compile(r"^[a-z][a-z0-9_.:-]{0,63}$")
_ALLOWED_SKILL_FRONTMATTER_KEYS: frozenset[str] = frozenset({
    "name",
    "description",
    "requires",
    "required_permissions",
    "provenance_trace_id",
    "user_invocable",
    "enabled",
})
_ALLOWED_SKILL_REQUIRES_KEYS: frozenset[str] = frozenset({"tools"})
_SECRET_LITERAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bvault:", re.IGNORECASE),
    re.compile(r"vault://", re.IGNORECASE),
    re.compile(r"secret-ref:", re.IGNORECASE),
    re.compile(r"secret://", re.IGNORECASE),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{16,}=*", re.IGNORECASE),
)
_DANGEROUS_TOKEN_BOUNDARIES: Mapping[str, str] = MappingProxyType({
    "secret_ref": "secret_management",
    "get_secret": "secret_read",
    "store_secret": "secret_management",
    "execute_code": "sandbox_execution",
    "run_command": "sandbox_execution",
    "start_process": "container_process_execution",
})


class SkillDraftStatus(StrEnum):
    """Lifecycle states of a trace-derived or imported SKILL.md review draft."""

    PENDING_REVIEW = "pending_review"
    ACTIVATED = "activated"
    REJECTED = "rejected"


class SkillDraftSourceKind(StrEnum):
    """Origin of a pending SKILL.md review draft."""

    TRACE = "trace"
    IMPORT = "import"


class SkillDraftError(ValueError):
    """Typed fail-closed refusal for SKILL.md drafting, review, or activation."""

    def __init__(self, code: str, status_code: int = 422, detail: str | None = None) -> None:
        super().__init__(detail or code)
        self.code = code
        self.status_code = status_code
        self.detail = detail or code


@dataclass(frozen=True)
class TraceStepInput:
    """One completed tool/action step from an operator-approved task trace."""

    tool_name: str
    summary: str
    outcome: str = "succeeded"
    step_number: int = 1


@dataclass(frozen=True)
class SkillDraftRecord:
    """Inert, owner-scoped SKILL.md draft with diff, permissions, and trace provenance."""

    draft_id: str
    skill_name: str
    file_name: str
    description: str
    provenance_trace_id: str
    required_permissions: tuple[str, ...]
    declared_permissions: tuple[str, ...]
    requires_tools: tuple[str, ...]
    elevated_permissions: tuple[str, ...]
    draft_content: str
    existing_content: str
    unified_diff: str
    is_update: bool
    status: SkillDraftStatus
    revision: int
    draft_digest: str
    owner_principal_id: str
    owner_session_id: str
    created_at: str
    updated_at: str
    activated_path: str | None = None
    rejection_reason: str | None = None
    source_kind: SkillDraftSourceKind = SkillDraftSourceKind.TRACE
    scan_findings: tuple[dict[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": _SKILL_DRAFT_SCHEMA_VERSION,
            "draft_id": self.draft_id,
            "skill_name": self.skill_name,
            "file_name": self.file_name,
            "description": self.description,
            "source_kind": self.source_kind.value,
            "provenance_trace_id": self.provenance_trace_id,
            "required_permissions": list(self.required_permissions),
            "declared_permissions": list(self.declared_permissions),
            "requires_tools": list(self.requires_tools),
            "elevated_permissions": list(self.elevated_permissions),
            "scan_findings": [dict(item) for item in self.scan_findings],
            "draft_content": self.draft_content,
            "unified_diff": self.unified_diff,
            "is_update": self.is_update,
            "status": self.status.value,
            "revision": self.revision,
            "draft_digest": self.draft_digest,
            "auto_activated": False,
            "requires_operator_review": self.status is SkillDraftStatus.PENDING_REVIEW,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "activated_path": self.activated_path,
            "rejection_reason": self.rejection_reason,
        }


def _skill_drafts_dir() -> Path:
    package_root = workspace_capability_package_root()
    if package_root.exists():
        reject_symlink_entries(package_root)
    return _validate_evolution_path_containment(package_root / "evolution" / _SKILL_DRAFT_DIR_NAME)


def _skill_draft_path(draft_id: str) -> Path:
    clean_id = _safe_lineage_identifier(draft_id)
    if not clean_id:
        raise SkillDraftError("skill_draft_not_found", 404)
    return _validate_evolution_path_containment(_skill_drafts_dir() / f"{clean_id}.json")


def _validate_skill_file_name_for_activation(file_name: str) -> str:
    candidate = str(file_name or "").strip()
    windows_path = PureWindowsPath(candidate)
    if (
        not candidate
        or candidate.startswith(".")
        or _SKILL_FILENAME_CONTROL_RE.search(candidate)
        or "/" in candidate
        or "\\" in candidate
        or os.path.isabs(candidate)
        or windows_path.is_absolute()
        or bool(windows_path.drive)
        or any(part in {".", ".."} for part in windows_path.parts)
        or Path(candidate).name != candidate
        or not candidate.lower().endswith(".md")
        or is_evolution_candidate_file_name(candidate)
    ):
        raise SkillDraftError("skill_file_name_invalid", 422)
    return candidate


def _normalize_for_security_scan(text: str) -> str:
    """Normalize compatibility glyphs (NFKC) and strip Unicode format/zero-width chars."""
    nfkc = unicodedata.normalize("NFKC", str(text or ""))
    return "".join(ch for ch in nfkc if unicodedata.category(ch) != "Cf")


def find_suspicious_skill_context(content: str) -> list[ContextScanFinding]:
    """Scan normalized SKILL.md content (including fenced blocks) for prompt-injection patterns."""
    normalized = _normalize_for_security_scan(content)
    return scan_text_for_suspicious_context(normalized, include_fenced_blocks=True)


def contains_secret_literal(text: str) -> bool:
    """Detect credentials, API keys, and vault/secret-ref references after NFKC + Cf stripping."""
    normalized = _normalize_for_security_scan(text)
    return any(pattern.search(normalized) is not None for pattern in _SECRET_LITERAL_PATTERNS)


_contains_secret_literal = contains_secret_literal


def _inferred_elevated_permissions_for_skill(
    requires_tools: Sequence[str],
    body_text: str,
) -> set[str]:
    elevated: set[str] = set()
    profile = evaluate_tool_permissions(None, tool_names=list(requires_tools))
    for boundary in profile.get("required_execution_boundaries", ()):
        if str(boundary) in _PRIVILEGED_PROMPT_BOUNDARIES:
            elevated.add(str(boundary))

    lowered_body = _normalize_for_security_scan(body_text).lower()
    for token, boundary in _DANGEROUS_TOKEN_BOUNDARIES.items():
        if re.search(rf"(?<![a-z0-9_]){re.escape(token)}(?![a-z0-9_])", lowered_body):
            elevated.add(boundary)
    for tool_name, metadata in TOOL_METADATA.items():
        tool_boundaries = [
            str(b) for b in metadata.get("execution_boundaries", ()) if str(b) in _PRIVILEGED_PROMPT_BOUNDARIES
        ]
        if not tool_boundaries:
            continue
        if re.search(rf"(?<![a-z0-9_]){re.escape(tool_name.lower())}(?![a-z0-9_])", lowered_body):
            elevated.update(tool_boundaries)
    return elevated


def validate_skill_draft_for_activation(
    content: str,
    *,
    file_name: str,
    expected_declared_permissions: Sequence[str] | None = None,
    required_provenance_trace_id: str | None = None,
) -> dict[str, Any]:
    """Fail-closed validation of a SKILL.md draft before persistence or activation."""
    clean_file_name = _validate_skill_file_name_for_activation(file_name)
    if not isinstance(content, str) or not content.strip():
        raise SkillDraftError("skill_schema_invalid", 422, "Skill content must not be empty")
    if len(content) > _SKILL_MAX_CONTENT_CHARS:
        raise SkillDraftError("skill_content_too_large", 422, "Skill content exceeds maximum length")
    if _SKILL_CONTROL_CHAR_RE.search(content):
        raise SkillDraftError(
            "skill_control_characters_forbidden",
            422,
            "Skill content contains forbidden control or bidirectional override characters",
        )
    if contains_secret_literal(content):
        raise SkillDraftError(
            "skill_secret_literal_forbidden",
            422,
            "Skill content must not contain secret literals or vault references",
        )
    suspicious_findings = find_suspicious_skill_context(content)
    if suspicious_findings:
        summary = "; ".join(
            f"{finding.code}: {finding.description}"
            for finding in suspicious_findings[:3]
        )
        raise SkillDraftError(
            "skill_suspicious_context_blocked",
            422,
            f"Skill content contains suspicious prompt-bearing instructions ({summary})",
        )

    try:
        frontmatter, body = _split_frontmatter(content)
    except ValueError as exc:
        raise SkillDraftError("skill_schema_invalid", 422, str(exc)) from exc

    unknown_keys = sorted(str(key) for key in frontmatter.keys() if key not in _ALLOWED_SKILL_FRONTMATTER_KEYS)
    if unknown_keys:
        raise SkillDraftError(
            "skill_schema_invalid",
            422,
            f"Unknown frontmatter key(s): {', '.join(unknown_keys)}",
        )
    if "requires" in frontmatter:
        raw_requires = frontmatter["requires"]
        if not isinstance(raw_requires, dict):
            raise SkillDraftError("skill_schema_invalid", 422, "requires must be a mapping")
        unknown_req = sorted(str(key) for key in raw_requires.keys() if key not in _ALLOWED_SKILL_REQUIRES_KEYS)
        if unknown_req:
            raise SkillDraftError(
                "skill_schema_invalid",
                422,
                f"Unknown requires key(s): {', '.join(unknown_req)}",
            )
    if "enabled" in frontmatter and type(frontmatter["enabled"]) is not bool:
        raise SkillDraftError("skill_schema_invalid", 422, "enabled must be a boolean")
    if "user_invocable" in frontmatter and type(frontmatter["user_invocable"]) is not bool:
        raise SkillDraftError("skill_schema_invalid", 422, "user_invocable must be a boolean")

    errors: list[dict[str, str]] = []
    parsed_skill = parse_skill_content(content, path=clean_file_name, errors=errors)
    if parsed_skill is None:
        raise SkillDraftError(
            "skill_schema_invalid",
            422,
            errors[0]["message"] if errors else "Skill schema validation failed",
        )
    if not body.strip() or len(body) > _SKILL_MAX_BODY_CHARS:
        raise SkillDraftError("skill_schema_invalid", 422, "Skill body must be non-empty and bounded")

    raw_perms = frontmatter.get("required_permissions", [])
    if not isinstance(raw_perms, list) or not all(isinstance(item, str) for item in raw_perms):
        raise SkillDraftError("skill_schema_invalid", 422, "required_permissions must be a list of strings")
    declared_permissions: list[str] = []
    for item in raw_perms:
        cleaned = item.strip().lower()
        if not cleaned or not _SKILL_PERMISSION_RE.fullmatch(cleaned):
            raise SkillDraftError("skill_schema_invalid", 422, "Invalid permission identifier in frontmatter")
        if cleaned not in declared_permissions:
            declared_permissions.append(cleaned)
    declared_permissions.sort()

    raw_trace_id = frontmatter.get("provenance_trace_id")
    provenance_trace_id = ""
    if raw_trace_id is not None:
        if not isinstance(raw_trace_id, str):
            raise SkillDraftError("skill_schema_invalid", 422, "provenance_trace_id must be a string")
        provenance_trace_id = _safe_lineage_identifier(raw_trace_id)
        if not provenance_trace_id:
            raise SkillDraftError("skill_schema_invalid", 422, "provenance_trace_id must be a safe identifier")
    if required_provenance_trace_id is not None:
        expected_trace = _safe_lineage_identifier(required_provenance_trace_id)
        if not provenance_trace_id or provenance_trace_id != expected_trace:
            raise SkillDraftError(
                "skill_provenance_mismatch",
                422,
                "provenance_trace_id must match the draft trace provenance",
            )

    tool_profile = evaluate_tool_permissions(None, tool_names=list(parsed_skill.requires_tools))
    inferred_elevated = _inferred_elevated_permissions_for_skill(
        parsed_skill.requires_tools,
        f"{parsed_skill.name}\n{parsed_skill.description}\n{body}",
    )
    required_by_tools = set(inferred_elevated)
    if bool(tool_profile.get("requires_network")):
        required_by_tools.add("network")
    undeclared_required = sorted(required_by_tools - set(declared_permissions))
    if undeclared_required:
        raise SkillDraftError(
            "skill_undeclared_elevated_permission",
            422,
            f"Undeclared required/elevated permission(s): {', '.join(undeclared_required)}",
        )
    if expected_declared_permissions is not None:
        expected_set = {str(item).strip().lower() for item in expected_declared_permissions if str(item).strip()}
        guarded_perms = set(_PRIVILEGED_PROMPT_BOUNDARIES) | {"network"}
        added_guarded = sorted((set(declared_permissions) & guarded_perms) - expected_set)
        if added_guarded:
            raise SkillDraftError(
                "skill_undeclared_elevated_permission",
                422,
                f"Edit introduced unreviewed elevated/network permission(s): {', '.join(added_guarded)}",
            )

    pref_constraint = _preference_diversity_constraint("", content)
    if pref_constraint.blocked:
        raise SkillDraftError("skill_preference_collapse_blocked", 422, pref_constraint.summary)

    return {
        "skill_name": parsed_skill.name,
        "description": parsed_skill.description,
        "file_name": clean_file_name,
        "requires_tools": list(parsed_skill.requires_tools),
        "declared_permissions": declared_permissions,
        "elevated_permissions": sorted(set(declared_permissions) & _PRIVILEGED_PROMPT_BOUNDARIES),
        "provenance_trace_id": provenance_trace_id,
    }


def _compute_unified_diff(*, file_name: str, existing_content: str, draft_content: str) -> str:
    existing_lines = existing_content.splitlines()
    draft_lines = draft_content.splitlines()
    diff_lines = list(
        difflib.unified_diff(
            existing_lines,
            draft_lines,
            fromfile=f"a/skills/{file_name}" if existing_content else "/dev/null",
            tofile=f"b/skills/{file_name}",
            lineterm="",
        )
    )
    return "\n".join(diff_lines) + ("\n" if diff_lines else "")


def _is_path_inside_skills_dir(file_path: str | Path) -> bool:
    if not skill_manager._skills_dir:
        return False
    try:
        Path(file_path).resolve().relative_to(Path(skill_manager._skills_dir).resolve())
        return True
    except ValueError:
        return False


def _assert_skill_not_manifest_shadowed(skill_name: str, target_file_name: str) -> None:
    """Fail closed if a skill is manifest-managed or resides outside the writable skills dir."""
    _ensure_target_catalog_loaded()
    existing = skill_manager.get_skill(skill_name)
    if existing is not None:
        if getattr(existing, "source", "legacy") == "manifest":
            raise SkillDraftError(
                "skill_manifest_managed_read_only",
                409,
                "Manifest-managed skills cannot be overwritten or shadowed by trace drafts",
            )
        if existing.file_path and skill_manager._skills_dir and not _is_path_inside_skills_dir(existing.file_path):
            raise SkillDraftError(
                "skill_manifest_managed_read_only",
                409,
                "Skills outside the managed workspace skills directory cannot be shadowed",
            )
    for loaded in skill_manager._skills:
        if getattr(loaded, "source", "legacy") == "manifest" and loaded.file_path:
            if Path(loaded.file_path).name.casefold() == target_file_name.casefold():
                raise SkillDraftError(
                    "skill_manifest_managed_read_only",
                    409,
                    "Target file name collides with a manifest-managed skill",
                )


def _read_existing_skill_content(skill_name: str, file_name: str) -> tuple[str, str]:
    """Return (resolved_file_name, existing_content) if an active writable skill already exists."""
    _assert_skill_not_manifest_shadowed(skill_name, file_name)
    allowed_roots = tuple(
        root
        for root in (skill_manager._skills_dir, *skill_manager._manifest_roots)
        if root
    )
    existing = skill_manager.get_skill(skill_name)
    if existing is not None and existing.file_path:
        path = Path(existing.file_path)
        if path.is_symlink():
            raise SkillDraftError("skill_symlink_forbidden", 422)
        if path.is_file():
            try:
                content, _digest = read_skill_file_safely(
                    str(path),
                    allowed_roots=allowed_roots or None,
                )
            except (OSError, ValueError, UnicodeDecodeError) as exc:
                raise SkillDraftError("skill_existing_unreadable", 422, str(exc)) from exc
            return path.name, content
    if skill_manager._skills_dir:
        direct = Path(skill_manager._skills_dir) / file_name
        if direct.is_symlink():
            raise SkillDraftError("skill_symlink_forbidden", 422)
        if direct.is_file():
            try:
                content, _digest = read_skill_file_safely(
                    str(direct),
                    allowed_roots=allowed_roots or None,
                )
            except (OSError, ValueError, UnicodeDecodeError) as exc:
                raise SkillDraftError("skill_existing_unreadable", 422, str(exc)) from exc
            return direct.name, content
    return file_name, ""


def _write_skill_draft_record(record: SkillDraftRecord) -> Path:
    drafts_dir = _skill_drafts_dir()
    drafts_dir.mkdir(parents=True, exist_ok=True)
    draft_path = _skill_draft_path(record.draft_id)
    if draft_path.is_symlink():
        raise SkillDraftError("skill_symlink_forbidden", 422)
    payload = {
        **record.to_dict(),
        "existing_content": record.existing_content,
        "owner_principal_id": record.owner_principal_id,
        "owner_session_id": record.owner_session_id,
    }
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    tmp_path = drafts_dir / f".{record.draft_id}.{uuid.uuid4().hex}.tmp"
    descriptor = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        descriptor = -1
        if draft_path.is_symlink():
            raise SkillDraftError("skill_symlink_forbidden", 422)
        os.replace(tmp_path, draft_path)
        tmp_path = Path("")
    except Exception:
        if descriptor >= 0:
            os.close(descriptor)
        if str(tmp_path):
            tmp_path.unlink(missing_ok=True)
        raise
    return draft_path


def _load_skill_draft_record(path: Path) -> SkillDraftRecord | None:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, os.O_RDONLY | nofollow)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            total += len(chunk)
            if total > _SKILL_DRAFT_MAX_BYTES:
                return None
            chunks.append(chunk)
        raw_text = b"".join(chunks).decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        os.close(fd)
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or payload.get("schema_version") != _SKILL_DRAFT_SCHEMA_VERSION:
        return None
    try:
        status = SkillDraftStatus(str(payload.get("status") or ""))
    except ValueError:
        return None
    try:
        source_kind = SkillDraftSourceKind(
            str(payload.get("source_kind") or SkillDraftSourceKind.TRACE.value)
        )
    except ValueError:
        return None
    raw_findings = payload.get("scan_findings")
    scan_findings: list[dict[str, str]] = []
    if isinstance(raw_findings, list):
        for item in raw_findings:
            if isinstance(item, dict):
                scan_findings.append(
                    {
                        "code": str(item.get("code") or ""),
                        "description": str(item.get("description") or ""),
                        "excerpt": str(item.get("excerpt") or ""),
                    }
                )
    return SkillDraftRecord(
        draft_id=str(payload.get("draft_id") or path.stem),
        skill_name=str(payload.get("skill_name") or ""),
        file_name=str(payload.get("file_name") or ""),
        description=str(payload.get("description") or ""),
        provenance_trace_id=str(payload.get("provenance_trace_id") or ""),
        required_permissions=tuple(str(x) for x in (payload.get("required_permissions") or [])),
        declared_permissions=tuple(str(x) for x in (payload.get("declared_permissions") or [])),
        requires_tools=tuple(str(x) for x in (payload.get("requires_tools") or [])),
        elevated_permissions=tuple(str(x) for x in (payload.get("elevated_permissions") or [])),
        draft_content=str(payload.get("draft_content") or ""),
        existing_content=str(payload.get("existing_content") or ""),
        unified_diff=str(payload.get("unified_diff") or ""),
        is_update=bool(payload.get("is_update", False)),
        status=status,
        revision=int(payload.get("revision") or 1),
        draft_digest=str(payload.get("draft_digest") or ""),
        owner_principal_id=str(payload.get("owner_principal_id") or ""),
        owner_session_id=str(payload.get("owner_session_id") or ""),
        created_at=str(payload.get("created_at") or ""),
        updated_at=str(payload.get("updated_at") or ""),
        activated_path=str(payload["activated_path"]) if payload.get("activated_path") else None,
        rejection_reason=str(payload["rejection_reason"]) if payload.get("rejection_reason") else None,
        source_kind=source_kind,
        scan_findings=tuple(scan_findings),
    )


def import_skill_draft(
    *,
    content: str,
    file_name: str | None = None,
    authority_check: EvolutionAuthorityCheck | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """Stage pasted/uploaded SKILL.md content inertly as a PENDING_REVIEW draft (never auto-activated)."""
    principal = require_evolution_operator_authority()
    _check_evolution_boundary(authority_check)

    if not isinstance(content, str) or not content.strip():
        raise SkillDraftError("skill_schema_invalid", 422, "Skill content must not be empty")
    if len(content.encode("utf-8")) > SKILL_MAX_IMPORT_BYTES:
        raise SkillDraftError("skill_content_too_large", 422, "Skill content exceeds maximum byte size")

    if file_name is not None and str(file_name).strip():
        initial_file_name = _validate_skill_file_name_for_activation(file_name)
    else:
        parsed_preview = parse_skill_content(content, path="<import>")
        default_stem = _slugify(parsed_preview.name) if parsed_preview is not None else "imported-skill"
        initial_file_name = _validate_skill_file_name_for_activation(f"{default_stem}.md")

    validated = validate_skill_draft_for_activation(
        content,
        file_name=initial_file_name,
        required_provenance_trace_id=None,
    )
    resolved_file_name, existing_content = _read_existing_skill_content(
        str(validated["skill_name"]),
        str(validated["file_name"]),
    )
    resolved_file_name = _validate_skill_file_name_for_activation(resolved_file_name)
    unified_diff = _compute_unified_diff(
        file_name=resolved_file_name,
        existing_content=existing_content,
        draft_content=content,
    )
    now_iso = get_clock().now(timezone.utc).isoformat()
    draft_id = _new_proposal_id()
    record = SkillDraftRecord(
        draft_id=draft_id,
        skill_name=str(validated["skill_name"]),
        file_name=resolved_file_name,
        description=str(validated["description"]),
        provenance_trace_id=str(validated["provenance_trace_id"]),
        required_permissions=tuple(validated["declared_permissions"]),
        declared_permissions=tuple(validated["declared_permissions"]),
        requires_tools=tuple(validated["requires_tools"]),
        elevated_permissions=tuple(validated["elevated_permissions"]),
        draft_content=content,
        existing_content=existing_content,
        unified_diff=unified_diff,
        is_update=bool(existing_content),
        status=SkillDraftStatus.PENDING_REVIEW,
        revision=1,
        draft_digest=_sha256_text(content),
        owner_principal_id=str(principal.principal_id),
        owner_session_id=str(get_current_session_id() or principal.session_id or ""),
        created_at=now_iso,
        updated_at=now_iso,
        source_kind=SkillDraftSourceKind.IMPORT,
        scan_findings=(),
    )
    if persist:
        _check_evolution_boundary(authority_check)
        _write_skill_draft_record(record)
    return record.to_dict()


def draft_skill_from_trace(
    *,
    trace_id: str,
    skill_name: str,
    description: str,
    steps: Sequence[TraceStepInput | Mapping[str, Any]],
    existing_skill_name: str | None = None,
    required_permissions: Sequence[str] | None = None,
    guardrails: Sequence[str] = (),
    file_name: str | None = None,
    authority_check: EvolutionAuthorityCheck | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """Turn a completed multi-step task/tool trace into a reviewed SKILL.md draft (never auto-activated)."""
    principal = require_evolution_operator_authority()
    _check_evolution_boundary(authority_check)

    clean_trace_id = _safe_lineage_identifier(trace_id)
    if not clean_trace_id:
        raise SkillDraftError("skill_trace_id_invalid", 422, "trace_id must be a safe identifier")
    clean_name = " ".join(str(skill_name or "").split()).strip()
    clean_description = " ".join(str(description or "").split()).strip()
    if not clean_name or len(clean_name) > 120 or _SKILL_CONTROL_CHAR_RE.search(clean_name):
        raise SkillDraftError("skill_schema_invalid", 422, "Invalid skill_name")
    if not clean_description or len(clean_description) > 400 or _SKILL_CONTROL_CHAR_RE.search(clean_description):
        raise SkillDraftError("skill_schema_invalid", 422, "Invalid description")
    if _contains_secret_literal(clean_name) or _contains_secret_literal(clean_description):
        raise SkillDraftError("skill_secret_literal_forbidden", 422)

    normalized_steps: list[TraceStepInput] = []
    for idx, raw in enumerate(steps[:_SKILL_MAX_TRACE_STEPS], start=1):
        if isinstance(raw, TraceStepInput):
            step = raw
        elif isinstance(raw, Mapping):
            step = TraceStepInput(
                tool_name=str(raw.get("tool_name") or "").strip(),
                summary=str(raw.get("summary") or "").strip(),
                outcome=str(raw.get("outcome") or "succeeded").strip() or "succeeded",
                step_number=int(raw.get("step_number") or idx),
            )
        else:
            continue
        if not step.summary:
            continue
        if _SKILL_CONTROL_CHAR_RE.search(step.summary) or _SKILL_CONTROL_CHAR_RE.search(step.tool_name):
            raise SkillDraftError("skill_control_characters_forbidden", 422)
        if _contains_secret_literal(step.summary) or _contains_secret_literal(step.tool_name):
            raise SkillDraftError("skill_secret_literal_forbidden", 422)
        normalized_steps.append(step)
    if not normalized_steps:
        raise SkillDraftError("skill_trace_empty", 422, "At least one completed trace step is required")

    requires_tools = sorted(
        {
            step.tool_name
            for step in normalized_steps
            if step.tool_name and _SKILL_PERMISSION_RE.fullmatch(step.tool_name.lower())
        }
    )
    tool_profile = evaluate_tool_permissions(None, tool_names=requires_tools)
    inferred_perms: set[str] = {
        str(boundary).strip().lower()
        for boundary in tool_profile.get("required_execution_boundaries", ())
        if str(boundary).strip()
    }
    if bool(tool_profile.get("requires_network")):
        inferred_perms.add("network")
    for perm in required_permissions or ():
        clean_perm = str(perm or "").strip().lower()
        if not clean_perm or not _SKILL_PERMISSION_RE.fullmatch(clean_perm):
            raise SkillDraftError("skill_schema_invalid", 422, f"Invalid required permission: {perm}")
        inferred_perms.add(clean_perm)

    default_file_name = f"{_slugify(existing_skill_name or clean_name)}.md"
    target_file_name = _validate_skill_file_name_for_activation(file_name or default_file_name)
    resolved_file_name, existing_content = _read_existing_skill_content(
        existing_skill_name or clean_name,
        target_file_name,
    )
    resolved_file_name = _validate_skill_file_name_for_activation(resolved_file_name)

    step_lines = []
    for index, step in enumerate(normalized_steps, start=1):
        tool_label = f"`{step.tool_name}`: " if step.tool_name else ""
        step_lines.append(f"{index}. {tool_label}{' '.join(step.summary.split())}")
    guardrail_lines = [
        "- Preserve operator approval gates and declared permission boundaries.",
        "- Never embed credentials, tokens, or vault references in skill output.",
    ]
    for extra_rule in guardrails[:8]:
        cleaned_rule = " ".join(str(extra_rule or "").split()).strip()
        if cleaned_rule:
            if _SKILL_CONTROL_CHAR_RE.search(cleaned_rule):
                raise SkillDraftError("skill_control_characters_forbidden", 422)
            if _contains_secret_literal(cleaned_rule):
                raise SkillDraftError("skill_secret_literal_forbidden", 422)
            guardrail_lines.append(f"- {cleaned_rule}")

    body = (
        "## Workflow Steps\n"
        + "\n".join(step_lines)
        + "\n\n## Guardrails\n"
        + "\n".join(guardrail_lines)
    )
    if len(body) > _SKILL_MAX_BODY_CHARS:
        body = body[: _SKILL_MAX_BODY_CHARS - 20].rstrip() + "\n- (truncated)"

    inferred_perms.update(
        _inferred_elevated_permissions_for_skill(requires_tools, f"{clean_name}\n{clean_description}\n{body}")
    )
    declared_permissions = sorted(inferred_perms)

    frontmatter: dict[str, Any] = {
        "name": clean_name,
        "description": clean_description,
        "requires": {"tools": requires_tools},
        "required_permissions": declared_permissions,
        "provenance_trace_id": clean_trace_id,
        "user_invocable": True,
        "enabled": True,
    }
    draft_content = (
        "---\n"
        + yaml.safe_dump(frontmatter, sort_keys=False).strip()
        + "\n---\n\n"
        + body.strip()
        + "\n"
    )
    validated = validate_skill_draft_for_activation(
        draft_content,
        file_name=resolved_file_name,
        required_provenance_trace_id=clean_trace_id,
    )
    unified_diff = _compute_unified_diff(
        file_name=resolved_file_name,
        existing_content=existing_content,
        draft_content=draft_content,
    )
    now_iso = get_clock().now(timezone.utc).isoformat()
    draft_id = _new_proposal_id()
    record = SkillDraftRecord(
        draft_id=draft_id,
        skill_name=str(validated["skill_name"]),
        file_name=resolved_file_name,
        description=str(validated["description"]),
        provenance_trace_id=clean_trace_id,
        required_permissions=tuple(validated["declared_permissions"]),
        declared_permissions=tuple(validated["declared_permissions"]),
        requires_tools=tuple(validated["requires_tools"]),
        elevated_permissions=tuple(validated["elevated_permissions"]),
        draft_content=draft_content,
        existing_content=existing_content,
        unified_diff=unified_diff,
        is_update=bool(existing_content),
        status=SkillDraftStatus.PENDING_REVIEW,
        revision=1,
        draft_digest=_sha256_text(draft_content),
        owner_principal_id=str(principal.principal_id),
        owner_session_id=str(get_current_session_id() or principal.session_id or ""),
        created_at=now_iso,
        updated_at=now_iso,
    )
    if persist:
        _check_evolution_boundary(authority_check)
        _write_skill_draft_record(record)
    return record.to_dict()


def list_skill_drafts(
    *,
    owner_principal_id: str,
    owner_session_id: str,
    status: SkillDraftStatus | None = None,
) -> list[dict[str, Any]]:
    """Return owner-scoped SKILL.md drafts with real content, diffs, and permissions."""
    drafts_dir = _skill_drafts_dir()
    if not drafts_dir.is_dir():
        return []
    records: list[SkillDraftRecord] = []
    for item in sorted(drafts_dir.glob("*.json")):
        rec = _load_skill_draft_record(item)
        if rec is None:
            continue
        if rec.owner_principal_id != owner_principal_id or rec.owner_session_id != owner_session_id:
            continue
        if status is not None and rec.status is not status:
            continue
        records.append(rec)
    records.sort(key=lambda item: (item.updated_at, item.draft_id), reverse=True)
    return [item.to_dict() for item in records]


def get_skill_draft(
    draft_id: str,
    *,
    owner_principal_id: str,
    owner_session_id: str,
) -> dict[str, Any]:
    """Return one owner-scoped SKILL.md review draft; 404 without existence hint for other owners."""
    path = _skill_draft_path(draft_id)
    rec = _load_skill_draft_record(path)
    if (
        rec is None
        or rec.owner_principal_id != owner_principal_id
        or rec.owner_session_id != owner_session_id
    ):
        raise SkillDraftError("skill_draft_not_found", 404)
    return rec.to_dict()


def _snapshot_writable_skill_file(file_name: str) -> tuple[bytes | None, int]:
    """Snapshot an existing writable skill file before activation so failures can roll back cleanly."""
    if not skill_manager._skills_dir:
        return None, 0o600
    target_path = Path(skill_manager._skills_dir) / file_name
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target_path, os.O_RDONLY | nofollow)
    except OSError:
        return None, 0o600
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, 0o600
        mode = stat.S_IMODE(st.st_mode) or 0o600
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read(), mode
    finally:
        if fd >= 0:
            os.close(fd)


def _restore_skill_file_after_failed_activation(
    installed_path: Path,
    *,
    prior_bytes: bytes | None,
    prior_mode: int,
) -> None:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        if prior_bytes is None:
            installed_path.unlink(missing_ok=True)
        else:
            restore_tmp = installed_path.parent / f".{installed_path.name}.{uuid.uuid4().hex}.restore.tmp"
            fd = os.open(restore_tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o600)
            try:
                os.fchmod(fd, prior_mode & 0o600 or 0o600)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(prior_bytes)
                    handle.flush()
                    os.fsync(handle.fileno())
                fd = -1
                os.replace(restore_tmp, installed_path)
            except Exception:
                if fd >= 0:
                    os.close(fd)
                restore_tmp.unlink(missing_ok=True)
                raise
    finally:
        skill_manager.reload()


def activate_skill_draft(
    draft_id: str,
    *,
    owner_principal_id: str,
    owner_session_id: str,
    expected_revision: int | None = None,
    expected_digest: str | None = None,
    edited_content: str | None = None,
    authority_check: EvolutionAuthorityCheck | None = None,
) -> dict[str, Any]:
    """Validate fail-closed, write atomically (0o600, O_NOFOLLOW) to skills dir, pin digest, and reload SkillManager."""
    _check_evolution_boundary(authority_check)
    path = _skill_draft_path(draft_id)
    initial_rec = _load_skill_draft_record(path)
    if (
        initial_rec is None
        or initial_rec.owner_principal_id != owner_principal_id
        or initial_rec.owner_session_id != owner_session_id
    ):
        raise SkillDraftError("skill_draft_not_found", 404)

    lock_file_name = _validate_skill_file_name_for_activation(initial_rec.file_name)
    with _evolution_target_write_lock("skill", lock_file_name):
        _check_evolution_boundary(authority_check)
        rec = _load_skill_draft_record(path)
        if (
            rec is None
            or rec.owner_principal_id != owner_principal_id
            or rec.owner_session_id != owner_session_id
        ):
            raise SkillDraftError("skill_draft_not_found", 404)
        if rec.status is not SkillDraftStatus.PENDING_REVIEW:
            raise SkillDraftError("skill_draft_not_pending", 409)
        if expected_revision is not None and rec.revision != expected_revision:
            raise SkillDraftError("skill_draft_changed", 409)

        stored_digest = _sha256_text(rec.draft_content)
        if not rec.draft_digest or not hmac.compare_digest(rec.draft_digest.lower(), stored_digest.lower()):
            raise SkillDraftError(
                "skill_draft_digest_mismatch",
                409,
                "Stored draft content does not match its recorded SHA-256 digest",
            )
        if expected_digest is not None:
            clean_expected = str(expected_digest).strip().lower()
            if not _LINEAGE_DIGEST_RE.fullmatch(clean_expected) or not hmac.compare_digest(
                rec.draft_digest.lower(), clean_expected
            ):
                raise SkillDraftError(
                    "skill_draft_digest_mismatch",
                    409,
                    "Draft digest does not match expected_digest",
                )

        final_content = rec.draft_content if edited_content is None else edited_content
        validated = validate_skill_draft_for_activation(
            final_content,
            file_name=rec.file_name,
            expected_declared_permissions=rec.declared_permissions if edited_content is not None else None,
            required_provenance_trace_id=(
                rec.provenance_trace_id if rec.source_kind is SkillDraftSourceKind.TRACE else None
            ),
        )
        new_skill_name = str(validated["skill_name"])
        target_file_name = str(validated["file_name"])
        _assert_skill_not_manifest_shadowed(rec.skill_name, target_file_name)
        _assert_skill_not_manifest_shadowed(new_skill_name, target_file_name)

        expected_target = (
            (Path(skill_manager._skills_dir) / target_file_name).resolve()
            if skill_manager._skills_dir
            else None
        )
        if new_skill_name in skill_manager._quarantined_skills:
            raise SkillDraftError(
                "skill_name_collision",
                409,
                f"Skill name '{new_skill_name}' is currently quarantined and cannot be overwritten by a draft",
            )
        existing_named = skill_manager.get_skill(new_skill_name)
        if existing_named is not None and existing_named.file_path and expected_target is not None:
            if Path(existing_named.file_path).resolve() != expected_target:
                raise SkillDraftError(
                    "skill_name_collision",
                    409,
                    f"Skill name '{new_skill_name}' already belongs to another skill file",
                )

        final_digest = _sha256_text(final_content)
        prior_bytes, prior_mode = _snapshot_writable_skill_file(target_file_name)
        prior_pin = skill_manager.get_pinned_digest(new_skill_name)
        _check_evolution_boundary(authority_check)
        installed_path = skill_manager.install_skill_atomically(
            file_name=target_file_name,
            content=final_content,
            pin_skill_name=new_skill_name,
            pin_digest=final_digest,
        )
        try:
            loaded = skill_manager.get_skill(new_skill_name)
            if (
                loaded is None
                or not loaded.file_path
                or Path(loaded.file_path).resolve() != installed_path.resolve()
            ):
                raise SkillDraftError(
                    "skill_activation_shadowed",
                    409,
                    "Activated skill did not resolve to the newly installed file",
                )
            now_iso = get_clock().now(timezone.utc).isoformat()
            updated = replace(
                rec,
                skill_name=new_skill_name,
                description=str(validated["description"]),
                required_permissions=tuple(validated["declared_permissions"]),
                declared_permissions=tuple(validated["declared_permissions"]),
                requires_tools=tuple(validated["requires_tools"]),
                elevated_permissions=tuple(validated["elevated_permissions"]),
                draft_content=final_content,
                unified_diff=_compute_unified_diff(
                    file_name=rec.file_name,
                    existing_content=rec.existing_content,
                    draft_content=final_content,
                ),
                status=SkillDraftStatus.ACTIVATED,
                revision=rec.revision + 1,
                draft_digest=final_digest,
                updated_at=now_iso,
                activated_path=str(installed_path),
            )
            _write_skill_draft_record(updated)
        except Exception as exc:
            try:
                if prior_pin is not None:
                    skill_manager.pin_skill_digest(new_skill_name, prior_pin)
                else:
                    skill_manager.unpin_skill_digest(new_skill_name)
            except (OSError, ValueError) as rollback_exc:
                logger.error(
                    "Failed to roll back pinned digest for skill %s after activation failure: %s",
                    new_skill_name,
                    rollback_exc,
                )
                exc.add_note(f"pin_rollback_failed:{new_skill_name}:{rollback_exc}")
            _restore_skill_file_after_failed_activation(
                installed_path,
                prior_bytes=prior_bytes,
                prior_mode=prior_mode,
            )
            raise
        return {
            "status": "activated",
            "draft": updated.to_dict(),
            "installed_path": str(installed_path),
            "skills": skill_manager.list_skills(),
        }


def reject_skill_draft(
    draft_id: str,
    *,
    owner_principal_id: str,
    owner_session_id: str,
    expected_revision: int | None = None,
    reason: str = "",
    authority_check: EvolutionAuthorityCheck | None = None,
) -> dict[str, Any]:
    """Reject a pending SKILL.md draft without touching active workspace skills."""
    _check_evolution_boundary(authority_check)
    path = _skill_draft_path(draft_id)
    initial_rec = _load_skill_draft_record(path)
    if (
        initial_rec is None
        or initial_rec.owner_principal_id != owner_principal_id
        or initial_rec.owner_session_id != owner_session_id
    ):
        raise SkillDraftError("skill_draft_not_found", 404)

    lock_file_name = _validate_skill_file_name_for_activation(initial_rec.file_name)
    with _evolution_target_write_lock("skill", lock_file_name):
        _check_evolution_boundary(authority_check)
        rec = _load_skill_draft_record(path)
        if (
            rec is None
            or rec.owner_principal_id != owner_principal_id
            or rec.owner_session_id != owner_session_id
        ):
            raise SkillDraftError("skill_draft_not_found", 404)
        if rec.status is not SkillDraftStatus.PENDING_REVIEW:
            raise SkillDraftError("skill_draft_not_pending", 409)
        if expected_revision is not None and rec.revision != expected_revision:
            raise SkillDraftError("skill_draft_changed", 409)

        clean_reason = " ".join(_SKILL_CONTROL_CHAR_RE.sub(" ", str(reason or "")).split())[:200]
        now_iso = get_clock().now(timezone.utc).isoformat()
        updated = replace(
            rec,
            status=SkillDraftStatus.REJECTED,
            revision=rec.revision + 1,
            updated_at=now_iso,
            rejection_reason=clean_reason or None,
        )
        _write_skill_draft_record(updated)
        return {
            "status": "rejected",
            "draft": updated.to_dict(),
        }


# ─── Deterministic Repeated-Tool-Sequence Detector (#1321) ───────────────


@dataclass(frozen=True)
class RepeatedToolSequenceCandidate:
    """Deterministic zero-LLM pattern discovered across completed tool traces."""

    tool_sequence: tuple[str, ...]
    trace_ids: tuple[str, ...]
    occurrence_count: int
    suggested_skill_name: str
    suggested_description: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_sequence": list(self.tool_sequence),
            "trace_ids": list(self.trace_ids),
            "occurrence_count": self.occurrence_count,
            "suggested_skill_name": self.suggested_skill_name,
            "suggested_description": self.suggested_description,
        }


def _extract_completed_trace_tools(trace: Mapping[str, Any]) -> tuple[str, tuple[str, ...]] | None:
    status = str(trace.get("status") or "completed").strip().lower()
    if status not in {"completed", "succeeded"}:
        return None
    trace_id = _safe_lineage_identifier(str(trace.get("trace_id") or ""))
    if not trace_id:
        return None
    raw_steps = trace.get("steps")
    tools: list[str] = []
    if isinstance(raw_steps, Sequence) and not isinstance(raw_steps, (str, bytes)):
        for step in raw_steps:
            if isinstance(step, TraceStepInput):
                name = str(step.tool_name or "").strip().lower()
            elif isinstance(step, Mapping):
                name = str(step.get("tool_name") or "").strip().lower()
            elif isinstance(step, str):
                name = step.strip().lower()
            else:
                continue
            if name and _SKILL_PERMISSION_RE.fullmatch(name):
                tools.append(name)
    if not tools:
        return None
    return trace_id, tuple(tools)


def detect_repeated_tool_sequences(
    traces: Sequence[Mapping[str, Any]],
    *,
    min_traces: int = 2,
    min_sequence_length: int = 3,
    max_candidates: int = 5,
) -> list[RepeatedToolSequenceCandidate]:
    """Deterministically detect repeated >=3-tool sequences across >=2 completed traces (zero LLM)."""
    req_traces = max(2, int(min_traces))
    req_len = max(3, int(min_sequence_length))
    parsed: list[tuple[str, tuple[str, ...]]] = []
    seen_trace_ids: set[str] = set()
    for trace in traces:
        if not isinstance(trace, Mapping):
            continue
        item = _extract_completed_trace_tools(trace)
        if item is None or item[0] in seen_trace_ids:
            continue
        seen_trace_ids.add(item[0])
        parsed.append(item)

    if len(parsed) < req_traces:
        return []

    seq_to_traces: dict[tuple[str, ...], set[str]] = {}
    for trace_id, tools in parsed:
        n = len(tools)
        if n < req_len:
            continue
        for length in range(req_len, min(n, 8) + 1):
            for start in range(0, n - length + 1):
                sub = tools[start : start + length]
                seq_to_traces.setdefault(sub, set()).add(trace_id)

    qualifying = [
        (seq, tuple(sorted(tids)))
        for seq, tids in seq_to_traces.items()
        if len(tids) >= req_traces
    ]
    qualifying.sort(key=lambda item: (-len(item[0]), -len(item[1]), item[0]))

    # Keep maximal sequences (drop strict sub-sequences already covered by the same trace set).
    kept: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    for seq, tids in qualifying:
        tids_set = set(tids)
        subsumed = False
        for k_seq, k_tids in kept:
            if len(k_seq) > len(seq) and tids_set.issubset(set(k_tids)):
                joined_k = "\x00" + "\x00".join(k_seq) + "\x00"
                joined_s = "\x00" + "\x00".join(seq) + "\x00"
                if joined_s in joined_k:
                    subsumed = True
                    break
        if not subsumed:
            kept.append((seq, tids))
        if len(kept) >= max(1, int(max_candidates)):
            break

    candidates: list[RepeatedToolSequenceCandidate] = []
    for seq, tids in kept:
        digest = _sha256_text("->".join(seq))[:8]
        pretty = " -> ".join(seq)
        candidates.append(
            RepeatedToolSequenceCandidate(
                tool_sequence=seq,
                trace_ids=tids,
                occurrence_count=len(tids),
                suggested_skill_name=f"Repeated Workflow {digest}",
                suggested_description=f"Reusable sequence ({pretty}) observed across {len(tids)} completed traces.",
            )
        )
    return candidates


def propose_skill_drafts_from_repeated_traces(
    traces: Sequence[Mapping[str, Any]],
    *,
    min_traces: int = 2,
    min_sequence_length: int = 3,
    max_drafts: int = 3,
    persist: bool = True,
    authority_check: EvolutionAuthorityCheck | None = None,
) -> list[dict[str, Any]]:
    """Propose PENDING_REVIEW SKILL.md drafts for repeated tool sequences (never auto-activating)."""
    require_evolution_operator_authority()
    _check_evolution_boundary(authority_check)
    candidates = detect_repeated_tool_sequences(
        traces,
        min_traces=min_traces,
        min_sequence_length=min_sequence_length,
        max_candidates=max_drafts,
    )
    drafts: list[dict[str, Any]] = []
    for candidate in candidates:
        steps = [
            TraceStepInput(
                tool_name=tool_name,
                summary=f"Execute `{tool_name}` as step {idx} of the repeated workflow.",
                outcome="succeeded",
                step_number=idx,
            )
            for idx, tool_name in enumerate(candidate.tool_sequence, start=1)
        ]
        draft = draft_skill_from_trace(
            trace_id=candidate.trace_ids[0],
            skill_name=candidate.suggested_skill_name,
            description=candidate.suggested_description,
            steps=steps,
            guardrails=(
                f"Observed across {candidate.occurrence_count} completed traces: {', '.join(candidate.trace_ids[:5])}.",
            ),
            authority_check=authority_check,
            persist=persist,
        )
        drafts.append(draft)
    return drafts

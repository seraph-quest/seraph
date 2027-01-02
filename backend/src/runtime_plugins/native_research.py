"""Native Python owners for ``research.*`` and ``source-extraction.extract`` (#1026).

Pure deterministic port of the retired TypeScript plugins under
``runtime/cordis/src/plugins/{research,source_extraction}/`` and
``runtime/cordis/src/providers/goal-plan.ts``:

* ``research.buildPlan`` — reads one Python-staged planning request, constructs
  the inert 4-step ``GoalResearchPlanSpecV1`` plan, and stages it back through
  the canonical dispatcher.
* ``research.executeAccepted`` — reads the adopted extraction request, extracts
  each staged raw public snapshot using the reviewed profile's format mapping,
  records per-slot rejections durably, stages normalized snapshots, reads them
  back, and reports the canonical job.
* ``source-extraction.extract`` — performs bounded chunked reads of a staged
  raw-source envelope and normalizes it with either ``normalize_source_text``
  (reusing ``src.guardian.source_watch``) or ``native_feed.feed_text``.

No network egress, no subprocesses, no LLM calls, and no authority live here:
every byte read or staged crosses ``NativeServiceDispatcher.dispatch`` under
the original ``CalledServiceInvocation`` witness.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from enum import StrEnum
import hashlib
from typing import Any

from src.guardian.source_watch import SourceWatchError, normalize_source_text

from .composition import plugin_config_digest
from .contracts import blocked, succeeded, validate_request, validate_result
from .dispatch import CalledServiceInvocation, NativeServiceBlocked, _canonical
from .native_feed import FeedRejected, feed_text
from .ownership import RuntimeCompositionBinding
from .protocol import ProtocolError, decode_json
from .research_dispatch import SOURCE_REJECTIONS

MAX_NORMALIZED_BYTES = 65_536
MAX_SOURCE_CHUNKS = 10
MAX_SOURCE_LINES = 4096
MAX_EVIDENCE_CHUNKS = 64
MAX_SOURCES_PER_REQUEST = 4
EVIDENCE_CHUNK_BYTES = 4096

GOAL_PLAN_PLUGIN = "seraph.goal-plan.v1"
RESEARCH_PLUGIN = "seraph.research.v1"
GUARDIAN_RESEARCH_PLUGIN = "seraph.guardian-research.v1"
SOURCE_EXTRACTION_PLUGIN = "seraph.source-extraction.v1"

_PLAN_STEPS: tuple[str, ...] = ("plan_queries", "search_public", "extract_sources", "prepare_brief")
_PLAN_STAGES: tuple[tuple[str, str, tuple[tuple[str, str], ...]], ...] = (
    ("plan_queries", "guardian.query-plan.v1", (("queries", "QueryPlan.v1"),)),
    (
        "search_public",
        "guardian.public-search.v1",
        (("manifest", "SearchManifest.v1"), ("selection", "SourceSelection.v1")),
    ),
    ("extract_sources", "source.public-extract.v1", (("snapshots", "PublicSnapshots.v1"),)),
    ("prepare_brief", "guardian.prepare-brief.v1", (("brief", "DiscoveryBrief.v1"),)),
)
_REQUEST_KEYS = frozenset({
    "deadline_at", "goal_id", "goal_revision", "grant_id", "grant_revision", "idempotency_key",
    "issued_at", "limits_ceiling", "output_caps", "plan_id", "programme_id", "programme_revision",
    "public_brief_digest", "public_brief_ref", "route_epoch", "schema_version", "strategy_binding",
})
_PLAN_KEYS = frozenset({
    "deadline_at", "goal_id", "goal_revision", "grant_id", "grant_revision", "idempotency_key",
    "issued_at", "limits", "plan_id", "programme_id", "programme_revision", "public_brief_digest",
    "route_epoch", "schema_version", "steps", "strategy_binding",
})
_EXTRACTION_REQUEST_KEYS = frozenset({"job_ref", "pins", "schema_version", "sources"})
_EXTRACTION_SOURCE_KEYS = frozenset({"acquisition_receipt_ref", "artifact_ref", "source_slot"})
_RAW_ENVELOPE_KEYS = frozenset({"body", "media_type", "schema_version", "source_slot"})


class FormatProvider(StrEnum):
    """Interchangeable source-format providers selected only by reviewed profile config."""

    PLAIN_TEXT = "plain-text"
    HTML_TEXT = "html-text"
    RSS_ATOM = "rss-atom"


def _format_plain_text(body: str) -> str:
    return normalize_source_text(body, html_content=False)


def _format_html_text(body: str) -> str:
    return normalize_source_text(body, html_content=True)


_FORMAT_HANDLERS: Mapping[FormatProvider, Callable[[str], str]] = {
    FormatProvider.PLAIN_TEXT: _format_plain_text,
    FormatProvider.HTML_TEXT: _format_html_text,
    FormatProvider.RSS_ATOM: feed_text,
}


def _strict_json_object(content: str) -> dict[str, Any] | None:
    try:
        parsed = decode_json(content.encode("utf-8", errors="strict"))
    except (ProtocolError, UnicodeError, ValueError, TypeError, RecursionError):
        return None
    return parsed if type(parsed) is dict else None


def _is_valid_source_slot(value: Any) -> bool:
    return type(value) is int and 0 <= value <= (MAX_SOURCES_PER_REQUEST - 1)


def _split_evidence_chunks(text: str) -> list[str]:
    """Split normalized text into <= 4 KiB UTF-8 chunks on code point boundaries."""
    result: list[str] = []
    current: list[str] = []
    size = 0
    for char in text:
        char_bytes = len(char.encode("utf-8"))
        if size + char_bytes > EVIDENCE_CHUNK_BYTES:
            result.append("".join(current))
            current = []
            size = 0
        current.append(char)
        size += char_bytes
    if current:
        result.append("".join(current))
    return result


def _bounded_plan(plan: dict[str, Any]) -> str | None:
    if set(plan) != _PLAN_KEYS:
        return None
    steps = plan.get("steps")
    if (
        plan.get("schema_version") != 1
        or type(steps) is not list
        or len(steps) != len(_PLAN_STEPS)
        or any(
            type(step) is not dict or step.get("step_id") != _PLAN_STEPS[index]
            for index, step in enumerate(steps)
        )
    ):
        return None
    content = _canonical(plan)
    return content if len(content.encode("utf-8")) <= MAX_NORMALIZED_BYTES else None


def _parse_extraction_request(content: str) -> dict[str, Any] | None:
    value = _strict_json_object(content)
    if (
        value is None
        or set(value) != _EXTRACTION_REQUEST_KEYS
        or value.get("schema_version") != 1
        or type(value.get("job_ref")) is not str
        or type(value.get("sources")) is not list
        or len(value["sources"]) > MAX_SOURCES_PER_REQUEST
    ):
        return None
    for item in value["sources"]:
        if (
            type(item) is not dict
            or set(item) != _EXTRACTION_SOURCE_KEYS
            or type(item.get("artifact_ref")) is not str
            or type(item.get("acquisition_receipt_ref")) is not str
            or not _is_valid_source_slot(item.get("source_slot"))
        ):
            return None
    return value


def _parse_raw_envelope(content: str) -> dict[str, Any] | None:
    value = _strict_json_object(content)
    if (
        value is None
        or set(value) != _RAW_ENVELOPE_KEYS
        or value.get("schema_version") != 1
        or type(value.get("body")) is not str
        or type(value.get("media_type")) is not str
        or not _is_valid_source_slot(value.get("source_slot"))
    ):
        return None
    return value


_ACTIVE_HOST: ContextVar[Any | None] = ContextVar("seraph_active_composition_host", default=None)


@contextmanager
def bind_active_host(host: Any) -> Iterator[None]:
    """Bind the invoking host for the duration of one native dispatch call."""
    token = _ACTIVE_HOST.set(host)
    try:
        yield
    finally:
        _ACTIVE_HOST.reset(token)


def _active_host() -> Any | None:
    """Return the bound ``NativeCompositionHost`` for the current call, else ``None``."""
    from .native_host import NativeCompositionHost

    scoped = _ACTIVE_HOST.get()
    return scoped if type(scoped) is NativeCompositionHost else None


def is_native_research_bound() -> bool:
    """True only when invoked in-process under an active ``NativeCompositionHost``."""
    return _active_host() is not None


def _unbound_reason(method: str) -> str:
    return (
        "native_research_plan_not_bound"
        if method == "research.buildPlan"
        else "native_research_execution_not_bound"
    )


def _profile_spec(reviewed: Any, plugin_id: str) -> dict[str, Any] | None:
    profile = getattr(reviewed, "profile", None)
    if not isinstance(profile, Mapping):
        return None
    plugins = profile.get("plugins")
    if not isinstance(plugins, list):
        return None
    for spec in plugins:
        if isinstance(spec, dict) and spec.get("id") == plugin_id:
            return spec
    return None


def _source_config_and_digest(reviewed: Any) -> tuple[dict[str, str], str, str] | None:
    spec = _profile_spec(reviewed, SOURCE_EXTRACTION_PLUGIN)
    if spec is None:
        return None
    config = spec.get("config")
    formats = config.get("formats") if isinstance(config, Mapping) else None
    if not isinstance(formats, Mapping):
        return None
    provider_digest = (getattr(reviewed, "plugin_digests", None) or {}).get(SOURCE_EXTRACTION_PLUGIN)
    if not isinstance(provider_digest, str) or len(provider_digest) != 64:
        return None
    config_digest = plugin_config_digest(SOURCE_EXTRACTION_PLUGIN, reviewed.profile)
    return dict(formats), provider_digest, config_digest


def _validate_host_composition(called_scope: CalledServiceInvocation) -> Any:
    """Ensure the invoking native host is live and matches the exact bound digests."""
    host = _active_host()
    if host is None:
        raise NativeServiceBlocked(_unbound_reason(called_scope.method))
    reviewed = getattr(host, "reviewed", None)
    witness = called_scope.original.witness
    if (
        not getattr(host, "admitting", False)
        or getattr(host, "boot_nonce", None) != called_scope.host_boot_nonce
        or reviewed is None
        or getattr(reviewed, "package_digest", None) != witness.get("package_digest")
        or getattr(reviewed, "composition_digest", None) != witness.get("host_composition_digest")
    ):
        raise NativeServiceBlocked("native_original_host_changed")
    return reviewed


def _binding(called_scope: CalledServiceInvocation) -> RuntimeCompositionBinding:
    binding = called_scope.original.binding
    if not isinstance(binding, RuntimeCompositionBinding):
        raise NativeServiceBlocked("native_original_scope_changed")
    return binding


async def _call_child(
    dispatcher: Any,
    parent_scope: CalledServiceInvocation,
    method: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Forward one bounded callback through ``NativeServiceDispatcher.dispatch``."""
    host = _active_host()
    if (
        host is None
        or not getattr(host, "admitting", False)
        or getattr(host, "boot_nonce", None) != parent_scope.host_boot_nonce
    ):
        return blocked("native_original_host_changed")
    scope = parent_scope.original
    binding = _binding(parent_scope)
    if not binding.allows(method):
        return blocked("native_method_not_in_closure")
    epoch = binding.epoch_for(method)
    child_frame = {
        "protocol": 1,
        "boot_nonce": parent_scope.host_boot_nonce,
        "request_id": f"{parent_scope.parent_request_id}:{method}",
        "seq": 0,
        "kind": "request",
        "method": method,
        "invocation_ref": scope.witness["invocation_ref"],
        "composition_epoch": epoch,
        "composition_digest": scope.witness["host_composition_digest"],
        "package_digest": scope.witness["package_digest"],
        "deadline_at": parent_scope.deadline_at,
        "payload": payload,
    }
    child_scope = CalledServiceInvocation(
        scope,
        method,
        epoch,
        parent_scope.deadline_at,
        child_frame["request_id"],
        parent_scope.host_boot_nonce,
    )
    return await dispatcher.dispatch(child_frame, called_scope=child_scope)


async def _read_whole_artifact(
    dispatcher: Any,
    called_scope: CalledServiceInvocation,
    artifact_ref: str,
) -> tuple[str, str] | dict[str, Any]:
    """Bounded chunked read of one staged raw-source envelope; verifies whole SHA-256."""
    parts: list[str] = []
    offset = 0
    digest: str | None = None
    for _ in range(MAX_SOURCE_CHUNKS):
        read = await _call_child(
            dispatcher,
            called_scope,
            "artifacts.read",
            {"artifact_ref": artifact_ref, "max_bytes": MAX_NORMALIZED_BYTES, "offset": offset},
        )
        if read["status"] != "succeeded":
            return blocked(read["reason_code"])
        value = read["value"]
        content = value["content"]
        size_bytes = value["size_bytes"]
        if (digest or value["digest"]) != value["digest"] or len(content.encode("utf-8")) != size_bytes:
            return blocked("source_envelope_invalid")
        digest = value["digest"]
        if size_bytes == 0:
            joined = "".join(parts)
            if hashlib.sha256(joined.encode("utf-8")).hexdigest() != digest:
                return blocked("source_envelope_invalid")
            return joined, digest
        parts.append(content)
        offset += size_bytes
    return blocked("source_output_oversize")


async def _extract_source(
    dispatcher: Any,
    called_scope: CalledServiceInvocation,
    payload: dict[str, Any],
    *,
    reviewed: Any,
) -> dict[str, Any]:
    request = validate_request("source-extraction.extract", payload)
    resolved = _source_config_and_digest(reviewed)
    if resolved is None:
        return blocked("source_extraction_provider_unavailable")
    formats, provider_digest, config_digest = resolved

    raw = await _read_whole_artifact(dispatcher, called_scope, request["artifact_ref"])
    if isinstance(raw, dict):
        return validate_result("source-extraction.extract", raw)
    raw_content, raw_digest = raw
    source = _parse_raw_envelope(raw_content)
    if source is None or source["source_slot"] != request["source_slot"]:
        return blocked("source_envelope_invalid")

    provider_name = formats.get(source["media_type"])
    try:
        provider = FormatProvider(provider_name) if isinstance(provider_name, str) else None
    except ValueError:
        provider = None
    if provider is None:
        return blocked("source_format_provider_unavailable")

    try:
        text = _FORMAT_HANDLERS[provider](source["body"])
    except FeedRejected as exc:
        return blocked(exc.reason)
    except SourceWatchError:
        return blocked("source_output_oversize")

    if not text:
        return blocked("source_normalized_empty")
    lines = text.split("\n")
    if len(text.encode("utf-8")) > MAX_NORMALIZED_BYTES or len(lines) > MAX_SOURCE_LINES:
        return blocked("source_output_oversize")

    span = "\n".join(lines[request["first_line"] - 1:request["last_line"]])
    chunks = _split_evidence_chunks(span)
    if len(chunks) > MAX_EVIDENCE_CHUNKS:
        return blocked("source_output_oversize")
    evidence = [
        {"source_ref": f"source:{request['source_slot']}:{index}", "text": chunk}
        for index, chunk in enumerate(chunks)
    ]
    return succeeded(
        "source-extraction.extract",
        {
            "artifact_ref": request["artifact_ref"],
            "input_digest": raw_digest,
            "provider_digest": provider_digest,
            "config_digest": config_digest,
            "evidence": evidence,
        },
    )


async def _build_plan(
    dispatcher: Any,
    called_scope: CalledServiceInvocation,
    payload: dict[str, Any],
    *,
    reviewed: Any,
) -> dict[str, Any]:
    if _binding(called_scope).native_branch != "programme_planning":
        return blocked("native_research_branch_changed")
    request = validate_request("research.buildPlan", payload)
    if _profile_spec(reviewed, GOAL_PLAN_PLUGIN) is None:
        return blocked("research_plan_provider_unavailable")

    staged_request = await _call_child(
        dispatcher,
        called_scope,
        "artifacts.read",
        {"artifact_ref": request["task_ref"], "max_bytes": MAX_NORMALIZED_BYTES, "offset": 0},
    )
    if staged_request["status"] != "succeeded":
        return blocked(staged_request["reason_code"])
    plan_request = _strict_json_object(staged_request["value"]["content"])
    if (
        plan_request is None
        or set(plan_request) != _REQUEST_KEYS
        or plan_request.get("schema_version") != 1
        or type(plan_request.get("limits_ceiling")) is not dict
        or type(plan_request.get("output_caps")) is not dict
        or type(plan_request.get("public_brief_ref")) is not dict
    ):
        return blocked("research_plan_request_invalid")

    caps = plan_request["output_caps"]
    input_refs: list[list[dict[str, Any]]] = [
        [plan_request["public_brief_ref"]],
        [{"producer_step_id": "plan_queries", "output_slot": "queries", "json_pointer": ""}],
        [
            {"producer_step_id": "search_public", "output_slot": "manifest", "json_pointer": ""},
            {"producer_step_id": "search_public", "output_slot": "selection", "json_pointer": ""},
        ],
        [{"producer_step_id": "extract_sources", "output_slot": "snapshots", "json_pointer": ""}],
    ]
    steps = [
        {
            "step_id": step_id,
            "capability_id": capability_id,
            "capability_version": 1,
            "input_refs": input_refs[index],
            "output_slots": [
                {"slot": slot, "artifact_type": artifact_type, "max_bytes": caps.get(slot)}
                for slot, artifact_type in outputs
            ],
        }
        for index, (step_id, capability_id, outputs) in enumerate(_PLAN_STAGES)
    ]
    plan = {
        "schema_version": 1,
        "plan_id": plan_request["plan_id"],
        "programme_id": plan_request["programme_id"],
        "programme_revision": plan_request["programme_revision"],
        "goal_id": plan_request["goal_id"],
        "goal_revision": plan_request["goal_revision"],
        "grant_id": plan_request["grant_id"],
        "grant_revision": plan_request["grant_revision"],
        "public_brief_digest": plan_request["public_brief_digest"],
        "route_epoch": plan_request["route_epoch"],
        "strategy_binding": plan_request["strategy_binding"],
        "issued_at": plan_request["issued_at"],
        "deadline_at": plan_request["deadline_at"],
        "idempotency_key": plan_request["idempotency_key"],
        "limits": dict(plan_request["limits_ceiling"]),
        "steps": steps,
    }
    content = _bounded_plan(plan)
    if content is None:
        return blocked("research_plan_output_invalid")

    staged = await _call_child(
        dispatcher,
        called_scope,
        "artifacts.stage",
        {
            "request_ref": "research-plan",
            "content": content,
            "content_digest": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        },
    )
    if staged["status"] != "succeeded":
        return blocked(staged["reason_code"])
    return succeeded("research.buildPlan", {"plan_ref": staged["value"]["artifact_ref"], "revision": 1})


async def _execute_accepted(
    dispatcher: Any,
    called_scope: CalledServiceInvocation,
    payload: dict[str, Any],
    *,
    reviewed: Any,
) -> dict[str, Any]:
    if _binding(called_scope).native_branch != "programme_discovery":
        return blocked("native_research_branch_changed")
    request = validate_request("research.executeAccepted", payload)
    if _profile_spec(reviewed, GUARDIAN_RESEARCH_PLUGIN) is None:
        return blocked("research_consumer_unavailable")

    staged = await _call_child(
        dispatcher,
        called_scope,
        "artifacts.read",
        {"artifact_ref": request["plan_ref"], "max_bytes": MAX_NORMALIZED_BYTES, "offset": 0},
    )
    if staged["status"] != "succeeded":
        return blocked(staged["reason_code"])
    accepted = _parse_extraction_request(staged["value"]["content"])
    if accepted is None:
        return blocked("research_extraction_request_invalid")

    job = await _call_child(dispatcher, called_scope, "tasks.inspect", {"job_ref": accepted["job_ref"]})
    if job["status"] != "succeeded":
        return blocked(job["reason_code"])
    if job["value"]["state"] != "running" or any(
        source["artifact_ref"] not in job["value"]["artifact_refs"] for source in accepted["sources"]
    ):
        return blocked("research_job_not_executable")

    if _source_config_and_digest(reviewed) is None:
        return blocked("source_extraction_provider_unavailable")

    for source in accepted["sources"]:
        source_slot = source["source_slot"]

        async def _reject(reason: str) -> dict[str, Any] | None:
            recorded = await _call_child(
                dispatcher,
                called_scope,
                "tasks.checkpoint",
                {"checkpoint_ref": f"source-rejected:{source_slot}:{reason}"},
            )
            return None if recorded["status"] == "succeeded" else blocked(recorded["reason_code"])

        extracted = await _extract_source(
            dispatcher,
            called_scope,
            {
                "artifact_ref": source["artifact_ref"],
                "acquisition_receipt_ref": source["acquisition_receipt_ref"],
                "source_slot": source_slot,
                "first_line": 1,
                "last_line": MAX_SOURCE_LINES,
            },
            reviewed=reviewed,
        )
        if extracted["status"] != "succeeded":
            reason_code = extracted["reason_code"]
            if reason_code not in SOURCE_REJECTIONS:
                return blocked(reason_code)
            failed = await _reject(reason_code)
            if failed is not None:
                return failed
            continue

        value = extracted["value"]
        content = _canonical({
            "schema_version": 1,
            "source_slot": source_slot,
            "input_digest": value["input_digest"],
            "provider_digest": value["provider_digest"],
            "config_digest": value["config_digest"],
            "text": "".join(item["text"] for item in value["evidence"]),
        })
        if len(content.encode("utf-8")) > MAX_NORMALIZED_BYTES:
            failed = await _reject("source_output_oversize")
            if failed is not None:
                return failed
            continue

        snapshot = await _call_child(
            dispatcher,
            called_scope,
            "artifacts.stage",
            {
                "request_ref": f"snapshot:{source_slot}",
                "content": content,
                "content_digest": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            },
        )
        if snapshot["status"] != "succeeded":
            if snapshot["reason_code"] in SOURCE_REJECTIONS:
                continue
            return blocked(snapshot["reason_code"])

        readback = await _call_child(
            dispatcher,
            called_scope,
            "artifacts.read",
            {"artifact_ref": snapshot["value"]["artifact_ref"], "max_bytes": MAX_NORMALIZED_BYTES, "offset": 0},
        )
        if readback["status"] != "succeeded":
            return blocked(readback["reason_code"])
        if readback["value"]["digest"] != snapshot["value"]["digest"]:
            return blocked("research_snapshot_readback_changed")

    settled = await _call_child(dispatcher, called_scope, "tasks.inspect", {"job_ref": accepted["job_ref"]})
    if settled["status"] != "succeeded":
        return blocked(settled["reason_code"])
    return succeeded(
        "research.executeAccepted",
        {
            "job_ref": settled["value"]["job_ref"],
            "revision": settled["value"]["revision"],
            "state": settled["value"]["state"],
        },
    )


async def dispatch_native_research(
    dispatcher: Any,
    frame: Mapping[str, Any],
    payload: dict[str, Any],
    called_scope: CalledServiceInvocation,
) -> dict[str, Any]:
    """Entry point from ``NativeServiceDispatcher.dispatch`` for research methods."""
    reviewed = _validate_host_composition(called_scope)
    method = frame["method"]
    if method == "research.buildPlan":
        return await _build_plan(dispatcher, called_scope, payload, reviewed=reviewed)
    if method == "research.executeAccepted":
        return await _execute_accepted(dispatcher, called_scope, payload, reviewed=reviewed)
    if method == "source-extraction.extract":
        return await _extract_source(dispatcher, called_scope, payload, reviewed=reviewed)
    raise NativeServiceBlocked("native_method_candidate_not_bound")


__all__ = [
    "FormatProvider",
    "GOAL_PLAN_PLUGIN",
    "GUARDIAN_RESEARCH_PLUGIN",
    "MAX_NORMALIZED_BYTES",
    "RESEARCH_PLUGIN",
    "SOURCE_EXTRACTION_PLUGIN",
    "bind_active_host",
    "dispatch_native_research",
    "is_native_research_bound",
]

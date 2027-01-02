"""Focused security and edge-case tests for native research & feed owners (#1026)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.runtime_plugins import native_host as native_host_mod
from src.runtime_plugins.dispatch import (
    CalledServiceInvocation,
    NativeServiceDispatcher,
    OriginalServiceInvocation,
)
from src.runtime_plugins.native_feed import (
    MAX_FEED_INPUT_BYTES,
    FeedElement,
    FeedRejected,
    FeedRejectionReason,
    feed_text,
    parse_xml,
)
from src.runtime_plugins.native_host import NativeCompositionError, build_native_composition
from src.runtime_plugins.native_research import (
    _active_host,
    _parse_extraction_request,
    _parse_raw_envelope,
    _strict_json_object,
    bind_active_host,
    is_native_research_bound,
)
from src.runtime_plugins.ownership import CompositionDependency, RuntimeCompositionBinding
from src.runtime_plugins.profiles import REVIEWED_PROFILE_PATH, reviewed_connector_pins
from src.runtime_plugins.trust import is_pinned_domain


def _minimal_binding(method: str, branch: str) -> RuntimeCompositionBinding:
    from src.runtime_plugins.ownership import BINDING_SCHEMA, closure_dependencies, method_closure

    deps = tuple(
        CompositionDependency(
            domain,
            "legacy" if is_pinned_domain(domain) else "native",
            1,
            "a" * 64,
        )
        for domain in closure_dependencies(method, branch, goal_bound=False)
    )
    return RuntimeCompositionBinding(
        runtime_domain="seraph.research.v1" if method.startswith("research.") else "seraph.source-extraction.v1",
        origin_method=method,
        native_branch=branch,
        allowed_child_methods=method_closure(method, branch),
        dependency_vector=deps,
        host_package_digest="b" * 64,
        host_composition_digest="c" * 64,
        goal_bound=False,
        schema_version=BINDING_SCHEMA,
    )


def test_parse_xml_rejects_lone_surrogate_as_malformed():
    with pytest.raises(FeedRejected) as exc_info:
        parse_xml("<rss><channel><title>\ud800</title></channel></rss>")
    assert exc_info.value.reason == FeedRejectionReason.MALFORMED.value


def test_parse_xml_handles_chunked_262kb_feed_with_incremental_byte_count():
    # Thousands of tiny text chunks separated by empty processing instructions
    # would trigger O(N^2) re-encoding if _append re-encoded current.text.
    prefix = "<rss><channel><title>"
    suffix = "</title></channel></rss>"
    unit = "a<??>"
    repeats = (MAX_FEED_INPUT_BYTES - len(prefix) - len(suffix)) // len(unit)
    body = prefix + (unit * repeats) + suffix
    assert len(body.encode("utf-8")) <= MAX_FEED_INPUT_BYTES

    root = parse_xml(body)
    title = root.children[0].children[0]
    assert isinstance(title, FeedElement)
    assert title.byte_count == len(title.text.encode("utf-8")) == repeats


def test_parse_xml_rejects_oversized_multibyte_and_char_count():
    # Over MAX_FEED_INPUT_BYTES in UTF-8 bytes even when char count is below limit.
    multi = "<rss><title>" + ("\u20ac" * 90_000) + "</title></rss>"
    assert len(multi) < MAX_FEED_INPUT_BYTES
    assert len(multi.encode("utf-8")) > MAX_FEED_INPUT_BYTES
    with pytest.raises(FeedRejected) as exc_info:
        parse_xml(multi)
    assert exc_info.value.reason == FeedRejectionReason.OVERSIZE.value

    # Over MAX_FEED_INPUT_BYTES in characters.
    with pytest.raises(FeedRejected) as exc_info:
        parse_xml("a" * (MAX_FEED_INPUT_BYTES + 1))
    assert exc_info.value.reason == FeedRejectionReason.OVERSIZE.value


def test_atom_xhtml_skips_noscript_body():
    atom = (
        '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">'
        "<title>Log</title><entry><title>Item</title>"
        '<content type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml">'
        "<p>Keep</p><noscript>Drop me</noscript><p>Also keep</p>"
        "</div></content></entry></feed>"
    )
    rendered = feed_text(atom)
    assert "Keep" in rendered and "Also keep" in rendered
    assert "Drop me" not in rendered


@pytest.mark.parametrize(
    "raw",
    [
        '{"a": 1, "a": 2}',
        '{"a": NaN}',
        '{"a": Infinity}',
        '{"a": -Infinity}',
        "[" * 20 + "]" * 20,
        "[]",
        "\ud800",
    ],
)
def test_strict_json_object_rejects_duplicates_nonfinite_depth_and_non_objects(raw: str):
    assert _strict_json_object(raw) is None


@pytest.mark.parametrize("bad_slot", [-1, 4, 999, "0", True])
def test_parse_extraction_request_and_raw_envelope_reject_out_of_range_slot(bad_slot):
    req = json.dumps({
        "schema_version": 1,
        "job_ref": "job-1",
        "pins": {},
        "sources": [{
            "source_slot": bad_slot,
            "artifact_ref": "art-1",
            "acquisition_receipt_ref": "rcpt-1",
        }],
    })
    assert _parse_extraction_request(req) is None

    env = json.dumps({
        "schema_version": 1,
        "source_slot": bad_slot,
        "media_type": "text/plain",
        "body": "ok",
    })
    assert _parse_raw_envelope(env) is None


@pytest.mark.asyncio
async def test_bind_active_host_resets_on_exception_and_cancellation():
    fake_host = native_host_mod.NativeCompositionHost()
    assert _active_host() is None
    assert is_native_research_bound() is False

    with pytest.raises(RuntimeError, match="boom"):
        with bind_active_host(fake_host):
            assert _active_host() is fake_host
            assert is_native_research_bound() is True
            raise RuntimeError("boom")
    assert _active_host() is None
    assert is_native_research_bound() is False

    started = asyncio.Event()

    async def _cancellable():
        with bind_active_host(fake_host):
            assert _active_host() is fake_host
            started.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(_cancellable())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _active_host() is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "branch", "payload", "expected_reason"),
    [
        ("research.buildPlan", "programme_planning", {"task_ref": "req-1"}, "native_research_plan_not_bound"),
        ("research.executeAccepted", "programme_discovery", {"plan_ref": "plan-1"}, "native_research_execution_not_bound"),
        ("source-extraction.extract", "base", {
            "artifact_ref": "art-1",
            "acquisition_receipt_ref": "rcpt-1",
            "source_slot": 0,
            "first_line": 1,
            "last_line": 10,
        }, "native_research_execution_not_bound"),
    ],
)
async def test_research_methods_reject_unbound_or_legacy_caller(method, branch, payload, expected_reason):
    binding = _minimal_binding(method, branch)
    boot_nonce = "d" * 64
    scope = OriginalServiceInvocation(
        witness={
            "invocation_ref": "inv-1",
            "original_deadline_at": 9_999_999_999_000,
            "package_digest": binding.host_package_digest,
            "host_composition_digest": binding.host_composition_digest,
            "host_boot_nonce": boot_nonce,
        },
        binding=binding,
        host_boot_nonce=boot_nonce,
    )
    called_scope = CalledServiceInvocation(
        scope, method, binding.epoch_for(method), 9_999_999_999_000, "req-1", boot_nonce
    )
    frame = {
        "protocol": 1,
        "boot_nonce": boot_nonce,
        "request_id": "req-1",
        "seq": 1,
        "kind": "request",
        "method": method,
        "invocation_ref": "inv-1",
        "composition_epoch": binding.epoch_for(method),
        "composition_digest": binding.host_composition_digest,
        "package_digest": binding.host_package_digest,
        "deadline_at": 9_999_999_999_000,
        "payload": payload,
    }
    dispatcher = NativeServiceDispatcher()
    # Unbound (e.g. cordis_legacy RPC callback path) must never enter native_research.
    result = await dispatcher.dispatch(frame, called_scope=called_scope)
    assert result == {"status": "blocked", "reason_code": expected_reason, "memory_status": "no_learning"}

    # Even a spoofed duck-typed object must be rejected by strict NativeCompositionHost check.
    spoof = SimpleNamespace(admitting=True, boot_nonce=boot_nonce, reviewed=None)
    with bind_active_host(spoof):
        result = await dispatcher.dispatch(frame, called_scope=called_scope)
    assert result == {"status": "blocked", "reason_code": expected_reason, "memory_status": "no_learning"}


def test_build_native_composition_fails_closed_on_invalid_or_tampered_profile(monkeypatch):
    valid = json.loads(REVIEWED_PROFILE_PATH.read_text(encoding="utf-8"))
    connector_root = Path(__file__).resolve().parents[1] / "src"

    # Duplicate plugin ID.
    dup = json.loads(json.dumps(valid))
    dup["plugins"].append(dup["plugins"][0])
    monkeypatch.setattr(native_host_mod, "_discover_reviewed_connectors_profile", lambda: (dup, connector_root))
    with pytest.raises(NativeCompositionError) as exc_dup:
        build_native_composition()
    assert exc_dup.value.reason_code == "native_profile_invalid"

    # Non-dict config on a plugin.
    bad_cfg = json.loads(json.dumps(valid))
    next(item for item in bad_cfg["plugins"] if item["id"] == "seraph.source-extraction.v1")["config"] = "bad"
    monkeypatch.setattr(native_host_mod, "_discover_reviewed_connectors_profile", lambda: (bad_cfg, connector_root))
    with pytest.raises(NativeCompositionError) as exc_cfg:
        build_native_composition()
    assert exc_cfg.value.reason_code == "native_profile_invalid"

    # Tampered connector manifest digest.
    tampered = json.loads(json.dumps(valid))
    conn_spec = next(item for item in tampered["plugins"] if item["id"] == "seraph.connectors.v1")
    conn_spec["config"]["providers"]["gmail"] = "0" * 64
    monkeypatch.setattr(native_host_mod, "_discover_reviewed_connectors_profile", lambda: (tampered, connector_root))
    with pytest.raises(NativeCompositionError) as exc_tampered:
        build_native_composition()
    assert exc_tampered.value.reason_code == "native_profile_invalid"


def test_reviewed_connector_pins_rejects_symlink_profile(tmp_path, monkeypatch):
    real = tmp_path / "real-profile.json"
    real.write_bytes(REVIEWED_PROFILE_PATH.read_bytes())
    link = tmp_path / "profile.json"
    link.symlink_to(real)
    monkeypatch.setattr("src.runtime_plugins.profiles.REVIEWED_PROFILE_PATH", link)
    monkeypatch.setattr("src.runtime_plugins.profiles.REVIEWED_CONNECTOR_ROOT", Path(__file__).resolve().parents[1] / "src")
    assert reviewed_connector_pins() == {}

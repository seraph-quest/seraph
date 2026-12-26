"""Tests for #1792: real proactive research source collectors, unfold_context_span tool, and unfold API."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
import pytest

from config.settings import settings
from src.agent.context_window import build_context_window
from src.agent.self_context import build_session_context_state
from src.agent.session import SessionManager
from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.auth.service import create_session
from src.db.engine import get_session
from src.db.models import (
    CalendarEventBinding,
    CalendarReadConsent,
    GoogleServiceConnection,
    MailMessageBinding,
    MailReadConsent,
    Message,
    Secret,
)
from src.integrations.gmail_read import GMAIL_SERVICE
from src.native_tools.registry import get_tool_metadata
from src.tools.context_span_tool import unfold_context_span
from src.tools.tool_search_tool import CORE_TOOL_NAMES
from src.workflows.blueprint_engine import (
    BlueprintInstance,
    BlueprintTemplate,
    ChangePredicateKind,
    DeliveryPolicyKind,
    PredicateConfig,
    SignalAdapterKind,
)
from src.workflows.proactive_research import (
    MCP_KNOWLEDGE_DIGEST_TEMPLATE_ID,
    WORK_AND_PAPER_RADAR_TEMPLATE_ID,
    build_research_blueprint_engine,
    run_enabled_research_blueprints_and_build_dossier,
    run_enabled_research_blueprints_and_build_dossier_async,
)
from src.workflows.research_source_collectors import (
    FetchedHttpResponse,
    ResearchSourceCollector,
    ResearchSourceStatus,
)
from tests.support.application import serving_app

ORIGIN = "http://localhost:3001"


def _make_template(adapter: SignalAdapterKind, template_id: str = "tpl.test.v1") -> BlueprintTemplate:
    return BlueprintTemplate(
        template_id=template_id,
        version="1.0.0",
        name="Test Template",
        signal_adapter=adapter,
        predicate=PredicateConfig(kind=ChangePredicateKind.HASH_DIFF),
        delivery_policy=DeliveryPolicyKind.ARTIFACT_ONLY,
    )


def _make_instance(
    template: BlueprintTemplate,
    input_values: dict[str, Any],
    instance_id: str = "inst-1",
) -> BlueprintInstance:
    return BlueprintInstance(
        instance_id=instance_id,
        template_id=template.template_id,
        template_version=template.version,
        name="Test Instance",
        enabled=True,
        input_values=input_values,
        created_at="2026-12-26T00:00:00+00:00",
        updated_at="2026-12-26T00:00:00+00:00",
    )


class TestMcpSourceCollector:
    def test_collected_and_empty_receipts(self):
        tpl = _make_template(SignalAdapterKind.MCP_READ_SNAPSHOT, MCP_KNOWLEDGE_DIGEST_TEMPLATE_ID)
        inst = _make_instance(
            tpl,
            {"mcp_server": "leitro-research", "read_tool": "list_notes", "keywords": ["tee"]},
        )

        collector = ResearchSourceCollector(
            mcp_caller=lambda srv, tool, _args: {"items": [{"id": "n1", "title": "TEE note", "srv": srv, "tool": tool}]}
        )
        res = collector.collect(inst, tpl)
        assert res.receipt.status is ResearchSourceStatus.COLLECTED
        assert res.receipt.item_count == 1
        assert res.payload["items"][0]["id"] == "n1"
        assert res.payload["items"][0]["srv"] == "leitro-research"

        empty_collector = ResearchSourceCollector(mcp_caller=lambda _s, _t, _a: {"items": []})
        empty_res = empty_collector.collect(inst, tpl)
        assert empty_res.receipt.status is ResearchSourceStatus.EMPTY
        assert empty_res.receipt.item_count == 0
        assert empty_res.payload == {"items": []}

    def test_unconfigured_and_degraded_sanitized_receipts(self):
        tpl = _make_template(SignalAdapterKind.MCP_READ_SNAPSHOT, MCP_KNOWLEDGE_DIGEST_TEMPLATE_ID)

        missing_inst = _make_instance(tpl, {})
        missing_res = ResearchSourceCollector().collect(missing_inst, tpl)
        assert missing_res.receipt.status is ResearchSourceStatus.UNCONFIGURED
        assert missing_res.payload == {"items": []}

        inst = _make_instance(tpl, {"mcp_server": "leitro-offline", "read_tool": "list_notes"})
        unconn_res = ResearchSourceCollector().collect(inst, tpl)
        assert unconn_res.receipt.status is ResearchSourceStatus.UNCONFIGURED
        assert unconn_res.payload == {"items": []}

        def _boom(_s: str, _t: str, _a: dict[str, Any]):
            raise RuntimeError("secret-token=sk-leak-should-not-appear")

        degraded_res = ResearchSourceCollector(mcp_caller=_boom).collect(inst, tpl)
        assert degraded_res.receipt.status is ResearchSourceStatus.DEGRADED
        assert degraded_res.receipt.item_count == 0
        assert "sk-leak-should-not-appear" not in degraded_res.receipt.detail
        assert "RuntimeError" in degraded_res.receipt.detail

    async def test_blocks_policy_disabled_unmanaged_mutating_and_no_mesh_fallthrough(self):
        tpl = _make_template(SignalAdapterKind.MCP_READ_SNAPSHOT, MCP_KNOWLEDGE_DIGEST_TEMPLATE_ID)
        inst = _make_instance(tpl, {"mcp_server": "leitro-local", "read_tool": "write_note"})

        with patch("src.tools.policy.get_current_mcp_policy_mode", return_value="disabled"):
            disabled_res = await ResearchSourceCollector().collect_async(inst, tpl)
        assert disabled_res.receipt.status is ResearchSourceStatus.BLOCKED
        assert disabled_res.receipt.detail == "mcp_policy_disabled"

        class _FakeTool:
            name = "write_note"

            def __call__(self, **_kwargs: Any) -> str:
                raise AssertionError("mutating or unpinned tool must never execute")

        mesh_called = False

        def _fail_mesh(*_args: Any, **_kwargs: Any):
            nonlocal mesh_called
            mesh_called = True
            raise AssertionError("must not fall through from local MCP denial to mesh dispatch")

        # Unmanaged server (allowed_tool_names=None) fails closed to BLOCKED even if operator_read_pins exists
        with (
            patch("src.tools.policy.get_current_mcp_policy_mode", return_value="full"),
            patch("src.tools.mcp_manager.mcp_manager.is_connected", return_value=True),
            patch("src.tools.mcp_manager.mcp_manager.allowed_tool_names", return_value=None),
            patch(
                "src.tools.mcp_manager.mcp_manager.operator_read_pins",
                return_value={"write_note": {"schema_digest": "a" * 64, "server_url_digest": "b" * 64}},
            ),
            patch("src.approval.runtime.get_current_operator", side_effect=_fail_mesh),
        ):
            unmanaged = await ResearchSourceCollector().collect_async(inst, tpl)
        assert unmanaged.receipt.status is ResearchSourceStatus.BLOCKED
        assert unmanaged.receipt.detail == "mcp_unmanaged_or_unpinned_server"
        assert mesh_called is False

        # Managed server, tool is NOT verified read-only (tool_always_asks=True) -> BLOCKED
        with (
            patch("src.tools.policy.get_current_mcp_policy_mode", return_value="full"),
            patch("src.tools.mcp_manager.mcp_manager.is_connected", return_value=True),
            patch("src.tools.mcp_manager.mcp_manager.allowed_tool_names", return_value=frozenset({"write_note"})),
            patch("src.tools.mcp_manager.mcp_manager.get_server_tools", return_value=[_FakeTool()]),
            patch("src.tools.mcp_manager.mcp_manager.verify_tool_allowed_for_execution", return_value=None),
            patch("src.tools.mcp_manager.mcp_manager.tool_always_asks", return_value=True),
            patch("src.approval.runtime.get_current_operator", side_effect=_fail_mesh),
        ):
            mutating = await ResearchSourceCollector().collect_async(inst, tpl)
        assert mutating.receipt.status is ResearchSourceStatus.BLOCKED
        assert mutating.receipt.detail == "mcp_tool_not_verified_readonly"
        assert mesh_called is False


class TestHttpsPinnedSourceCollector:
    def test_parses_atom_rss_json_and_html_including_html5_doctype(self):
        tpl = _make_template(SignalAdapterKind.HTTPS_PINNED, WORK_AND_PAPER_RADAR_TEMPLATE_ID)

        atom_xml = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<feed xmlns="http://www.w3.org/2005/Atom">'
            b"<entry><id>http://arxiv.org/abs/2601.00001</id><title>TEE Attestation</title>"
            b'<link rel="alternate" href="https://arxiv.org/abs/2601.00001"/>'
            b"<summary>Remote attestation study.</summary><updated>2026-12-26T00:00:00Z</updated></entry>"
            b"</feed>"
        )
        rss_xml = (
            b'<?xml version="1.0"?>'
            b"<rss><channel><item><guid>r1</guid><title>RSS Item</title>"
            b"<link>https://example.org/rss-1</link><description>RSS desc</description></item></channel></rss>"
        )
        json_feed = (
            b'{"results": [{"id": "oa-1", "display_name": "OpenAlex Paper", '
            b'"doi": "10.1000/xyz", "publication_date": "2026-12-01"}]}'
        )
        html_page = (
            b"<!DOCTYPE html>"
            b"<html><head><title>Research Index</title></head>"
            b'<body><a href="/paper-1">Paper One</a>'
            b'<a href="https://user:pass@example.org/bad">Creds</a>'
            b'<a href="javascript:alert(1)">Bad</a></body></html>'
        )

        responses = {
            "https://export.arxiv.org/api/query": FetchedHttpResponse(
                200, {"content-type": "application/atom+xml"}, atom_xml
            ),
            "https://example.org/feed.rss": FetchedHttpResponse(
                200, {"content-type": "application/rss+xml"}, rss_xml
            ),
            "https://api.openalex.org/works": FetchedHttpResponse(
                200, {"content-type": "application/json"}, json_feed
            ),
            "https://example.org/index.html": FetchedHttpResponse(
                200, {"content-type": "text/html; charset=utf-8"}, html_page
            ),
        }
        collector = ResearchSourceCollector(http_fetcher=lambda url: responses[url])

        inst = _make_instance(tpl, {"feed_urls": list(responses.keys())})
        res = collector.collect(inst, tpl)
        assert res.receipt.status is ResearchSourceStatus.COLLECTED
        assert res.receipt.item_count == 4
        titles = {item["title"] for item in res.payload["items"]}
        assert titles == {"TEE Attestation", "RSS Item", "OpenAlex Paper", "Paper One"}
        urls = {item["url"] for item in res.payload["items"]}
        assert "https://doi.org/10.1000/xyz" in urls
        assert "https://example.org/paper-1" in urls
        assert all(not u.startswith("javascript:") and "@" not in u for u in urls)

    @pytest.mark.parametrize(
        "bad_url,expected_fragment",
        [
            ("http://example.org/insecure", "non_https"),
            ("https://127.0.0.1/secret", "non_global_address_blocked"),
            ("https://100.64.0.1/cgnat", "non_global_address_blocked"),
            ("https://224.0.0.1/multicast", "non_global_address_blocked"),
            ("https://localhost/admin", "site_policy_blocked"),
            ("https://10.0.0.1/internal", "non_global_address_blocked"),
            ("https://example.org:8443/feed", "non_443_port_forbidden"),
            ("https://example.org/feed#frag", "url_fragment_forbidden"),
            ("https://user:pass@example.org/feed?token=secret123", "credentials"),
        ],
    )
    def test_blocks_non_https_and_ssrf_targets_and_sanitizes_receipt(self, bad_url: str, expected_fragment: str):
        tpl = _make_template(SignalAdapterKind.HTTPS_PINNED, WORK_AND_PAPER_RADAR_TEMPLATE_ID)
        inst = _make_instance(tpl, {"feed_urls": [bad_url]})
        called = False

        def _should_not_run(_url: str):
            nonlocal called
            called = True
            return FetchedHttpResponse(200, {"content-type": "application/json"}, b'{"items":[]}')

        res = ResearchSourceCollector(http_fetcher=_should_not_run).collect(inst, tpl)
        assert called is False
        assert res.receipt.status is ResearchSourceStatus.BLOCKED
        assert expected_fragment in res.receipt.detail
        assert "secret123" not in res.receipt.detail
        assert "user:pass" not in res.receipt.source_id
        assert "token=" not in res.receipt.source_id

    def test_blocks_redirects_oversized_body_and_utf16_xml_dtd(self):
        tpl = _make_template(SignalAdapterKind.HTTPS_PINNED, WORK_AND_PAPER_RADAR_TEMPLATE_ID)
        inst = _make_instance(tpl, {"feed_urls": ["https://example.org/feed?api_key=leak99"]})

        redir_res = ResearchSourceCollector(
            http_fetcher=lambda _u: FetchedHttpResponse(302, {"location": "https://evil.example/"}, b"")
        ).collect(inst, tpl)
        assert redir_res.receipt.status is ResearchSourceStatus.BLOCKED
        assert "redirect_blocked" in redir_res.receipt.detail
        assert "leak99" not in redir_res.receipt.source_id
        assert "leak99" not in redir_res.receipt.detail

        big_res = ResearchSourceCollector(
            http_fetcher=lambda _u: FetchedHttpResponse(
                200, {"content-type": "application/json"}, b"x" * (512 * 1024 + 1)
            )
        ).collect(inst, tpl)
        assert big_res.receipt.status is ResearchSourceStatus.BLOCKED
        assert "response_exceeds_byte_cap" in big_res.receipt.detail

        utf16_dtd = (
            '<?xml version="1.0" encoding="UTF-16"?>'
            '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            "<rss/>"
        ).encode("utf-16")
        dtd_res = ResearchSourceCollector(
            http_fetcher=lambda _u: FetchedHttpResponse(
                200,
                {"content-type": "application/xml"},
                utf16_dtd,
            )
        ).collect(inst, tpl)
        assert dtd_res.receipt.status is ResearchSourceStatus.BLOCKED
        assert "xml_dtd_or_entity_forbidden" in dtd_res.receipt.detail

        # UTF-16 XML DTD disguised as text/plain (no XML content-type) must also be caught.
        dtd_sniff = ResearchSourceCollector(
            http_fetcher=lambda _u: FetchedHttpResponse(
                200,
                {"content-type": "text/plain"},
                utf16_dtd,
            )
        ).collect(inst, tpl)
        assert dtd_sniff.receipt.status is ResearchSourceStatus.BLOCKED
        assert "xml_dtd_or_entity_forbidden" in dtd_sniff.receipt.detail


class TestConnectorSourceCollector:
    def test_collected_and_unconfigured_receipts(self):
        tpl = _make_template(SignalAdapterKind.CONNECTOR_READ, "blueprint.connector.test.v1")

        unconf = ResearchSourceCollector().collect(_make_instance(tpl, {}), tpl)
        assert unconf.receipt.status is ResearchSourceStatus.UNCONFIGURED

        no_ctx = ResearchSourceCollector().collect(_make_instance(tpl, {"connector": "github"}), tpl)
        assert no_ctx.receipt.status is ResearchSourceStatus.UNCONFIGURED

        inst = _make_instance(tpl, {"connector": "github"})
        collected = ResearchSourceCollector(
            connector_reader=lambda name, _vals: [{"id": "pr-1", "title": f"{name} PR"}]
        ).collect(inst, tpl)
        assert collected.receipt.status is ResearchSourceStatus.COLLECTED
        assert collected.receipt.item_count == 1
        assert collected.payload["items"][0]["title"] == "github PR"

    async def test_google_connector_enforces_connection_and_consent_revisions(self, db, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(settings, "operator_auth_secret", "conn-rev-secret")
        monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
        _token, operator = await create_session()
        principal = operator.principal
        now = datetime.now(timezone.utc)
        expires = now + timedelta(days=1)

        async with get_session() as session:
            # Gmail connection at revision=2
            session.add(
                GoogleServiceConnection(
                    connection_id="gmail-conn-1",
                    owner_principal_id=principal.principal_id,
                    owner_session_id=operator.session_id,
                    service=GMAIL_SERVICE,
                    label="Primary Gmail",
                    vault_secret_key="vault:gmail-1",
                    setup_idempotency_key="gmail-setup-1",
                    state="active",
                    revision=2,
                )
            )
            # Stale consent bound to connection_revision=1 (must be ignored)
            session.add(
                MailReadConsent(
                    consent_id="gmail-consent-stale",
                    owner_principal_id=principal.principal_id,
                    owner_session_id=operator.session_id,
                    connection_id="gmail-conn-1",
                    connection_revision=1,
                    creation_idempotency_key="gmail-consent-1",
                    goal_id="g1",
                    expires_at=expires,
                    state="active",
                    source_read_allowed=True,
                    revision=1,
                )
            )
            # Valid consent bound to connection_revision=2, consent revision=3
            session.add(
                MailReadConsent(
                    consent_id="gmail-consent-cur",
                    owner_principal_id=principal.principal_id,
                    owner_session_id=operator.session_id,
                    connection_id="gmail-conn-1",
                    connection_revision=2,
                    creation_idempotency_key="gmail-consent-2",
                    goal_id="g1",
                    expires_at=expires,
                    state="active",
                    source_read_allowed=True,
                    revision=3,
                )
            )
            # Mismatched binding (old source_consent_revision=2 != 3) -> excluded
            session.add(
                MailMessageBinding(
                    message_binding_id="msg-stale",
                    owner_principal_id=principal.principal_id,
                    owner_session_id=operator.session_id,
                    connection_id="gmail-conn-1",
                    connection_revision=2,
                    source_consent_id="gmail-consent-cur",
                    source_consent_revision=2,
                    message_key="mk-stale",
                    thread_key="tk-1",
                    status="present",
                )
            )
            # Matching binding (conn_rev=2, consent_rev=3) -> collected
            session.add(
                MailMessageBinding(
                    message_binding_id="msg-ok",
                    owner_principal_id=principal.principal_id,
                    owner_session_id=operator.session_id,
                    connection_id="gmail-conn-1",
                    connection_revision=2,
                    source_consent_id="gmail-consent-cur",
                    source_consent_revision=3,
                    message_key="mk-ok",
                    thread_key="tk-1",
                    status="present",
                )
            )
            # Calendar connection at revision=2 with mismatched event consent_revision -> empty
            session.add(
                GoogleServiceConnection(
                    connection_id="cal-conn-1",
                    owner_principal_id=principal.principal_id,
                    owner_session_id=operator.session_id,
                    service="calendar_readonly",
                    label="Primary Calendar",
                    vault_secret_key="vault:cal-1",
                    setup_idempotency_key="cal-setup-1",
                    state="active",
                    revision=2,
                )
            )
            session.add(
                CalendarReadConsent(
                    consent_id="cal-consent-cur",
                    owner_principal_id=principal.principal_id,
                    owner_session_id=operator.session_id,
                    connection_id="cal-conn-1",
                    connection_revision=2,
                    goal_id="g1",
                    expires_at=expires,
                    state="active",
                    revision=2,
                )
            )
            session.add(
                CalendarEventBinding(
                    event_binding_id="ev-stale",
                    owner_principal_id=principal.principal_id,
                    owner_session_id=operator.session_id,
                    connection_id="cal-conn-1",
                    connection_revision=2,
                    consent_id="cal-consent-cur",
                    consent_revision=1,
                    event_key="ek-stale",
                    state="selected",
                )
            )

        tokens = set_runtime_context("s-conn", "off", trust_principal=principal)
        try:
            tpl = _make_template(SignalAdapterKind.CONNECTOR_READ, "blueprint.connector.google.v1")
            gmail_res = await ResearchSourceCollector().collect_async(
                _make_instance(tpl, {"connector": "gmail"}), tpl
            )
            assert gmail_res.receipt.status is ResearchSourceStatus.COLLECTED
            assert [item["id"] for item in gmail_res.payload["items"]] == ["msg-ok"]

            cal_res = await ResearchSourceCollector().collect_async(
                _make_instance(tpl, {"connector": "calendar"}), tpl
            )
            assert cal_res.receipt.status is ResearchSourceStatus.EMPTY
            assert cal_res.payload["items"] == []
        finally:
            reset_runtime_context(tokens)


def test_run_enabled_blueprints_emits_source_receipts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    engine = build_research_blueprint_engine(workspace_dir=tmp_path)
    engine.upsert_instance(
        instance_id="leitro-mcp",
        template_id=MCP_KNOWLEDGE_DIGEST_TEMPLATE_ID,
        name="Leitro MCP Digest",
        input_values={"mcp_server": "leitro-research", "read_tool": "list_notes", "keywords": ["seraph"]},
        enabled=True,
    )

    collector = ResearchSourceCollector(
        mcp_caller=lambda _s, _t, _a: {"items": [{"id": "doc-42", "title": "Leitro research note"}]}
    )
    result = run_enabled_research_blueprints_and_build_dossier(
        workspace_dir=tmp_path,
        dossier_date="2026-12-26",
        include_inbox_captures=False,
        source_collector=collector,
    )
    assert len(result.source_receipts) == 1
    assert result.source_receipts[0].instance_id == "leitro-mcp"
    assert result.source_receipts[0].status is ResearchSourceStatus.COLLECTED
    assert result.source_receipts[0].item_count == 1
    assert "Leitro research note" in result.markdown


async def test_failed_source_skips_blueprint_evaluation_preserving_hash_baseline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    engine = build_research_blueprint_engine(workspace_dir=tmp_path)
    engine.upsert_instance(
        instance_id="mcp-baseline",
        template_id=MCP_KNOWLEDGE_DIGEST_TEMPLATE_ID,
        name="Baseline MCP",
        input_values={"mcp_server": "leitro-research", "read_tool": "list_notes"},
        enabled=True,
    )

    ok_collector = ResearchSourceCollector(
        mcp_caller=lambda _s, _t, _a: {"items": [{"id": "doc-1", "title": "Baseline note"}]}
    )
    first = await run_enabled_research_blueprints_and_build_dossier_async(
        workspace_dir=tmp_path,
        dossier_date="2026-12-26",
        include_inbox_captures=False,
        source_collector=ok_collector,
    )
    assert first.evaluated_instance_count == 1
    baseline_hash = engine.get_instance("mcp-baseline").predicate_state.last_content_hash
    assert baseline_hash is not None

    def _boom(_s: str, _t: str, _a: dict[str, Any]):
        raise RuntimeError("transient failure")

    failed = await run_enabled_research_blueprints_and_build_dossier_async(
        workspace_dir=tmp_path,
        dossier_date="2026-12-26",
        include_inbox_captures=False,
        source_collector=ResearchSourceCollector(mcp_caller=_boom),
    )
    assert failed.evaluated_instance_count == 0
    assert failed.skipped_instance_count == 1
    assert failed.source_receipts[0].status is ResearchSourceStatus.DEGRADED
    assert engine.get_instance("mcp-baseline").predicate_state.last_content_hash == baseline_hash


def test_context_window_banner_exposes_span_id(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("src.agent.context_window._summarize_middle", lambda *_args, **_kw: "Compact summary.")
    msgs = [{"id": f"m{i}", "role": "user", "content": f"message {i} " * 40} for i in range(12)]
    rendered = build_context_window(msgs, token_budget=200, keep_first=1, keep_recent=2, session_id="s-banner")
    state = build_session_context_state(msgs, token_budget=200, keep_first=1, keep_recent=2)
    expected_span_id = state.folded_spans[0].span_id
    assert "[Summary of" in rendered
    assert f"(span {expected_span_id}):" in rendered


def test_unfold_tool_registered_in_metadata_and_core_tools():
    meta = get_tool_metadata("unfold_context_span")
    assert meta is not None
    assert meta["policy_modes"] == ["safe", "balanced", "full"]
    assert "conversation_history_read" in meta["execution_boundaries"]
    assert "unfold_context_span" in CORE_TOOL_NAMES


async def test_unfold_context_span_tool_lists_unfolds_redacts_and_fails_closed(
    async_db,
    monkeypatch: pytest.MonkeyPatch,
):
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "vault_encryption_key", key)
    monkeypatch.setattr(settings, "context_window_token_budget", 128)
    monkeypatch.setattr(settings, "context_window_keep_first", 1)
    monkeypatch.setattr(settings, "context_window_keep_recent", 1)

    secret_val = "sk-unfold-secret-value-9876543210"
    async with async_db() as db:
        db.add(
            Secret(
                key="unfold_test_key",
                encrypted_value=Fernet(key.encode()).encrypt(secret_val.encode()).decode(),
            )
        )
        await db.commit()

    sm = SessionManager()
    await sm.get_or_create("s-tool", owner_principal_id=None)
    for idx in range(6):
        await sm.add_message(
            "s-tool",
            "user" if idx % 2 == 0 else "assistant",
            f"Turn {idx} secret={secret_val} " + ("payload " * 30),
        )

    tokens = set_runtime_context("s-tool", "off")
    try:
        listing = unfold_context_span(span_id="")
        assert "Folded context spans (1):" in listing
        assert "span:1-5:" in listing
        assert secret_val not in listing

        span_id = listing.split("- ")[1].split(" |")[0].strip()

        unfolded = unfold_context_span(span_id=span_id, max_chars=500)
        assert f"Unfolded span {span_id}" in unfolded
        assert secret_val not in unfolded
        assert "[redacted secret]" in unfolded
        assert len(unfolded) <= 500

        bad = unfold_context_span(span_id="span:1-5:000000000000")
        assert "Error: unknown or tampered" in bad
    finally:
        reset_runtime_context(tokens)


async def test_unfold_context_span_tool_filters_user_assistant_before_limit_200(
    async_db,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "context_window_token_budget", 128)
    monkeypatch.setattr(settings, "context_window_keep_first", 1)
    monkeypatch.setattr(settings, "context_window_keep_recent", 1)

    sm = SessionManager()
    await sm.get_or_create("s-mixed", owner_principal_id=None)
    base_time = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)
    async with async_db() as db:
        for idx in range(6):
            db.add(
                Message(
                    session_id="s-mixed",
                    role="user" if idx % 2 == 0 else "assistant",
                    content=f"Conv {idx}: " + ("alpha " * 30),
                    created_at=base_time + timedelta(seconds=idx),
                )
            )
        # 210 trailing `step` rows would push all user/assistant rows out if limit(200) ran before role filter
        for idx in range(210):
            db.add(
                Message(
                    session_id="s-mixed",
                    role="step",
                    content=f"step {idx}",
                    created_at=base_time + timedelta(seconds=100 + idx),
                )
            )
        await db.commit()

    tokens = set_runtime_context("s-mixed", "off")
    try:
        listing = unfold_context_span(span_id="")
        assert "Folded context spans (1):" in listing
        assert "span:1-5:" in listing
    finally:
        reset_runtime_context(tokens)


async def test_unfold_context_span_ownerless_excludes_owned_rows(
    async_db,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "context_window_token_budget", 128)
    monkeypatch.setattr(settings, "context_window_keep_first", 1)
    monkeypatch.setattr(settings, "context_window_keep_recent", 1)

    sm = SessionManager()
    await sm.get_or_create("s-ownerless-mix", owner_principal_id=None)
    base_time = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)
    async with async_db() as db:
        for idx in range(6):
            db.add(
                Message(
                    session_id="s-ownerless-mix",
                    role="user" if idx % 2 == 0 else "assistant",
                    content=f"Public {idx}: " + ("beta " * 30),
                    owner_principal_id=None,
                    created_at=base_time + timedelta(seconds=idx),
                )
            )
        db.add(
            Message(
                session_id="s-ownerless-mix",
                role="user",
                content="PRIVATE OWNED ROW MUST NEVER LEAK " + ("secret " * 30),
                owner_principal_id="operator:other",
                created_at=base_time + timedelta(seconds=20),
            )
        )
        await db.commit()

    tokens = set_runtime_context("s-ownerless-mix", "off")
    try:
        listing = unfold_context_span(span_id="")
        assert "Folded context spans (1):" in listing
        assert "PRIVATE OWNED ROW" not in listing
        span_id = listing.split("- ")[1].split(" |")[0].strip()
        unfolded = unfold_context_span(span_id=span_id)
        assert "PRIVATE OWNED ROW" not in unfolded
        assert "Public 1:" in unfolded
    finally:
        reset_runtime_context(tokens)


async def test_unfold_context_span_api_owner_auth_redaction_and_404(
    db,
    monkeypatch: pytest.MonkeyPatch,
):
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "vault_encryption_key", key)
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_secret", "unfold-api-test-secret")
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test,localhost,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN)
    monkeypatch.setattr(settings, "context_window_keep_first", 1)
    monkeypatch.setattr(settings, "context_window_keep_recent", 2)

    token, operator = await create_session()
    owner_id = operator.principal.principal_id
    secret_val = "sk-api-unfold-secret-1122334455"

    async with get_session() as session:
        session.add(
            Secret(
                key="unfold_api_key",
                encrypted_value=Fernet(key.encode()).encrypt(secret_val.encode()).decode(),
            )
        )

    sm = SessionManager()
    await sm.get_or_create("s-api", owner_principal_id=owner_id)
    await sm.get_or_create("s-foreign", owner_principal_id="operator:other")
    for idx in range(7):
        await sm.add_message(
            "s-api",
            "user" if idx % 2 == 0 else "assistant",
            f"API Turn {idx} {secret_val} " + ("content " * 30),
            tool_used=f"tool_{secret_val}" if idx == 2 else None,
        )
    # Add a message belonging to a different operator_session_id (must be excluded).
    async with get_session() as session:
        session.add(
            Message(
                session_id="s-api",
                role="user",
                content="other session secret note",
                owner_principal_id=owner_id,
                operator_session_id="other-operator-session",
            )
        )

    app = serving_app()
    cookies = {settings.operator_auth_cookie_name: token}

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
        cookies=cookies,
    ) as client:
        state_resp = await client.get("/api/sessions/s-api/context-state", params={"token_budget": 128})
        assert state_resp.status_code == 200
        span_id = state_resp.json()["folded_spans"][0]["span_id"]

        unfold_resp = await client.get(f"/api/sessions/s-api/context-spans/{span_id}")
        assert unfold_resp.status_code == 200
        assert unfold_resp.headers.get("cache-control") == "no-store"
        body = unfold_resp.json()
        assert body["session_id"] == "s-api"
        assert body["span_id"] == span_id
        assert body["turn_count"] == 4
        assert len(body["turns"]) == 4
        assert secret_val not in unfold_resp.text
        assert "[redacted secret]" in unfold_resp.text
        assert "other session secret note" not in unfold_resp.text
        assert any(t.get("tool_used") == "tool_[redacted secret]" for t in body["turns"])

        # Fail-closed when load_readonly_redaction_values returns None
        all_msgs = await sm.get_messages("s-api", limit=200, offset=0, newest_first=True)
        scoped_unavailable = [
            {**m, "content": "[redaction unavailable]"}
            for m in all_msgs
            if m.get("operator_session_id") in (None, operator.session_id)
        ]
        unavailable_span = build_session_context_state(
            scoped_unavailable,
            token_budget=1,
            keep_first=1,
            keep_recent=2,
        ).folded_spans[0].span_id
        with patch("src.api.sessions.load_readonly_redaction_values", return_value=None):
            fc_resp = await client.get(f"/api/sessions/s-api/context-spans/{unavailable_span}")
        assert fc_resp.status_code == 200
        assert secret_val not in fc_resp.text
        assert "[redaction unavailable]" in fc_resp.text
        assert all(t["role"] == "[redaction unavailable]" for t in fc_resp.json()["turns"])

        tampered = await client.get("/api/sessions/s-api/context-spans/span:1-5:deadbeef0000")
        assert tampered.status_code == 404

        foreign = await client.get(f"/api/sessions/s-foreign/context-spans/{span_id}")
        assert foreign.status_code == 403

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
    ) as unauth:
        assert (await unauth.get(f"/api/sessions/s-api/context-spans/{span_id}")).status_code == 401

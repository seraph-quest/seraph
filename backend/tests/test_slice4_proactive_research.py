"""Focused tests for Slice 4 (#1742): Proactive Research Packs, Blueprints, Inbox Capture & Daily Dossiers."""

from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
import stat

from httpx import ASGITransport, AsyncClient
import pytest
import yaml

from config.settings import settings
from src.auth.service import authenticate_token
from src.db.engine import get_session
from src.db.models import OperatorIdentity, OperatorSession
from src.extensions.capability_pack import InferencePriority
from src.extensions.connectors import load_managed_connector_definition
from src.extensions.pack_scanner import (
    TrustSeverity,
    read_pack_text_content_safely,
    scan_pack_trust_diff,
)
from src.extensions.registry import ExtensionRegistry
from src.extensions.scaffold import validate_extension_package
from src.extensions.telegram_transport import (
    capture_forwarded_signal,
    extract_forward_metadata,
)
from src.workflows.blueprint_engine import (
    BlueprintEngine,
    BlueprintRunReceipt,
    BlueprintRunStatus,
    BlueprintSynthesisRequest,
    ChangePredicateKind,
    ChangePredicateResult,
    DeliveryPolicyKind,
    SignalAdapterKind,
)
from src.workflows.proactive_research import (
    INBOX_CAPTURE_DIGEST_TEMPLATE_ID,
    MCP_KNOWLEDGE_DIGEST_TEMPLATE_ID,
    WORK_AND_PAPER_RADAR_TEMPLATE_ID,
    ActionCardKind,
    ActionCardRiskTier,
    InboxCaptureRequest,
    InboxCaptureSource,
    InboxCaptureStore,
    ProactiveResearchError,
    build_and_persist_daily_dossier,
    list_persisted_dossiers,
    register_proactive_research_blueprints,
)
from tests.support.application import serving_app

ORIGIN = "http://localhost:3001"
TEST_TOKEN = "slice4-operator-token"

CATALOG_EXTENSIONS_ROOT = (
    Path(__file__).resolve().parents[1] / "src" / "defaults" / "catalog-extensions"
)


@pytest.fixture
async def operator_auth_cookies(db, monkeypatch) -> dict[str, str]:
    monkeypatch.setattr(settings, "operator_auth_secret", "slice4-test-secret")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test,localhost,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN)
    async with get_session() as session:
        identity = OperatorIdentity()
        session.add(identity)
        await session.flush()
        session.add(
            OperatorSession(
                operator_identity_id=identity.id,
                token_hash=hashlib.sha256(TEST_TOKEN.encode("utf-8")).hexdigest(),
                idle_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
                absolute_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
            )
        )
    await authenticate_token(TEST_TOKEN, touch=False)
    return {settings.operator_auth_cookie_name: TEST_TOKEN}


@pytest.mark.parametrize(
    ("pack_dir_name", "expected_id"),
    [
        ("research-radar-pack", "seraph.research-radar-pack"),
        ("mcp-research-pack", "seraph.mcp-research-pack"),
    ],
)
def test_bundled_proactive_research_packs_validate_and_pass_trust_diff(
    pack_dir_name: str,
    expected_id: str,
) -> None:
    pack_root = CATALOG_EXTENSIONS_ROOT / pack_dir_name
    assert pack_root.is_dir()

    # Validate via ExtensionRegistry
    registry = ExtensionRegistry(
        manifest_roots=[str(pack_root)],
        skill_dirs=[],
        workflow_dirs=[],
        mcp_runtime=None,
    )
    snapshot = registry.snapshot()
    assert not snapshot.load_errors, f"Unexpected load errors: {snapshot.load_errors}"
    assert len(snapshot.extensions) == 1
    assert snapshot.extensions[0].manifest.id == expected_id

    # Validate via validate_extension_package (doctor report)
    doctor_report = validate_extension_package(pack_root)
    assert doctor_report.ok, f"Doctor issues: {doctor_report.results}"

    # Trust Diff scan must produce zero HIGH or CRITICAL findings
    pack_text = read_pack_text_content_safely(pack_root)
    manifest_payload = yaml.safe_load((pack_root / "manifest.yaml").read_text(encoding="utf-8"))
    trust_report = scan_pack_trust_diff(content=pack_text, manifest=manifest_payload)
    high_or_critical = [
        finding
        for finding in trust_report.findings
        if finding.severity in {TrustSeverity.HIGH, TrustSeverity.CRITICAL}
    ]
    assert not high_or_critical, f"Unexpected HIGH/CRITICAL findings: {high_or_critical}"


def test_mcp_research_pack_templates_have_readonly_classification_and_fields() -> None:
    pack_root = CATALOG_EXTENSIONS_ROOT / "mcp-research-pack"
    for slug, expected_provider in (("leitro-mcp", "leitro"), ("gleanly-mcp", "gleanly")):
        yaml_path = pack_root / "connectors" / "managed" / f"{slug}.yaml"
        raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        assert raw["classification"]["access_mode"] == "read_only"
        assert raw["classification"]["operator_pinned"] is True
        assert raw["classification"]["ambient_credentials"] is False
        assert isinstance(raw["data"], dict) and raw["data"]["pinned_read_tools"]
        assert isinstance(raw["options"], dict) and raw["options"]["access_profile"]
        assert isinstance(raw["help_md"], str) and len(raw["help_md"].strip()) > 20

        parsed = load_managed_connector_definition(yaml_path)
        assert parsed.provider == expected_provider
        assert parsed.enabled is False
        assert len(parsed.config_fields) >= 3
        assert all(field.secret is False for field in parsed.config_fields)


def test_register_proactive_research_blueprints_and_deterministic_eval(tmp_path: Path) -> None:
    engine = BlueprintEngine(workspace_dir=tmp_path)
    registered = register_proactive_research_blueprints(engine)
    assert {tpl.template_id for tpl in registered} == {
        WORK_AND_PAPER_RADAR_TEMPLATE_ID,
        MCP_KNOWLEDGE_DIGEST_TEMPLATE_ID,
        INBOX_CAPTURE_DIGEST_TEMPLATE_ID,
    }

    work_tpl = engine.get_template(WORK_AND_PAPER_RADAR_TEMPLATE_ID)
    assert work_tpl is not None
    assert work_tpl.signal_adapter is SignalAdapterKind.HTTPS_PINNED
    assert {slot.name for slot in work_tpl.input_slots} == {
        "repos",
        "feed_urls",
        "keywords",
        "cadence",
        "delivery_policy",
    }

    mcp_tpl = engine.get_template(MCP_KNOWLEDGE_DIGEST_TEMPLATE_ID)
    assert mcp_tpl is not None
    assert mcp_tpl.signal_adapter is SignalAdapterKind.MCP_READ_SNAPSHOT
    assert {slot.name for slot in mcp_tpl.input_slots} == {
        "mcp_server",
        "read_tool",
        "keywords",
        "cadence",
        "delivery_policy",
    }

    inbox_tpl = engine.get_template(INBOX_CAPTURE_DIGEST_TEMPLATE_ID)
    assert inbox_tpl is not None
    assert inbox_tpl.signal_adapter is SignalAdapterKind.INBOX_CAPTURE
    assert inbox_tpl.predicate.kind is ChangePredicateKind.DEDUPE

    # Instantiate and evaluate work_and_paper_radar: synthesizer runs ONLY when changed
    engine.upsert_instance(
        instance_id="daily-radar",
        template_id=WORK_AND_PAPER_RADAR_TEMPLATE_ID,
        name="Daily Radar",
        input_values={
            "repos": ["seraph"],
            "feed_urls": ["https://export.arxiv.org/api/query"],
            "keywords": ["attestation"],
            "cadence": "daily",
            "delivery_policy": DeliveryPolicyKind.ARTIFACT_ONLY.value,
        },
    )

    calls: list[BlueprintSynthesisRequest] = []

    def fake_synthesizer(req: BlueprintSynthesisRequest) -> str:
        calls.append(req)
        return f"Synthesized {len(req.matched_items)} paper(s)"

    payload = {
        "items": [
            {"id": "arxiv:2601.00001", "title": "TEE Attestation in Practice", "url": "https://arxiv.org/abs/2601.00001"}
        ]
    }
    first = engine.run_blueprint("daily-radar", signal_payload=payload, synthesizer=fake_synthesizer)
    assert first.status is BlueprintRunStatus.SYNTHESIZED
    assert first.synthesizer_invoked is True
    assert first.inference_priority is InferencePriority.REPORTS_RESEARCH_MEMORY
    assert len(calls) == 1

    # Re-evaluating unchanged payload must NOT invoke synthesizer
    second = engine.run_blueprint("daily-radar", signal_payload=payload, synthesizer=fake_synthesizer)
    assert second.status is BlueprintRunStatus.SKIPPED_UNCHANGED
    assert second.synthesizer_invoked is False
    assert len(calls) == 1

    # Inbox capture blueprint deduplicates by capture_id
    engine.upsert_instance(
        instance_id="daily-inbox",
        template_id=INBOX_CAPTURE_DIGEST_TEMPLATE_ID,
        name="Daily Inbox",
        input_values={"tags": ["research"], "cadence": "daily"},
    )
    cap_payload = {"items": [{"capture_id": "cap_1", "title": "Paper link"}]}
    r1 = engine.run_blueprint("daily-inbox", signal_payload=cap_payload, synthesizer=fake_synthesizer)
    assert r1.status is BlueprintRunStatus.SYNTHESIZED
    assert len(calls) == 2

    r2 = engine.run_blueprint("daily-inbox", signal_payload=cap_payload, synthesizer=fake_synthesizer)
    assert r2.status is BlueprintRunStatus.SKIPPED_UNCHANGED
    assert len(calls) == 2


def test_telegram_forward_helper_extracts_and_captures_without_breaking_task_commands(tmp_path: Path) -> None:
    forwarded_msg = {
        "message_id": 42,
        "text": "Check out this paper https://arxiv.org/abs/2601.12345 on local agents",
        "forward_origin": {
            "type": "channel",
            "chat": {"title": "ML Papers"},
            "date": 1734850000,
        },
    }
    meta = extract_forward_metadata(forwarded_msg)
    assert meta == {"origin_type": "channel", "origin_name": "ML Papers", "forward_date": "1734850000"}

    captured = capture_forwarded_signal(forwarded_msg, workspace_dir=tmp_path)
    assert captured is not None
    assert captured.source is InboxCaptureSource.TELEGRAM_FORWARD
    assert captured.url == "https://arxiv.org/abs/2601.12345"
    assert captured.metadata["origin_name"] == "ML Papers"

    # /task commands and non-forwarded messages must be ignored
    assert capture_forwarded_signal({**forwarded_msg, "text": "/task review PR"}, workspace_dir=tmp_path) is None
    assert capture_forwarded_signal({"message_id": 43, "text": "Plain chat message"}, workspace_dir=tmp_path) is None


async def test_signals_capture_api_auth_validation_redaction_and_atomic_persistence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operator_auth_cookies: dict[str, str],
) -> None:
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))

    app = serving_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
    ) as unauth_client:
        resp = await unauth_client.post(
            "/api/signals/capture",
            json={
                "source": "manual",
                "title": "Unauthenticated attempt",
                "content": "Should fail with 401",
            },
        )
        assert resp.status_code == 401

        get_resp = await unauth_client.get("/api/signals/captures")
        assert get_resp.status_code == 401

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
        cookies=operator_auth_cookies,
    ) as client:
        # Reject URL with embedded credentials
        bad_url_resp = await client.post(
            "/api/signals/capture",
            json={
                "source": "browser_clip",
                "title": "Cred URL",
                "content": "Should be rejected",
                "url": "https://alice:supersecret@example.com/private",
            },
        )
        assert bad_url_resp.status_code == 422

        # Reject extra unknown fields
        extra_resp = await client.post(
            "/api/signals/capture",
            json={
                "source": "manual",
                "title": "Extra field",
                "content": "Body",
                "unexpected": True,
            },
        )
        assert extra_resp.status_code == 422

        # Valid capture with inline secrets must redact before persisting
        ok_resp = await client.post(
            "/api/signals/capture",
            json={
                "source": "selected_text",
                "title": "API notes",
                "content": "Token Bearer abcdef1234567890 and key sk-1234567890abcdef and api_key=mysecretvalue123",
                "url": "https://arxiv.org/abs/2601.00001",
                "tags": ["research", "Research", "security"],
                "no_learning": True,
            },
        )
        assert ok_resp.status_code == 200
        assert ok_resp.headers.get("cache-control") == "no-store"
        item = ok_resp.json()["item"]
        assert item["redacted"] is True
        assert "abcdef1234567890" not in item["content"]
        assert "sk-1234567890abcdef" not in item["content"]
        assert "mysecretvalue123" not in item["content"]
        assert item["no_learning"] is True
        assert item["tags"] == ["research", "security"]

        # Verify atomic 0o600 persistence on disk
        store_file = tmp_path / "artifacts" / "signals" / "inbox_capture.json"
        assert store_file.is_file()
        mode = stat.S_IMODE(store_file.stat().st_mode)
        assert mode == 0o600
        disk_text = store_file.read_text(encoding="utf-8")
        assert "abcdef1234567890" not in disk_text
        assert "sk-1234567890abcdef" not in disk_text

        # List captures returns bounded items with Cache-Control: no-store
        list_resp = await client.get("/api/signals/captures", params={"limit": 10})
        assert list_resp.status_code == 200
        assert list_resp.headers.get("cache-control") == "no-store"
        body = list_resp.json()
        assert body["total"] == 1
        assert len(body["items"]) == 1
        assert body["items"][0]["capture_id"] == item["capture_id"]


async def test_dossiers_build_and_list_endpoints_with_artifact_sha256_readback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operator_auth_cookies: dict[str, str],
) -> None:
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))

    engine = BlueprintEngine(workspace_dir=tmp_path)
    register_proactive_research_blueprints(engine)
    engine.upsert_instance(
        instance_id="mcp-leitro",
        template_id=MCP_KNOWLEDGE_DIGEST_TEMPLATE_ID,
        name="Leitro Digest",
        input_values={
            "mcp_server": "leitro-research",
            "read_tool": "search_knowledge",
            "keywords": ["architecture"],
            "cadence": "daily",
            "delivery_policy": DeliveryPolicyKind.EXACT_DIGEST_APPROVAL.value,
        },
    )
    mcp_receipt = engine.run_blueprint(
        "mcp-leitro",
        signal_payload={
            "items": [
                {"id": "doc-1", "title": "ADR-044 Notes", "url": "https://mcp.leitro.example/docs/1"}
            ]
        },
    )

    app = serving_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
    ) as unauth_client:
        assert (await unauth_client.get("/api/signals/dossiers")).status_code == 401
        assert (await unauth_client.post("/api/signals/dossiers/build", json={})).status_code == 401

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
        cookies=operator_auth_cookies,
    ) as client:
        # Capture one inbox item first
        cap_resp = await client.post(
            "/api/signals/capture",
            json={
                "source": "manual",
                "title": "Follow-up paper",
                "content": "Read section 4 on bounded note appends.",
                "url": "https://openalex.org/W1234567890",
                "tags": ["daily"],
            },
        )
        assert cap_resp.status_code == 200

        # Build dossier via API
        build_resp = await client.post(
            "/api/signals/dossiers/build",
            json={
                "dossier_date": "2026-12-22",
                "title": "Morning Work & Research Dossier",
                "blueprint_receipts": [mcp_receipt.model_dump(mode="json")],
                "include_inbox_captures": True,
            },
        )
        assert build_resp.status_code == 200
        assert build_resp.headers.get("cache-control") == "no-store"
        dossier = build_resp.json()["dossier"]
        assert dossier["dossier_date"] == "2026-12-22"
        assert dossier["synthesizer_invoked"] is False
        assert dossier["changed_signal_count"] == 2
        assert dossier["push_summary"]

        # Verify action cards distinguish SESSION_LOW_RISK vs EXACT_DIGEST_APPROVAL
        cards = dossier["action_cards"]
        tiers = {card["risk_tier"] for card in cards}
        assert ActionCardRiskTier.SESSION_LOW_RISK.value in tiers
        assert ActionCardRiskTier.EXACT_DIGEST_APPROVAL.value in tiers
        for card in cards:
            if card["risk_tier"] == ActionCardRiskTier.EXACT_DIGEST_APPROVAL.value:
                assert card["requires_exact_digest_approval"] is True
                assert card["kind"] == ActionCardKind.EXTERNAL_WRITE_APPROVAL.value
            else:
                assert card["requires_exact_digest_approval"] is False

        # Verify .md and .json artifacts exist with 0o600 and exact SHA-256 readback
        md_rec = dossier["artifacts"]["markdown_record"]
        json_rec = dossier["artifacts"]["json_record"]
        md_path = tmp_path / md_rec["file_path"]
        json_path = tmp_path / json_rec["file_path"]
        assert md_path.is_file()
        assert json_path.is_file()
        assert stat.S_IMODE(md_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(json_path.stat().st_mode) == 0o600

        assert hashlib.sha256(md_path.read_bytes()).hexdigest() == md_rec["content_sha256"]
        assert hashlib.sha256(json_path.read_bytes()).hexdigest() == json_rec["content_sha256"]
        assert md_rec["exists"] is True
        assert json_rec["exists"] is True
        assert json.loads(json_path.read_text(encoding="utf-8"))["dossier_id"] == dossier["dossier_id"]

        # GET /api/signals/dossiers returns persisted dossier
        list_resp = await client.get("/api/signals/dossiers", params={"dossier_date": "2026-12-22"})
        assert list_resp.status_code == 200
        assert list_resp.headers.get("cache-control") == "no-store"
        dossiers = list_resp.json()["dossiers"]
        assert len(dossiers) == 1
        assert dossiers[0]["dossier_id"] == dossier["dossier_id"]
        assert dossiers[0]["artifacts"]["json_record"]["content_sha256"] == json_rec["content_sha256"]


def test_dossier_builder_skips_synthesizer_when_no_signals_changed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    invocations = 0

    def _synth(sections):
        nonlocal invocations
        invocations += 1
        return f"Summary of {len(sections)} sections"

    dossier = build_and_persist_daily_dossier(
        workspace_dir=tmp_path,
        dossier_date="2026-12-22",
        blueprint_receipts=[],
        inbox_captures=[],
        synthesizer=_synth,
    )
    assert dossier.changed_signal_count == 0
    assert dossier.synthesizer_invoked is False
    assert invocations == 0


def test_inbox_capture_redacts_url_query_secrets_before_persist(tmp_path: Path) -> None:
    store = InboxCaptureStore(workspace_dir=tmp_path)
    item = store.append(
        InboxCaptureRequest(
            source=InboxCaptureSource.BROWSER_CLIP,
            title="Feed link",
            content="Check feed updates",
            url="https://api.example.com/v1/feed?api_key=supersecret999&client_secret=topsecret888",
        )
    )
    assert item.redacted is True
    assert item.url is not None
    assert "supersecret999" not in item.url
    assert "topsecret888" not in item.url
    disk_text = store.store_file.read_text(encoding="utf-8")
    assert "supersecret999" not in disk_text
    assert "topsecret888" not in disk_text


def test_delivery_policy_cannot_be_downgraded_and_rejects_unknown_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    content_hash = hashlib.sha256(b"payload").hexdigest()
    downgrade_receipt = BlueprintRunReceipt(
        instance_id="strict-inst",
        template_id="blueprint.research.strict.v1",
        template_version="1.0.0",
        status=BlueprintRunStatus.EVALUATED_NO_SYNTHESIZER,
        adapter_kind=SignalAdapterKind.MCP_READ_SNAPSHOT,
        predicate_result=ChangePredicateResult(
            kind=ChangePredicateKind.HASH_DIFF,
            changed=True,
            matched_items=[{"id": "item-1", "title": "Sensitive change"}],
            content_hash=content_hash,
        ),
        delivery_policy=DeliveryPolicyKind.EXACT_DIGEST_APPROVAL,
        inference_priority=InferencePriority.REPORTS_RESEARCH_MEMORY,
        synthesizer_invoked=False,
        resolved_inputs={"delivery_policy": DeliveryPolicyKind.SESSION_LOW_RISK_DRAFT.value},
        evaluated_at="2026-12-22T09:00:00+00:00",
    )
    dossier = build_and_persist_daily_dossier(
        workspace_dir=tmp_path,
        dossier_date="2026-12-22",
        blueprint_receipts=[downgrade_receipt],
    )
    assert len(dossier.action_cards) == 1
    assert dossier.action_cards[0].delivery_policy is DeliveryPolicyKind.EXACT_DIGEST_APPROVAL
    assert dossier.action_cards[0].risk_tier is ActionCardRiskTier.EXACT_DIGEST_APPROVAL
    assert dossier.action_cards[0].requires_exact_digest_approval is True

    bad_override_receipt = downgrade_receipt.model_copy(
        update={"resolved_inputs": {"delivery_policy": "totally_invalid_policy"}}
    )
    with pytest.raises(ProactiveResearchError) as exc_info:
        build_and_persist_daily_dossier(
            workspace_dir=tmp_path,
            dossier_date="2026-12-22",
            blueprint_receipts=[bad_override_receipt],
        )
    assert exc_info.value.code == "invalid_delivery_policy"


def test_symlink_rejection_in_inbox_capture_store_and_list_persisted_dossiers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("secret", encoding="utf-8")

    # Symlink lock file in InboxCaptureStore must fail closed
    signals_dir = tmp_path / "artifacts" / "signals"
    signals_dir.mkdir(parents=True)
    (signals_dir / ".inbox_capture.lock").symlink_to(outside_file)
    store = InboxCaptureStore(workspace_dir=tmp_path)
    with pytest.raises(ProactiveResearchError) as lock_exc:
        store.list_captures()
    assert lock_exc.value.code == "workspace_symlink_forbidden"

    # Symlinked artifacts directory in list_persisted_dossiers must fail closed
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (ws2 / "artifacts").symlink_to(outside_dir)
    with pytest.raises(ProactiveResearchError) as dir_exc:
        list_persisted_dossiers(workspace_dir=ws2)
    assert dir_exc.value.code == "workspace_symlink_forbidden"

    # Symlinked dossier json file must fail closed
    date_dir = tmp_path / "artifacts" / "research-dossiers" / "2026-12-22"
    date_dir.mkdir(parents=True)
    (date_dir / "dossier-2026-12-22-deadbeef1234.json").symlink_to(outside_file)
    with pytest.raises(ProactiveResearchError) as file_exc:
        list_persisted_dossiers(workspace_dir=tmp_path, dossier_date="2026-12-22")
    assert file_exc.value.code == "workspace_symlink_forbidden"


def test_max_length_blueprint_receipt_ids_produce_valid_bounded_dossier_section(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    max_instance_id = "i" * 128
    max_template_id = "t" * 128
    content_hash = hashlib.sha256(b"max-len").hexdigest()
    receipt = BlueprintRunReceipt(
        instance_id=max_instance_id,
        template_id=max_template_id,
        template_version="1.0.0",
        status=BlueprintRunStatus.EVALUATED_NO_SYNTHESIZER,
        adapter_kind=SignalAdapterKind.HTTPS_PINNED,
        predicate_result=ChangePredicateResult(
            kind=ChangePredicateKind.HASH_DIFF,
            changed=True,
            matched_items=[{"id": "p1", "title": "Paper"}],
            content_hash=content_hash,
        ),
        delivery_policy=DeliveryPolicyKind.SESSION_LOW_RISK_DRAFT,
        inference_priority=InferencePriority.REPORTS_RESEARCH_MEMORY,
        synthesizer_invoked=False,
        resolved_inputs={},
        evaluated_at="2026-12-22T09:00:00+00:00",
    )
    dossier = build_and_persist_daily_dossier(
        workspace_dir=tmp_path,
        dossier_date="2026-12-22",
        blueprint_receipts=[receipt],
    )
    assert len(dossier.sections) == 1
    assert len(dossier.sections[0].section_id) <= 128
    assert len(dossier.sections[0].title) <= 200
    assert len(dossier.action_cards) == 1
    assert len(dossier.action_cards[0].title) <= 200
    assert len(dossier.action_cards[0].summary) <= 500
    assert len(dossier.action_cards[0].source_ref) <= 200


def test_inbox_capture_store_trims_to_byte_budget_and_stays_readable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.workflows.proactive_research as pr_mod

    monkeypatch.setattr(pr_mod, "_MAX_CAPTURE_STORE_BYTES", 2048)
    store = InboxCaptureStore(workspace_dir=tmp_path)
    for idx in range(5):
        store.append(
            InboxCaptureRequest(
                source=InboxCaptureSource.MANUAL,
                title=f"Entry {idx}",
                content=("x" * 400) + f"-{idx}",
            )
        )
    assert store.store_file.stat().st_size <= 2048
    items, total = store.list_captures(limit=10)
    assert total == len(items) >= 1
    assert items[0].title == "Entry 4"

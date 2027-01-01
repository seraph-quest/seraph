"""Focused tests for #1752: Daily research_dossier_daily scheduler job, orchestration, and Signals Blueprint API."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import hashlib
from pathlib import Path
from typing import Any

from apscheduler.triggers.cron import CronTrigger
from httpx import ASGITransport, AsyncClient
import pytest

from config.settings import settings
from src.auth.service import authenticate_token
from src.db.engine import get_session
from src.db.models import OperatorIdentity, OperatorSession
from src.extensions.telegram_transport import TelegramTransportError
from src.runtime_plugins.lifecycle import SCHEDULER_GATED_JOBS, job_domain
from src.runtime_plugins.ownership import SCHEDULER_DOMAIN
from src.scheduler import engine as scheduler_engine
from src.scheduler.jobs.research_dossier_daily import (
    RESEARCH_DOSSIER_DAILY_JOB_ID,
    register_dossier_schedule_grant,
    reset_dossier_schedule_grants,
    run_research_dossier_daily,
)
from src.workflows.blueprint_engine import DeliveryPolicyKind
from src.workflows.proactive_research import (
    INBOX_CAPTURE_DIGEST_TEMPLATE_ID,
    WORK_AND_PAPER_RADAR_TEMPLATE_ID,
    InboxCaptureRequest,
    InboxCaptureSource,
    InboxCaptureStore,
    ProactiveResearchError,
    TelegramDossierDeliveryStatus,
    build_and_persist_daily_dossier,
    build_research_blueprint_engine,
    read_dossier_markdown,
    run_enabled_research_blueprints_and_build_dossier,
    send_dossier_telegram_summary,
)
from tests.support.application import serving_app

ORIGIN = "http://localhost:3001"
TEST_TOKEN = "research-dossier-daily-token"


@pytest.fixture
async def operator_auth_cookies(db, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.setattr(settings, "operator_auth_secret", "research-dossier-daily-secret")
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


class _StubTelegramAdapter:
    """Deterministic in-memory Telegram adapter double for testing idempotency and unpaired fail-safety."""

    def __init__(self, *, paired: bool = True) -> None:
        self.paired = paired
        self.calls: list[dict[str, Any]] = []

    async def send_proactive_message(
        self,
        *,
        content: str,
        idempotency_key: str,
        reply_markup: dict[str, Any] | None = None,
        expected_owner_principal_id: str | None = None,
    ) -> dict[str, Any]:
        del reply_markup, expected_owner_principal_id
        self.calls.append({"content": content, "idempotency_key": idempotency_key})
        if not self.paired:
            raise TelegramTransportError("telegram_pairing_not_active", "Telegram pairing is not active")
        return {
            "status": "delivered",
            "response_code": 200,
            "external_message_id": f"tg-msg-{len(self.calls)}",
            "chat_id": 123456,
        }


def test_run_enabled_research_blueprints_and_build_dossier_orchestration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))

    # Capture an inbox item under canonical artifacts/signals/
    store = InboxCaptureStore(workspace_dir=tmp_path)
    store.append(
        InboxCaptureRequest(
            source=InboxCaptureSource.MANUAL,
            title="Local-first research note",
            content="Deterministic blueprint orchestration test.",
            url="https://arxiv.org/abs/2602.00001",
            tags=["research"],
        )
    )

    engine = build_research_blueprint_engine(workspace_dir=tmp_path)
    engine.upsert_instance(
        instance_id="inbox-daily",
        template_id=INBOX_CAPTURE_DIGEST_TEMPLATE_ID,
        name="Inbox Daily Digest",
        input_values={"tags": ["research"], "cadence": "daily"},
        enabled=True,
    )
    engine.upsert_instance(
        instance_id="disabled-radar",
        template_id=WORK_AND_PAPER_RADAR_TEMPLATE_ID,
        name="Disabled Radar",
        input_values={
            "repos": ["seraph"],
            "keywords": ["tee"],
            "delivery_policy": DeliveryPolicyKind.ARTIFACT_ONLY.value,
        },
        enabled=False,
    )

    result = run_enabled_research_blueprints_and_build_dossier(
        workspace_dir=tmp_path,
        dossier_date="2026-12-22",
    )

    assert result.evaluated_instance_count == 1
    assert result.skipped_instance_count == 1
    assert result.failed_instances == []
    assert result.dossier.dossier_date == "2026-12-22"
    assert result.dossier.synthesizer_invoked is False
    assert result.dossier.changed_signal_count >= 1
    assert result.dossier.artifacts is not None
    assert "# Daily Work & Research Dossier (2026-12-22)" in result.markdown

    # Verify only canonical top-level workspace directories were created
    top_level_entries = {p.name for p in tmp_path.iterdir()}
    assert top_level_entries <= {"artifacts", "workflows"}


async def test_signals_blueprints_and_run_daily_api_endpoints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operator_auth_cookies: dict[str, str],
) -> None:
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    app = serving_app()

    # Unauthenticated requests fail closed with 401
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
    ) as unauth:
        assert (await unauth.get("/api/signals/blueprints/templates")).status_code == 401
        assert (await unauth.get("/api/signals/blueprints")).status_code == 401
        assert (await unauth.post("/api/signals/dossiers/run-daily", json={})).status_code == 401

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
        cookies=operator_auth_cookies,
    ) as client:
        # Templates endpoint includes proactive research blueprints
        tpl_resp = await client.get("/api/signals/blueprints/templates")
        assert tpl_resp.status_code == 200
        assert tpl_resp.headers.get("cache-control") == "no-store"
        template_ids = {t["template_id"] for t in tpl_resp.json()["templates"]}
        assert WORK_AND_PAPER_RADAR_TEMPLATE_ID in template_ids
        assert INBOX_CAPTURE_DIGEST_TEMPLATE_ID in template_ids

        # Create a blueprint instance
        create_resp = await client.post(
            "/api/signals/blueprints",
            json={
                "instance_id": "daily-inbox-ui",
                "template_id": INBOX_CAPTURE_DIGEST_TEMPLATE_ID,
                "name": "Daily Inbox UI",
                "input_values": {"tags": ["daily"], "cadence": "daily"},
                "enabled": True,
            },
        )
        assert create_resp.status_code == 200
        assert create_resp.json()["instance"]["enabled"] is True

        # List instances
        list_resp = await client.get("/api/signals/blueprints")
        assert list_resp.status_code == 200
        instances = list_resp.json()["instances"]
        assert len(instances) == 1
        assert instances[0]["instance_id"] == "daily-inbox-ui"

        # Toggle enabled -> False -> True
        toggle_off = await client.patch(
            "/api/signals/blueprints/daily-inbox-ui",
            json={"enabled": False},
        )
        assert toggle_off.status_code == 200
        assert toggle_off.json()["instance"]["enabled"] is False

        toggle_on = await client.patch(
            "/api/signals/blueprints/daily-inbox-ui",
            json={"enabled": True},
        )
        assert toggle_on.status_code == 200
        assert toggle_on.json()["instance"]["enabled"] is True

        # Capture an inbox signal and run daily dossier via API
        cap_resp = await client.post(
            "/api/signals/capture",
            json={
                "source": "manual",
                "title": "API Daily Signal",
                "content": "Captured before run-daily call.",
                "tags": ["daily"],
            },
        )
        assert cap_resp.status_code == 200

        run_resp = await client.post(
            "/api/signals/dossiers/run-daily",
            json={"dossier_date": "2026-12-22", "notify_telegram": False},
        )
        assert run_resp.status_code == 200
        assert run_resp.headers.get("cache-control") == "no-store"
        body = run_resp.json()
        assert body["evaluated_instance_count"] == 1
        assert body["skipped_instance_count"] == 0
        assert body["dossier"]["dossier_date"] == "2026-12-22"
        assert body["dossier"]["synthesizer_invoked"] is False
        assert body["telegram"]["status"] == TelegramDossierDeliveryStatus.SKIPPED_DISABLED.value
        assert "API Daily Signal" in body["markdown"]

        # Read back markdown endpoint
        dossier_id = body["dossier"]["dossier_id"]
        md_resp = await client.get(f"/api/signals/dossiers/{dossier_id}/markdown")
        assert md_resp.status_code == 200
        assert md_resp.json()["dossier_id"] == dossier_id
        assert md_resp.json()["markdown"] == body["markdown"]


async def test_scheduler_job_fail_safe_unpaired_and_telegram_idempotency(
    db,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))

    # Registration check in fail-closed lifecycle classification
    assert RESEARCH_DOSSIER_DAILY_JOB_ID in SCHEDULER_GATED_JOBS
    assert job_domain(RESEARCH_DOSSIER_DAILY_JOB_ID) == SCHEDULER_DOMAIN

    # Without an opted-in per-owner grant, scheduled runs fail closed (never run with None owner).
    reset_dossier_schedule_grants()
    skipped_res = await run_research_dossier_daily(
        workspace_dir=tmp_path,
        dossier_date="2026-12-21",
        telegram_adapter=_StubTelegramAdapter(paired=False),
    )
    assert skipped_res["status"] == "skipped"
    assert skipped_res["dossier_id"] is None
    assert skipped_res["delegated_grant_used"] is False

    # Seed a live operator session and opt in to the scheduled dossier grant.
    async with get_session() as session:
        identity = OperatorIdentity()
        session.add(identity)
        await session.flush()
        op_session = OperatorSession(
            operator_identity_id=identity.id,
            principal_id="op-dossier-sched",
            token_hash=hashlib.sha256(b"dossier-sched-token").hexdigest(),
            idle_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
            absolute_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
        )
        session.add(op_session)
        await session.flush()
        op_session_id = str(op_session.id)
    register_dossier_schedule_grant(
        owner_principal_id="op-dossier-sched",
        operator_session_id=op_session_id,
    )
    try:
        # 1. Unpaired Telegram must succeed cleanly and report skipped_not_paired
        unpaired_adapter = _StubTelegramAdapter(paired=False)
        unpaired_res = await run_research_dossier_daily(
            workspace_dir=tmp_path,
            dossier_date="2026-12-21",
            telegram_adapter=unpaired_adapter,
        )
        assert unpaired_res["allow_model_inference"] is False
        assert unpaired_res["dossier_date"] == "2026-12-21"
        assert unpaired_res["dossier_id"] is not None
        assert unpaired_res["telegram_status"] == TelegramDossierDeliveryStatus.SKIPPED_NOT_PAIRED.value
        assert len(unpaired_adapter.calls) == 1

        # 2. Paired Telegram sends ONCE for 2026-12-22, and skips duplicates on re-run
        expected_owner_hash = hashlib.sha256(b"op-dossier-sched").hexdigest()[:16]
        paired_adapter = _StubTelegramAdapter(paired=True)
        first_res = await run_research_dossier_daily(
            workspace_dir=tmp_path,
            dossier_date="2026-12-22",
            telegram_adapter=paired_adapter,
        )
        assert first_res["allow_model_inference"] is False
        assert first_res["telegram_status"] == TelegramDossierDeliveryStatus.SENT.value
        assert len(paired_adapter.calls) == 1
        assert paired_adapter.calls[0]["idempotency_key"] == f"research-dossier-daily:{expected_owner_hash}:2026-12-22"

        second_res = await run_research_dossier_daily(
            workspace_dir=tmp_path,
            dossier_date="2026-12-22",
            telegram_adapter=paired_adapter,
        )
        assert second_res["telegram_status"] == TelegramDossierDeliveryStatus.SKIPPED_ALREADY_SENT.value
        assert second_res["telegram_reason"] == "already_sent_for_date"
        # Transport was NOT called a second time for the same date
        assert len(paired_adapter.calls) == 1

        # 3. A new date sends a fresh notification with its own idempotency key
        next_day_res = await run_research_dossier_daily(
            workspace_dir=tmp_path,
            dossier_date="2026-12-23",
            telegram_adapter=paired_adapter,
        )
        assert next_day_res["telegram_status"] == TelegramDossierDeliveryStatus.SENT.value
        assert len(paired_adapter.calls) == 2
        assert paired_adapter.calls[1]["idempotency_key"] == f"research-dossier-daily:{expected_owner_hash}:2026-12-23"
    finally:
        reset_dossier_schedule_grants()


async def test_concurrent_telegram_sends_same_date_dispatch_only_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    dossier = build_and_persist_daily_dossier(
        workspace_dir=tmp_path,
        dossier_date="2026-12-22",
    )

    entered = asyncio.Event()
    release = asyncio.Event()
    dispatched: list[str] = []

    class _GatedTelegramAdapter:
        async def send_proactive_message(
            self,
            *,
            content: str,
            idempotency_key: str,
            expected_owner_principal_id: str | None = None,
        ) -> dict[str, Any]:
            del content, expected_owner_principal_id
            dispatched.append(idempotency_key)
            entered.set()
            await release.wait()
            return {"status": "delivered", "response_code": 200, "external_message_id": "tg-concurrent-1"}

    adapter = _GatedTelegramAdapter()
    task1 = asyncio.create_task(
        send_dossier_telegram_summary(dossier, workspace_dir=tmp_path, telegram_adapter=adapter)
    )
    await entered.wait()
    task2 = asyncio.create_task(
        send_dossier_telegram_summary(dossier, workspace_dir=tmp_path, telegram_adapter=adapter)
    )
    release.set()
    r1, r2 = await asyncio.gather(task1, task2)

    statuses = {r1.status, r2.status}
    assert statuses == {
        TelegramDossierDeliveryStatus.SENT,
        TelegramDossierDeliveryStatus.SKIPPED_ALREADY_SENT,
    }
    assert len(dispatched) == 1


async def test_corrupt_telegram_delivery_state_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    dossier = build_and_persist_daily_dossier(
        workspace_dir=tmp_path,
        dossier_date="2026-12-22",
    )
    state_file = tmp_path / "artifacts" / "research-dossiers" / "telegram_delivery_state.json"
    state_file.write_text("{corrupt-json", encoding="utf-8")

    adapter = _StubTelegramAdapter(paired=True)
    with pytest.raises(ProactiveResearchError) as exc_info:
        await send_dossier_telegram_summary(dossier, workspace_dir=tmp_path, telegram_adapter=adapter)
    assert exc_info.value.code == "telegram_delivery_state_corrupt"
    assert adapter.calls == []


async def test_invalid_calendar_date_and_corrupt_markdown_fail_closed(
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
        cookies=operator_auth_cookies,
    ) as client:
        bad_date = await client.post(
            "/api/signals/dossiers/run-daily",
            json={"dossier_date": "2026-99-99", "notify_telegram": False},
        )
        assert bad_date.status_code == 422

    # Non-UTF-8 markdown file fails closed with typed ProactiveResearchError
    date_dir = tmp_path / "artifacts" / "research-dossiers" / "2026-12-22"
    date_dir.mkdir(parents=True, exist_ok=True)
    (date_dir / "dossier-2026-12-22-deadbeef1234.md").write_bytes(b"\xff\xfe\xfd")
    with pytest.raises(ProactiveResearchError) as exc_info:
        read_dossier_markdown(dossier_id="dossier-2026-12-22-deadbeef1234", workspace_dir=tmp_path)
    assert exc_info.value.code == "dossier_markdown_corrupt"


async def test_init_scheduler_registers_research_dossier_daily_without_model_inference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_flags: dict[str, bool] = {}
    real_wrapper = scheduler_engine._async_job_wrapper

    def _spy_wrapper(coro_func, _loop, *, job_id: str, allow_model_inference: bool = False):
        recorded_flags[job_id] = allow_model_inference
        return real_wrapper(coro_func, _loop, job_id=job_id, allow_model_inference=allow_model_inference)

    monkeypatch.setattr("src.runtime_plugins.profiles.scheduler_enabled", lambda: True)
    monkeypatch.setattr("src.runtime_plugins.profiles.screenshot_folder_ingest_enabled", lambda: False)
    monkeypatch.setattr("src.runtime_plugins.profiles.screenshot_observation_digest_enabled", lambda: False)
    monkeypatch.setattr(scheduler_engine, "_async_job_wrapper", _spy_wrapper)
    scheduler = scheduler_engine.init_scheduler()
    try:
        assert scheduler is not None
        job = scheduler.get_job(RESEARCH_DOSSIER_DAILY_JOB_ID)
        assert job is not None
        assert isinstance(job.trigger, CronTrigger)
        assert job.coalesce is True
        assert job.max_instances == 1
        assert job.misfire_grace_time == 300
        assert recorded_flags.get(RESEARCH_DOSSIER_DAILY_JOB_ID) is False
    finally:
        scheduler_engine.shutdown_scheduler()

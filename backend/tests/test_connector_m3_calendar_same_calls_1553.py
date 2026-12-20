"""M3 (#1553): the Calendar provider wrapper and the direct owner path make the same
fake-transport calls for the read path.

Cordis-independent: the wrapper (``read_events`` -> ``api.calendar.read_consented_events``) does not
go through the governed native connection job, so no Cordis child is required and this test never
carries ``needs_cordis``. The fake calendar transport records each ``(method, url)`` contact; the
wrapper call and the direct owner call, given identical arguments, must produce the same transport
calls — the same calls, not a subset.

The read path is the only Calendar bound-adapter operation (``calendar_seam.ADAPTER_OPERATIONS`` is
exactly ``{"calendar.read_events"}``); Calendar has no send operation behind the adapter, so there is
no send same-calls proof to defer here.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from config.settings import settings
from src.db.models import CalendarReadConsent, Goal, GoogleServiceConnection
from src.vault import encrypt
from src.work_board.contracts import WorkBoardOwner
from tests.test_inference_accounting import accounting_db  # noqa: F401

pytestmark = [pytest.mark.asyncio]


def _provider_event() -> dict[str, object]:
    return {
        "id": "event-same-calls-1",
        "summary": "Architecture review",
        "start": {"dateTime": "2026-10-01T09:00:00Z"},
        "end": {"dateTime": "2026-10-01T10:00:00Z"},
        "status": "confirmed",
    }


async def test_calendar_wrapper_read_and_direct_read_make_the_same_fake_transport_calls(
        accounting_db, monkeypatch):
    from src.api.calendar import read_consented_events
    from src.auth.service import create_session
    from src.connectors.calendar_provider import calendar_provider

    tmp_path, engine, factory = accounting_db
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "deployment_environment", "test")
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_secret", "calendar-same-calls-auth-secret")
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")

    _token, operator = await create_session()
    owner = WorkBoardOwner(principal_id=operator.principal.principal_id, session_id=operator.session_id)

    # The consented read window derives from api.calendar._now(); freeze it so the direct and
    # the wrapper read compute the identical timeMin/timeMax window. This is the Calendar
    # analogue of the Gmail slice excluding the by-design-varying request_uuid: the window is
    # an input derived from the clock, not a difference between the two code paths.
    fixed_now = datetime.now(timezone.utc)
    monkeypatch.setattr("src.api.calendar._now", lambda: fixed_now)

    event = _provider_event()
    async with factory.accounting_sessions() as db:
        goal = Goal(id="goal-calendar-same-calls", title="Calendar same-calls", status="active", revision=1,
                    owner_principal_id=owner.principal_id, owner_session_id=owner.session_id)
        connection = GoogleServiceConnection(owner_principal_id=owner.principal_id, owner_session_id=owner.session_id,
                                             vault_secret_key="vault:calendar-same-calls", revision=1, state="active")
        consent = CalendarReadConsent(owner_principal_id=owner.principal_id, owner_session_id=owner.session_id,
                                      connection_id=connection.connection_id, calendar_id=encrypt("primary"),
                                      goal_id=goal.id, goal_revision=1,
                                      allowed_fields_json=json.dumps(["summary", "start", "end"]),
                                      allow_remote_model=True,
                                      expires_at=fixed_now + timedelta(hours=1),
                                      state="active", revision=1, connection_revision=1)
        db.add(goal)
        db.add(connection)
        db.add(consent)
        await db.commit()

    provider_requests: list[tuple[str, str]] = []
    from src.integrations.google_calendar import vault_repository
    vault_read = vault_repository.get

    async def vault_get(key: str, *args, **kwargs) -> str:
        if key == "near_api_key":
            return await vault_read(key, *args, **kwargs)
        assert key == "vault:calendar-same-calls"
        return json.dumps({"client_id": "calendar-client", "refresh_token": "calendar-refresh"})

    async def provider_request(url: str, **kwargs):
        method = str(kwargs.get("method", "GET"))
        provider_requests.append((method, url))
        if method == "POST":
            return SimpleNamespace(status_code=200, headers={"content-type": "application/json"},
                                   content=json.dumps({"access_token": "calendar-access",
                                                      "scope": "https://www.googleapis.com/auth/calendar.readonly"}).encode("utf-8"))
        return SimpleNamespace(status_code=200, headers={"content-type": "application/json"},
                               content=json.dumps({"items": [event]}).encode("utf-8"))

    monkeypatch.setattr("src.integrations.google_calendar.vault_repository.get", vault_get)
    monkeypatch.setattr("src.integrations.google_calendar.request_pinned_https", provider_request)

    # Direct path: the owner function the HTTP route invokes.
    provider_requests.clear()
    await read_consented_events(owner, connection_id=connection.connection_id, consent_id=consent.consent_id,
                                max_events=10, publish_selection=False)
    direct_calls = list(provider_requests)

    # Wrapper path: the provider the bound adapter delegates through.
    provider_requests.clear()
    await calendar_provider.read_events(owner, connection_id=connection.connection_id, consent_id=consent.consent_id,
                                        max_events=10)
    wrapper_calls = list(provider_requests)

    assert direct_calls, "the direct read produced no calendar transport calls"
    assert wrapper_calls == direct_calls
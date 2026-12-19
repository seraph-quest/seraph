"""Deterministic tests for Slice 9 (#1642): voice_metadata catalog and read-only /api/operator/checkup."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException, Response
from starlette.requests import Request

from src.auth.coach_phone import CoachPhoneOperator
from src.auth.service import AuthenticatedOperator
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.voice.catalog import build_voice_metadata, describe_voice


def _make_request(operator) -> Request:
    app = SimpleNamespace(version="2026.12.2")
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/operator/checkup",
            "headers": [],
            "query_string": b"",
            "app": app,
            "state": {"operator": operator},
        }
    )


def _make_operator() -> AuthenticatedOperator:
    now = datetime.now(timezone.utc)
    principal = TrustPrincipal(
        principal_id="operator:slice9-test",
        principal_type=PrincipalType.OPERATOR,
        authenticated=True,
        revoked=False,
        grants=(AuthorityGrant.INGRESS, AuthorityGrant.CAPABILITY_EXECUTE),
        session_id="sess-slice9",
        operator_session_id="sess-slice9",
    )
    return AuthenticatedOperator(
        session_id="sess-slice9",
        principal=principal,
        idle_expires_at=now + timedelta(hours=1),
        absolute_expires_at=now + timedelta(hours=2),
        _token_hash="hash-slice9",
        operator_identity_id="id-slice9",
    )


def test_voice_catalog_known_and_fallback_metadata():
    meta = build_voice_metadata(["af_heart", "ff_siwis", "af_heart", "bm_custom"])
    assert [item["id"] for item in meta] == ["af_heart", "ff_siwis", "bm_custom"]
    assert meta[0]["label"] == "Heart (Warm US)"
    assert meta[0]["primary_locale"] == "en"
    assert meta[1]["primary_locale"] == "fr"
    assert describe_voice("bm_custom").accent == "British"
    assert describe_voice("bm_custom").primary_locale == "en"


@pytest.mark.asyncio
async def test_voice_status_preserves_fields_and_adds_voice_metadata():
    from src.api.voice import get_voice_status

    raw_status = {
        "available": True,
        "mode": "cpu_only",
        "gpu_vram_mib": 0,
        "voices": ["af_heart", "ff_siwis"],
    }
    resp = Response()
    with (
        patch("src.api.voice._require_operator_owner"),
        patch("src.api.voice.voice_service_client.status", new=AsyncMock(return_value=raw_status)),
    ):
        payload = await get_voice_status(_make_request(_make_operator()), resp)

    assert resp.headers["Cache-Control"] == "no-store"
    assert payload["available"] is True
    assert payload["mode"] == "cpu_only"
    assert payload["gpu_vram_mib"] == 0
    assert payload["voices"] == ["af_heart", "ff_siwis"]
    assert len(payload["voice_metadata"]) == 2
    assert payload["voice_metadata"][0]["label"] == "Heart (Warm US)"
    assert "voice_metadata" not in raw_status


@pytest.mark.asyncio
async def test_operator_checkup_auth_no_inference_offline_voice_and_redaction(db):
    from src.api.operator import get_operator_checkup

    # 1. Unauthenticated request rejected with 401.
    with pytest.raises(HTTPException) as unauth_exc:
        await get_operator_checkup(_make_request(None), Response())
    assert unauth_exc.value.status_code == 401

    # 2. CoachPhoneOperator rejected with 403.
    phone_op = CoachPhoneOperator(
        session_id="sess-phone",
        principal=TrustPrincipal(
            principal_id="operator:phone",
            principal_type=PrincipalType.OPERATOR,
            authenticated=True,
            revoked=False,
            grants=(AuthorityGrant.INGRESS,),
            session_id="sess-phone",
            operator_session_id="sess-phone",
        ),
        idle_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        absolute_expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
        _token_hash="hash-phone",
    )
    with patch("src.auth.service.require_authenticated_operator", return_value=phone_op):
        with pytest.raises(HTTPException) as phone_exc:
            await get_operator_checkup(_make_request(phone_op), Response())
        assert phone_exc.value.status_code == 403

    # 3. Authenticated checkup returns calm rows, uses real database doctor, handles offline voice,
    #    makes zero inference calls, and scrubs secrets.
    resp = Response()
    with (
        patch("src.auth.service.require_authenticated_operator", return_value=_make_operator()),
        patch(
            "src.voice.client.voice_service_client.status",
            new=AsyncMock(return_value={"available": False, "mode": "cpu_only", "gpu_vram_mib": 0, "code": "voice_service_unreachable"}),
        ),
        patch(
            "src.tools.mcp_manager.mcp_manager.get_host_sync_status",
            return_value={
                "state": "degraded",
                "synced_server_count": 0,
                "error": "GET https://alice:hunter2@host.test/mcp Authorization: Bearer sk-secret-999",
            },
        ),
        patch(
            "src.tools.mcp_manager.mcp_manager.connect_deferred",
            side_effect=AssertionError("checkup must never schedule or run deferred MCP connects"),
        ),
        patch(
            "src.api.operator._active_chat_runtime_status",
            return_value={"active_profile": "near_tee"},
        ),
        patch(
            "src.api.model_fabric_settings.model_fabric_runtime_status",
            new=AsyncMock(return_value={"status": "ready", "inference_readiness": {"status": "ready"}}),
        ),
        patch(
            "src.api.operator._effective_runtime_route_status",
            return_value={"model_label": "Qwen 35B", "inference_readiness": {"status": "ready"}},
        ),
        patch(
            "src.api.operator._adr035_chat_identity",
            side_effect=lambda rt, eff: (rt, eff),
        ),
        patch(
            "src.llm_runtime.get_remote_inference_admission_broker",
            side_effect=AssertionError("checkup must never touch remote inference broker"),
        ),
    ):
        report = await get_operator_checkup(_make_request(_make_operator()), resp)

    assert resp.headers["Cache-Control"] == "no-store"
    assert report["overall_status"] == "warn"
    rows_by_id = {r["id"]: r for r in report["rows"]}
    assert rows_by_id["host"]["status"] == "ok"
    assert rows_by_id["ai_route"]["status"] == "ok"
    assert "Qwen 35B" in rows_by_id["ai_route"]["summary"]
    assert rows_by_id["database"]["status"] == "ok"
    assert rows_by_id["voice"]["status"] == "warn"
    assert "text chat still works" in rows_by_id["voice"]["summary"]
    assert rows_by_id["extensions"]["status"] == "warn"
    serialized = str(report)
    assert "hunter2" not in serialized
    assert "sk-secret-999" not in serialized

    # 4. Degraded database doctor payload produces database=fail and overall_status=fail;
    #    exception paths expose only error_type and never leak secret strings.
    degraded_resp = Response()
    with (
        patch("src.auth.service.require_authenticated_operator", return_value=_make_operator()),
        patch(
            "src.api.operator._operator_database_doctor_payload",
            new=AsyncMock(
                return_value={
                    "summary": {"database_status": "degraded", "missing_table_count": 1},
                    "missing_tables": ["sessions"],
                }
            ),
        ),
        patch(
            "src.voice.client.voice_service_client.status",
            new=AsyncMock(side_effect=RuntimeError("Bearer super-secret-voice-token")),
        ),
        patch(
            "src.tools.mcp_manager.mcp_manager.get_host_sync_status",
            return_value={"state": "connected", "synced_server_count": 1},
        ),
        patch(
            "src.api.operator._active_chat_runtime_status",
            return_value={"active_profile": "near_tee"},
        ),
        patch(
            "src.api.model_fabric_settings.model_fabric_runtime_status",
            new=AsyncMock(return_value={"status": "ready", "inference_readiness": {"status": "ready"}}),
        ),
        patch(
            "src.api.operator._effective_runtime_route_status",
            return_value={"model_label": "Qwen 35B", "inference_readiness": {"status": "ready"}},
        ),
        patch(
            "src.api.operator._adr035_chat_identity",
            side_effect=lambda rt, eff: (rt, eff),
        ),
    ):
        degraded_report = await get_operator_checkup(_make_request(_make_operator()), degraded_resp)

    degraded_rows = {r["id"]: r for r in degraded_report["rows"]}
    assert degraded_rows["database"]["status"] == "fail"
    assert degraded_report["overall_status"] == "fail"
    assert degraded_report["technical_details"]["database"]["missing_tables"] == ["sessions"]
    assert degraded_report["technical_details"]["voice"] == {"error_type": "RuntimeError"}
    assert "super-secret-voice-token" not in str(degraded_report)

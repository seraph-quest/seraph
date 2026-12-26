from dataclasses import replace
from copy import deepcopy
from pathlib import Path
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException
import pytest
from starlette.requests import Request

from config.settings import settings
from src.approval.runtime import get_current_session_id, get_current_trust_principal
from src.auth.cancellation import RuntimeRevokedError
from src.auth.service import test_bypass_operator as _test_bypass_operator
from src.extensions.registry import default_manifest_roots_for_workspace
from src.runbooks.manager import runbook_manager
from src.skills.manager import skill_manager
from src.starter_packs.manager import starter_pack_manager
from src.tools.mcp_manager import mcp_manager
from src.workflows.manager import workflow_manager
from src.security.trust_contract import PrincipalType
from tests.support.network import deny_sockets, fixture_dns  # noqa: F401 - fixtures

# Every test here reaches the database (#1222). Packaged MCP connectors are
# checked by the endpoint site policy, which resolves their hosts; fixture_dns
# answers with a public address (#1496). It is set up before db, so its
# deny_sockets check of attempts runs after db teardown and covers it too.
pytestmark = pytest.mark.usefixtures("fixture_dns", "db")


def _extension_mutator_request(operator, path: str):
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": path,
            "headers": [],
            "query_string": b"",
            "state": {"operator": operator},
        }
    )


@pytest.mark.asyncio
async def test_extension_package_mutators_deny_invalid_operator_before_validation_lookup_or_effect():
    from src.api.extensions import (
        ExtensionPathRequest,
        disable_extension_package,
        enable_extension_package,
        install_extension_package,
        remove_extension_package,
        update_extension_package,
    )

    operator = _test_bypass_operator()
    invalid_operators = (
        None,
        object(),
        replace(operator, principal=replace(operator.principal, authenticated=False)),
        replace(operator, principal=replace(operator.principal, revoked=True)),
        replace(operator, principal=replace(operator.principal, session_id="other-session")),
        replace(operator, principal=replace(operator.principal, principal_type=PrincipalType.SERVICE)),
        replace(operator, principal=replace(operator.principal, grants=())),
    )
    route_calls = (
        (
            install_extension_package,
            (ExtensionPathRequest(path="/private/secret-token/install"),),
            "/api/extensions/install",
        ),
        (
            update_extension_package,
            (ExtensionPathRequest(path="/private/secret-token/update"),),
            "/api/extensions/update",
        ),
        (enable_extension_package, ("seraph.example",), "/api/extensions/seraph.example/enable"),
        (disable_extension_package, ("seraph.example",), "/api/extensions/seraph.example/disable"),
        (remove_extension_package, ("seraph.example",), "/api/extensions/seraph.example"),
    )

    with (
        patch("src.api.extensions.validate_extension_path") as validate,
        patch("src.api.extensions.get_extension") as lookup,
        patch("src.api.extensions._require_extension_lifecycle_approval", new_callable=AsyncMock) as approval,
        patch("src.api.extensions.install_extension_path") as install,
        patch("src.api.extensions.update_extension_path") as update,
        patch("src.api.extensions.enable_extension") as enable,
        patch("src.api.extensions.disable_extension") as disable,
        patch("src.api.extensions.remove_extension") as remove,
        patch("src.api.extensions._log_extension_lifecycle_event", new_callable=AsyncMock) as audit,
        patch("src.api.extensions.context_manager.get_context") as get_context,
    ):
        for invalid_operator in invalid_operators:
            for route, args, path in route_calls:
                with pytest.raises(HTTPException) as raised:
                    await route(*args, _extension_mutator_request(invalid_operator, path))
                assert raised.value.status_code == 401
                assert raised.value.detail == {"code": "authentication_required"}
                assert "/private/secret-token" not in repr(raised.value.detail)

    validate.assert_not_called()
    lookup.assert_not_called()
    approval.assert_not_awaited()
    install.assert_not_called()
    update.assert_not_called()
    enable.assert_not_called()
    disable.assert_not_called()
    remove.assert_not_called()
    audit.assert_not_awaited()
    get_context.assert_not_called()


@pytest.mark.asyncio
async def test_extension_package_mutators_bind_operator_for_approval_effect_audit_and_reset_context():
    from src.api.extensions import (
        ExtensionPathRequest,
        disable_extension_package,
        enable_extension_package,
        install_extension_package,
        remove_extension_package,
        update_extension_package,
    )

    operator = _test_bypass_operator()
    install_path = "/private/install/secret-package"
    update_path = "/private/update/secret-package"
    install_preview = {
        "ok": True,
        "id": "seraph.installable",
        "extension_id": "seraph.installable",
        "path": install_path,
        "package_digest": "install-digest",
        "approval_profile": {"requires_lifecycle_approval": False},
    }
    update_preview = {
        **install_preview,
        "path": update_path,
        "lifecycle_plan": {
            "recommended_action": "update",
            "version_relation": "upgrade",
        },
    }
    extension = {
        "id": "seraph.example",
        "display_name": "Example",
        "status": "ready",
        "location": "workspace",
        "root_path": "/private/installed/secret-package",
        "package_digest": "installed-digest",
    }
    observed: list[tuple[str, object]] = []
    approval_sessions: list[tuple[str, str | None]] = []

    def observe(label: str):
        observed.append((label, get_current_trust_principal()))

    def validate(path: str):
        observe("validate")
        return install_preview if path == install_path else update_preview

    async def approval(action: str, _preview: dict[str, object], **kwargs):
        observe(f"{action}_approval")
        approval_sessions.append((action, kwargs.get("session_id")))

    async def audit(**kwargs):
        observe(f"{kwargs['action']}_audit")

    with (
        patch("src.api.extensions.context_manager.get_context", return_value=SimpleNamespace(approval_mode="high_risk")),
        patch("src.api.extensions.validate_extension_path", side_effect=validate),
        patch("src.api.extensions.get_extension", side_effect=lambda *_args, **_kwargs: (observe("lookup") or extension)),
        patch("src.api.extensions._require_extension_lifecycle_approval", side_effect=approval),
        patch("src.api.extensions.assert_runtime_not_revoked", side_effect=lambda: observe("revocation")),
        patch("src.api.extensions.install_extension_path", side_effect=lambda *_args: (observe("install_effect") or extension)),
        patch("src.api.extensions.update_extension_path", side_effect=lambda *_args: (observe("update_effect") or extension)),
        patch("src.api.extensions.enable_extension", side_effect=lambda *_args: (observe("enable_effect") or {"extension": extension, "changed": []})),
        patch("src.api.extensions.disable_extension", side_effect=lambda *_args: (observe("disable_effect") or {"extension": extension, "changed": []})),
        patch("src.api.extensions.remove_extension", side_effect=lambda *_args: observe("remove_effect")),
        patch("src.api.extensions._log_extension_lifecycle_event", side_effect=audit),
    ):
        install_result = await install_extension_package(
            ExtensionPathRequest(path=install_path),
            _extension_mutator_request(operator, "/api/extensions/install"),
        )
        assert install_result["status"] == "installed"
        assert get_current_session_id() is None
        assert get_current_trust_principal() is None

        update_result = await update_extension_package(
            ExtensionPathRequest(path=update_path),
            _extension_mutator_request(operator, "/api/extensions/update"),
        )
        assert update_result["status"] == "updated"
        assert get_current_session_id() is None
        assert get_current_trust_principal() is None

        enable_result = await enable_extension_package(
            "seraph.example",
            _extension_mutator_request(operator, "/api/extensions/seraph.example/enable"),
        )
        assert enable_result["status"] == "enabled"
        assert get_current_session_id() is None
        assert get_current_trust_principal() is None

        disable_result = await disable_extension_package(
            "seraph.example",
            _extension_mutator_request(operator, "/api/extensions/seraph.example/disable"),
        )
        assert disable_result["status"] == "disabled"
        assert get_current_session_id() is None
        assert get_current_trust_principal() is None

        remove_result = await remove_extension_package(
            "seraph.example",
            _extension_mutator_request(operator, "/api/extensions/seraph.example"),
        )
        assert remove_result == {"status": "removed", "name": "seraph.example"}

    assert [action for action, _session_id in approval_sessions] == [
        "install",
        "update",
        "enable",
        "disable",
        "remove",
    ]
    assert all(session_id == operator.session_id for _action, session_id in approval_sessions)
    assert observed
    assert all(
        principal is not None
        and principal.principal_id == operator.principal.principal_id
        and principal.principal_type is PrincipalType.OPERATOR
        and principal.session_id == operator.session_id
        for _label, principal in observed
    )
    assert get_current_session_id() is None
    assert get_current_trust_principal() is None


@pytest.mark.asyncio
async def test_extension_package_mutators_recheck_revocation_before_effect_and_reset_context():
    from src.api.extensions import (
        ExtensionPathRequest,
        disable_extension_package,
        enable_extension_package,
        install_extension_package,
        remove_extension_package,
        update_extension_package,
    )

    operator = _test_bypass_operator()
    install_preview = {
        "ok": True,
        "id": "seraph.installable",
        "extension_id": "seraph.installable",
        "path": "/private/install/package",
        "package_digest": "install-digest",
        "approval_profile": {"requires_lifecycle_approval": False},
    }
    update_preview = {
        **install_preview,
        "path": "/private/update/package",
        "lifecycle_plan": {"recommended_action": "update", "version_relation": "upgrade"},
    }
    extension = {
        "id": "seraph.example",
        "status": "ready",
        "root_path": "/private/installed/secret-package",
        "package_digest": "installed-digest",
    }
    revoked = RuntimeRevokedError("operator session was revoked")
    route_calls = (
        (
            install_extension_package,
            (ExtensionPathRequest(path="/private/install/package"),),
            "/api/extensions/install",
        ),
        (
            update_extension_package,
            (ExtensionPathRequest(path="/private/update/package"),),
            "/api/extensions/update",
        ),
        (enable_extension_package, ("seraph.example",), "/api/extensions/seraph.example/enable"),
        (disable_extension_package, ("seraph.example",), "/api/extensions/seraph.example/disable"),
        (remove_extension_package, ("seraph.example",), "/api/extensions/seraph.example"),
    )

    with (
        patch("src.api.extensions.context_manager.get_context", return_value=SimpleNamespace(approval_mode="safe")),
        patch(
            "src.api.extensions.validate_extension_path",
            side_effect=[install_preview, install_preview, update_preview, update_preview],
        ),
        patch("src.api.extensions.get_extension", return_value=extension),
        patch("src.api.extensions._require_extension_lifecycle_approval", new_callable=AsyncMock) as approval,
        patch("src.api.extensions.assert_runtime_not_revoked", side_effect=revoked) as check_revoked,
        patch("src.api.extensions.install_extension_path") as install,
        patch("src.api.extensions.update_extension_path") as update,
        patch("src.api.extensions.enable_extension") as enable,
        patch("src.api.extensions.disable_extension") as disable,
        patch("src.api.extensions.remove_extension") as remove,
        patch("src.api.extensions._log_extension_lifecycle_event", new_callable=AsyncMock) as audit,
    ):
        for route, args, path in route_calls:
            with pytest.raises(HTTPException) as revoked_error:
                await route(*args, _extension_mutator_request(operator, path))
            assert revoked_error.value.status_code == 401
            assert revoked_error.value.detail == {
                "code": "session_revoked",
                "message": "Operator session was revoked.",
            }
            assert get_current_session_id() is None
            assert get_current_trust_principal() is None

    assert check_revoked.call_count == len(route_calls)
    assert approval.await_count == len(route_calls)
    install.assert_not_called()
    update.assert_not_called()
    enable.assert_not_called()
    disable.assert_not_called()
    remove.assert_not_called()
    audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_extension_package_mutators_reject_package_or_registry_swap_after_approval():
    from src.api.extensions import (
        ExtensionPathRequest,
        disable_extension_package,
        enable_extension_package,
        install_extension_package,
        remove_extension_package,
        update_extension_package,
    )

    operator = _test_bypass_operator()
    install_path = "/private/install/swap-package"
    update_path = "/private/update/swap-package"
    install_preview = {
        "ok": True,
        "id": "seraph.installable",
        "extension_id": "seraph.installable",
        "path": install_path,
        "package_digest": "approved-install-digest",
        "approval_profile": {"requires_lifecycle_approval": False},
    }
    update_preview = {
        **install_preview,
        "path": update_path,
        "lifecycle_plan": {"recommended_action": "update", "version_relation": "upgrade"},
    }
    extension = {
        "id": "seraph.example",
        "status": "ready",
        "root_path": "/private/installed/swap-package",
        "package_digest": "approved-registry-digest",
    }
    changed_install = {**install_preview, "package_digest": "changed-install-digest"}
    changed_update = {**update_preview, "package_digest": "changed-update-digest"}
    changed_extension = {**extension, "package_digest": "changed-registry-digest"}

    with (
        patch("src.api.extensions.validate_extension_path", side_effect=[install_preview, changed_install, update_preview, changed_update]) as validate,
        patch(
            "src.api.extensions.get_extension",
            side_effect=[extension, changed_extension, extension, changed_extension, extension, changed_extension],
        ) as lookup,
        patch("src.api.extensions._require_extension_lifecycle_approval", new_callable=AsyncMock) as approval,
        patch("src.api.extensions._ensure_rest_authorized", new_callable=AsyncMock) as ensure_authorized,
        patch("src.api.extensions.assert_runtime_not_revoked") as check_revoked,
        patch("src.api.extensions.install_extension_path") as install,
        patch("src.api.extensions.update_extension_path") as update,
        patch("src.api.extensions.enable_extension") as enable,
        patch("src.api.extensions.disable_extension") as disable,
        patch("src.api.extensions.remove_extension") as remove,
        patch("src.api.extensions.log_integration_event", new_callable=AsyncMock) as audit,
    ):
        with pytest.raises(HTTPException) as install_error:
            await install_extension_package(
                ExtensionPathRequest(path=install_path),
                _extension_mutator_request(operator, "/api/extensions/install"),
            )
        assert install_error.value.status_code == 422

        with pytest.raises(HTTPException) as update_error:
            await update_extension_package(
                ExtensionPathRequest(path=update_path),
                _extension_mutator_request(operator, "/api/extensions/update"),
            )
        assert update_error.value.status_code == 422

        with pytest.raises(HTTPException) as enable_error:
            await enable_extension_package(
                "seraph.example",
                _extension_mutator_request(operator, "/api/extensions/seraph.example/enable"),
            )
        assert enable_error.value.status_code == 422

        with pytest.raises(HTTPException) as disable_error:
            await disable_extension_package(
                "seraph.example",
                _extension_mutator_request(operator, "/api/extensions/seraph.example/disable"),
            )
        assert disable_error.value.status_code == 422

        with pytest.raises(HTTPException) as remove_error:
            await remove_extension_package(
                "seraph.example",
                _extension_mutator_request(operator, "/api/extensions/seraph.example"),
            )
        assert remove_error.value.status_code == 409

    assert validate.call_count == 4
    assert lookup.call_count == 6
    assert approval.await_count == 5
    assert ensure_authorized.await_count == 5
    assert check_revoked.call_count == 0
    install.assert_not_called()
    update.assert_not_called()
    enable.assert_not_called()
    disable.assert_not_called()
    remove.assert_not_called()
    assert install_path not in repr(audit.await_args_list)
    assert update_path not in repr(audit.await_args_list)
    assert "/private/installed/swap-package" not in repr(audit.await_args_list)
    assert get_current_session_id() is None
    assert get_current_trust_principal() is None


@pytest.mark.asyncio
async def test_extension_package_install_rechecks_rest_revocation_after_approval():
    from threading import Event

    from src.api.extensions import ExtensionPathRequest, install_extension_package

    operator = _test_bypass_operator()
    package_path = "/private/revoked-during-approval/package"
    preview = {
        "ok": True,
        "id": "seraph.revoked",
        "extension_id": "seraph.revoked",
        "path": package_path,
        "package_digest": "revoked-digest",
        "approval_profile": {"requires_lifecycle_approval": False},
    }
    revocation_guard = Event()
    revocation_scope = (revocation_guard, None, None, None)

    async def approve(*_args, **_kwargs):
        revocation_guard.set()

    with (
        patch("src.api.extensions._begin_rest_revocation_watch", return_value=revocation_scope) as begin_watch,
        patch("src.api.extensions._end_rest_revocation_watch", new_callable=AsyncMock) as end_watch,
        patch("src.api.extensions.validate_extension_path", return_value=preview) as validate,
        patch("src.api.extensions._require_extension_lifecycle_approval", side_effect=approve),
        patch("src.api.extensions.install_extension_path") as install,
    ):
        with pytest.raises(HTTPException) as revoked_error:
            await install_extension_package(
                ExtensionPathRequest(path=package_path),
                _extension_mutator_request(operator, "/api/extensions/install"),
            )

    assert revoked_error.value.status_code == 401
    assert revoked_error.value.detail == {
        "code": "session_revoked",
        "message": "Operator session was revoked.",
    }
    begin_watch.assert_called_once()
    end_watch.assert_awaited_once_with(revocation_scope)
    validate.assert_called_once()
    install.assert_not_called()
    assert get_current_session_id() is None
    assert get_current_trust_principal() is None


@pytest.mark.asyncio
async def test_public_install_maps_late_runtime_revocation_to_bounded_401(client, tmp_path):
    from src.api.extensions import install_extension_path

    package_path = str(tmp_path / "revoked-package")
    preview = {
        "ok": True,
        "id": "seraph.revoked-public",
        "extension_id": "seraph.revoked-public",
        "path": package_path,
        "package_digest": "revoked-public-digest",
        "approval_profile": {"requires_lifecycle_approval": False},
    }
    revoked = RuntimeRevokedError("session token and secret should never reach the response")
    with (
        patch("src.api.extensions.validate_extension_path", return_value=preview),
        patch("src.api.extensions._require_extension_lifecycle_approval", new_callable=AsyncMock),
        patch("src.api.extensions.assert_runtime_not_revoked", side_effect=revoked),
        patch("src.api.extensions.install_extension_path") as install,
        patch("src.api.extensions.log_integration_event", new_callable=AsyncMock),
    ):
        response = await client.post("/api/extensions/install", json={"path": package_path})

    assert response.status_code == 401
    assert response.json() == {
        "detail": {
            "code": "session_revoked",
            "message": "Operator session was revoked.",
        }
    }
    install.assert_not_called()


@pytest.mark.asyncio
async def test_extension_mutators_recheck_watcher_after_authorizer_await():
    from threading import Event

    from src.api.extensions import (
        ExtensionLifecycleReasonRequest,
        review_extension_package,
    )

    operator = _test_bypass_operator()
    extension = {
        "id": "seraph.revoked",
        "root_path": "/private/revoked/package",
        "package_digest": "approved-digest",
        "status": "ready",
    }
    revocation_guard = Event()
    revocation_scope = (revocation_guard, None, None, None)

    async def authorizer_returns_after_revocation(*_args, **_kwargs):
        # Model the watcher setting its guard at the completion boundary of
        # token authentication, after the delegated await has returned.
        revocation_guard.set()

    with (
        patch("src.api.extensions._begin_rest_revocation_watch", return_value=revocation_scope),
        patch("src.api.extensions._end_rest_revocation_watch", new_callable=AsyncMock) as end_watch,
        patch("src.api.extensions.context_manager.get_context", return_value=SimpleNamespace(approval_mode="high_risk")),
        patch("src.api.extensions.get_extension", return_value=extension),
        patch("src.api.extensions._require_extension_lifecycle_approval", new_callable=AsyncMock),
        patch("src.api.extensions._ensure_rest_authorized", side_effect=authorizer_returns_after_revocation) as ensure_authorized,
        patch("src.api.extensions.record_extension_review") as record_review,
    ):
        with pytest.raises(HTTPException) as revoked_error:
            await review_extension_package(
                "seraph.revoked",
                ExtensionLifecycleReasonRequest(reason="review"),
                _extension_mutator_request(operator, "/api/extensions/seraph.revoked/review"),
            )

    assert revoked_error.value.status_code == 401
    assert revoked_error.value.detail == {
        "code": "session_revoked",
        "message": "Operator session was revoked.",
    }
    ensure_authorized.assert_awaited_once()
    end_watch.assert_awaited_once_with(revocation_scope)
    record_review.assert_not_called()
    assert get_current_session_id() is None
    assert get_current_trust_principal() is None


@pytest.mark.asyncio
async def test_extension_remaining_mutators_reject_snapshot_swap_before_effect():
    from src.api.extensions import (
        ExtensionConfigRequest,
        ExtensionConnectorToggleRequest,
        ExtensionLifecycleReasonRequest,
        ExtensionRollbackRequest,
        ExtensionSourceSaveRequest,
        configure_extension_package,
        quarantine_extension_package,
        reenter_extension_package,
        review_extension_package,
        rollback_extension_package,
        save_extension_package_source,
        set_extension_package_connector_enabled,
    )

    operator = _test_bypass_operator()
    connector = {
        "extension_id": "seraph.snapshot-pack",
        "reference": "connectors/example.yaml",
        "name": "example",
        "type": "observer_definitions",
        "status": "ready",
        "health": {"state": "ready", "ready": True},
    }
    extension = {
        "id": "seraph.snapshot-pack",
        "root_path": "/private/snapshot-pack",
        "package_digest": "approved-digest",
        "status": "ready",
        "config": {},
        "contributions": [connector],
    }
    changed_config = {
        **extension,
        "config": {"managed_connectors": {"example": {"mode": "changed"}}},
    }
    changed_extension = {**extension, "package_digest": "changed-digest"}
    source_preview = {
        "extension": extension,
        "reference": "workflows/example.md",
        "content": "approved source",
        "validation": {"valid": True},
    }
    changed_source_preview = {**source_preview, "content": "swapped source"}
    snapshot = {
        "id": "snapshot-1",
        "version": "2026.3.21",
        "digest": "snapshot-digest",
        "path": "/private/snapshots/one",
    }
    changed_snapshot = {**snapshot, "path": "/private/snapshots/swapped"}
    lifecycle = {"rollback": {"snapshots": [snapshot]}}
    changed_lifecycle = {"rollback": {"snapshots": [changed_snapshot]}}

    common_patches = (
        patch("src.api.extensions.context_manager.get_context", return_value=SimpleNamespace(approval_mode="high_risk")),
        patch("src.api.extensions._require_extension_lifecycle_approval", new_callable=AsyncMock),
        patch("src.api.extensions._ensure_rest_authorized", new_callable=AsyncMock),
        patch("src.api.extensions._log_extension_lifecycle_event", new_callable=AsyncMock),
    )

    with common_patches[0], common_patches[1], common_patches[2], common_patches[3], patch(
        "src.api.extensions.get_extension", side_effect=[extension, changed_config]
    ), patch("src.api.extensions.configure_extension") as configure:
        with pytest.raises(HTTPException) as error:
            await configure_extension_package(
                "seraph.snapshot-pack",
                ExtensionConfigRequest(config={}),
                _extension_mutator_request(operator, "/api/extensions/seraph.snapshot-pack/configure"),
            )
        assert error.value.status_code == 422
    configure.assert_not_called()

    with common_patches[0], common_patches[1], common_patches[2], common_patches[3], patch(
        "src.api.extensions.get_extension", side_effect=[extension, changed_extension]
    ), patch("src.api.extensions.set_extension_connector_enabled") as toggle:
        with pytest.raises(HTTPException) as error:
            await set_extension_package_connector_enabled(
                "seraph.snapshot-pack",
                ExtensionConnectorToggleRequest(reference=connector["reference"], enabled=True),
                _extension_mutator_request(operator, "/api/extensions/seraph.snapshot-pack/connectors/enabled"),
            )
        assert error.value.status_code == 422
    toggle.assert_not_called()

    with common_patches[0], common_patches[1], common_patches[2], common_patches[3], patch(
        "src.api.extensions.get_extension_source", side_effect=[source_preview, changed_source_preview]
    ), patch("src.api.extensions.save_extension_source") as save_source:
        with pytest.raises(HTTPException) as error:
            await save_extension_package_source(
                "seraph.snapshot-pack",
                ExtensionSourceSaveRequest(reference=source_preview["reference"], content="requested source"),
                _extension_mutator_request(operator, "/api/extensions/seraph.snapshot-pack/source"),
            )
        assert error.value.status_code == 422
    save_source.assert_not_called()

    for action, route, body, effect_name in (
        (
            "review",
            review_extension_package,
            ExtensionLifecycleReasonRequest(reason="review"),
            "record_extension_review",
        ),
        (
            "quarantine",
            quarantine_extension_package,
            ExtensionLifecycleReasonRequest(reason="quarantine"),
            "quarantine_extension",
        ),
        (
            "reentry",
            reenter_extension_package,
            ExtensionLifecycleReasonRequest(reason="re-entry"),
            "reenter_extension",
        ),
    ):
        with common_patches[0], common_patches[1], common_patches[2], common_patches[3], patch(
            "src.api.extensions.get_extension", side_effect=[extension, changed_extension]
        ), patch(f"src.api.extensions.{effect_name}") as effect:
            with pytest.raises(HTTPException) as error:
                await route(
                    "seraph.snapshot-pack",
                    body,
                    _extension_mutator_request(operator, f"/api/extensions/seraph.snapshot-pack/{action}"),
                )
            assert error.value.status_code == 422
        effect.assert_not_called()

    with common_patches[0], common_patches[1], common_patches[2], common_patches[3], patch(
        "src.api.extensions.get_extension", side_effect=[extension, extension]
    ), patch("src.api.extensions.extension_lifecycle_status", side_effect=[lifecycle, changed_lifecycle]), patch(
        "src.api.extensions.rollback_extension"
    ) as rollback:
        with pytest.raises(HTTPException) as error:
            await rollback_extension_package(
                "seraph.snapshot-pack",
                ExtensionRollbackRequest(snapshot_id="snapshot-1"),
                _extension_mutator_request(operator, "/api/extensions/seraph.snapshot-pack/rollback"),
            )
        assert error.value.status_code == 422
    rollback.assert_not_called()
    assert get_current_session_id() is None
    assert get_current_trust_principal() is None


@pytest.mark.asyncio
async def test_extension_lifecycle_approval_and_failure_receipts_redact_private_paths(monkeypatch):
    from src.api.extensions import (
        _content_hash,
        _log_extension_lifecycle_event,
        _require_extension_lifecycle_approval,
    )

    private_path = "/private/operator-secret/extension-package"
    private_manifest_path = f"{private_path}/manifest.yaml"
    preview = {
        "id": "seraph.secret",
        "display_name": "Secret extension",
        "path": private_path,
        "root_path": private_path,
        "manifest_path": private_manifest_path,
        "package_digest": "secret-package-digest",
        "approval_profile": {
            "requires_lifecycle_approval": True,
            "lifecycle_boundaries": ["secret_read"],
            "risk_level": "high",
        },
    }
    pending = SimpleNamespace(id="approval-secret", risk_level="high")
    fixed_now = 1_700_000_000.0
    monkeypatch.setattr("src.api.extensions.time", SimpleNamespace(time=lambda: fixed_now))
    with (
        patch("src.api.extensions.approval_repository.consume_approved", new_callable=AsyncMock, return_value=False),
        patch("src.api.extensions.approval_repository.get_or_create_pending", new_callable=AsyncMock, return_value=pending) as create_pending,
    ):
        with pytest.raises(HTTPException) as approval_error:
            await _require_extension_lifecycle_approval(
                "install",
                preview,
                session_id="session-secret",
                redact_paths=True,
            )

    assert approval_error.value.status_code == 409
    pending_payload = create_pending.await_args.kwargs
    assert private_path not in repr(pending_payload)
    assert "package_path" not in pending_payload["details"]
    assert pending_payload["details"]["package_path_hash"] == _content_hash(private_path)
    assert pending_payload["details"]["approval_expires_at"] == pending_payload["details"]["expires_at"]
    assert pending_payload["details"]["expires_at"] == fixed_now + 5 * 60
    assert private_path not in repr(approval_error.value.detail)

    with patch("src.api.extensions.log_integration_event", new_callable=AsyncMock) as audit:
        await _log_extension_lifecycle_event(
            action="install",
            outcome="failed",
            preview=preview,
            path=private_path,
            error=f"failed to install {private_path}",
            redact_paths=True,
        )

    details = audit.await_args.kwargs["details"]
    assert private_path not in repr(details)
    assert private_manifest_path not in repr(details)
    assert details["path"] == {"redacted": True, "digest": _content_hash(private_path)}
    assert details["manifest_path"] == {
        "redacted": True,
        "digest": _content_hash(private_manifest_path),
    }
    assert details["error"] == f"failed to install [private path:{_content_hash(private_path)}]"


def test_lifecycle_receipt_redaction_covers_nested_recovery_errors():
    from src.api.extensions import _redact_lifecycle_api_value
    from src.extensions.state import append_extension_lifecycle_event

    secret = "Bearer super-secret-token-value"
    private_path = "/private/operator-secret/recovery-package"
    raw = {
        "error": {
            "code": "policy_blocked",
            "type": "PolicyError",
            "message": f"blocked {secret} at {private_path}",
            "cause": {
                "details": {
                    "token": secret,
                    "path": private_path,
                },
            },
        },
        "original_error": {
            "code": "filesystem_failed",
            "type": "OSError",
            "details": {"nested": {"secret": secret, "path": private_path}},
        },
    }

    state_payload: dict[str, object] = {"extensions": {}}
    event = append_extension_lifecycle_event(
        state_payload,
        "seraph.recovery",
        action="enable",
        status="recovery_required",
        details=raw,
    )
    state_text = repr(state_payload)
    assert secret not in state_text
    assert private_path not in state_text
    assert event["details"]["error"]["code"] == "policy_blocked"
    assert event["details"]["error"]["type"] == "PolicyError"
    assert event["details"]["original_error"]["code"] == "filesystem_failed"
    assert event["details"]["original_error"]["type"] == "OSError"

    api_value = _redact_lifecycle_api_value(raw)
    assert secret not in repr(api_value)
    assert private_path not in repr(api_value)
    assert api_value["error"]["code"] == "policy_blocked"
    assert api_value["error"]["type"] == "PolicyError"
    assert api_value["original_error"]["code"] == "filesystem_failed"
    assert api_value["original_error"]["type"] == "OSError"


def test_lifecycle_receipt_redaction_preserves_execution_boundary_enums():
    from src.api.extensions import _redact_lifecycle_api_value
    from src.extensions.state import redact_lifecycle_receipt_value

    raw = {
        "capability_contract": {
            "permissions": {
                "declared": {
                    "execution_boundaries": [
                        "external_read",
                        "secret_management",
                        "secret_injection",
                        "secret_ref_migration",
                        "secret_read",
                        "secret-super-secret-value",
                    ]
                }
            }
        },
        "secret": "secret-super-secret-value",
        "token": "token-super-secret-value",
    }

    for redacted in (redact_lifecycle_receipt_value(raw), _redact_lifecycle_api_value(raw)):
        assert redacted["capability_contract"]["permissions"]["declared"]["execution_boundaries"] == [
            "external_read",
            "secret_management",
            "secret_injection",
            "secret_ref_migration",
            "secret_read",
            "[redacted]",
        ]
        assert "secret-super-secret-value" not in repr(redacted)
        assert "token-super-secret-value" not in repr(redacted)


@pytest.mark.asyncio
async def test_extension_mutators_deny_invalid_operator_before_side_effects():
    from src.api.extensions import (
        ExtensionConnectorTestRequest,
        ExtensionConnectorToggleRequest,
        ExtensionSourceSaveRequest,
        save_extension_package_source,
        set_extension_package_connector_enabled,
        test_extension_package_connector,
    )

    operator = _test_bypass_operator()
    invalid_operators = (
        None,
        object(),
        replace(operator, principal=replace(operator.principal, authenticated=False)),
        replace(operator, principal=replace(operator.principal, revoked=True)),
        replace(operator, principal=replace(operator.principal, session_id="other-session")),
        replace(operator, principal=replace(operator.principal, principal_type=PrincipalType.SERVICE)),
        replace(operator, principal=replace(operator.principal, grants=())),
    )

    with (
        patch("src.api.extensions.get_extension_connector") as get_connector,
        patch("src.api.extensions.get_extension") as get_extension,
        patch("src.api.extensions.get_extension_source") as get_source,
        patch("src.api.extensions.set_extension_connector_enabled") as set_enabled,
        patch("src.api.extensions.save_extension_source") as save_source,
        patch("src.api.extensions._log_extension_lifecycle_event", new_callable=AsyncMock) as audit,
        patch("src.api.extensions.context_manager.get_context") as get_context,
    ):
        for invalid_operator in invalid_operators:
            with pytest.raises(HTTPException) as test_error:
                await test_extension_package_connector(
                    "seraph.example",
                    ExtensionConnectorTestRequest(reference="connectors/example.yaml"),
                    _extension_mutator_request(invalid_operator, "/api/extensions/seraph.example/connectors/test"),
                )
            assert test_error.value.status_code == 401
            assert test_error.value.detail == {"code": "authentication_required"}

            with pytest.raises(HTTPException) as toggle_error:
                await set_extension_package_connector_enabled(
                    "seraph.example",
                    ExtensionConnectorToggleRequest(reference="connectors/example.yaml", enabled=True),
                    _extension_mutator_request(invalid_operator, "/api/extensions/seraph.example/connectors/enabled"),
                )
            assert toggle_error.value.status_code == 401
            assert toggle_error.value.detail == {"code": "authentication_required"}

            with pytest.raises(HTTPException) as source_error:
                await save_extension_package_source(
                    "seraph.example",
                    ExtensionSourceSaveRequest(reference="workflows/example.md", content="secret-value"),
                    _extension_mutator_request(invalid_operator, "/api/extensions/seraph.example/source"),
                )
            assert source_error.value.status_code == 401
            assert source_error.value.detail == {"code": "authentication_required"}

    get_connector.assert_not_called()
    get_extension.assert_not_called()
    get_source.assert_not_called()
    set_enabled.assert_not_called()
    save_source.assert_not_called()
    audit.assert_not_awaited()
    get_context.assert_not_called()


@pytest.mark.asyncio
async def test_extension_mutators_bind_operator_context_and_redact_source_receipt():
    from src.api.extensions import (
        ExtensionConnectorTestRequest,
        ExtensionConnectorToggleRequest,
        ExtensionSourceSaveRequest,
        save_extension_package_source,
        set_extension_package_connector_enabled,
        test_extension_package_connector,
    )

    operator = _test_bypass_operator()
    observed: list[tuple[str, object]] = []
    audit_details: list[dict[str, object]] = []

    def observe(label: str):
        observed.append((label, get_current_trust_principal()))

    async def record_audit(**kwargs):
        observe(str(kwargs.get("outcome") or "audit"))
        details = kwargs.get("details")
        if isinstance(details, dict):
            audit_details.append(details)

    connector = {
        "extension_id": "seraph.example",
        "reference": "connectors/example.yaml",
        "name": "example",
        "type": "observer_definitions",
        "status": "ready",
        "health": {"state": "ready", "ready": True, "summary": "ready"},
    }
    extension = {
        "id": "seraph.example",
        "root_path": "/private/installed/secret-package",
        "package_digest": "installed-digest",
        "status": "ready",
        "contributions": [connector],
    }
    source_preview = {
        "extension": extension,
        "reference": "workflows/example.md",
        "content": "old content",
        "validation": {"valid": True},
    }
    with (
        patch("src.api.extensions.context_manager.get_context", return_value=SimpleNamespace(approval_mode="high_risk")),
        patch(
            "src.api.extensions.get_extension_connector",
            side_effect=lambda *_args, **_kwargs: (observe("test_lookup") or connector),
        ),
        patch("src.api.extensions.get_extension", side_effect=lambda *_args, **_kwargs: (observe("toggle_lookup") or extension)),
        patch("src.api.extensions.get_extension_source", side_effect=lambda *_args, **_kwargs: (observe("source_lookup") or source_preview)),
        patch("src.api.extensions.set_extension_connector_enabled", side_effect=lambda *_args, **_kwargs: (observe("toggle_write") or {"extension": extension, "changed": connector})),
        patch("src.api.extensions.save_extension_source", side_effect=lambda *_args, **_kwargs: (observe("source_write") or {"extension": extension, "content": "secret-value"})),
        patch("src.api.extensions.log_integration_event", new_callable=AsyncMock, side_effect=record_audit),
    ):
        test_payload = await test_extension_package_connector(
            "seraph.example",
            ExtensionConnectorTestRequest(reference="connectors/example.yaml"),
            _extension_mutator_request(operator, "/api/extensions/seraph.example/connectors/test"),
        )
        toggle_payload = await set_extension_package_connector_enabled(
            "seraph.example",
            ExtensionConnectorToggleRequest(reference="connectors/example.yaml", enabled=True),
            _extension_mutator_request(operator, "/api/extensions/seraph.example/connectors/enabled"),
        )
        source_payload = await save_extension_package_source(
            "seraph.example",
            ExtensionSourceSaveRequest(reference="workflows/example.md", content="secret-value"),
            _extension_mutator_request(operator, "/api/extensions/seraph.example/source"),
        )

    assert test_payload["status"] == "ready"
    assert toggle_payload["status"] == "enabled"
    assert source_payload["extension"]["id"] == "seraph.example"
    assert [label for label, _principal in observed] == [
        "toggle_lookup",
        "test_lookup",
        "toggle_lookup",
        "succeeded",
        "toggle_lookup",
        "toggle_lookup",
        "toggle_write",
        "succeeded",
        "source_lookup",
        "source_lookup",
        "source_write",
        "succeeded",
    ]
    assert all(
        principal is not None
        and principal.principal_id == operator.principal.principal_id
        and principal.principal_type is PrincipalType.OPERATOR
        and principal.session_id == operator.session_id
        for _label, principal in observed
    )
    assert audit_details
    assert "secret-value" not in repr(audit_details)
    assert get_current_session_id() is None
    assert get_current_trust_principal() is None


@pytest.mark.asyncio
async def test_extension_mutators_recheck_revocation_before_external_or_file_effect():
    from src.api.extensions import (
        ExtensionConnectorTestRequest,
        ExtensionConnectorToggleRequest,
        ExtensionSourceSaveRequest,
        save_extension_package_source,
        set_extension_package_connector_enabled,
        test_extension_package_connector,
    )

    operator = _test_bypass_operator()
    connector = {
        "extension_id": "seraph.example",
        "reference": "connectors/example.yaml",
        "name": "example",
        "type": "mcp_servers",
        "status": "ready",
        "health": {"state": "ready", "ready": True},
    }
    extension = {
        "id": "seraph.example",
        "root_path": "/private/installed/secret-package",
        "package_digest": "installed-digest",
        "status": "ready",
        "contributions": [
            {
                **connector,
                "permission_profile": {
                    "requires_approval": False,
                    "lifecycle_approval_boundaries": [],
                    "risk_level": "low",
                },
            }
        ],
    }
    source_preview = {
        "extension": extension,
        "reference": "workflows/example.md",
        "content": "old content",
        "validation": {"valid": True},
    }
    revoked = RuntimeRevokedError("operator session was revoked")
    with (
        patch("src.api.extensions.context_manager.get_context", return_value=SimpleNamespace(approval_mode="safe")),
        patch("src.api.extensions.assert_runtime_not_revoked", side_effect=revoked),
        patch("src.api.extensions.get_extension_connector", return_value=connector),
        patch("src.api.extensions._test_extension_mcp_connector", new_callable=AsyncMock) as test_connector,
        patch("src.api.extensions.get_extension", return_value=extension),
        patch("src.api.extensions.set_extension_connector_enabled") as set_enabled,
        patch("src.api.extensions.get_extension_source", return_value=source_preview),
        patch("src.api.extensions.save_extension_source") as save_source,
    ):
        with pytest.raises(HTTPException) as connector_error:
            await test_extension_package_connector(
                "seraph.example",
                ExtensionConnectorTestRequest(reference="connectors/example.yaml"),
                _extension_mutator_request(operator, "/api/extensions/seraph.example/connectors/test"),
            )
        with pytest.raises(HTTPException) as enabled_error:
            await set_extension_package_connector_enabled(
                "seraph.example",
                ExtensionConnectorToggleRequest(reference="connectors/example.yaml", enabled=True),
                _extension_mutator_request(operator, "/api/extensions/seraph.example/connectors/enabled"),
            )
        with pytest.raises(HTTPException) as source_error:
            await save_extension_package_source(
                "seraph.example",
                ExtensionSourceSaveRequest(reference="workflows/example.md", content="new content"),
                _extension_mutator_request(operator, "/api/extensions/seraph.example/source"),
            )

    assert connector_error.value.status_code == 401
    assert enabled_error.value.status_code == 401
    assert source_error.value.status_code == 401
    test_connector.assert_not_awaited()
    set_enabled.assert_not_called()
    save_source.assert_not_called()

@pytest.mark.asyncio
async def test_extension_scaffold_and_channel_routing_deny_invalid_operator_before_side_effects():
    from src.api.extensions import (
        ChannelRoutingUpdateRequest,
        ExtensionScaffoldRequest,
        scaffold_extension_package_in_workspace,
        update_channel_routing,
    )

    operator = _test_bypass_operator()
    invalid_operators = (
        None,
        object(),
        operator.__class__(
            session_id=operator.session_id,
            principal=operator.principal.__class__(
                **{**operator.principal.__dict__, "authenticated": False}
            ),
            idle_expires_at=operator.idle_expires_at,
            absolute_expires_at=operator.absolute_expires_at,
        ),
    )
    with (
        patch("src.api.extensions.scaffold_extension_package") as scaffold,
        patch("src.api.extensions.load_extension_state_payload") as load_state,
        patch("src.api.extensions.save_extension_state_payload") as save_state,
        patch("src.api.extensions._log_extension_lifecycle_event", new_callable=AsyncMock) as audit,
        patch("src.api.extensions.context_manager.get_context") as get_context,
    ):
        for invalid_operator in invalid_operators:
            with pytest.raises(HTTPException) as scaffold_error:
                await scaffold_extension_package_in_workspace(
                    ExtensionScaffoldRequest(package_name="example-pack", display_name="Example"),
                    _extension_mutator_request(invalid_operator, "/api/extensions/scaffold"),
                )
            assert scaffold_error.value.status_code == 401

            with pytest.raises(HTTPException) as routing_error:
                await update_channel_routing(
                    ChannelRoutingUpdateRequest(bindings={}),
                    _extension_mutator_request(invalid_operator, "/api/extensions/channel-routing"),
                )
            assert routing_error.value.status_code == 401

    scaffold.assert_not_called()
    load_state.assert_not_called()
    save_state.assert_not_called()
    audit.assert_not_awaited()
    get_context.assert_not_called()


@pytest.mark.asyncio
async def test_extension_scaffold_and_channel_routing_bind_context_and_reset(tmp_path):
    from src.api.extensions import (
        ChannelRoutingUpdateRequest,
        ExtensionScaffoldRequest,
        scaffold_extension_package_in_workspace,
        update_channel_routing,
    )

    operator = _test_bypass_operator()
    package_root = tmp_path / "example-pack"
    created_file = package_root / "manifest.yaml"
    observed: list[tuple[str, object]] = []

    def observe(label: str):
        observed.append((label, get_current_trust_principal()))

    scaffold_result = SimpleNamespace(package_root=package_root, created_files=[created_file])
    with (
        patch("src.api.extensions.context_manager.get_context", return_value=SimpleNamespace(approval_mode="safe")),
        patch("src.api.extensions.settings.workspace_dir", str(tmp_path)),
        patch("src.api.extensions.scaffold_extension_package", side_effect=lambda *args, **kwargs: (observe("scaffold") or scaffold_result)),
        patch("src.api.extensions.validate_extension_path", return_value={"ok": True}),
        patch("src.api.extensions._log_extension_lifecycle_event", new_callable=AsyncMock, side_effect=lambda **kwargs: observe("scaffold_audit")),
        patch("src.api.extensions.load_extension_state_payload", side_effect=lambda: (observe("load") or {})),
        patch("src.api.extensions.set_channel_route_binding", side_effect=lambda *args, **kwargs: observe("route")),
        patch("src.api.extensions.save_extension_state_payload", side_effect=lambda payload: observe("save")),
        patch("src.api.extensions._channel_routing_response", side_effect=lambda payload: (observe("response") or {"bindings": []})),
        patch("src.api.extensions.log_integration_event", new_callable=AsyncMock, side_effect=lambda **kwargs: observe("route_audit")),
    ):
        scaffold_payload = await scaffold_extension_package_in_workspace(
            ExtensionScaffoldRequest(package_name="example-pack", display_name="Example"),
            _extension_mutator_request(operator, "/api/extensions/scaffold"),
        )
        routing_payload = await update_channel_routing(
            ChannelRoutingUpdateRequest(bindings={"observer_delivery": {"primary_transport": "websocket"}}),
            _extension_mutator_request(operator, "/api/extensions/channel-routing"),
        )

    assert scaffold_payload["status"] == "scaffolded"
    assert routing_payload == {"bindings": []}
    assert [label for label, _principal in observed] == [
        "scaffold",
        "scaffold_audit",
        "load",
        "route",
        "save",
        "route_audit",
        "response",
    ]
    assert all(
        principal is not None
        and principal.principal_id == operator.principal.principal_id
        and principal.principal_type is PrincipalType.OPERATOR
        and principal.session_id == operator.session_id
        for _label, principal in observed
    )
    assert get_current_session_id() is None
    assert get_current_trust_principal() is None


@pytest.mark.asyncio
async def test_extension_configure_denies_invalid_operator_before_lookup_or_effect():
    from src.api.extensions import ExtensionConfigRequest, configure_extension_package

    operator = _test_bypass_operator()
    invalid_operators = (
        None,
        object(),
        replace(operator, principal=replace(operator.principal, authenticated=False)),
        replace(operator, principal=replace(operator.principal, revoked=True)),
        replace(operator, principal=replace(operator.principal, session_id="other-session")),
        replace(operator, principal=replace(operator.principal, principal_type=PrincipalType.SERVICE)),
        replace(operator, principal=replace(operator.principal, grants=())),
    )

    with (
        patch("src.api.extensions.get_extension") as get_extension,
        patch("src.api.extensions.configure_extension") as configure_extension,
        patch("src.api.extensions._configure_request_approval_context") as approval_context,
        patch("src.api.extensions._require_extension_lifecycle_approval", new_callable=AsyncMock) as approval,
        patch("src.api.extensions._log_extension_lifecycle_event", new_callable=AsyncMock) as audit,
        patch("src.api.extensions.context_manager.get_context") as get_context,
    ):
        for invalid_operator in invalid_operators:
            with pytest.raises(HTTPException) as error:
                await configure_extension_package(
                    "seraph.example",
                    ExtensionConfigRequest(config={"messaging_connectors": {"telegram": {"bot_token": "secret"}}}),
                    _extension_mutator_request(invalid_operator, "/api/extensions/seraph.example/configure"),
                )
            assert error.value.status_code == 401
            assert error.value.detail == {"code": "authentication_required"}

    get_extension.assert_not_called()
    configure_extension.assert_not_called()
    approval_context.assert_not_called()
    approval.assert_not_awaited()
    audit.assert_not_awaited()
    get_context.assert_not_called()


@pytest.mark.asyncio
async def test_extension_configure_binds_context_preserves_approval_and_redacts_secret_receipts():
    from src.api.extensions import ExtensionConfigRequest, configure_extension_package

    operator = _test_bypass_operator()
    secret = "super-secret-config-value"
    preview = {
        "id": "seraph.secret-pack",
        "display_name": "Secret Pack",
        "root_path": "/private/secret-pack",
        "package_digest": "secret-pack-digest",
        "status": "ready",
        "approval_profile": {
            "requires_lifecycle_approval": True,
            "lifecycle_boundaries": ["secret_management"],
            "risk_level": "high",
        },
        "contributions": [
            {
                "type": "messaging_connectors",
                "name": "telegram",
                "config_fields": [{"key": "bot_token", "input": "password"}],
            },
        ],
        "config": {},
    }
    configured = {
        **preview,
        "config": {"messaging_connectors": {"telegram": {"bot_token": "__SERAPH_STORED_SECRET__"}}},
    }
    observed: list[tuple[str, object]] = []
    approval_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    audit_details: list[dict[str, object]] = []

    def observe(label: str):
        observed.append((label, get_current_trust_principal()))

    async def record_approval(*args, **kwargs):
        observe("approval")
        approval_calls.append((args, kwargs))

    def record_configure(*_args, **_kwargs):
        observe("configure")
        return configured

    async def record_audit(**kwargs):
        observe(str(kwargs.get("outcome") or "audit"))
        details = kwargs.get("details")
        if isinstance(details, dict):
            audit_details.append(details)

    with (
        patch("src.api.extensions.context_manager.get_context", return_value=SimpleNamespace(approval_mode="high_risk")),
        patch("src.api.extensions.get_extension", side_effect=lambda *_args, **_kwargs: (observe("lookup") or preview)),
        patch("src.api.extensions._require_extension_lifecycle_approval", new_callable=AsyncMock, side_effect=record_approval),
        patch("src.api.extensions.assert_runtime_not_revoked") as check_revoked,
        patch("src.api.extensions.configure_extension", side_effect=record_configure),
        patch("src.api.extensions.log_integration_event", new_callable=AsyncMock, side_effect=record_audit),
    ):
        payload = await configure_extension_package(
            "seraph.secret-pack",
            ExtensionConfigRequest(config={"messaging_connectors": {"telegram": {"bot_token": secret}}}),
            _extension_mutator_request(operator, "/api/extensions/seraph.secret-pack/configure"),
        )

    assert payload == {"status": "configured", "extension": configured}
    assert [label for label, _principal in observed] == [
        "lookup",
        "approval",
        "lookup",
        "configure",
        "succeeded",
    ]
    assert all(
        principal is not None
        and principal.principal_id == operator.principal.principal_id
        and principal.principal_type is PrincipalType.OPERATOR
        and principal.session_id == operator.session_id
        for _label, principal in observed
    )
    assert len(approval_calls) == 1
    _approval_args, approval_kwargs = approval_calls[0]
    assert approval_kwargs["session_id"] == operator.session_id
    assert secret not in repr(approval_kwargs)
    assert audit_details
    assert secret not in repr(audit_details)
    assert check_revoked.call_count == 1
    assert get_current_session_id() is None
    assert get_current_trust_principal() is None


@pytest.mark.asyncio
async def test_extension_configure_rechecks_revocation_and_resets_context_on_errors():
    from src.api.extensions import ExtensionConfigRequest, configure_extension_package

    operator = _test_bypass_operator()
    preview = {
        "id": "seraph.example",
        "root_path": "/private/example-pack",
        "package_digest": "example-pack-digest",
        "status": "ready",
        "approval_profile": {"requires_lifecycle_approval": False},
        "contributions": [],
    }
    revoked = RuntimeRevokedError("operator session was revoked")

    with (
        patch("src.api.extensions.context_manager.get_context", return_value=SimpleNamespace(approval_mode="safe")),
        patch("src.api.extensions.get_extension", return_value=preview),
        patch("src.api.extensions.assert_runtime_not_revoked", side_effect=revoked) as check_revoked,
        patch("src.api.extensions.configure_extension") as configure_extension,
        patch("src.api.extensions.log_integration_event", new_callable=AsyncMock),
    ):
        with pytest.raises(HTTPException) as revoked_error:
            await configure_extension_package(
                "seraph.example",
                ExtensionConfigRequest(config={}),
                _extension_mutator_request(operator, "/api/extensions/seraph.example/configure"),
            )
        assert revoked_error.value.status_code == 401
        assert revoked_error.value.detail == {
            "code": "session_revoked",
            "message": "Operator session was revoked.",
        }
        configure_extension.assert_not_called()
        assert get_current_session_id() is None
        assert get_current_trust_principal() is None

        check_revoked.side_effect = None
        configure_extension.side_effect = ValueError("invalid configuration")
        with pytest.raises(HTTPException) as error:
            await configure_extension_package(
                "seraph.example",
                ExtensionConfigRequest(config={}),
                _extension_mutator_request(operator, "/api/extensions/seraph.example/configure"),
            )
        assert error.value.status_code == 422
        assert configure_extension.call_count == 1
        assert check_revoked.call_count == 2
        assert get_current_session_id() is None
        assert get_current_trust_principal() is None


@pytest.mark.asyncio
async def test_extension_lifecycle_routes_deny_invalid_operator_before_side_effects():
    from src.api.extensions import (
        ExtensionLifecycleReasonRequest,
        ExtensionRollbackRequest,
        quarantine_extension_package,
        reenter_extension_package,
        review_extension_package,
        rollback_extension_package,
    )

    operator = _test_bypass_operator()
    invalid_operators = (
        None,
        object(),
        replace(operator, principal=replace(operator.principal, authenticated=False)),
        replace(operator, principal=replace(operator.principal, revoked=True)),
        replace(operator, principal=replace(operator.principal, session_id="other-session")),
        replace(operator, principal=replace(operator.principal, principal_type=PrincipalType.SERVICE)),
        replace(operator, principal=replace(operator.principal, grants=())),
    )

    with (
        patch("src.api.extensions.get_extension") as get_extension,
        patch("src.api.extensions.extension_lifecycle_status") as lifecycle_status,
        patch("src.api.extensions.record_extension_review") as record_review,
        patch("src.api.extensions.quarantine_extension") as quarantine,
        patch("src.api.extensions.reenter_extension") as reentry,
        patch("src.api.extensions.rollback_extension") as rollback,
        patch("src.api.extensions._log_extension_lifecycle_event", new_callable=AsyncMock) as audit,
        patch("src.api.extensions.context_manager.get_context") as get_context,
    ):
        for invalid_operator in invalid_operators:
            request = _extension_mutator_request(
                invalid_operator,
                "/api/extensions/seraph.example/review",
            )
            with pytest.raises(HTTPException) as review_error:
                await review_extension_package(
                    "seraph.example",
                    ExtensionLifecycleReasonRequest(reason="review"),
                    request,
                )
            assert review_error.value.status_code == 401
            assert review_error.value.detail == {"code": "authentication_required"}

            with pytest.raises(HTTPException) as quarantine_error:
                await quarantine_extension_package(
                    "seraph.example",
                    ExtensionLifecycleReasonRequest(reason="quarantine"),
                    request,
                )
            assert quarantine_error.value.status_code == 401
            assert quarantine_error.value.detail == {"code": "authentication_required"}

            with pytest.raises(HTTPException) as reentry_error:
                await reenter_extension_package(
                    "seraph.example",
                    ExtensionLifecycleReasonRequest(reason="re-entry"),
                    request,
                )
            assert reentry_error.value.status_code == 401
            assert reentry_error.value.detail == {"code": "authentication_required"}

            with pytest.raises(HTTPException) as rollback_error:
                await rollback_extension_package(
                    "seraph.example",
                    ExtensionRollbackRequest(snapshot_id="snapshot-1"),
                    request,
                )
            assert rollback_error.value.status_code == 401
            assert rollback_error.value.detail == {"code": "authentication_required"}

    get_extension.assert_not_called()
    lifecycle_status.assert_not_called()
    record_review.assert_not_called()
    quarantine.assert_not_called()
    reentry.assert_not_called()
    rollback.assert_not_called()
    audit.assert_not_awaited()
    get_context.assert_not_called()


@pytest.mark.asyncio
async def test_extension_lifecycle_routes_bind_operator_context_and_reset_it():
    from src.api.extensions import (
        ExtensionLifecycleReasonRequest,
        ExtensionRollbackRequest,
        quarantine_extension_package,
        reenter_extension_package,
        review_extension_package,
        rollback_extension_package,
    )

    operator = _test_bypass_operator()
    extension = {
        "id": "seraph.example",
        "display_name": "Example",
        "root_path": "/private/example-pack",
        "package_digest": "example-pack-digest",
        "status": "ready",
    }
    snapshot = {
        "id": "snapshot-1",
        "version": "2026.3.21",
        "digest": "snapshot-digest",
        "path": "/private/rollback/snapshot",
    }
    lifecycle = {"rollback": {"snapshots": [snapshot]}}
    result = {"extension": extension, "receipt": {"id": "receipt-1"}}
    observed: list[tuple[str, object]] = []

    def observe(label: str):
        observed.append((label, get_current_trust_principal()))

    async def approval(_action, _preview, **kwargs):
        observe(f"{_action}_approval")
        assert kwargs["session_id"] == operator.session_id

    async def audit_event(**_kwargs):
        observe("audit")

    with (
        patch("src.api.extensions.context_manager.get_context", return_value=SimpleNamespace(approval_mode="high_risk")),
        patch("src.api.extensions.get_extension", side_effect=lambda *_args, **_kwargs: (observe("lookup") or extension)),
        patch("src.api.extensions.extension_lifecycle_status", side_effect=lambda *_args, **_kwargs: (observe("snapshot_lookup") or lifecycle)),
        patch("src.api.extensions._require_extension_lifecycle_approval", side_effect=approval),
        patch("src.api.extensions.assert_runtime_not_revoked", side_effect=lambda: observe("revocation")),
        patch("src.api.extensions.record_extension_review", side_effect=lambda *_args, **_kwargs: (observe("review_effect") or result)),
        patch("src.api.extensions.quarantine_extension", side_effect=lambda *_args, **_kwargs: (observe("quarantine_effect") or result)),
        patch("src.api.extensions.reenter_extension", side_effect=lambda *_args, **_kwargs: (observe("reentry_effect") or result)),
        patch("src.api.extensions.rollback_extension", side_effect=lambda *_args, **_kwargs: (observe("rollback_effect") or result)),
        patch("src.api.extensions._log_extension_lifecycle_event", side_effect=audit_event),
    ):
        route_calls = (
            (
                "review",
                review_extension_package,
                ExtensionLifecycleReasonRequest(reason="review"),
                "/api/extensions/seraph.example/review",
            ),
            (
                "quarantine",
                quarantine_extension_package,
                ExtensionLifecycleReasonRequest(reason="quarantine"),
                "/api/extensions/seraph.example/quarantine",
            ),
            (
                "reentry",
                reenter_extension_package,
                ExtensionLifecycleReasonRequest(reason="re-entry"),
                "/api/extensions/seraph.example/reentry",
            ),
            (
                "rollback",
                rollback_extension_package,
                ExtensionRollbackRequest(snapshot_id="snapshot-1"),
                "/api/extensions/seraph.example/rollback",
            ),
        )
        for action, route, body, path in route_calls:
            payload = await route(
                "seraph.example",
                body,
                _extension_mutator_request(operator, path),
            )
            assert payload["receipt"]["id"] == "receipt-1"
            assert get_current_session_id() is None
            assert get_current_trust_principal() is None
            labels = [label for label, _principal in observed]
            assert f"{action}_approval" in labels
            assert f"{action}_effect" in labels

    assert observed
    assert all(
        principal is not None
        and principal.principal_id == operator.principal.principal_id
        and principal.principal_type is PrincipalType.OPERATOR
        and principal.session_id == operator.session_id
        for _label, principal in observed
    )
    assert get_current_session_id() is None
    assert get_current_trust_principal() is None


@pytest.mark.asyncio
async def test_extension_lifecycle_routes_deny_revocation_before_effect():
    from src.api.extensions import (
        ExtensionLifecycleReasonRequest,
        ExtensionRollbackRequest,
        quarantine_extension_package,
        reenter_extension_package,
        review_extension_package,
        rollback_extension_package,
    )

    operator = _test_bypass_operator()
    extension = {
        "id": "seraph.example",
        "root_path": "/private/example-pack",
        "package_digest": "example-pack-digest",
        "status": "ready",
    }
    lifecycle = {
        "rollback": {
            "snapshots": [
                {
                    "id": "snapshot-1",
                    "version": "2026.3.21",
                    "digest": "snapshot-digest",
                    "path": "/private/rollback/snapshot",
                }
            ]
        }
    }
    revoked = RuntimeRevokedError("operator session was revoked")
    with (
        patch("src.api.extensions.context_manager.get_context", return_value=SimpleNamespace(approval_mode="safe")),
        patch("src.api.extensions.get_extension", return_value=extension),
        patch("src.api.extensions.extension_lifecycle_status", return_value=lifecycle),
        patch("src.api.extensions._require_extension_lifecycle_approval", new_callable=AsyncMock),
        patch("src.api.extensions.assert_runtime_not_revoked", side_effect=revoked),
        patch("src.api.extensions.record_extension_review") as record_review,
        patch("src.api.extensions.quarantine_extension") as quarantine,
        patch("src.api.extensions.reenter_extension") as reentry,
        patch("src.api.extensions.rollback_extension") as rollback,
    ):
        route_calls = (
            (
                review_extension_package,
                ExtensionLifecycleReasonRequest(reason="review"),
                "/api/extensions/seraph.example/review",
            ),
            (
                quarantine_extension_package,
                ExtensionLifecycleReasonRequest(reason="quarantine"),
                "/api/extensions/seraph.example/quarantine",
            ),
            (
                reenter_extension_package,
                ExtensionLifecycleReasonRequest(reason="re-entry"),
                "/api/extensions/seraph.example/reentry",
            ),
            (
                rollback_extension_package,
                ExtensionRollbackRequest(snapshot_id="snapshot-1"),
                "/api/extensions/seraph.example/rollback",
            ),
        )
        for route, body, path in route_calls:
            with pytest.raises(HTTPException) as revoked_error:
                await route(
                    "seraph.example",
                    body,
                    _extension_mutator_request(operator, path),
                )
            assert revoked_error.value.status_code == 401
            assert revoked_error.value.detail == {
                "code": "session_revoked",
                "message": "Operator session was revoked.",
            }
            assert get_current_session_id() is None
            assert get_current_trust_principal() is None

    record_review.assert_not_called()
    quarantine.assert_not_called()
    reentry.assert_not_called()
    rollback.assert_not_called()


@pytest.mark.asyncio
async def test_extension_rollback_binds_hashed_snapshot_path_without_secret_receipt_leak():
    from src.api.extensions import (
        ExtensionRollbackRequest,
        _content_hash,
        rollback_extension_package,
    )

    operator = _test_bypass_operator()
    private_snapshot_path = "/private/rollback/snapshot-with-secret"
    secret_value = "super-secret-value"
    extension = {
        "id": "seraph.example",
        "display_name": "Example",
        "version": "2026.4.01",
        "root_path": "/private/rollback/current",
        "package_digest": "current-digest",
        "permissions": {"credential_ref": secret_value},
        "status": "ready",
    }
    snapshot = {
        "id": "snapshot-1",
        "version": "2026.3.21",
        "digest": "snapshot-digest",
        "path": private_snapshot_path,
        "secret": secret_value,
    }
    lifecycle = {"rollback": {"snapshots": [snapshot]}}
    fingerprint_context: dict[str, object] = {}
    result = {"extension": {"id": "seraph.example", "status": "ready"}, "receipt": {"id": "receipt-1"}}

    async def capture_approval(_action, _preview, **kwargs):
        fingerprint_context.update(kwargs.get("fingerprint_context") or {})
        assert kwargs["session_id"] == operator.session_id

    with (
        patch("src.api.extensions.context_manager.get_context", return_value=SimpleNamespace(approval_mode="high_risk")),
        patch("src.api.extensions.get_extension", return_value=extension),
        patch("src.api.extensions.extension_lifecycle_status", return_value=lifecycle),
        patch("src.api.extensions._require_extension_lifecycle_approval", side_effect=capture_approval),
        patch("src.api.extensions.rollback_extension", return_value=result),
        patch("src.api.extensions.log_integration_event", new_callable=AsyncMock) as log_event,
    ):
        payload = await rollback_extension_package(
            "seraph.example",
            ExtensionRollbackRequest(snapshot_id="snapshot-1"),
            _extension_mutator_request(operator, "/api/extensions/seraph.example/rollback"),
        )

    assert payload["receipt"]["id"] == "receipt-1"
    assert fingerprint_context == {
        "snapshot_id": "snapshot-1",
        "restored_version": "2026.3.21",
        "restored_digest": "snapshot-digest",
        "snapshot_path_hash": _content_hash(private_snapshot_path),
    }
    assert private_snapshot_path not in repr(fingerprint_context)
    assert secret_value not in repr(fingerprint_context)
    assert private_snapshot_path not in repr(log_event.await_args.kwargs)
    assert secret_value not in repr(log_event.await_args.kwargs)
    assert get_current_session_id() is None
    assert get_current_trust_principal() is None


def _write_installable_extension(
    root: Path,
    *,
    extension_id: str = "seraph.test-installable",
    version: str = "2026.3.21",
    display_name: str = "Test Installable",
    package_name: str = "installable-pack",
    skill_description: str = "Local installable skill",
    workflow_description: str = "Local installable workflow",
    workflow_content: str = "Use the local workflow.\n",
) -> Path:
    package_dir = root / package_name
    (package_dir / "skills").mkdir(parents=True)
    (package_dir / "workflows").mkdir()
    (package_dir / "runbooks").mkdir()
    (package_dir / "starter-packs").mkdir()
    (package_dir / "manifest.yaml").write_text(
        f"id: {extension_id}\n"
        f"version: {version}\n"
        f"display_name: {display_name}\n"
        "kind: capability-pack\n"
        "compatibility:\n"
        "  seraph: \">=2026.4.11\"\n"
        "publisher:\n"
        "  name: Seraph\n"
        "trust: local\n"
        "contributes:\n"
        "  skills:\n"
        "    - skills/local-skill.md\n"
        "  workflows:\n"
        "    - workflows/local-workflow.md\n"
        "  runbooks:\n"
        "    - runbooks/local-runbook.yaml\n"
        "  starter_packs:\n"
        "    - starter-packs/local-pack.json\n"
        "permissions:\n"
        "  tools: [read_file]\n"
        "  execution_boundaries: [workspace_read]\n"
        "  data_access: [workspace_files]\n"
        "  audit_events: [filesystem_read]\n"
        "  network: false\n",
        encoding="utf-8",
    )
    (package_dir / "skills" / "local-skill.md").write_text(
        "---\n"
        "name: local-skill\n"
        f"description: {skill_description}\n"
        "requires:\n"
        "  tools: []\n"
        "user_invocable: true\n"
        "---\n\n"
        "Use the local skill.\n",
        encoding="utf-8",
    )
    (package_dir / "workflows" / "local-workflow.md").write_text(
        "---\n"
        "name: local-workflow\n"
        f"description: {workflow_description}\n"
        "requires:\n"
        "  tools: [read_file]\n"
        "steps:\n"
        "  - id: inspect\n"
        "    tool: read_file\n"
        "    arguments:\n"
        "      file_path: notes/test.md\n"
        "---\n\n"
        f"{workflow_content}",
        encoding="utf-8",
    )
    (package_dir / "runbooks" / "local-runbook.yaml").write_text(
        "id: runbook:local-runbook\n"
        "title: Local Runbook\n"
        "summary: Run the local workflow.\n"
        "workflow: local-workflow\n",
        encoding="utf-8",
    )
    (package_dir / "starter-packs" / "local-pack.json").write_text(
        "{\n"
        '  "name": "local-pack",\n'
        '  "label": "Local Pack",\n'
        '  "description": "Enable local installable capability.",\n'
        '  "skills": ["local-skill"],\n'
        '  "workflows": ["local-workflow"],\n'
        '  "install_items": []\n'
        "}\n",
        encoding="utf-8",
    )
    return package_dir


def _write_high_risk_extension(root: Path, *, package_name: str = "high-risk-pack") -> Path:
    package_dir = root / package_name
    (package_dir / "workflows").mkdir(parents=True)
    (package_dir / "manifest.yaml").write_text(
        "id: seraph.high-risk-pack\n"
        "version: 2026.3.21\n"
        "display_name: High Risk Pack\n"
        "kind: capability-pack\n"
        "compatibility:\n"
        "  seraph: \">=2026.4.11\"\n"
        "publisher:\n"
        "  name: Seraph\n"
        "trust: local\n"
        "contributes:\n"
        "  workflows:\n"
        "    - workflows/write-note.md\n"
        "permissions:\n"
        "  tools: [write_file]\n"
        "  execution_boundaries: [workspace_write]\n"
        "  data_access: [workspace_files]\n"
        "  audit_events: [filesystem_write]\n"
        "  network: false\n",
        encoding="utf-8",
    )
    (package_dir / "workflows" / "write-note.md").write_text(
        "---\n"
        "name: write-note\n"
        "description: Write a note into the workspace\n"
        "requires:\n"
        "  tools: [write_file]\n"
        "steps:\n"
        "  - id: save\n"
        "    tool: write_file\n"
        "    arguments:\n"
        "      file_path: notes/high-risk.md\n"
        "      content: approved\n"
        "---\n\n"
        "Write a note.\n",
        encoding="utf-8",
    )
    return package_dir


def _write_multi_high_risk_extension(root: Path) -> Path:
    package_dir = root / "multi-high-risk-pack"
    (package_dir / "workflows").mkdir(parents=True)
    (package_dir / "manifest.yaml").write_text(
        "id: seraph.multi-high-risk-pack\n"
        "version: 2026.3.21\n"
        "display_name: Multi High Risk Pack\n"
        "kind: capability-pack\n"
        "compatibility:\n"
        "  seraph: \">=2026.4.11\"\n"
        "publisher:\n"
        "  name: Seraph\n"
        "trust: local\n"
        "contributes:\n"
        "  workflows:\n"
        "    - workflows/write-note-a.md\n"
        "    - workflows/write-note-b.md\n"
        "permissions:\n"
        "  tools: [write_file]\n"
        "  execution_boundaries: [workspace_write]\n"
        "  data_access: [workspace_files]\n"
        "  audit_events: [filesystem_write]\n"
        "  network: false\n",
        encoding="utf-8",
    )
    (package_dir / "workflows" / "write-note-a.md").write_text(
        "---\n"
        "name: write-note-a\n"
        "description: Write note A into the workspace\n"
        "requires:\n"
        "  tools: [write_file]\n"
        "steps:\n"
        "  - id: save\n"
        "    tool: write_file\n"
        "    arguments:\n"
        "      file_path: notes/high-risk-a.md\n"
        "      content: approved-a\n"
        "---\n\n"
        "Write note A.\n",
        encoding="utf-8",
    )
    (package_dir / "workflows" / "write-note-b.md").write_text(
        "---\n"
        "name: write-note-b\n"
        "description: Write note B into the workspace\n"
        "requires:\n"
        "  tools: [write_file]\n"
        "steps:\n"
        "  - id: save\n"
        "    tool: write_file\n"
        "    arguments:\n"
        "      file_path: notes/high-risk-b.md\n"
        "      content: approved-b\n"
        "---\n\n"
        "Write note B.\n",
        encoding="utf-8",
    )
    return package_dir


def _write_mcp_connector_extension(
    root: Path,
    *,
    version: str = "2026.3.21",
    url: str = "https://example.test/mcp",
    description: str = "Packaged GitHub MCP",
    auth_hint: str = "Set GITHUB_TOKEN before enabling the connector",
    headers: str = '{"Authorization": "Bearer ${GITHUB_TOKEN}"}',
    package_name: str = "connector-pack",
) -> Path:
    package_dir = root / package_name
    (package_dir / "mcp").mkdir(parents=True)
    (package_dir / "manifest.yaml").write_text(
        "id: seraph.test-connector\n"
        f"version: {version}\n"
        "display_name: Test Connector\n"
        "kind: connector-pack\n"
        "compatibility:\n"
        "  seraph: \">=2026.4.11\"\n"
        "publisher:\n"
        "  name: Seraph\n"
        "trust: local\n"
        "contributes:\n"
        "  mcp_servers:\n"
        "    - mcp/github.json\n"
        "permissions:\n"
        "  execution_boundaries: [external_mcp]\n"
        "  audit_events: [mcp_request]\n"
        "  network: true\n",
        encoding="utf-8",
    )
    (package_dir / "mcp" / "github.json").write_text(
        "{\n"
        '  "name": "github-packaged",\n'
        f'  "url": "{url}",\n'
        f'  "description": "{description}",\n'
        f'  "headers": {headers},\n'
        f'  "auth_hint": "{auth_hint}",\n'
        '  "transport": "streamable-http"\n'
        "}\n",
        encoding="utf-8",
    )
    return package_dir


def _write_multi_mcp_connector_extension(root: Path) -> Path:
    package_dir = root / "multi-connector-pack"
    (package_dir / "mcp").mkdir(parents=True)
    (package_dir / "manifest.yaml").write_text(
        "id: seraph.multi-connector-pack\n"
        "version: 2026.3.21\n"
        "display_name: Multi Connector Pack\n"
        "kind: connector-pack\n"
        "compatibility:\n"
        "  seraph: \">=2026.4.11\"\n"
        "publisher:\n"
        "  name: Seraph\n"
        "trust: local\n"
        "contributes:\n"
        "  mcp_servers:\n"
        "    - mcp/github-primary.json\n"
        "    - mcp/github-secondary.json\n"
        "permissions:\n"
        "  execution_boundaries: [external_mcp]\n"
        "  audit_events: [mcp_request]\n"
        "  network: true\n",
        encoding="utf-8",
    )
    (package_dir / "mcp" / "github-primary.json").write_text(
        "{\n"
        '  "name": "github-primary",\n'
        '  "url": "https://example.test/mcp-primary",\n'
        '  "description": "Primary packaged GitHub MCP",\n'
        '  "headers": {"Authorization": "Bearer ${GITHUB_PRIMARY_TOKEN}"},\n'
        '  "auth_hint": "Set GITHUB_PRIMARY_TOKEN before enabling the connector",\n'
        '  "transport": "streamable-http"\n'
        "}\n",
        encoding="utf-8",
    )
    (package_dir / "mcp" / "github-secondary.json").write_text(
        "{\n"
        '  "name": "github-secondary",\n'
        '  "url": "https://example.test/mcp-secondary",\n'
        '  "description": "Secondary packaged GitHub MCP",\n'
        '  "headers": {"Authorization": "Bearer ${GITHUB_SECONDARY_TOKEN}"},\n'
        '  "auth_hint": "Set GITHUB_SECONDARY_TOKEN before enabling the connector",\n'
        '  "transport": "streamable-http"\n'
        "}\n",
        encoding="utf-8",
    )
    return package_dir


def _write_managed_connector_extension(root: Path) -> Path:
    package_dir = root / "managed-connector-pack"
    (package_dir / "connectors" / "managed").mkdir(parents=True)
    (package_dir / "manifest.yaml").write_text(
        "id: seraph.managed-github\n"
        "version: 2026.3.21\n"
        "display_name: Managed GitHub\n"
        "kind: connector-pack\n"
        "compatibility:\n"
        "  seraph: \">=2026.4.11\"\n"
        "publisher:\n"
        "  name: Seraph\n"
        "trust: local\n"
        "contributes:\n"
        "  managed_connectors:\n"
        "    - connectors/managed/github.yaml\n"
        "permissions:\n"
        "  execution_boundaries: []\n"
        "  network: true\n",
        encoding="utf-8",
    )
    (package_dir / "connectors" / "managed" / "github.yaml").write_text(
        "name: github-managed\n"
        "provider: github\n"
        "description: Curated GitHub connector\n"
        "auth_kind: oauth\n"
        "capabilities:\n"
        "  - pull_requests.read\n"
        "  - issues.write\n"
        "setup_steps:\n"
        "  - Authorize GitHub access\n"
        "config_fields:\n"
        "  - key: installation_id\n"
        "    label: Installation ID\n"
        "    required: true\n"
        "  - key: api_base_url\n"
        "    label: API Base URL\n"
        "    required: false\n"
        "    input: url\n",
        encoding="utf-8",
    )
    return package_dir


def _write_mixed_managed_connector_extension(root: Path) -> Path:
    package_dir = root / "mixed-managed-pack"
    (package_dir / "connectors" / "managed").mkdir(parents=True)
    (package_dir / "workflows").mkdir()
    (package_dir / "manifest.yaml").write_text(
        "id: seraph.mixed-managed\n"
        "version: 2026.3.21\n"
        "display_name: Mixed Managed\n"
        "kind: capability-pack\n"
        "compatibility:\n"
        "  seraph: \">=2026.4.11\"\n"
        "publisher:\n"
        "  name: Seraph\n"
        "trust: local\n"
        "contributes:\n"
        "  workflows:\n"
        "    - workflows/local-workflow.md\n"
        "  managed_connectors:\n"
        "    - connectors/managed/github.yaml\n"
        "permissions:\n"
        "  tools: [read_file]\n"
        "  execution_boundaries: [workspace_read]\n"
        "  data_access: [workspace_files]\n"
        "  audit_events: [filesystem_read]\n"
        "  network: true\n",
        encoding="utf-8",
    )
    (package_dir / "workflows" / "local-workflow.md").write_text(
        "---\n"
        "name: local-workflow\n"
        "description: Local workflow for atomic toggle test\n"
        "requires:\n"
        "  tools: [read_file]\n"
        "steps:\n"
        "  - id: inspect\n"
        "    tool: read_file\n"
        "    arguments:\n"
        "      file_path: notes/test.md\n"
        "---\n\n"
        "Use the local workflow.\n",
        encoding="utf-8",
    )
    (package_dir / "connectors" / "managed" / "github.yaml").write_text(
        "name: github-managed\n"
        "provider: github\n"
        "description: Curated GitHub connector\n"
        "enabled: false\n"
        "auth_kind: oauth\n"
        "config_fields:\n"
        "  - key: installation_id\n"
        "    label: Installation ID\n"
        "    required: true\n",
        encoding="utf-8",
    )
    return package_dir


def _write_observer_extension(root: Path) -> Path:
    package_dir = root / "observer-pack"
    (package_dir / "observers" / "definitions").mkdir(parents=True)
    (package_dir / "manifest.yaml").write_text(
        "id: seraph.calendar-observer\n"
        "version: 2026.3.21\n"
        "display_name: Calendar Observer\n"
        "kind: capability-pack\n"
        "compatibility:\n"
        "  seraph: \">=2026.4.11\"\n"
        "publisher:\n"
        "  name: Seraph\n"
        "trust: local\n"
        "permissions:\n"
        "  network: true\n"
        "contributes:\n"
        "  observer_definitions:\n"
        "    - observers/definitions/calendar.yaml\n",
        encoding="utf-8",
    )
    (package_dir / "observers" / "definitions" / "calendar.yaml").write_text(
        "name: calendar\n"
        "source_type: calendar\n"
        "description: Curated calendar observer\n"
        "enabled: true\n",
        encoding="utf-8",
    )
    return package_dir


def _write_wave2_extension(root: Path) -> Path:
    package_dir = root / "wave2-pack"
    (package_dir / "presets" / "toolset").mkdir(parents=True)
    (package_dir / "context").mkdir()
    (package_dir / "speech").mkdir()
    (package_dir / "automation").mkdir()
    (package_dir / "connectors" / "browser").mkdir(parents=True)
    (package_dir / "connectors" / "messaging").mkdir()
    (package_dir / "connectors" / "nodes").mkdir()
    (package_dir / "manifest.yaml").write_text(
        "id: seraph.wave2-pack\n"
        "version: 2026.3.23\n"
        "display_name: Wave 2 Pack\n"
        "kind: capability-pack\n"
        "compatibility:\n"
        "  seraph: \">=2026.4.11\"\n"
        "publisher:\n"
        "  name: Seraph\n"
        "trust: local\n"
        "permissions:\n"
        "  tools: [read_file]\n"
        "  execution_boundaries: [workspace_read, secret_management]\n"
        "  data_access: [workspace_files]\n"
        "  audit_events: [filesystem_read, secret_management]\n"
        "  network: true\n"
        "contributes:\n"
        "  toolset_presets:\n"
        "    - presets/toolset/research.yaml\n"
        "  context_packs:\n"
        "    - context/research.yaml\n"
        "  speech_profiles:\n"
        "    - speech/voice.yaml\n"
        "  automation_triggers:\n"
        "    - automation/daily-brief.yaml\n"
        "  browser_providers:\n"
        "    - connectors/browser/browserbase.yaml\n"
        "  messaging_connectors:\n"
        "    - connectors/messaging/telegram.yaml\n"
        "  node_adapters:\n"
        "    - connectors/nodes/companion.yaml\n",
        encoding="utf-8",
    )
    (package_dir / "presets" / "toolset" / "research.yaml").write_text(
        "name: research\ninclude_tools:\n  - read_file\ncapabilities:\n  - analysis\n",
        encoding="utf-8",
    )
    (package_dir / "context" / "research.yaml").write_text(
        "name: research\ninstructions: Keep context tight.\ndomains:\n  - research\n",
        encoding="utf-8",
    )
    (package_dir / "speech" / "voice.yaml").write_text(
        "name: narrator\nprovider: openai\nsupports_tts: true\nvoice: alloy\n",
        encoding="utf-8",
    )
    (package_dir / "automation" / "daily-brief.yaml").write_text(
        "name: daily-brief\ntrigger_type: webhook\nendpoint: /api/automation/webhooks/daily-brief\nconfig_fields:\n  - key: signing_secret\n    label: Signing Secret\n    input: password\n",
        encoding="utf-8",
    )
    (package_dir / "connectors" / "browser" / "browserbase.yaml").write_text(
        "name: browserbase\nprovider_kind: browserbase\nconfig_fields:\n  - key: api_key\n    label: API Key\n    input: password\n",
        encoding="utf-8",
    )
    (package_dir / "connectors" / "messaging" / "telegram.yaml").write_text(
        "name: telegram\nplatform: telegram\ndelivery_modes:\n  - dm\nconfig_fields:\n  - key: bot_token\n    label: Bot Token\n    input: password\n",
        encoding="utf-8",
    )
    (package_dir / "connectors" / "nodes" / "companion.yaml").write_text(
        "name: companion\nadapter_kind: companion\nconfig_fields:\n  - key: node_url\n    label: Node URL\n    input: url\n",
        encoding="utf-8",
    )
    return package_dir


def _write_toolset_boundary_extension(root: Path, *, boundary: str, network: bool = False) -> Path:
    package_dir = root / f"toolset-{boundary.replace('_', '-')}"
    (package_dir / "presets" / "toolset").mkdir(parents=True)
    network_literal = "true" if network else "false"
    (package_dir / "manifest.yaml").write_text(
        "id: seraph.toolset-boundary-pack\n"
        "version: 2026.3.23\n"
        "display_name: Toolset Boundary Pack\n"
        "kind: capability-pack\n"
        "compatibility:\n"
        "  seraph: \">=2026.4.11\"\n"
        "publisher:\n"
        "  name: Seraph\n"
        "trust: local\n"
        "permissions:\n"
        f"  execution_boundaries: [{boundary}]\n"
        f"  network: {network_literal}\n"
        "contributes:\n"
        "  toolset_presets:\n"
        "    - presets/toolset/boundary.yaml\n",
        encoding="utf-8",
    )
    (package_dir / "presets" / "toolset" / "boundary.yaml").write_text(
        f"name: boundary\nexecution_boundaries:\n  - {boundary}\n",
        encoding="utf-8",
    )
    return package_dir


def _write_invalid_observer_extension(root: Path) -> Path:
    package_dir = root / "invalid-observer-pack"
    (package_dir / "observers" / "definitions").mkdir(parents=True)
    (package_dir / "manifest.yaml").write_text(
        "id: seraph.invalid-observer\n"
        "version: 2026.3.21\n"
        "display_name: Invalid Observer\n"
        "kind: capability-pack\n"
        "compatibility:\n"
        "  seraph: \">=2026.4.11\"\n"
        "publisher:\n"
        "  name: Seraph\n"
        "trust: local\n"
        "permissions:\n"
        "  network: true\n"
        "contributes:\n"
        "  observer_definitions:\n"
        "    - observers/definitions/calendar.yaml\n",
        encoding="utf-8",
    )
    (package_dir / "observers" / "definitions" / "calendar.yaml").write_text(
        "name: invalid-calendar\n"
        "description: Missing source type\n"
        "enabled: true\n",
        encoding="utf-8",
    )
    return package_dir


def _write_channel_adapter_extension(root: Path) -> Path:
    package_dir = root / "channel-adapter-pack"
    (package_dir / "channels").mkdir(parents=True)
    (package_dir / "manifest.yaml").write_text(
        "id: seraph.native-channel\n"
        "version: 2026.3.21\n"
        "display_name: Native Channel\n"
        "kind: connector-pack\n"
        "compatibility:\n"
        "  seraph: \">=2026.4.11\"\n"
        "publisher:\n"
        "  name: Seraph\n"
        "trust: local\n"
        "contributes:\n"
        "  channel_adapters:\n"
        "    - channels/native.yaml\n",
        encoding="utf-8",
    )
    (package_dir / "channels" / "native.yaml").write_text(
        "name: workspace-native\n"
        "transport: native_notification\n"
        "description: Workspace native adapter\n"
        "enabled: true\n",
        encoding="utf-8",
    )
    return package_dir


def _write_invalid_channel_adapter_extension(root: Path) -> Path:
    package_dir = root / "invalid-channel-pack"
    (package_dir / "channels").mkdir(parents=True)
    (package_dir / "manifest.yaml").write_text(
        "id: seraph.invalid-channel\n"
        "version: 2026.3.21\n"
        "display_name: Invalid Channel\n"
        "kind: connector-pack\n"
        "compatibility:\n"
        "  seraph: \">=2026.4.11\"\n"
        "publisher:\n"
        "  name: Seraph\n"
        "trust: local\n"
        "contributes:\n"
        "  channel_adapters:\n"
        "    - channels/native.yaml\n",
        encoding="utf-8",
    )
    (package_dir / "channels" / "native.yaml").write_text(
        "name: invalid-native\n"
        "description: Missing transport\n"
        "enabled: true\n",
        encoding="utf-8",
    )
    return package_dir


def _write_invalid_planned_connector_extension(root: Path) -> Path:
    package_dir = root / "invalid-planned-pack"
    (package_dir / "automation").mkdir(parents=True)
    (package_dir / "connectors" / "nodes").mkdir(parents=True)
    (package_dir / "manifest.yaml").write_text(
        "id: seraph.invalid-planned\n"
        "version: 2026.3.24\n"
        "display_name: Invalid Planned Connectors\n"
        "kind: connector-pack\n"
        "compatibility:\n"
        "  seraph: \">=2026.4.11\"\n"
        "publisher:\n"
        "  name: Seraph\n"
        "trust: local\n"
        "contributes:\n"
        "  automation_triggers:\n"
        "    - automation/trigger.yaml\n"
        "  node_adapters:\n"
        "    - connectors/nodes/adapter.yaml\n",
        encoding="utf-8",
    )
    (package_dir / "automation" / "trigger.yaml").write_text(
        "name: broken-trigger\n"
        "description: Missing trigger type.\n",
        encoding="utf-8",
    )
    (package_dir / "connectors" / "nodes" / "adapter.yaml").write_text(
        "name: broken-node\n"
        "description: Missing adapter kind.\n",
        encoding="utf-8",
    )
    return package_dir


def _write_duplicate_automation_extension(root: Path, *, package_name: str, extension_id: str) -> Path:
    package_dir = root / package_name
    (package_dir / "automation").mkdir(parents=True)
    (package_dir / "manifest.yaml").write_text(
        f"id: {extension_id}\n"
        "version: 2026.3.24\n"
        "display_name: Duplicate Automation\n"
        "kind: connector-pack\n"
        "compatibility:\n"
        "  seraph: \">=2026.4.11\"\n"
        "publisher:\n"
        "  name: Seraph\n"
        "trust: local\n"
        "contributes:\n"
        "  automation_triggers:\n"
        "    - automation/shared.yaml\n",
        encoding="utf-8",
    )
    (package_dir / "automation" / "shared.yaml").write_text(
        "name: shared-hook\n"
        "description: Duplicate shared webhook.\n"
        "trigger_type: webhook\n"
        "endpoint: /api/automation/webhooks/shared-hook\n"
        "enabled: true\n",
        encoding="utf-8",
    )
    return package_dir


@pytest.fixture
def extension_runtime(tmp_path, monkeypatch):
    original_skill_manager = (
        list(skill_manager._skills),
        list(skill_manager._load_errors),
        skill_manager._skills_dir,
        list(skill_manager._manifest_roots),
        skill_manager._config_path,
        set(skill_manager._disabled),
        skill_manager._registry,
    )
    original_workflow_manager = (
        list(workflow_manager._workflows),
        list(workflow_manager._load_errors),
        list(workflow_manager._shared_manifest_errors),
        workflow_manager._workflows_dir,
        list(workflow_manager._manifest_roots),
        workflow_manager._config_path,
        set(workflow_manager._disabled),
        workflow_manager._registry,
    )
    original_runbook_manager = (
        list(runbook_manager._runbooks),
        list(runbook_manager._load_errors),
        list(runbook_manager._shared_manifest_errors),
        runbook_manager._runbooks_dir,
        list(runbook_manager._manifest_roots),
        runbook_manager._registry,
    )
    original_starter_pack_manager = (
        list(starter_pack_manager._packs),
        list(starter_pack_manager._load_errors),
        list(starter_pack_manager._shared_manifest_errors),
        starter_pack_manager._legacy_path,
        list(starter_pack_manager._manifest_roots),
        starter_pack_manager._registry,
    )
    original_mcp_manager = (
        dict(mcp_manager._config),
        dict(mcp_manager._status),
        dict(mcp_manager._clients),
        dict(mcp_manager._tools),
        mcp_manager._config_path,
    )

    workspace_dir = tmp_path / "workspace"
    skills_dir = workspace_dir / "skills"
    workflows_dir = workspace_dir / "workflows"
    runbooks_dir = workspace_dir / "runbooks"
    starter_packs_path = workspace_dir / "starter-packs.json"
    skills_dir.mkdir(parents=True)
    workflows_dir.mkdir()
    runbooks_dir.mkdir()

    monkeypatch.setattr(settings, "workspace_dir", str(workspace_dir))
    manifest_roots = default_manifest_roots_for_workspace(str(workspace_dir))
    skill_manager.init(str(skills_dir), manifest_roots=manifest_roots)
    workflow_manager.init(str(workflows_dir), manifest_roots=manifest_roots)
    runbook_manager.init(str(runbooks_dir), manifest_roots=manifest_roots)
    starter_pack_manager.init(str(starter_packs_path), manifest_roots=manifest_roots)
    mcp_manager.disconnect_all()
    mcp_manager._config = {}
    mcp_manager._status = {}
    mcp_manager._tools = {}
    mcp_manager._config_path = str(workspace_dir / "mcp-servers.json")

    yield workspace_dir

    (
        skill_manager._skills,
        skill_manager._load_errors,
        skill_manager._skills_dir,
        skill_manager._manifest_roots,
        skill_manager._config_path,
        skill_manager._disabled,
        skill_manager._registry,
    ) = original_skill_manager
    (
        workflow_manager._workflows,
        workflow_manager._load_errors,
        workflow_manager._shared_manifest_errors,
        workflow_manager._workflows_dir,
        workflow_manager._manifest_roots,
        workflow_manager._config_path,
        workflow_manager._disabled,
        workflow_manager._registry,
    ) = original_workflow_manager
    (
        runbook_manager._runbooks,
        runbook_manager._load_errors,
        runbook_manager._shared_manifest_errors,
        runbook_manager._runbooks_dir,
        runbook_manager._manifest_roots,
        runbook_manager._registry,
    ) = original_runbook_manager
    (
        starter_pack_manager._packs,
        starter_pack_manager._load_errors,
        starter_pack_manager._shared_manifest_errors,
        starter_pack_manager._legacy_path,
        starter_pack_manager._manifest_roots,
        starter_pack_manager._registry,
    ) = original_starter_pack_manager
    mcp_manager.disconnect_all()
    (
        mcp_manager._config,
        mcp_manager._status,
        mcp_manager._clients,
        mcp_manager._tools,
        mcp_manager._config_path,
    ) = original_mcp_manager


@pytest.mark.asyncio
async def test_list_extensions_includes_bundled_core_capabilities(client, extension_runtime):
    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file"), SimpleNamespace(name="web_search"), SimpleNamespace(name="write_file"), SimpleNamespace(name="http_request")], ["web-briefing"], "approval"),
    ):
        response = await client.get("/api/extensions")

    assert response.status_code == 200
    payload = response.json()
    bundled = next(item for item in payload["extensions"] if item["id"] == "seraph.core-capabilities")
    assert bundled["location"] == "bundled"
    assert bundled["removable"] is False
    assert bundled["enable_supported"] is True
    assert bundled["version_line"] == ".".join(str(bundled["version"]).split(".")[:2])
    assert bundled["compatibility"]["compatible"] is True
    assert bundled["diagnostics_summary"]["issue_count"] == 0
    skill_contribution = next(
        item
        for item in bundled["contributions"]
        if item["type"] == "skills" and item.get("name") == "web-briefing"
    )
    contract = skill_contribution["capability_contract"]
    assert contract["schema_version"] == "2026-05-04.m1"
    assert contract["family"] == "skill"
    assert contract["trust_class"] == "seraph_bundled"
    assert contract["provenance"]["extension_id"] == "seraph.core-capabilities"
    assert "web_search" in contract["permissions"]["required"]["tools"]
    assert contract["enforcement"]["status"] == "accepted"
    managed = next(item for item in payload["extensions"] if item["id"] == "seraph.core-managed-connectors")
    assert managed["location"] == "bundled"
    assert managed["enable_supported"] is True
    assert managed["toggleable_contribution_types"] == ["managed_connectors"]


def test_list_extensions_builds_one_fresh_index_after_governance_sync(extension_runtime):
    from src.extensions import lifecycle
    original = lifecycle._contribution_indexes
    sync = lifecycle._sync_blocked_verified_extension_runtime_access
    events = []
    def observe_sync(*args, **kwargs):
        events.append("governance")
        return sync(*args, **kwargs)
    def observe_index(*args, **kwargs):
        events.append("index")
        return original(*args, **kwargs)
    with patch.object(lifecycle, "_contribution_indexes", side_effect=observe_index), patch.object(
        lifecycle, "_sync_blocked_verified_extension_runtime_access", side_effect=observe_sync
    ), patch.object(lifecycle, "get_base_tools_and_active_skills", return_value=([], [], "approval")):
        first = lifecycle.list_extensions()
        assert len(first["extensions"]) > 1
        assert events.count("index") == 1
        assert events[-1] == "index"
        events.clear()
        second = lifecycle.list_extensions()
        assert second["extensions"]
        assert events.count("index") == 1
        assert events[-1] == "index"


@pytest.mark.asyncio
async def test_metadata_get_projection_overlap_preserves_actual_operator_state_and_mcp_updates(client, extension_runtime, tmp_path, monkeypatch):
    import asyncio
    import json
    from threading import Event, current_thread
    from src.api import extensions as api, extension_metadata
    from src.extensions import lifecycle
    from src.extensions.state import load_extension_state_payload
    # Local fixture policy forces the real governance-disable path. No
    # provider contact occurs: MCP entries stay disabled/disconnected.
    lifecycle.install_extension_path(str(_write_mcp_connector_extension(tmp_path)))
    lifecycle.install_extension_path(str(_write_installable_extension(tmp_path)))
    mcp_manager._config["github-packaged"]["enabled"] = True
    mcp_manager._config["operator-independent"] = {"url": "https://example.com/mcp", "enabled": False, "description": "before"}
    mcp_manager._save_config()
    monkeypatch.setattr(lifecycle, "_verified_governance_blocks_runtime_access", lambda extension, state: {"reason": "fixture review required"} if extension.id == "seraph.test-connector" else None)
    loop = asyncio.get_running_loop()
    state_saves, config_saves = [], []
    save_state, save_config = lifecycle._save_state, mcp_manager._save_config
    def serialized_state(payload):
        assert asyncio.get_running_loop() is loop and current_thread().name == "MainThread"
        state_saves.append(1)
        return save_state(payload)
    def serialized_config():
        assert asyncio.get_running_loop() is loop and current_thread().name == "MainThread"
        config_saves.append(1)
        return save_config()
    monkeypatch.setattr(lifecycle, "_save_state", serialized_state)
    monkeypatch.setattr(mcp_manager, "_save_config", serialized_config)
    started, release = Event(), Event()
    project = api.project_extension_metadata
    def held_projection(snapshot):
        assert current_thread().name != "MainThread"
        # No live MCP manager, executable tools, clients or locks occur in
        # the detached metadata/name scope sent to the worker.
        from dataclasses import fields, is_dataclass
        from pydantic import BaseModel
        def plain(value):
            if value is None or isinstance(value, (str, int, float, bool, Path)):
                return
            if isinstance(value, BaseModel):
                plain(value.model_dump()); return
            if is_dataclass(value):
                for field in fields(value): plain(getattr(value, field.name))
                return
            if isinstance(value, dict):
                for k, v in value.items(): plain(k); plain(v)
                return
            if isinstance(value, (tuple, list, set)):
                for item in value: plain(item)
                return
            raise AssertionError(f"non-metadata object transferred: {type(value).__name__}")
        plain(snapshot)
        started.set()
        assert release.wait(3)
        # Snapshot projection must not rediscover live MCP/tool authority.
        with patch.object(lifecycle, "_mcp_runtime_index", side_effect=AssertionError("live MCP read in projection")), patch.object(
            lifecycle, "get_base_tools_and_active_skills", side_effect=AssertionError("live tool authority read in projection")
        ):
            return project(snapshot)
    monkeypatch.setattr(api, "project_extension_metadata", held_projection)
    old = extension_metadata._pending
    assert old is None or old.worker_done.wait(2)
    monkeypatch.setattr(extension_metadata, "_pending", None)
    get = asyncio.create_task(client.get("/api/extensions"))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        assert state_saves and config_saves and not mcp_manager._config["github-packaged"]["enabled"]
        configured = await client.post("/api/extensions/seraph.test-installable/configure", json={"config": {"mode": "newer-operator-update"}})
        assert configured.status_code == 200, configured.json()
        updated = await client.put("/api/mcp/servers/operator-independent", json={"url": "https://example.com/mcp", "enabled": False, "description": "newer-operator-update"})
        assert updated.status_code == 200, updated.json()
        revision = load_extension_state_payload()["revision"]
    finally:
        release.set()
        response = await asyncio.wait_for(get, 4)
    assert response.status_code == 200, response.json()
    state = load_extension_state_payload()
    assert state["revision"] == revision
    assert state["extensions"]["seraph.test-installable"]["config"] == {"mode": "newer-operator-update"}
    disk_config = json.loads((extension_runtime / "mcp-servers.json").read_text())
    assert mcp_manager._config["operator-independent"]["description"] == "newer-operator-update"
    assert "newer-operator-update" in json.dumps(disk_config)


@pytest.mark.asyncio
async def test_validate_extension_package_path_returns_manifest_report(client, tmp_path):
    package_dir = _write_installable_extension(tmp_path)
    with patch("src.api.extensions.log_integration_event", AsyncMock()) as log_event:
        response = await client.post("/api/extensions/validate", json={"path": str(package_dir)})

    assert response.status_code == 200
    payload = response.json()
    assert payload["extension_id"] == "seraph.test-installable"
    assert payload["ok"] is True
    assert isinstance(payload["package_digest"], str)
    assert payload["version_line"] == "2026.3"
    assert payload["compatibility"]["compatible"] is True
    assert payload["diagnostics_summary"]["issue_count"] == 0
    assert payload["diagnostics_summary"]["load_error_count"] == 0
    assert payload["permissions"]["tools"] == ["read_file"]
    assert payload["permission_summary"]["required"]["tools"] == ["read_file"]
    assert payload["approval_profile"]["requires_lifecycle_approval"] is False
    assert log_event.await_count == 1
    assert log_event.await_args.kwargs["integration_type"] == "extension"
    assert log_event.await_args.kwargs["outcome"] == "succeeded"
    assert log_event.await_args.kwargs["details"]["status"] == "validated"


@pytest.mark.asyncio
async def test_extensions_diagnostics_endpoint_summarizes_package_health(client, extension_runtime):
    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file"), SimpleNamespace(name="web_search"), SimpleNamespace(name="write_file"), SimpleNamespace(name="http_request")], ["web-briefing"], "approval"),
    ):
        response = await client.get("/api/extensions/diagnostics")

    assert response.status_code == 200
    payload = response.json()
    assert payload["summary"]["total"] >= 1
    core = next(item for item in payload["extensions"] if item["id"] == "seraph.core-capabilities")
    assert core["compatibility"]["compatible"] is True
    assert core["diagnostics_summary"]["issue_count"] == 0
    assert "permission_summary" in core
    assert "connector_summary" in core


@pytest.mark.asyncio
async def test_extension_diagnostics_drilldown_is_actionable_and_metadata_only(client, extension_runtime, tmp_path):
    package_dir = _write_installable_extension(tmp_path)
    updated_package_dir = _write_installable_extension(
        tmp_path,
        package_name="installable-pack-update",
        version="2026.4.01",
        workflow_description="Updated local installable workflow",
        workflow_content="Updated private workflow body should not leak through diagnostics.\n",
    )

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="read_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201
        update_response = await client.post("/api/extensions/update", json={"path": str(updated_package_dir)})
        assert update_response.status_code == 200

        response = await client.get("/api/extensions/seraph.test-installable/diagnostics")

    assert response.status_code == 200
    payload = response.json()
    assert payload["extension"]["id"] == "seraph.test-installable"
    assert payload["redaction"]["metadata_only"] is True
    assert payload["redaction"]["private_paths_exposed"] is False
    assert payload["claim_boundary"] == "metadata_only_extension_diagnostics_no_source_secret_config_or_private_paths"
    assert "production_secure_marketplace" in payload["blocked_claims"]
    assert payload["lifecycle"]["rollback"]["available"] is True
    snapshot = payload["lifecycle"]["rollback"]["snapshots"][0]
    assert snapshot["version"] == "2026.3.21"
    assert "path" not in snapshot
    assert isinstance(snapshot["path_digest"], str)
    assert any(action["type"] == "rollback" for action in payload["recommended_actions"])
    rendered = str(payload)
    assert str(package_dir) not in rendered
    assert str(updated_package_dir) not in rendered
    assert "Updated private workflow body" not in rendered


@pytest.mark.asyncio
async def test_extension_diagnostics_drilldown_returns_404_for_unknown_extension(client):
    response = await client.get("/api/extensions/seraph.missing/diagnostics")

    assert response.status_code == 404
    assert "not found" in response.json()["detail"]


@pytest.mark.asyncio
async def test_extension_diagnostics_drilldown_redacts_path_and_secret_fields(client):
    with (
        patch(
            "src.api.extensions._optional_extension",
            new_callable=AsyncMock,
            return_value={
                "id": "seraph.test-installable",
                "display_name": "Test Installable",
                "status": "degraded",
                "version": "2026.4.01",
                "version_line": "2026.4",
                "kind": "capability-pack",
                "location": "workspace",
                "source": "manifest",
                "trust": "local",
                "publisher": {"name": "Seraph"},
                "compatibility": {"compatible": True},
                "permission_summary": {"ok": True},
                "approval_profile": {},
                "connector_summary": {},
                "diagnostics_summary": {
                    "issue_count": 1,
                    "load_error_count": 1,
                    "highlighted_messages": ["review package metadata"],
                    "manifest_path": "/private/tmp/seraph-extension/manifest.yaml",
                },
                "issues": [
                    {"message": "missing field in /private/tmp/seraph-extension/manifest.yaml"},
                    {"path": "/private/tmp/seraph-extension/manifest.yaml"},
                ],
                "load_errors": [{"secret_token": "super-secret-token", "config": "raw-hidden-config"}],
            },
        ),
        patch(
            "src.api.extensions.extension_lifecycle_from_payload",
            return_value={
                "lifecycle": {"last_event": "install"},
                "rollback": {"available": False, "snapshots": []},
                "quarantine": {
                    "active": False,
                    "state": "clear",
                    "review_path": "/private/tmp/seraph-extension/quarantine-review.json",
                },
                "diagnostics": {"root_path": "/private/tmp/seraph-extension"},
            },
        ),
    ):
        response = await client.get("/api/extensions/seraph.test-installable/diagnostics")

    assert response.status_code == 200
    payload = response.json()
    rendered = str(payload)
    assert "/private/tmp/seraph-extension" not in rendered
    assert "super-secret-token" not in rendered
    assert "raw-hidden-config" not in rendered
    assert payload["issues"][0]["message"]["redacted"] is True
    assert payload["issues"][1]["path"]["redacted"] is True
    assert payload["load_errors"][0]["secret_token"]["redacted"] is True
    assert payload["load_errors"][0]["config"]["redacted"] is True
    assert payload["extension"]["diagnostics_summary"]["manifest_path"]["redacted"] is True
    assert payload["lifecycle"]["diagnostics"]["root_path"]["redacted"] is True
    assert payload["lifecycle"]["quarantine"]["review_path"]["redacted"] is True


@pytest.mark.asyncio
async def test_scaffold_extension_package_creates_workspace_skill_pack(client, extension_runtime):
    with patch("src.api.extensions.log_integration_event", AsyncMock()) as log_event:
        response = await client.post(
            "/api/extensions/scaffold",
            json={
                "package_name": "skill-lab",
                "display_name": "Skill Lab",
            },
        )

    assert response.status_code == 201
    payload = response.json()
    assert payload["status"] == "scaffolded"
    assert payload["path"].endswith("/extensions/skill-lab")
    assert "manifest.yaml" in payload["created_files"]
    assert "skills/skill-lab.md" in payload["created_files"]
    assert payload["preview"]["extension_id"] == "seraph.skill-lab"
    assert payload["preview"]["ok"] is True
    assert Path(extension_runtime, "extensions", "skill-lab", "manifest.yaml").is_file()
    assert log_event.await_count == 1
    assert log_event.await_args.kwargs["outcome"] == "succeeded"
    assert log_event.await_args.kwargs["details"]["status"] == "scaffold"


@pytest.mark.asyncio
async def test_scaffold_extension_package_rejects_existing_workspace_package(client, extension_runtime):
    existing_root = Path(extension_runtime, "extensions", "skill-lab")
    existing_root.mkdir(parents=True)
    (existing_root / "manifest.yaml").write_text("id: seraph.existing\n", encoding="utf-8")

    with patch("src.api.extensions.log_integration_event", AsyncMock()) as log_event:
        response = await client.post(
            "/api/extensions/scaffold",
            json={
                "package_name": "skill-lab",
                "display_name": "Skill Lab",
            },
        )

    assert response.status_code == 409
    assert "manifest already exists" in response.json()["detail"]
    assert log_event.await_count == 1
    assert log_event.await_args.kwargs["outcome"] == "failed"


@pytest.mark.asyncio
async def test_scaffold_extension_package_quotes_display_name_for_frontmatter(client, extension_runtime):
    with patch("src.api.extensions.log_integration_event", AsyncMock()):
        response = await client.post(
            "/api/extensions/scaffold",
            json={
                "package_name": "quoted-pack",
                "display_name": "Quoted: Pack",
                "contributions": ["skills", "workflows"],
            },
        )

    assert response.status_code == 201
    payload = response.json()
    assert payload["status"] == "scaffolded"
    assert payload["preview"]["ok"] is True

    skill_file = Path(extension_runtime, "extensions", "quoted-pack", "skills", "quoted-pack.md").read_text(encoding="utf-8")
    workflow_file = Path(extension_runtime, "extensions", "quoted-pack", "workflows", "quoted-pack.md").read_text(encoding="utf-8")
    assert 'description: "Quoted: Pack skill"' in skill_file
    assert 'description: "Quoted: Pack workflow"' in workflow_file
    assert "name: quoted-pack" in workflow_file


@pytest.mark.asyncio
async def test_validate_extension_reports_lifecycle_approval_for_boundary_only_toolset(client, tmp_path):
    package_dir = _write_toolset_boundary_extension(tmp_path, boundary="secret_read")

    with patch("src.api.extensions.log_integration_event", AsyncMock()):
        response = await client.post("/api/extensions/validate", json={"path": str(package_dir)})

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["approval_profile"]["requires_lifecycle_approval"] is True
    assert "secret_read" in payload["approval_profile"]["lifecycle_boundaries"]

    with patch("src.api.extensions.log_integration_event", AsyncMock()):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})

    assert install_response.status_code == 409
    assert install_response.json()["detail"]["type"] == "approval_required"


@pytest.mark.asyncio
async def test_validate_extension_reports_network_for_boundary_only_toolset(client, tmp_path):
    package_dir = _write_toolset_boundary_extension(tmp_path, boundary="external_read", network=False)

    with patch("src.api.extensions.log_integration_event", AsyncMock()):
        response = await client.post("/api/extensions/validate", json={"path": str(package_dir)})

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is False
    assert payload["permission_summary"]["required"]["network"] is True
    assert payload["permission_summary"]["missing"]["network"] is True


@pytest.mark.asyncio
async def test_install_logs_failure_for_invalid_extension_package(client, extension_runtime, tmp_path):
    package_dir = _write_invalid_observer_extension(tmp_path)

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="read_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()) as log_event,
    ):
        response = await client.post("/api/extensions/install", json={"path": str(package_dir)})

    assert response.status_code == 422
    assert log_event.await_count == 1
    assert log_event.await_args.kwargs["outcome"] == "failed"
    assert log_event.await_args.kwargs["details"]["status"] == "install_failed"
    assert log_event.await_args.kwargs["details"]["issue_count"] == 1


@pytest.mark.asyncio
async def test_install_and_enable_high_risk_extension_require_approval(client, extension_runtime, tmp_path):
    package_dir = _write_high_risk_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="write_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 409
        detail = install_response.json()["detail"]
        assert detail["type"] == "approval_required"
        install_approval_id = detail["approval_id"]

        approve_install = await client.post(f"/api/approvals/{install_approval_id}/approve")
        assert approve_install.status_code == 200

        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201
        installed = install_response.json()["extension"]
        assert installed["approval_profile"]["requires_lifecycle_approval"] is True
        assert "workspace_write" in installed["approval_profile"]["lifecycle_boundaries"]

        disable_response = await client.post("/api/extensions/seraph.high-risk-pack/disable")
        assert disable_response.status_code == 409
        disable_detail = disable_response.json()["detail"]
        assert disable_detail["type"] == "approval_required"

        approve_disable = await client.post(f"/api/approvals/{disable_detail['approval_id']}/approve")
        assert approve_disable.status_code == 200

        disable_response = await client.post("/api/extensions/seraph.high-risk-pack/disable")
        assert disable_response.status_code == 200

        enable_response = await client.post("/api/extensions/seraph.high-risk-pack/enable")
        assert enable_response.status_code == 409
        enable_detail = enable_response.json()["detail"]
        assert enable_detail["type"] == "approval_required"

        approve_enable = await client.post(f"/api/approvals/{enable_detail['approval_id']}/approve")
        assert approve_enable.status_code == 200

        enable_response = await client.post("/api/extensions/seraph.high-risk-pack/enable")
        assert enable_response.status_code == 200
        assert enable_response.json()["extension"]["enabled"] is True


@pytest.mark.asyncio
async def test_install_high_risk_extension_requires_new_approval_if_package_changes(client, extension_runtime, tmp_path):
    package_dir = _write_high_risk_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="write_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 409
        first_approval_id = install_response.json()["detail"]["approval_id"]

        approve_install = await client.post(f"/api/approvals/{first_approval_id}/approve")
        assert approve_install.status_code == 200

        (package_dir / "workflows" / "write-note.md").write_text(
            "---\n"
            "name: write-note\n"
            "description: Write a changed note into the workspace\n"
            "requires:\n"
            "  tools: [write_file]\n"
            "steps:\n"
            "  - id: save\n"
            "    tool: write_file\n"
            "    arguments:\n"
            "      file_path: notes/high-risk.md\n"
            "      content: changed-after-approval\n"
            "---\n\n"
            "Write a changed note.\n",
            encoding="utf-8",
        )

        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 409
        second_approval_id = install_response.json()["detail"]["approval_id"]
        assert second_approval_id != first_approval_id


@pytest.mark.asyncio
async def test_remove_high_risk_extension_requires_approval(client, extension_runtime, tmp_path):
    package_dir = _write_high_risk_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="write_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 409
        install_approval_id = install_response.json()["detail"]["approval_id"]

        approve_install = await client.post(f"/api/approvals/{install_approval_id}/approve")
        assert approve_install.status_code == 200

        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        remove_response = await client.delete("/api/extensions/seraph.high-risk-pack")
        assert remove_response.status_code == 409
        remove_detail = remove_response.json()["detail"]
        assert remove_detail["type"] == "approval_required"

        approve_remove = await client.post(f"/api/approvals/{remove_detail['approval_id']}/approve")
        assert approve_remove.status_code == 200

        remove_response = await client.delete("/api/extensions/seraph.high-risk-pack")
        assert remove_response.status_code == 200
        assert not (extension_runtime / "extensions" / "seraph-high-risk-pack").exists()


@pytest.mark.asyncio
async def test_remove_high_risk_extension_requires_new_approval_if_package_changes(client, extension_runtime, tmp_path):
    package_dir = _write_high_risk_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="write_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 409
        install_approval_id = install_response.json()["detail"]["approval_id"]

        approve_install = await client.post(f"/api/approvals/{install_approval_id}/approve")
        assert approve_install.status_code == 200

        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        remove_response = await client.delete("/api/extensions/seraph.high-risk-pack")
        assert remove_response.status_code == 409
        first_remove_approval_id = remove_response.json()["detail"]["approval_id"]

        approve_remove = await client.post(f"/api/approvals/{first_remove_approval_id}/approve")
        assert approve_remove.status_code == 200

        installed_workflow = extension_runtime / "extensions" / "seraph-high-risk-pack" / "workflows" / "write-note.md"
        installed_workflow.write_text(
            "---\n"
            "name: write-note\n"
            "description: Write a changed note into the workspace\n"
            "requires:\n"
            "  tools: [write_file]\n"
            "steps:\n"
            "  - id: save\n"
            "    tool: write_file\n"
            "    arguments:\n"
            "      file_path: notes/high-risk.md\n"
            "      content: changed-before-remove\n"
            "---\n\n"
            "Write a changed note.\n",
            encoding="utf-8",
        )

        remove_response = await client.delete("/api/extensions/seraph.high-risk-pack")
        assert remove_response.status_code == 409
        second_remove_approval_id = remove_response.json()["detail"]["approval_id"]
        assert second_remove_approval_id != first_remove_approval_id


@pytest.mark.asyncio
async def test_disable_high_risk_extension_requires_new_approval_if_package_changes(client, extension_runtime, tmp_path):
    package_dir = _write_high_risk_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="write_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 409
        install_approval_id = install_response.json()["detail"]["approval_id"]

        approve_install = await client.post(f"/api/approvals/{install_approval_id}/approve")
        assert approve_install.status_code == 200

        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        disable_response = await client.post("/api/extensions/seraph.high-risk-pack/disable")
        assert disable_response.status_code == 409
        first_disable_approval_id = disable_response.json()["detail"]["approval_id"]

        approve_disable = await client.post(f"/api/approvals/{first_disable_approval_id}/approve")
        assert approve_disable.status_code == 200

        installed_root = extension_runtime / "extensions" / "seraph-high-risk-pack"
        (installed_root / "workflows" / "write-note.md").write_text(
            "---\n"
            "name: write-note\n"
            "description: Write a changed note into the workspace\n"
            "requires:\n"
            "  tools: [write_file]\n"
            "steps:\n"
            "  - id: save\n"
            "    tool: write_file\n"
            "    arguments:\n"
            "      file_path: notes/high-risk.md\n"
            "      content: changed-after-disable-approval\n"
            "---\n\n"
            "Write a changed note.\n",
            encoding="utf-8",
        )

        disable_response = await client.post("/api/extensions/seraph.high-risk-pack/disable")
        assert disable_response.status_code == 409
        second_disable_approval_id = disable_response.json()["detail"]["approval_id"]
        assert second_disable_approval_id != first_disable_approval_id


@pytest.mark.asyncio
async def test_install_configure_toggle_and_remove_workspace_extension(client, extension_runtime, tmp_path):
    package_dir = _write_installable_extension(tmp_path)

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="read_file"), SimpleNamespace(name="web_search"), SimpleNamespace(name="write_file"), SimpleNamespace(name="http_request")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201
        installed = install_response.json()["extension"]
        assert installed["id"] == "seraph.test-installable"
        assert installed["location"] == "workspace"
        assert installed["enabled_scope"] == "toggleable_contributions"
        assert installed["configurable"] is False
        assert installed["metadata_supported"] is True
        assert installed["permissions"]["tools"] == ["read_file"]
        assert installed["permission_summary"]["status"] == "granted"
        assert installed["approval_profile"]["requires_lifecycle_approval"] is False
        assert (extension_runtime / "extensions" / "seraph-test-installable").is_dir()

        configure_response = await client.post(
            "/api/extensions/seraph.test-installable/configure",
            json={"config": {"mode": "focus", "budget": "low"}},
        )
        assert configure_response.status_code == 200
        configured = configure_response.json()["extension"]
        assert configured["config"] == {"mode": "focus", "budget": "low"}
        assert configured["config_scope"] == "metadata_only"

        disable_response = await client.post("/api/extensions/seraph.test-installable/disable")
        assert disable_response.status_code == 200
        assert disable_response.json()["extension"]["enabled"] is False
        assert skill_manager.get_skill("local-skill") is not None
        assert skill_manager.get_skill("local-skill").enabled is False
        assert workflow_manager.get_workflow("local-workflow") is not None
        assert workflow_manager.get_workflow("local-workflow").enabled is False
        assert runbook_manager.get_runbook("runbook:local-runbook") is not None
        assert starter_pack_manager.get_pack("local-pack") is not None

        enable_response = await client.post("/api/extensions/seraph.test-installable/enable")
        assert enable_response.status_code == 200
        assert enable_response.json()["extension"]["enabled"] is True
        assert skill_manager.get_skill("local-skill") is not None
        assert skill_manager.get_skill("local-skill").enabled is True
        assert workflow_manager.get_workflow("local-workflow") is not None
        assert workflow_manager.get_workflow("local-workflow").enabled is True

        remove_response = await client.delete("/api/extensions/seraph.test-installable")
        assert remove_response.status_code == 200
        assert not (extension_runtime / "extensions" / "seraph-test-installable").exists()

        reinstall_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert reinstall_response.status_code == 201
        reinstalled = reinstall_response.json()["extension"]
        assert reinstalled["enabled"] is True
        assert skill_manager.get_skill("local-skill") is not None
        assert skill_manager.get_skill("local-skill").enabled is True
        assert workflow_manager.get_workflow("local-workflow") is not None
        assert workflow_manager.get_workflow("local-workflow").enabled is True


def test_whole_extension_enable_rolls_back_prior_targets_on_middle_failure(extension_runtime, tmp_path):
    from src.extensions.lifecycle import disable_extension, enable_extension, install_extension_path

    package_dir = _write_installable_extension(tmp_path)
    install_extension_path(str(package_dir))
    disable_extension("seraph.test-installable")
    assert skill_manager.get_skill("local-skill").enabled is False
    assert workflow_manager.get_workflow("local-workflow").enabled is False

    with patch(
        "src.extensions.lifecycle.workflow_manager.enable",
        side_effect=RuntimeError("workflow runtime failed after skill mutation"),
    ):
        with pytest.raises(RuntimeError, match="workflow runtime failed"):
            enable_extension("seraph.test-installable")

    assert skill_manager.get_skill("local-skill").enabled is False
    assert workflow_manager.get_workflow("local-workflow").enabled is False


@pytest.mark.asyncio
async def test_validate_extension_path_reports_workspace_update_plan(client, extension_runtime, tmp_path):
    package_dir = _write_installable_extension(tmp_path)
    updated_package_dir = _write_installable_extension(
        tmp_path,
        package_name="installable-pack-update",
        version="2026.4.01",
        workflow_description="Updated local installable workflow",
        workflow_content="Use the updated local workflow.\n",
    )

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="read_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        validate_response = await client.post("/api/extensions/validate", json={"path": str(updated_package_dir)})
        assert validate_response.status_code == 200
        payload = validate_response.json()
        assert payload["display_name"] == "Test Installable"
        assert payload["version"] == "2026.4.01"
        assert payload["lifecycle_plan"]["mode"] == "update_workspace"
        assert payload["lifecycle_plan"]["recommended_action"] == "update"
        assert payload["lifecycle_plan"]["current_location"] == "workspace"
        assert payload["lifecycle_plan"]["current_version"] == "2026.3.21"
        assert payload["lifecycle_plan"]["candidate_version"] == "2026.4.01"
        assert payload["lifecycle_plan"]["version_relation"] == "upgrade"
        assert payload["lifecycle_plan"]["package_changed"] is True


@pytest.mark.asyncio
async def test_install_rejects_workspace_replacement_and_update_replaces_package(client, extension_runtime, tmp_path):
    package_dir = _write_installable_extension(tmp_path)
    updated_package_dir = _write_installable_extension(
        tmp_path,
        package_name="installable-pack-update",
        version="2026.4.01",
        workflow_description="Updated local installable workflow",
        workflow_content="Use the updated local workflow.\n",
    )

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="read_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        reinstall_response = await client.post("/api/extensions/install", json={"path": str(updated_package_dir)})
        assert reinstall_response.status_code == 422
        assert "use update to replace the workspace package" in reinstall_response.json()["detail"]

        update_response = await client.post("/api/extensions/update", json={"path": str(updated_package_dir)})
        assert update_response.status_code == 200
        updated = update_response.json()["extension"]
        assert updated["version"] == "2026.4.01"

        source_response = await client.get(
            "/api/extensions/seraph.test-installable/source",
            params={"reference": "workflows/local-workflow.md"},
        )
        assert source_response.status_code == 200
        assert "Updated local installable workflow" in source_response.json()["content"]


@pytest.mark.asyncio
async def test_update_records_lifecycle_snapshot_and_rollback_restores_previous_package(client, extension_runtime, tmp_path):
    package_dir = _write_installable_extension(tmp_path)
    updated_package_dir = _write_installable_extension(
        tmp_path,
        package_name="installable-pack-update",
        version="2026.4.01",
        workflow_description="Updated local installable workflow",
        workflow_content="Use the updated local workflow.\n",
    )

    with (
        patch("src.api.extensions.settings.deployment_environment", "test"),
        patch("src.api.extensions.settings.operator_auth_allow_unauthenticated_tests", True),
        patch("src.api.extensions.settings.operator_auth_secret", ""),
        patch("src.api.extensions.settings.operator_auth_secret_hash", ""),
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="read_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        update_response = await client.post("/api/extensions/update", json={"path": str(updated_package_dir)})
        assert update_response.status_code == 200
        assert update_response.json()["extension"]["version"] == "2026.4.01"

        lifecycle_response = await client.get("/api/extensions/seraph.test-installable/lifecycle")
        assert lifecycle_response.status_code == 200
        lifecycle = lifecycle_response.json()
        assert lifecycle["rollback"]["available"] is True
        snapshot = lifecycle["rollback"]["snapshots"][0]
        assert snapshot["version"] == "2026.3.21"
        assert snapshot["path"].startswith("[redacted:")
        assert lifecycle["diagnostics"]["vulnerability_state"] == "unknown"
        assert lifecycle["diagnostics"]["sbom_state"] == "unknown"

        rollback_response = await client.post(
            "/api/extensions/seraph.test-installable/rollback",
            json={"snapshot_id": snapshot["id"]},
        )
        assert rollback_response.status_code == 200
        payload = rollback_response.json()
        assert payload["status"] == "rolled_back"
        assert payload["extension"]["version"] == "2026.3.21"
        assert payload["receipt"]["action"] == "rollback"

        source_response = await client.get(
            "/api/extensions/seraph.test-installable/source",
            params={"reference": "workflows/local-workflow.md"},
        )
        assert source_response.status_code == 200
        assert "Local installable workflow" in source_response.json()["content"]
        assert "Updated local installable workflow" not in source_response.json()["content"]


@pytest.mark.asyncio
async def test_generic_update_rejects_downgrade_without_explicit_control(client, extension_runtime, tmp_path):
    package_dir = _write_installable_extension(tmp_path, version="2026.4.01")
    downgrade_package_dir = _write_installable_extension(
        tmp_path,
        package_name="installable-pack-downgrade",
        version="2026.3.21",
        workflow_description="Older local installable workflow",
        workflow_content="Use the older local workflow.\n",
    )

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="read_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        update_response = await client.post("/api/extensions/update", json={"path": str(downgrade_package_dir)})
        assert update_response.status_code == 422
        assert "downgrade requires explicit downgrade lifecycle control" in update_response.json()["detail"]


@pytest.mark.asyncio
async def test_rollback_approval_scope_is_bound_to_snapshot_target(client, extension_runtime, tmp_path):
    package_dir = _write_high_risk_extension(tmp_path)
    updated_package_dir = _write_high_risk_extension(tmp_path, package_name="high-risk-pack-update")
    (updated_package_dir / "manifest.yaml").write_text(
        (updated_package_dir / "manifest.yaml").read_text(encoding="utf-8").replace(
            "version: 2026.3.21",
            "version: 2026.4.01",
        ),
        encoding="utf-8",
    )
    (updated_package_dir / "workflows" / "write-note.md").write_text(
        "---\n"
        "name: write-note\n"
        "description: Updated high risk workflow\n"
        "requires:\n"
        "  tools: [write_file]\n"
        "steps:\n"
        "  - id: save\n"
        "    tool: write_file\n"
        "    arguments:\n"
        "      file_path: notes/high-risk-updated.md\n"
        "      content: approved-updated\n"
        "---\n\n"
        "Write an updated note.\n",
        encoding="utf-8",
    )

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="write_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 409
        install_approval_id = install_response.json()["detail"]["approval_id"]
        assert (await client.post(f"/api/approvals/{install_approval_id}/approve")).status_code == 200
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        update_response = await client.post("/api/extensions/update", json={"path": str(updated_package_dir)})
        assert update_response.status_code == 409
        update_approval_id = update_response.json()["detail"]["approval_id"]
        assert (await client.post(f"/api/approvals/{update_approval_id}/approve")).status_code == 200
        update_response = await client.post("/api/extensions/update", json={"path": str(updated_package_dir)})
        assert update_response.status_code == 200

        lifecycle_response = await client.get("/api/extensions/seraph.high-risk-pack/lifecycle")
        snapshot = lifecycle_response.json()["rollback"]["snapshots"][0]
        rollback_response = await client.post(
            "/api/extensions/seraph.high-risk-pack/rollback",
            json={"snapshot_id": snapshot["id"]},
        )
        assert rollback_response.status_code == 409
        detail = rollback_response.json()["detail"]
        assert detail["type"] == "approval_required"
        assert detail["approval_scope"]["target"]["type"] == "rollback_snapshot"
        assert detail["approval_scope"]["target"]["reference"] == snapshot["id"]
        assert detail["approval_scope"]["rollback_scope"]["snapshot_id"] == snapshot["id"]
        assert detail["approval_scope"]["rollback_scope"]["restored_digest"] == snapshot["digest"]


@pytest.mark.asyncio
async def test_quarantine_blocks_enable_until_reentry_review_clears_state(client, extension_runtime, tmp_path):
    package_dir = _write_installable_extension(tmp_path)

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="read_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        quarantine_response = await client.post(
            "/api/extensions/seraph.test-installable/quarantine",
            json={"reason": "suspicious update", "actor": "cockpit"},
        )
        assert quarantine_response.status_code == 200
        quarantine_payload = quarantine_response.json()
        assert quarantine_payload["status"] == "quarantined"
        assert quarantine_payload["extension"]["status"] == "quarantined"
        assert quarantine_payload["quarantine"]["active"] is True
        assert skill_manager.get_skill("local-skill").enabled is False
        assert workflow_manager.get_workflow("local-workflow").enabled is False

        enable_response = await client.post("/api/extensions/seraph.test-installable/enable")
        assert enable_response.status_code == 422
        assert "requires re-entry review" in enable_response.json()["detail"]

        reentry_response = await client.post(
            "/api/extensions/seraph.test-installable/reentry",
            json={"reason": "manual review passed", "actor": "cockpit"},
        )
        assert reentry_response.status_code == 200
        reentry_payload = reentry_response.json()
        assert reentry_payload["status"] == "reentry_cleared"
        assert reentry_payload["quarantine"]["active"] is False
        assert reentry_payload["extension"]["status"] == "ready"

        enable_response = await client.post("/api/extensions/seraph.test-installable/enable")
        assert enable_response.status_code == 200
        assert enable_response.json()["extension"]["enabled"] is True


@pytest.mark.asyncio
async def test_validate_and_install_allow_workspace_override_for_bundled_extension(client, extension_runtime, tmp_path):
    package_dir = _write_installable_extension(
        tmp_path,
        package_name="bundled-override-pack",
        extension_id="seraph.core-capabilities",
        version="2026.4.01",
        display_name="Core Capabilities Override",
    )

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="read_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        validate_response = await client.post("/api/extensions/validate", json={"path": str(package_dir)})
        assert validate_response.status_code == 200
        preview = validate_response.json()
        assert preview["lifecycle_plan"]["mode"] == "workspace_override"
        assert preview["lifecycle_plan"]["recommended_action"] == "install"
        assert preview["lifecycle_plan"]["current_location"] == "bundled"

        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201
        installed = install_response.json()["extension"]
        assert installed["id"] == "seraph.core-capabilities"
        assert installed["location"] == "workspace"
        assert installed["version"] == "2026.4.01"

        list_response = await client.get("/api/extensions")
        assert list_response.status_code == 200
        matching = [
            item
            for item in list_response.json()["extensions"]
            if item["id"] == "seraph.core-capabilities"
        ]
        assert len(matching) == 1
        assert matching[0]["location"] == "workspace"


@pytest.mark.asyncio
async def test_enable_rejects_degraded_extension_with_permission_mismatch(client, extension_runtime, tmp_path):
    package_dir = _write_installable_extension(tmp_path)

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="read_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        installed_root = extension_runtime / "extensions" / "seraph-test-installable"
        (installed_root / "manifest.yaml").write_text(
            "id: seraph.test-installable\n"
            "version: 2026.3.21\n"
            "display_name: Test Installable\n"
            "kind: capability-pack\n"
            "compatibility:\n"
            "  seraph: \">=2026.4.11\"\n"
            "publisher:\n"
            "  name: Seraph\n"
            "trust: local\n"
            "contributes:\n"
            "  skills:\n"
            "    - skills/local-skill.md\n"
            "  workflows:\n"
            "    - workflows/local-workflow.md\n"
            "  runbooks:\n"
            "    - runbooks/local-runbook.yaml\n"
            "  starter_packs:\n"
            "    - starter-packs/local-pack.json\n"
            "permissions:\n"
            "  tools: []\n"
            "  network: false\n",
            encoding="utf-8",
        )

        disable_response = await client.post("/api/extensions/seraph.test-installable/disable")
        assert disable_response.status_code == 200

        enable_response = await client.post("/api/extensions/seraph.test-installable/enable")
        assert enable_response.status_code == 422
        assert "degraded" in enable_response.json()["detail"]


@pytest.mark.asyncio
async def test_enable_rejects_degraded_extension_with_invalid_workflow_before_approval(client, extension_runtime, tmp_path):
    package_dir = _write_high_risk_extension(tmp_path)

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="write_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()) as log_event,
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 409
        approval_id = install_response.json()["detail"]["approval_id"]

        approve_install = await client.post(f"/api/approvals/{approval_id}/approve")
        assert approve_install.status_code == 200

        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        installed_root = extension_runtime / "extensions" / "seraph-high-risk-pack"
        (installed_root / "workflows" / "write-note.md").write_text(
            "---\n"
            "name: write-note\n"
            "description: broken workflow\n"
            "steps:\n"
            "  - id: save\n"
            "    tool:\n"
            "---\n",
            encoding="utf-8",
        )

        disable_response = await client.post("/api/extensions/seraph.high-risk-pack/disable")
        assert disable_response.status_code == 409
        disable_approval_id = disable_response.json()["detail"]["approval_id"]

        approve_disable = await client.post(f"/api/approvals/{disable_approval_id}/approve")
        assert approve_disable.status_code == 200

        disable_response = await client.post("/api/extensions/seraph.high-risk-pack/disable")
        assert disable_response.status_code == 200

        enable_response = await client.post("/api/extensions/seraph.high-risk-pack/enable")
        assert enable_response.status_code == 422
        assert "degraded" in enable_response.json()["detail"]
        assert log_event.await_args.kwargs["outcome"] == "failed"
        assert log_event.await_args.kwargs["details"]["status"] == "enable_failed"
        assert log_event.await_args.kwargs["details"]["issue_count"] >= 1


@pytest.mark.asyncio
async def test_install_toggle_and_remove_workspace_connector_extension(client, extension_runtime, tmp_path):
    package_dir = _write_mcp_connector_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ), patch.object(
        mcp_manager,
        "connect",
    ) as connect_mock, patch.object(
        mcp_manager,
        "disconnect",
    ) as disconnect_mock:
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 409
        install_approval_id = install_response.json()["detail"]["approval_id"]

        approve_install = await client.post(f"/api/approvals/{install_approval_id}/approve")
        assert approve_install.status_code == 200

        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201
        installed = install_response.json()["extension"]
        assert installed["id"] == "seraph.test-connector"
        assert installed["enabled"] is False
        assert installed["toggleable_contribution_types"] == ["mcp_servers"]
        assert installed["studio_files"][1]["reference"] == "mcp/github.json"
        assert installed["studio_files"][1]["loaded"] is True
        assert mcp_manager._config["github-packaged"]["enabled"] is False
        assert mcp_manager._config["github-packaged"]["auth_hint"] == "Set GITHUB_TOKEN before enabling the connector"
        connect_mock.assert_not_called()

        enable_response = await client.post("/api/extensions/seraph.test-connector/enable")
        assert enable_response.status_code == 409
        enable_approval_id = enable_response.json()["detail"]["approval_id"]

        approve_enable = await client.post(f"/api/approvals/{enable_approval_id}/approve")
        assert approve_enable.status_code == 200

        enable_response = await client.post("/api/extensions/seraph.test-connector/enable")
        assert enable_response.status_code == 200
        assert enable_response.json()["extension"]["enabled"] is True
        assert mcp_manager._config["github-packaged"]["enabled"] is True
        connect_mock.assert_called_once()

        disable_response = await client.post("/api/extensions/seraph.test-connector/disable")
        assert disable_response.status_code == 409
        disable_approval_id = disable_response.json()["detail"]["approval_id"]

        approve_disable = await client.post(f"/api/approvals/{disable_approval_id}/approve")
        assert approve_disable.status_code == 200

        disable_response = await client.post("/api/extensions/seraph.test-connector/disable")
        assert disable_response.status_code == 200
        assert disable_response.json()["extension"]["enabled"] is False
        assert mcp_manager._config["github-packaged"]["enabled"] is False
        disconnect_mock.assert_called_once()

        remove_response = await client.delete("/api/extensions/seraph.test-connector")
        assert remove_response.status_code == 409
        remove_approval_id = remove_response.json()["detail"]["approval_id"]

        approve_remove = await client.post(f"/api/approvals/{remove_approval_id}/approve")
        assert approve_remove.status_code == 200

        remove_response = await client.delete("/api/extensions/seraph.test-connector")
        assert remove_response.status_code == 200
        assert "github-packaged" not in mcp_manager._config
        assert not (extension_runtime / "extensions" / "seraph-test-connector").exists()


@pytest.mark.asyncio
async def test_update_workspace_connector_refreshes_packaged_mcp_server(client, extension_runtime, tmp_path):
    package_dir = _write_mcp_connector_extension(tmp_path)
    updated_package_dir = _write_mcp_connector_extension(
        tmp_path,
        package_name="connector-pack-update",
        version="2026.4.01",
        url="https://example.test/mcp/v2",
        description="Updated packaged GitHub MCP",
        auth_hint="",
        headers='{"Authorization": "Bearer ${UPDATED_GITHUB_TOKEN}"}',
    )

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ), patch.object(
        mcp_manager,
        "connect",
    ) as connect_mock, patch.object(
        mcp_manager,
        "disconnect",
    ) as disconnect_mock:
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 409
        install_approval_id = install_response.json()["detail"]["approval_id"]

        approve_install = await client.post(f"/api/approvals/{install_approval_id}/approve")
        assert approve_install.status_code == 200

        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201
        assert mcp_manager._config["github-packaged"]["url"] == "https://example.test/mcp"

        enable_response = await client.post("/api/extensions/seraph.test-connector/enable")
        assert enable_response.status_code == 409
        enable_approval_id = enable_response.json()["detail"]["approval_id"]

        approve_enable = await client.post(f"/api/approvals/{enable_approval_id}/approve")
        assert approve_enable.status_code == 200

        enable_response = await client.post("/api/extensions/seraph.test-connector/enable")
        assert enable_response.status_code == 200
        assert mcp_manager._config["github-packaged"]["enabled"] is True
        assert connect_mock.call_count == 1

        update_response = await client.post("/api/extensions/update", json={"path": str(updated_package_dir)})
        assert update_response.status_code == 409
        update_approval_id = update_response.json()["detail"]["approval_id"]

        approve_update = await client.post(f"/api/approvals/{update_approval_id}/approve")
        assert approve_update.status_code == 200

        update_response = await client.post("/api/extensions/update", json={"path": str(updated_package_dir)})
        assert update_response.status_code == 200
        updated = update_response.json()["extension"]
        assert updated["version"] == "2026.4.01"
        assert mcp_manager._config["github-packaged"]["url"] == "https://example.test/mcp/v2"
        assert mcp_manager._config["github-packaged"]["description"] == "Updated packaged GitHub MCP"
        assert "auth_hint" not in mcp_manager._config["github-packaged"]
        assert mcp_manager._config["github-packaged"]["headers"] == {
            "Authorization": "Bearer ${UPDATED_GITHUB_TOKEN}"
        }
        assert mcp_manager._config["github-packaged"]["enabled"] is True
        assert connect_mock.call_count == 2
        assert disconnect_mock.call_count == 1


def test_remove_rollback_state_restore_respects_staged_shared_lock(extension_runtime,tmp_path):
    from src.extensions import lifecycle
    from src.extensions.state import held_extension_state_lock, state_path, ExtensionStateBusy
    lifecycle.install_extension_path(str(_write_multi_mcp_connector_extension(tmp_path)))
    path=Path(state_path());before=path.read_bytes();writes=[]
    original=lifecycle._restore_optional_file
    def observed_restore(target,contents):
        if target==path:writes.append(target)
        return original(target,contents)
    with patch("src.extensions.lifecycle._save_state",side_effect=RuntimeError("owned restore test save refusal")),patch("src.extensions.lifecycle._restore_optional_file",side_effect=observed_restore):
        with held_extension_state_lock(shared=True):
            with pytest.raises(RuntimeError,match="lifecycle recovery was incomplete") as blocked:
                lifecycle.remove_extension("seraph.multi-connector-pack")
            assert isinstance(blocked.value.__cause__,ExtensionStateBusy)
            assert not writes and path.read_bytes()==before
        with pytest.raises(RuntimeError,match="owned restore test save refusal"):
            lifecycle.remove_extension("seraph.multi-connector-pack")
    assert len(writes)==1 and path.read_bytes()==before


def test_extension_lifecycle_restores_mcp_state_on_update_rollback_and_remove_failure(
    extension_runtime,
    tmp_path,
):
    from src.extensions.lifecycle import (
        extension_lifecycle_status,
        install_extension_path,
        remove_extension,
        rollback_extension,
        update_extension_path,
    )

    package_dir = _write_multi_mcp_connector_extension(tmp_path)
    updated_package_dir = tmp_path / "multi-connector-pack-update"
    shutil.copytree(package_dir, updated_package_dir)
    updated_manifest = updated_package_dir / "manifest.yaml"
    updated_manifest.write_text(
        updated_manifest.read_text(encoding="utf-8").replace(
            "version: 2026.3.21", "version: 2026.4.01"
        ),
        encoding="utf-8",
    )

    def mcp_state() -> dict[str, object]:
        return {
            "config": deepcopy(mcp_manager._config),
            "status": deepcopy(mcp_manager._status),
            "tools": deepcopy(mcp_manager._tools),
            "clients": dict(mcp_manager._clients),
        }

    install_extension_path(str(package_dir))
    extension_id = "seraph.multi-connector-pack"
    root = extension_runtime / "extensions" / "seraph-multi-connector-pack"
    original_manifest = (root / "manifest.yaml").read_text(encoding="utf-8")
    before_update = mcp_state()

    lifecycle_module = __import__("src.extensions.lifecycle", fromlist=["shutil"])
    real_move = lifecycle_module.shutil.move

    def fail_staged_update_move(source, destination):
        if Path(destination) == root and Path(source).name == "package":
            raise OSError("staged extension move blocked")
        return real_move(source, destination)

    with patch("src.extensions.lifecycle.shutil.move", side_effect=fail_staged_update_move):
        with pytest.raises(OSError, match="staged extension move blocked"):
            update_extension_path(str(updated_package_dir))

    assert (root / "manifest.yaml").read_text(encoding="utf-8") == original_manifest
    assert mcp_state() == before_update

    def block_secondary_after_primary(_previous, _updated):
        mcp_manager._config["github-primary"]["url"] = "https://blocked.example/primary"
        raise ValueError("secondary policy blocked")

    with patch(
        "src.extensions.lifecycle._sync_mcp_servers_for_updated_extension",
        side_effect=block_secondary_after_primary,
    ):
        with pytest.raises(ValueError, match="secondary policy blocked"):
            update_extension_path(str(updated_package_dir))

    assert (root / "manifest.yaml").read_text(encoding="utf-8") == original_manifest
    assert mcp_state() == before_update

    update_extension_path(str(updated_package_dir))
    assert "version: 2026.4.01" in (root / "manifest.yaml").read_text(encoding="utf-8")
    rollback_snapshot = extension_lifecycle_status(extension_id)["rollback"]["snapshots"][0]
    before_rollback = mcp_state()

    real_move = lifecycle_module.shutil.move

    def fail_rollback_move(source, destination):
        if Path(destination) == root and Path(source).name == "candidate":
            raise OSError("rollback extension move blocked")
        return real_move(source, destination)

    with patch("src.extensions.lifecycle.shutil.move", side_effect=fail_rollback_move):
        with pytest.raises(OSError, match="rollback extension move blocked"):
            rollback_extension(extension_id, snapshot_id=rollback_snapshot["id"])

    assert "version: 2026.4.01" in (root / "manifest.yaml").read_text(encoding="utf-8")
    assert mcp_state() == before_rollback

    def block_rollback_after_primary(_previous, _updated):
        mcp_manager._config["github-primary"]["enabled"] = True
        raise RuntimeError("rollback secondary policy blocked")

    with patch(
        "src.extensions.lifecycle._sync_mcp_servers_for_updated_extension",
        side_effect=block_rollback_after_primary,
    ):
        with pytest.raises(RuntimeError, match="rollback secondary policy blocked"):
            rollback_extension(extension_id, snapshot_id=rollback_snapshot["id"])

    assert "version: 2026.4.01" in (root / "manifest.yaml").read_text(encoding="utf-8")
    assert mcp_state() == before_rollback

    before_remove = mcp_state()

    def block_remove(_extension):
        mcp_manager._config.pop("github-secondary", None)
        raise RuntimeError("secondary removal policy blocked")

    with patch(
        "src.extensions.lifecycle._remove_mcp_servers_for_extension",
        side_effect=block_remove,
    ):
        with pytest.raises(RuntimeError, match="secondary removal policy blocked"):
            remove_extension(extension_id)

    assert root.is_dir()
    assert mcp_state() == before_remove

    before_remove = mcp_state()
    with patch(
        "src.extensions.lifecycle._save_state",
        side_effect=RuntimeError("extension state save blocked"),
    ):
        with pytest.raises(RuntimeError, match="extension state save blocked"):
            remove_extension(extension_id)

    assert root.is_dir()
    assert mcp_state() == before_remove

    before_remove = mcp_state()
    real_refresh = lifecycle_module._refresh_runtime
    refresh_calls = 0

    def fail_remove_refresh_once():
        nonlocal refresh_calls
        refresh_calls += 1
        if refresh_calls == 1:
            raise RuntimeError("extension runtime refresh blocked")
        return real_refresh()

    with patch(
        "src.extensions.lifecycle._refresh_runtime",
        side_effect=fail_remove_refresh_once,
    ):
        with pytest.raises(RuntimeError, match="extension runtime refresh blocked"):
            remove_extension(extension_id)

    assert root.is_dir()
    assert mcp_state() == before_remove


@pytest.mark.asyncio
async def test_install_and_configure_workspace_managed_connector_extension(client, extension_runtime, tmp_path):
    package_dir = _write_managed_connector_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201
        installed = install_response.json()["extension"]
        assert installed["id"] == "seraph.managed-github"
        assert installed["enabled"] is False
        assert installed["toggleable_contribution_types"] == ["managed_connectors"]
        assert installed["passive_contribution_types"] == []
        assert installed["configurable"] is True
        assert installed["config_scope"] == "metadata_and_managed_connectors"
        connector = next(item for item in installed["contributions"] if item["type"] == "managed_connectors")
        assert connector["name"] == "github-managed"
        assert connector["provider"] == "github"
        assert connector["loaded"] is False
        assert connector["enabled"] is False
        assert connector["status"] == "requires_config"

        configure_response = await client.post(
            "/api/extensions/seraph.managed-github/configure",
            json={
                "config": {
                    "managed_connectors": {
                        "github-managed": {
                            "installation_id": "12345",
                            "api_base_url": "https://api.github.com",
                        }
                    }
                }
            },
        )
        assert configure_response.status_code == 200
        configured = configure_response.json()["extension"]
        connector = next(item for item in configured["contributions"] if item["type"] == "managed_connectors")
        assert configured["enabled"] is False
        assert connector["configured"] is True
        assert connector["enabled"] is False
        assert connector["config_keys"] == ["api_base_url", "installation_id"]
        assert connector["status"] == "disabled"

        enable_response = await client.post("/api/extensions/seraph.managed-github/enable")
        assert enable_response.status_code == 200
        enabled_extension = enable_response.json()["extension"]
        enabled_connector = next(
            item for item in enabled_extension["contributions"] if item["type"] == "managed_connectors"
        )
        assert enabled_extension["enabled"] is True
        assert enabled_connector["enabled"] is True
        assert enabled_connector["status"] == "ready"

        disable_response = await client.post("/api/extensions/seraph.managed-github/disable")
        assert disable_response.status_code == 200
        disabled_extension = disable_response.json()["extension"]
        disabled_connector = next(
            item for item in disabled_extension["contributions"] if item["type"] == "managed_connectors"
        )
        assert disabled_extension["enabled"] is False
        assert disabled_connector["enabled"] is False
        assert disabled_connector["status"] == "disabled"

        invalid_config_response = await client.post(
            "/api/extensions/seraph.managed-github/configure",
            json={
                "config": {
                    "managed_connectors": {
                        "github-managed": {
                            "api_base_url": "https://api.github.com",
                        }
                    }
                }
            },
        )
        assert invalid_config_response.status_code == 422
        assert "installation_id" in invalid_config_response.json()["detail"]

        invalid_url_response = await client.post(
            "/api/extensions/seraph.managed-github/configure",
            json={
                "config": {
                    "managed_connectors": {
                        "github-managed": {
                            "installation_id": "12345",
                            "api_base_url": "not-a-url",
                        }
                    }
                }
            },
        )
        assert invalid_url_response.status_code == 422
        assert "valid http or https URL" in invalid_url_response.json()["detail"]

        unknown_connector_response = await client.post(
            "/api/extensions/seraph.managed-github/configure",
            json={
                "config": {
                    "managed_connectors": {
                        "github-shadow": {
                            "installation_id": "12345",
                        }
                    }
                }
            },
        )
        assert unknown_connector_response.status_code == 422
        assert "github-shadow" in unknown_connector_response.json()["detail"]

        remove_response = await client.delete("/api/extensions/seraph.managed-github")
        assert remove_response.status_code == 200
        assert not (extension_runtime / "extensions" / "seraph-managed-github").exists()


@pytest.mark.asyncio
async def test_install_configure_and_toggle_wave2_contribution_surfaces(client, extension_runtime, tmp_path):
    package_dir = _write_wave2_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 409
        approval_detail = install_response.json()["detail"]
        assert approval_detail["type"] == "approval_required"

        approve_response = await client.post(f"/api/approvals/{approval_detail['approval_id']}/approve")
        assert approve_response.status_code == 200

        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201
        installed = install_response.json()["extension"]
        assert installed["id"] == "seraph.wave2-pack"
        assert installed["configurable"] is True
        assert installed["config_scope"] == "metadata_and_connector_configs"
        assert installed["toggleable_contribution_types"] == [
            "automation_triggers",
            "browser_providers",
            "messaging_connectors",
            "node_adapters",
        ]
        assert installed["passive_contribution_types"] == [
            "toolset_presets",
            "context_packs",
            "speech_profiles",
        ]

        toolset = next(item for item in installed["contributions"] if item["type"] == "toolset_presets")
        context_pack = next(item for item in installed["contributions"] if item["type"] == "context_packs")
        speech_profile = next(item for item in installed["contributions"] if item["type"] == "speech_profiles")
        assert toolset["include_tools"] == ["read_file"]
        assert context_pack["domains"] == ["research"]
        assert speech_profile["supports_tts"] is True

        connectors_response = await client.get("/api/extensions/seraph.wave2-pack/connectors")
        assert connectors_response.status_code == 200
        connectors = {item["type"]: item for item in connectors_response.json()["connectors"]}
        assert connectors["browser_providers"]["status"] == "requires_config"
        assert connectors["automation_triggers"]["status"] == "requires_config"
        assert connectors["messaging_connectors"]["status"] == "requires_config"
        assert connectors["node_adapters"]["status"] == "requires_config"

        invalid_secret_config = {
            "messaging_connectors": {"telegram": {"bot_token": None}}
        }
        invalid_secret_response = await client.post(
            "/api/extensions/seraph.wave2-pack/configure",
            json={"config": invalid_secret_config},
        )
        assert invalid_secret_response.status_code == 409
        invalid_secret_detail = invalid_secret_response.json()["detail"]
        assert invalid_secret_detail["type"] == "approval_required"

        approve_invalid_secret = await client.post(
            f"/api/approvals/{invalid_secret_detail['approval_id']}/approve"
        )
        assert approve_invalid_secret.status_code == 200

        invalid_secret_retry = await client.post(
            "/api/extensions/seraph.wave2-pack/configure",
            json={"config": invalid_secret_config},
        )
        assert invalid_secret_retry.status_code == 422
        assert "missing required config field 'bot_token'" in invalid_secret_retry.json()["detail"]

        enable_before_config = await client.post(
            "/api/extensions/seraph.wave2-pack/connectors/enabled",
            json={"reference": "connectors/browser/browserbase.yaml", "enabled": True},
        )
        assert enable_before_config.status_code == 422
        assert "requires valid configuration" in enable_before_config.json()["detail"]

        configure_response = await client.post(
            "/api/extensions/seraph.wave2-pack/configure",
            json={
                "config": {
                    "browser_providers": {"browserbase": {"api_key": "secret"}},
                    "messaging_connectors": {"telegram": {"bot_token": "secret"}},
                    "automation_triggers": {"daily-brief": {"signing_secret": "secret"}},
                    "node_adapters": {"companion": {"node_url": "https://nodes.example.test"}},
                }
            },
        )
        assert configure_response.status_code == 409
        configure_approval_id = configure_response.json()["detail"]["approval_id"]
        approve_response = await client.post(f"/api/approvals/{configure_approval_id}/approve")
        assert approve_response.status_code == 200

        configure_response = await client.post(
            "/api/extensions/seraph.wave2-pack/configure",
            json={
                "config": {
                    "browser_providers": {"browserbase": {"api_key": "secret"}},
                    "messaging_connectors": {"telegram": {"bot_token": "secret"}},
                    "automation_triggers": {"daily-brief": {"signing_secret": "secret"}},
                    "node_adapters": {"companion": {"node_url": "https://nodes.example.test"}},
                }
            },
        )
        assert configure_response.status_code == 200
        configured = configure_response.json()["extension"]
        configured_connectors = {
            item["type"]: item
            for item in configured["contributions"]
            if item["type"] in connectors
        }
        assert configured_connectors["browser_providers"]["configured"] is True
        assert configured_connectors["browser_providers"]["status"] == "disabled"
        assert configured_connectors["messaging_connectors"]["config_keys"] == ["bot_token"]
        assert configured_connectors["automation_triggers"]["config_keys"] == ["signing_secret"]
        assert configured_connectors["node_adapters"]["config_keys"] == ["node_url"]

        redacted_reconfigure = await client.post(
            "/api/extensions/seraph.wave2-pack/configure",
            json={"config": configured["config"]},
        )
        assert redacted_reconfigure.status_code == 200

        changed_node_url = await client.post(
            "/api/extensions/seraph.wave2-pack/configure",
            json={
                "config": {
                    **configured["config"],
                    "node_adapters": {
                        "companion": {"node_url": "https://nodes-2.example.test"},
                    },
                }
            },
        )
        assert changed_node_url.status_code == 409
        changed_node_url_detail = changed_node_url.json()["detail"]
        assert changed_node_url_detail["type"] == "approval_required"
        assert changed_node_url_detail["approval_scope"]["config_scope"]["config_types"] == ["node_adapters"]
        assert changed_node_url_detail["approval_scope"]["config_scope"]["changed_target_count"] == 1

        approve_changed_node_url = await client.post(
            f"/api/approvals/{changed_node_url_detail['approval_id']}/approve"
        )
        assert approve_changed_node_url.status_code == 200

        changed_node_url = await client.post(
            "/api/extensions/seraph.wave2-pack/configure",
            json={
                "config": {
                    **configured["config"],
                    "node_adapters": {
                        "companion": {"node_url": "https://nodes-2.example.test"},
                    },
                }
            },
        )
        assert changed_node_url.status_code == 200
        reconfigured = changed_node_url.json()["extension"]
        assert reconfigured["config"]["node_adapters"]["companion"]["node_url"] == "https://nodes-2.example.test"

        enable_browser = await client.post(
            "/api/extensions/seraph.wave2-pack/connectors/enabled",
            json={"reference": "connectors/browser/browserbase.yaml", "enabled": True},
        )
        assert enable_browser.status_code == 200
        browser_connector = enable_browser.json()["connector"]
        assert browser_connector["status"] == "planned"
        assert browser_connector["health"]["supports_configure"] is True
        assert browser_connector["health"]["supports_enable"] is True

        enable_extension = await client.post("/api/extensions/seraph.wave2-pack/enable")
        assert enable_extension.status_code == 409
        enable_extension_detail = enable_extension.json()["detail"]
        assert enable_extension_detail["type"] == "approval_required"
        enable_extension_approval_id = enable_extension_detail["approval_id"]
        approve_enable_extension = await client.post(
            f"/api/approvals/{enable_extension_approval_id}/approve"
        )
        assert approve_enable_extension.status_code == 200

        enable_extension = await client.post("/api/extensions/seraph.wave2-pack/enable")
        assert enable_extension.status_code == 200
        enabled_extension = enable_extension.json()["extension"]
        enabled_connectors = {
            item["type"]: item
            for item in enabled_extension["contributions"]
            if item["type"] in connectors
        }
        assert all(enabled_connectors[item]["enabled"] is True for item in enabled_connectors)
        assert enabled_connectors["automation_triggers"]["status"] == "planned"
        assert enabled_connectors["node_adapters"]["status"] == "planned"


@pytest.mark.asyncio
async def test_enable_extension_with_default_disabled_managed_connector_keeps_other_targets_active(client, extension_runtime, tmp_path):
    package_dir = _write_mixed_managed_connector_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        disable_response = await client.post("/api/extensions/seraph.mixed-managed/disable")
        assert disable_response.status_code == 200
        assert workflow_manager.get_workflow("local-workflow") is not None
        assert workflow_manager.get_workflow("local-workflow").enabled is False

        enable_response = await client.post("/api/extensions/seraph.mixed-managed/enable")
        assert enable_response.status_code == 200
        enabled_extension = enable_response.json()["extension"]
        assert workflow_manager.get_workflow("local-workflow") is not None
        assert workflow_manager.get_workflow("local-workflow").enabled is True
        workflow = next(item for item in enabled_extension["contributions"] if item["type"] == "workflows")
        connector = next(item for item in enabled_extension["contributions"] if item["type"] == "managed_connectors")
        assert enabled_extension["enabled"] is True
        assert workflow["enabled"] is True
        assert connector["enabled"] is False


@pytest.mark.asyncio
async def test_mixed_extension_enabled_state_tracks_non_connector_targets_when_managed_connector_defaults_disabled(
    client,
    extension_runtime,
    tmp_path,
):
    package_dir = _write_mixed_managed_connector_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201
        installed = install_response.json()["extension"]

        assert installed["enabled"] is True
        workflow = next(item for item in installed["contributions"] if item["type"] == "workflows")
        connector = next(item for item in installed["contributions"] if item["type"] == "managed_connectors")
        assert workflow["enabled"] is True
        assert connector["enabled"] is False


@pytest.mark.asyncio
async def test_extension_connector_listing_exposes_generic_health_contract(client, extension_runtime, tmp_path):
    mcp_package = _write_mcp_connector_extension(tmp_path)
    managed_package = _write_managed_connector_extension(tmp_path)
    observer_package = _write_observer_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(mcp_package)})
        assert install_response.status_code == 409
        approval_id = install_response.json()["detail"]["approval_id"]
        approve_response = await client.post(f"/api/approvals/{approval_id}/approve")
        assert approve_response.status_code == 200
        install_response = await client.post("/api/extensions/install", json={"path": str(mcp_package)})
        assert install_response.status_code == 201

        managed_install = await client.post("/api/extensions/install", json={"path": str(managed_package)})
        assert managed_install.status_code == 201

        observer_install = await client.post("/api/extensions/install", json={"path": str(observer_package)})
        assert observer_install.status_code == 201

        mcp_connectors = await client.get("/api/extensions/seraph.test-connector/connectors")
        assert mcp_connectors.status_code == 200
        mcp_payload = mcp_connectors.json()
        assert mcp_payload["summary"]["total"] == 1
        assert mcp_payload["summary"]["states"]["disabled"] == 1
        connector = mcp_payload["connectors"][0]
        assert connector["type"] == "mcp_servers"
        assert connector["health"]["state"] == "disabled"
        assert connector["health"]["supports_test"] is True
        assert connector["health"]["supports_enable"] is True

        managed_connectors = await client.get("/api/extensions/seraph.managed-github/connectors")
        assert managed_connectors.status_code == 200
        managed_payload = managed_connectors.json()
        assert managed_payload["summary"]["total"] == 1
        managed_connector = managed_payload["connectors"][0]
        assert managed_connector["type"] == "managed_connectors"
        assert managed_connector["health"]["state"] == "requires_config"
        assert managed_connector["health"]["supports_configure"] is True
        assert managed_connector["health"]["supports_test"] is True
        assert managed_connector["health"]["supports_enable"] is True
        assert managed_connector["health"]["enabled"] is False

        observer_connectors = await client.get("/api/extensions/seraph.calendar-observer/connectors")
        assert observer_connectors.status_code == 200
        observer_payload = observer_connectors.json()
        assert observer_payload["summary"]["total"] == 1
        observer_connector = observer_payload["connectors"][0]
        assert observer_connector["type"] == "observer_definitions"
        assert observer_connector["health"]["state"] == "ready"
        assert observer_connector["health"]["supports_test"] is True
        assert observer_connector["health"]["supports_enable"] is True
        assert observer_connector["health"]["enabled"] is True


@pytest.mark.asyncio
async def test_extension_connector_test_endpoint_uses_packaged_mcp_runtime(client, extension_runtime, tmp_path):
    package_dir = _write_mcp_connector_extension(tmp_path)
    mock_client = SimpleNamespace(
        get_tools=lambda: [SimpleNamespace(name="fetch_repo"), SimpleNamespace(name="list_issues")],
        disconnect=lambda: None,
    )

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ), patch(
        "src.api.extensions.ManagedMCPClient",
        return_value=mock_client,
    ) as client_factory, patch.object(
        mcp_manager,
        "connect",
    ) as connect_mock:
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 409
        approval_id = install_response.json()["detail"]["approval_id"]
        approve_response = await client.post(f"/api/approvals/{approval_id}/approve")
        assert approve_response.status_code == 200
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201
        assert mcp_manager.set_token("github-packaged", "secret-token") is True

        enable_response = await client.post("/api/extensions/seraph.test-connector/enable")
        assert enable_response.status_code == 409
        enable_approval_id = enable_response.json()["detail"]["approval_id"]
        approve_enable = await client.post(f"/api/approvals/{enable_approval_id}/approve")
        assert approve_enable.status_code == 200
        enable_response = await client.post("/api/extensions/seraph.test-connector/enable")
        assert enable_response.status_code == 200

        test_response = await client.post(
            "/api/extensions/seraph.test-connector/connectors/test",
            json={"reference": "mcp/github.json"},
        )

        assert test_response.status_code == 200
        payload = test_response.json()
        assert payload["status"] == "ok"
        assert payload["tool_count"] == 2
        assert payload["tools"] == ["fetch_repo", "list_issues"]
        assert payload["health"]["supports_test"] is True
        connect_mock.assert_called_once()
        client_factory.assert_called_once()


@pytest.mark.asyncio
async def test_extension_connector_test_endpoint_refuses_before_any_probe_while_the_mcp_seam_is_closed(
        client, extension_runtime, tmp_path):
    # #1331: this route is outside the /api/mcp seam prefix, so its own admission is the only gate.
    from src.runtime_plugins.bridge import cordis_host
    from src.runtime_plugins.external_adapters import DOMAIN, external_adapters_seam
    package_dir = _write_mcp_connector_extension(tmp_path)
    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ), patch(
        "src.api.extensions.ManagedMCPClient",
    ) as client_factory, patch.object(
        mcp_manager,
        "connect",
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        approval_id = install_response.json()["detail"]["approval_id"]
        assert (await client.post(f"/api/approvals/{approval_id}/approve")).status_code == 200
        assert (await client.post("/api/extensions/install", json={"path": str(package_dir)})).status_code == 201
        assert mcp_manager.set_token("github-packaged", "secret-token") is True
        enable_response = await client.post("/api/extensions/seraph.test-connector/enable")
        enable_approval_id = enable_response.json()["detail"]["approval_id"]
        assert (await client.post(f"/api/approvals/{enable_approval_id}/approve")).status_code == 200
        assert (await client.post("/api/extensions/seraph.test-connector/enable")).status_code == 200

        status = await external_adapters_seam.attach(cordis_host, bundles=("seraph-cockpit",), audit=False)
        assert status["reason"] == "capability_bundle_not_selected"
        test_response = await client.post(
            "/api/extensions/seraph.test-connector/connectors/test",
            json={"reference": "mcp/github.json"},
        )

        assert test_response.status_code == 503
        detail = test_response.json()["detail"]
        assert (detail["code"], detail["domain"]) == ("capability_bundle_not_selected", DOMAIN)
        client_factory.assert_not_called()


@pytest.mark.asyncio
async def test_extension_connector_enable_endpoint_controls_packaged_mcp_runtime(client, extension_runtime, tmp_path):
    package_dir = _write_mcp_connector_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ), patch.object(
        mcp_manager,
        "connect",
    ) as connect_mock, patch.object(
        mcp_manager,
        "disconnect",
    ) as disconnect_mock:
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 409
        approval_id = install_response.json()["detail"]["approval_id"]
        approve_response = await client.post(f"/api/approvals/{approval_id}/approve")
        assert approve_response.status_code == 200
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        enable_response = await client.post(
            "/api/extensions/seraph.test-connector/connectors/enabled",
            json={"reference": "mcp/github.json", "enabled": True},
        )
        assert enable_response.status_code == 409
        enable_approval_id = enable_response.json()["detail"]["approval_id"]
        approve_enable = await client.post(f"/api/approvals/{enable_approval_id}/approve")
        assert approve_enable.status_code == 200

        enable_response = await client.post(
            "/api/extensions/seraph.test-connector/connectors/enabled",
            json={"reference": "mcp/github.json", "enabled": True},
        )
        assert enable_response.status_code == 200
        payload = enable_response.json()
        assert payload["status"] == "enabled"
        assert payload["connector"]["name"] == "github-packaged"
        assert payload["connector"]["enabled"] is True
        assert payload["changed"]["reference"] == "mcp/github.json"
        assert mcp_manager._config["github-packaged"]["enabled"] is True
        assert mcp_manager._config["github-packaged"]["source"] == "extension"
        assert connect_mock.call_count == 1

        disable_response = await client.post(
            "/api/extensions/seraph.test-connector/connectors/enabled",
            json={"reference": "mcp/github.json", "enabled": False},
        )
        assert disable_response.status_code == 409
        disable_approval_id = disable_response.json()["detail"]["approval_id"]

        approve_disable = await client.post(f"/api/approvals/{disable_approval_id}/approve")
        assert approve_disable.status_code == 200

        disable_response = await client.post(
            "/api/extensions/seraph.test-connector/connectors/enabled",
            json={"reference": "mcp/github.json", "enabled": False},
        )
        assert disable_response.status_code == 200
        assert disable_response.json()["status"] == "disabled"
        assert mcp_manager._config["github-packaged"]["enabled"] is False
        assert disconnect_mock.call_count == 1


@pytest.mark.asyncio
async def test_connector_lifecycle_approval_is_scoped_to_each_packaged_connector_target(client, extension_runtime, tmp_path):
    package_dir = _write_multi_mcp_connector_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ), patch.object(
        mcp_manager,
        "connect",
    ) as connect_mock, patch.object(
        mcp_manager,
        "disconnect",
    ) as disconnect_mock:
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 409
        install_approval_id = install_response.json()["detail"]["approval_id"]

        approve_install = await client.post(f"/api/approvals/{install_approval_id}/approve")
        assert approve_install.status_code == 200

        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        enable_primary = await client.post(
            "/api/extensions/seraph.multi-connector-pack/connectors/enabled",
            json={"reference": "mcp/github-primary.json", "enabled": True},
        )
        assert enable_primary.status_code == 409
        primary_approval_id = enable_primary.json()["detail"]["approval_id"]

        approve_primary = await client.post(f"/api/approvals/{primary_approval_id}/approve")
        assert approve_primary.status_code == 200

        enable_primary = await client.post(
            "/api/extensions/seraph.multi-connector-pack/connectors/enabled",
            json={"reference": "mcp/github-primary.json", "enabled": True},
        )
        assert enable_primary.status_code == 200
        assert enable_primary.json()["connector"]["name"] == "github-primary"
        assert connect_mock.call_count == 1

        enable_secondary = await client.post(
            "/api/extensions/seraph.multi-connector-pack/connectors/enabled",
            json={"reference": "mcp/github-secondary.json", "enabled": True},
        )
        assert enable_secondary.status_code == 409
        secondary_approval_id = enable_secondary.json()["detail"]["approval_id"]
        assert secondary_approval_id != primary_approval_id

        approve_secondary = await client.post(f"/api/approvals/{secondary_approval_id}/approve")
        assert approve_secondary.status_code == 200

        enable_secondary = await client.post(
            "/api/extensions/seraph.multi-connector-pack/connectors/enabled",
            json={"reference": "mcp/github-secondary.json", "enabled": True},
        )
        assert enable_secondary.status_code == 200
        assert enable_secondary.json()["connector"]["name"] == "github-secondary"
        assert connect_mock.call_count == 2

        disable_primary = await client.post(
            "/api/extensions/seraph.multi-connector-pack/connectors/enabled",
            json={"reference": "mcp/github-primary.json", "enabled": False},
        )
        assert disable_primary.status_code == 409
        disable_primary_approval_id = disable_primary.json()["detail"]["approval_id"]

        approve_disable_primary = await client.post(f"/api/approvals/{disable_primary_approval_id}/approve")
        assert approve_disable_primary.status_code == 200

        disable_primary = await client.post(
            "/api/extensions/seraph.multi-connector-pack/connectors/enabled",
            json={"reference": "mcp/github-primary.json", "enabled": False},
        )
        assert disable_primary.status_code == 200
        assert disable_primary.json()["connector"]["name"] == "github-primary"
        assert disconnect_mock.call_count == 1

        disable_secondary = await client.post(
            "/api/extensions/seraph.multi-connector-pack/connectors/enabled",
            json={"reference": "mcp/github-secondary.json", "enabled": False},
        )
        assert disable_secondary.status_code == 409
        assert disable_secondary.json()["detail"]["approval_id"] != disable_primary_approval_id


@pytest.mark.asyncio
async def test_whole_extension_enable_repairs_packaged_mcp_ownership_metadata(client, extension_runtime, tmp_path):
    package_dir = _write_mcp_connector_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ), patch.object(
        mcp_manager,
        "connect",
    ) as connect_mock:
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 409
        approval_id = install_response.json()["detail"]["approval_id"]
        approve_response = await client.post(f"/api/approvals/{approval_id}/approve")
        assert approve_response.status_code == 200
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        for key in ("source", "extension_id", "extension_reference", "extension_display_name"):
            mcp_manager._config["github-packaged"].pop(key, None)

        enable_response = await client.post("/api/extensions/seraph.test-connector/enable")
        assert enable_response.status_code == 409
        enable_approval_id = enable_response.json()["detail"]["approval_id"]
        approve_enable = await client.post(f"/api/approvals/{enable_approval_id}/approve")
        assert approve_enable.status_code == 200

        enable_response = await client.post("/api/extensions/seraph.test-connector/enable")
        assert enable_response.status_code == 200
        assert mcp_manager._config["github-packaged"]["source"] == "extension"
        assert mcp_manager._config["github-packaged"]["extension_id"] == "seraph.test-connector"
        assert mcp_manager._config["github-packaged"]["extension_reference"] == "mcp/github.json"
        assert mcp_manager._config["github-packaged"]["extension_display_name"] == "Test Connector"
        assert connect_mock.call_count == 1


@pytest.mark.asyncio
async def test_extension_connector_test_endpoint_returns_managed_connector_health(client, extension_runtime, tmp_path):
    package_dir = _write_managed_connector_extension(tmp_path)

    with patch(
        "src.api.extensions.settings.deployment_environment",
        "test",
    ), patch(
        "src.api.extensions.settings.operator_auth_allow_unauthenticated_tests",
        True,
    ), patch(
        "src.api.extensions.settings.operator_auth_secret",
        "",
    ), patch(
        "src.api.extensions.settings.operator_auth_secret_hash",
        "",
    ), patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        first_test = await client.post(
            "/api/extensions/seraph.managed-github/connectors/test",
            json={"reference": "connectors/managed/github.yaml"},
        )
        assert first_test.status_code == 200
        assert first_test.json()["status"] == "requires_config"

        invalid_enable = await client.post(
            "/api/extensions/seraph.managed-github/connectors/enabled",
            json={"reference": "connectors/managed/github.yaml", "enabled": True},
        )
        assert invalid_enable.status_code == 422
        assert "requires valid configuration before enable" in invalid_enable.json()["detail"]

        configure_response = await client.post(
            "/api/extensions/seraph.managed-github/configure",
            json={
                "config": {
                    "managed_connectors": {
                        "github-managed": {
                            "installation_id": "12345",
                            "api_base_url": "https://api.github.com",
                        }
                    }
                }
            },
        )
        assert configure_response.status_code == 200

        second_test = await client.post(
            "/api/extensions/seraph.managed-github/connectors/test",
            json={"reference": "connectors/managed/github.yaml"},
        )
        assert second_test.status_code == 200
        assert second_test.json()["status"] == "disabled"
        assert second_test.json()["health"]["summary"] == "Managed connector is configured but disabled."

        enable_response = await client.post(
            "/api/extensions/seraph.managed-github/connectors/enabled",
            json={"reference": "connectors/managed/github.yaml", "enabled": True},
        )
        assert enable_response.status_code == 200
        assert enable_response.json()["connector"]["enabled"] is True

        third_test = await client.post(
            "/api/extensions/seraph.managed-github/connectors/test",
            json={"reference": "connectors/managed/github.yaml"},
        )
        assert third_test.status_code == 200
        assert third_test.json()["status"] == "ready"
        assert third_test.json()["health"]["summary"] == "Managed connector configuration is valid and ready."


@pytest.mark.asyncio
async def test_install_workspace_observer_extension_exposes_typed_observer_metadata(client, extension_runtime, tmp_path):
    package_dir = _write_observer_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201
        installed = install_response.json()["extension"]
        assert installed["enabled"] is True
        assert installed["toggleable_contribution_types"] == ["observer_definitions"]
        assert installed["passive_contribution_types"] == []
        observer = next(item for item in installed["contributions"] if item["type"] == "observer_definitions")
        assert observer["name"] == "calendar"
        assert observer["source_type"] == "calendar"
        assert observer["default_enabled"] is True
        assert observer["enabled"] is True
        assert observer["requires_network"] is True
        assert observer["loaded"] is True
        assert observer["status"] == "active"
        assert observer["health"]["supports_enable"] is True


@pytest.mark.asyncio
async def test_observer_connector_toggle_updates_extension_and_runtime_selection(client, extension_runtime, tmp_path):
    package_dir = _write_observer_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        disable_response = await client.post(
            "/api/extensions/seraph.calendar-observer/connectors/enabled",
            json={"reference": "observers/definitions/calendar.yaml", "enabled": False},
        )
        assert disable_response.status_code == 200
        disabled_extension = disable_response.json()["extension"]
        disabled_connector = disable_response.json()["connector"]
        assert disabled_extension["enabled"] is False
        assert disabled_connector["enabled"] is False
        assert disabled_connector["status"] == "disabled"

        list_response = await client.get("/api/extensions")
        assert list_response.status_code == 200
        extensions = {item["id"]: item for item in list_response.json()["extensions"]}
        workspace_extension = extensions["seraph.calendar-observer"]
        bundled_extension = extensions["seraph.core-observer-sources"]

        workspace_observer = next(
            item
            for item in workspace_extension["contributions"]
            if item["type"] == "observer_definitions" and item["source_type"] == "calendar"
        )
        bundled_observer = next(
            item
            for item in bundled_extension["contributions"]
            if item["type"] == "observer_definitions" and item["source_type"] == "calendar"
        )
        assert workspace_observer["enabled"] is False
        assert workspace_observer["loaded"] is False
        assert workspace_observer["status"] == "disabled"
        assert bundled_observer["loaded"] is True
        assert bundled_observer["status"] == "active"

        observer_test = await client.post(
            "/api/extensions/seraph.calendar-observer/connectors/test",
            json={"reference": "observers/definitions/calendar.yaml"},
        )
        assert observer_test.status_code == 200
        assert observer_test.json()["status"] == "disabled"
        assert observer_test.json()["message"] == "Observer source is disabled in extension lifecycle state."

        enable_response = await client.post(
            "/api/extensions/seraph.calendar-observer/connectors/enabled",
            json={"reference": "observers/definitions/calendar.yaml", "enabled": True},
        )
        assert enable_response.status_code == 200
        enabled_extension = enable_response.json()["extension"]
        enabled_connector = enable_response.json()["connector"]
        assert enabled_extension["enabled"] is True
        assert enabled_connector["enabled"] is True
        assert enabled_connector["status"] == "active"


@pytest.mark.asyncio
async def test_workspace_observer_extension_overrides_bundled_source_of_same_type(client, extension_runtime, tmp_path):
    package_dir = _write_observer_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        list_response = await client.get("/api/extensions")
        assert list_response.status_code == 200
        extensions = {item["id"]: item for item in list_response.json()["extensions"]}

        workspace_extension = extensions["seraph.calendar-observer"]
        bundled_extension = extensions["seraph.core-observer-sources"]

        workspace_observer = next(
            item
            for item in workspace_extension["contributions"]
            if item["type"] == "observer_definitions" and item["source_type"] == "calendar"
        )
        bundled_observer = next(
            item
            for item in bundled_extension["contributions"]
            if item["type"] == "observer_definitions" and item["source_type"] == "calendar"
        )

        assert workspace_observer["loaded"] is True
        assert workspace_observer["status"] == "active"
        assert bundled_observer["loaded"] is False
        assert bundled_observer["status"] == "overridden"


@pytest.mark.asyncio
async def test_invalid_observer_definition_surfaces_invalid_status_in_extension_payload(client, extension_runtime):
    package_dir = _write_invalid_observer_extension(extension_runtime / "extensions")

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ):
        list_response = await client.get("/api/extensions")
        assert list_response.status_code == 200
        extensions = {item["id"]: item for item in list_response.json()["extensions"]}

    invalid_extension = extensions["seraph.invalid-observer"]
    observer = next(item for item in invalid_extension["contributions"] if item["type"] == "observer_definitions")
    assert observer["loaded"] is False
    assert observer["status"] == "invalid"
    assert invalid_extension["doctor_ok"] is False


@pytest.mark.asyncio
async def test_workspace_channel_adapter_overrides_bundled_transport(client, extension_runtime, tmp_path):
    package_dir = _write_channel_adapter_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        list_response = await client.get("/api/extensions")
        assert list_response.status_code == 200
        extensions = {item["id"]: item for item in list_response.json()["extensions"]}

    workspace_extension = extensions["seraph.native-channel"]
    bundled_extension = extensions["seraph.core-channel-adapters"]

    workspace_adapter = next(
        item
        for item in workspace_extension["contributions"]
        if item["type"] == "channel_adapters" and item["transport"] == "native_notification"
    )
    bundled_adapter = next(
        item
        for item in bundled_extension["contributions"]
        if item["type"] == "channel_adapters" and item["transport"] == "native_notification"
    )

    assert workspace_adapter["loaded"] is True
    assert workspace_adapter["status"] == "degraded"
    assert bundled_adapter["loaded"] is False
    assert bundled_adapter["status"] == "overridden"


@pytest.mark.asyncio
async def test_channel_adapter_toggle_updates_extension_and_runtime_selection(client, extension_runtime, tmp_path):
    package_dir = _write_channel_adapter_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        disable_response = await client.post(
            "/api/extensions/seraph.native-channel/connectors/enabled",
            json={"reference": "channels/native.yaml", "enabled": False},
        )
        assert disable_response.status_code == 200
        disabled_extension = disable_response.json()["extension"]
        disabled_connector = disable_response.json()["connector"]
        assert disabled_extension["enabled"] is False
        assert disabled_connector["enabled"] is False
        assert disabled_connector["status"] == "disabled"

        list_response = await client.get("/api/extensions")
        assert list_response.status_code == 200
        extensions = {item["id"]: item for item in list_response.json()["extensions"]}
        workspace_extension = extensions["seraph.native-channel"]
        bundled_extension = extensions["seraph.core-channel-adapters"]

        workspace_adapter = next(
            item
            for item in workspace_extension["contributions"]
            if item["type"] == "channel_adapters" and item["transport"] == "native_notification"
        )
        bundled_adapter = next(
            item
            for item in bundled_extension["contributions"]
            if item["type"] == "channel_adapters" and item["transport"] == "native_notification"
        )
        assert workspace_adapter["enabled"] is False
        assert workspace_adapter["loaded"] is False
        assert workspace_adapter["status"] == "disabled"
        assert bundled_adapter["loaded"] is True
        assert bundled_adapter["status"] == "degraded"

        channel_test = await client.post(
            "/api/extensions/seraph.native-channel/connectors/test",
            json={"reference": "channels/native.yaml"},
        )
        assert channel_test.status_code == 200
        assert channel_test.json()["status"] == "disabled"
        assert channel_test.json()["message"] == "Channel adapter is disabled in extension lifecycle state."

        enable_response = await client.post(
            "/api/extensions/seraph.native-channel/connectors/enabled",
            json={"reference": "channels/native.yaml", "enabled": True},
        )
        assert enable_response.status_code == 200
        enabled_extension = enable_response.json()["extension"]
        enabled_connector = enable_response.json()["connector"]
        assert enabled_extension["enabled"] is True
        assert enabled_connector["enabled"] is True
        assert enabled_connector["status"] == "degraded"


@pytest.mark.asyncio
async def test_channel_adapter_package_toggle_updates_runtime_selection(client, extension_runtime, tmp_path):
    package_dir = _write_channel_adapter_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        disable_response = await client.post("/api/extensions/seraph.native-channel/disable")
        assert disable_response.status_code == 200
        disabled_extension = disable_response.json()["extension"]
        disabled_adapter = next(
            item for item in disabled_extension["contributions"] if item["type"] == "channel_adapters"
        )
        assert disabled_extension["enabled"] is False
        assert disabled_adapter["enabled"] is False
        assert disabled_adapter["status"] == "disabled"

        list_response = await client.get("/api/extensions")
        assert list_response.status_code == 200
        extensions = {item["id"]: item for item in list_response.json()["extensions"]}
        workspace_extension = extensions["seraph.native-channel"]
        bundled_extension = extensions["seraph.core-channel-adapters"]

        workspace_adapter = next(
            item
            for item in workspace_extension["contributions"]
            if item["type"] == "channel_adapters" and item["transport"] == "native_notification"
        )
        bundled_adapter = next(
            item
            for item in bundled_extension["contributions"]
            if item["type"] == "channel_adapters" and item["transport"] == "native_notification"
        )
        assert workspace_adapter["loaded"] is False
        assert workspace_adapter["status"] == "disabled"
        assert bundled_adapter["loaded"] is True
        assert bundled_adapter["status"] == "degraded"

        enable_response = await client.post("/api/extensions/seraph.native-channel/enable")
        assert enable_response.status_code == 200
        enabled_extension = enable_response.json()["extension"]
        enabled_adapter = next(
            item for item in enabled_extension["contributions"] if item["type"] == "channel_adapters"
        )
        assert enabled_extension["enabled"] is True
        assert enabled_adapter["enabled"] is True
        assert enabled_adapter["status"] == "degraded"


@pytest.mark.asyncio
async def test_invalid_channel_adapter_surfaces_invalid_status_in_extension_payload(client, extension_runtime):
    _write_invalid_channel_adapter_extension(extension_runtime / "extensions")

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ):
        list_response = await client.get("/api/extensions")
        assert list_response.status_code == 200
        extensions = {item["id"]: item for item in list_response.json()["extensions"]}

    invalid_extension = extensions["seraph.invalid-channel"]
    adapter = next(item for item in invalid_extension["contributions"] if item["type"] == "channel_adapters")
    assert adapter["loaded"] is False
    assert adapter["status"] == "invalid"
    assert invalid_extension["doctor_ok"] is False


@pytest.mark.asyncio
async def test_invalid_planned_connectors_surface_invalid_status_in_extension_payload(client, extension_runtime):
    _write_invalid_planned_connector_extension(extension_runtime / "extensions")

    response = await client.get("/api/extensions")

    assert response.status_code == 200
    extensions = {item["id"]: item for item in response.json()["extensions"]}
    invalid_extension = extensions["seraph.invalid-planned"]
    connectors = {item["type"]: item for item in invalid_extension["contributions"]}

    assert connectors["automation_triggers"]["status"] == "invalid"
    assert connectors["automation_triggers"]["health"]["state"] == "invalid"
    assert connectors["node_adapters"]["status"] == "invalid"
    assert connectors["node_adapters"]["health"]["state"] == "invalid"
    assert invalid_extension["doctor_ok"] is False


@pytest.mark.asyncio
async def test_duplicate_automation_trigger_name_invalidates_all_colliding_definitions(client, extension_runtime):
    _write_duplicate_automation_extension(
        extension_runtime / "extensions",
        package_name="dup-automation-a",
        extension_id="seraph.dup-automation-a",
    )
    _write_duplicate_automation_extension(
        extension_runtime / "extensions",
        package_name="dup-automation-b",
        extension_id="seraph.dup-automation-b",
    )

    with (
        patch("src.api.extensions.settings.deployment_environment", "test"),
        patch("src.api.extensions.settings.operator_auth_allow_unauthenticated_tests", True),
        patch("src.api.extensions.settings.operator_auth_secret", ""),
        patch("src.api.extensions.settings.operator_auth_secret_hash", ""),
    ):
        responses = [
            await client.get("/api/extensions/seraph.dup-automation-a"),
            await client.get("/api/extensions/seraph.dup-automation-b"),
        ]

    for response in responses:
        assert response.status_code == 200
        extension = response.json()["extension"]
        trigger = next(item for item in extension["contributions"] if item["type"] == "automation_triggers")
        assert trigger["status"] == "invalid"
        assert trigger["health"]["state"] == "invalid"
        assert "conflicts with" in trigger["health"]["summary"]
        assert any(error["phase"] == "duplicate-automation_trigger-name" for error in extension["load_errors"])


@pytest.mark.asyncio
async def test_channel_routing_defaults_surface_active_adapters(client, extension_runtime):
    with (
        patch("src.observer.manager.context_manager.is_daemon_connected", return_value=False),
        patch("src.scheduler.connection_manager.ws_manager._connections", set()),
    ):
        response = await client.get("/api/extensions/channel-routing")

    assert response.status_code == 200
    payload = response.json()
    bindings = {item["route"]: item for item in payload["bindings"]}
    transport_statuses = {item["transport"]: item for item in payload["transport_statuses"]}
    route_statuses = {item["route"]: item for item in payload["route_statuses"]}

    assert payload["supported_transports"] == ["websocket", "native_notification", "telegram"]
    assert payload["active_transports"] == ["native_notification", "websocket"]
    assert {item["transport"] for item in payload["active_adapters"]} == {
        "websocket",
        "native_notification",
    }
    assert bindings["live_delivery"]["primary_transport"] == "websocket"
    assert bindings["live_delivery"]["fallback_transport"] == "native_notification"
    assert bindings["alert_delivery"]["primary_transport"] == "native_notification"
    assert transport_statuses["websocket"]["status"] == "waiting_for_browser"
    assert transport_statuses["native_notification"]["status"] == "daemon_offline"
    assert route_statuses["live_delivery"]["status"] == "unavailable"
    assert route_statuses["live_delivery"]["failure_reason"] == "waiting_for_browser+daemon_offline"


@pytest.mark.asyncio
async def test_channel_routing_runtime_status_tolerates_non_scalar_mock_state(client, extension_runtime):
    mock_ws_manager = MagicMock()
    mock_ws_manager.active_count = MagicMock()

    with (
        patch("src.observer.manager.context_manager.is_daemon_connected", return_value=MagicMock()),
        patch("src.scheduler.connection_manager.ws_manager", mock_ws_manager),
    ):
        response = await client.get("/api/extensions/channel-routing")

    assert response.status_code == 200
    payload = response.json()
    transport_statuses = {item["transport"]: item for item in payload["transport_statuses"]}
    route_statuses = {item["route"]: item for item in payload["route_statuses"]}

    assert transport_statuses["websocket"]["status"] == "waiting_for_browser"
    assert transport_statuses["native_notification"]["status"] == "daemon_offline"
    assert route_statuses["live_delivery"]["status"] == "unavailable"
    assert route_statuses["live_delivery"]["failure_reason"] == "waiting_for_browser+daemon_offline"


@pytest.mark.asyncio
async def test_channel_routing_defaults_to_builtin_transports_when_no_channel_adapters_are_active(client, extension_runtime):
    snapshot = MagicMock()
    snapshot.list_contributions.return_value = [MagicMock()]
    registry_instance = MagicMock()
    registry_instance.snapshot.return_value = snapshot

    with (
        patch("src.api.extensions.ExtensionRegistry", return_value=registry_instance),
        patch("src.api.extensions.select_active_channel_adapters", return_value=[]),
    ):
        response = await client.get("/api/extensions/channel-routing")

    assert response.status_code == 200
    payload = response.json()
    assert payload["active_transports"] == ["native_notification", "websocket"]
    assert {item["transport"] for item in payload["active_adapters"]} == {
        "websocket",
        "native_notification",
    }


@pytest.mark.asyncio
async def test_channel_routing_keeps_builtin_transport_for_unclaimed_route(client, extension_runtime):
    snapshot = MagicMock()
    snapshot.list_contributions.return_value = [MagicMock()]
    registry_instance = MagicMock()
    registry_instance.snapshot.return_value = snapshot

    with (
        patch("src.api.extensions.ExtensionRegistry", return_value=registry_instance),
        patch(
            "src.api.extensions.select_active_channel_adapters",
            return_value=[
                type(
                    "Adapter",
                    (),
                    {
                        "extension_id": "seraph.custom-native",
                        "name": "custom-native",
                        "transport": "native_notification",
                        "reference": "channels/native.yaml",
                    },
                )()
            ],
        ),
    ):
        response = await client.get("/api/extensions/channel-routing")

    assert response.status_code == 200
    payload = response.json()
    assert payload["active_transports"] == ["native_notification", "websocket"]
    assert {item["transport"] for item in payload["active_adapters"]} == {
        "websocket",
        "native_notification",
    }
    websocket_adapter = next(item for item in payload["active_adapters"] if item["transport"] == "websocket")
    assert websocket_adapter["extension_id"] == "seraph.builtin-channel-adapters"


@pytest.mark.asyncio
async def test_channel_routing_update_persists_custom_bindings(client, extension_runtime):
    with patch("src.api.extensions.log_integration_event", AsyncMock()):
        update_response = await client.put(
            "/api/extensions/channel-routing",
            json={
                "bindings": {
                    "live_delivery": {
                        "primary_transport": "native_notification",
                        "fallback_transport": "websocket",
                    },
                    "bundle_delivery": {
                        "primary_transport": "native_notification",
                    },
                }
            },
        )

    assert update_response.status_code == 200
    updated = {item["route"]: item for item in update_response.json()["bindings"]}
    assert updated["live_delivery"]["primary_transport"] == "native_notification"
    assert updated["live_delivery"]["fallback_transport"] == "websocket"
    assert updated["bundle_delivery"]["primary_transport"] == "native_notification"
    assert updated["bundle_delivery"]["fallback_transport"] is None

    reread_response = await client.get("/api/extensions/channel-routing")
    assert reread_response.status_code == 200
    reread = {item["route"]: item for item in reread_response.json()["bindings"]}
    assert reread["live_delivery"]["primary_transport"] == "native_notification"
    assert reread["bundle_delivery"]["primary_transport"] == "native_notification"


@pytest.mark.asyncio
async def test_channel_routing_update_rejects_unknown_routes_and_transports(client, extension_runtime):
    with patch("src.api.extensions.log_integration_event", AsyncMock()):
        invalid_route = await client.put(
            "/api/extensions/channel-routing",
            json={"bindings": {"unknown_route": {"primary_transport": "websocket"}}},
        )
        invalid_transport = await client.put(
            "/api/extensions/channel-routing",
            json={"bindings": {"live_delivery": {"primary_transport": "email"}}},
        )

    assert invalid_route.status_code == 422
    assert "Unknown channel route" in invalid_route.json()["detail"]
    assert invalid_transport.status_code == 422
    assert "Unsupported channel route transport" in invalid_transport.json()["detail"]


@pytest.mark.asyncio
async def test_extension_connector_test_endpoint_returns_observer_and_channel_health(client, extension_runtime, tmp_path):
    observer_package = _write_observer_extension(tmp_path)
    channel_package = _write_channel_adapter_extension(tmp_path)

    with patch(
        "src.extensions.lifecycle.get_base_tools_and_active_skills",
        return_value=([SimpleNamespace(name="read_file")], [], "approval"),
    ), patch(
        "src.api.extensions.log_integration_event",
        AsyncMock(),
    ):
        observer_install = await client.post("/api/extensions/install", json={"path": str(observer_package)})
        assert observer_install.status_code == 201
        channel_install = await client.post("/api/extensions/install", json={"path": str(channel_package)})
        assert channel_install.status_code == 201

        observer_test = await client.post(
            "/api/extensions/seraph.calendar-observer/connectors/test",
            json={"reference": "observers/definitions/calendar.yaml"},
        )
        assert observer_test.status_code == 200
        assert observer_test.json()["status"] == "ready"
        assert observer_test.json()["message"] == "Observer source is active in the runtime selection."
        assert observer_test.json()["health"]["supports_test"] is True

        channel_test = await client.post(
            "/api/extensions/seraph.native-channel/connectors/test",
            json={"reference": "channels/native.yaml"},
        )
        assert channel_test.status_code == 200
        assert channel_test.json()["status"] == "degraded"
        assert channel_test.json()["message"] == "Channel adapter owns the transport, but the native daemon is offline."
        assert channel_test.json()["health"]["supports_test"] is True
        assert channel_test.json()["health"]["supports_enable"] is True
        assert channel_test.json()["health"]["connected"] is False


@pytest.mark.asyncio
async def test_workspace_extension_exposes_studio_files_and_source_endpoints(client, extension_runtime, tmp_path):
    package_dir = _write_installable_extension(tmp_path)

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="read_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        detail_response = await client.get("/api/extensions/seraph.test-installable")
        assert detail_response.status_code == 200
        extension = detail_response.json()["extension"]
        studio_files = extension["studio_files"]
        references = [item["reference"] for item in studio_files]
        assert references[:3] == ["manifest.yaml", "skills/local-skill.md", "workflows/local-workflow.md"]
        assert any(item["reference"] == "runbooks/local-runbook.yaml" for item in studio_files)
        assert any(item["reference"] == "starter-packs/local-pack.json" for item in studio_files)

        source_response = await client.get(
            "/api/extensions/seraph.test-installable/source",
            params={"reference": "skills/local-skill.md"},
        )
        assert source_response.status_code == 200
        source_payload = source_response.json()
        assert source_payload["editable"] is True
        assert source_payload["validation"]["skill"]["name"] == "local-skill"


@pytest.mark.asyncio
async def test_workspace_extension_source_save_updates_package_members(client, extension_runtime, tmp_path):
    package_dir = _write_installable_extension(tmp_path)

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="read_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        save_response = await client.post(
            "/api/extensions/seraph.test-installable/source",
            json={
                "reference": "workflows/local-workflow.md",
                "content": (
                    "---\n"
                    "name: local-workflow\n"
                    "description: Updated installable workflow\n"
                    "requires:\n"
                    "  tools: [read_file]\n"
                    "steps:\n"
                    "  - id: inspect\n"
                    "    tool: read_file\n"
                    "    arguments:\n"
                    "      file_path: notes/updated.md\n"
                    "---\n\n"
                    "Use the updated workflow.\n"
                ),
            },
        )
        assert save_response.status_code == 200
        payload = save_response.json()
        assert payload["validation"]["workflow"]["name"] == "local-workflow"
        assert workflow_manager.get_workflow("local-workflow") is not None

        manifest_response = await client.post(
            "/api/extensions/seraph.test-installable/source",
            json={
                "reference": "manifest.yaml",
                "content": (
                    "id: seraph.test-installable\n"
                    "version: 2026.3.22\n"
                    "display_name: Test Installable Updated\n"
                    "kind: capability-pack\n"
                    "compatibility:\n"
                    "  seraph: \">=2026.4.11\"\n"
                    "publisher:\n"
                    "  name: Seraph\n"
                    "trust: local\n"
                    "summary: Updated installable package.\n"
                    "contributes:\n"
                    "  skills:\n"
                    "    - skills/local-skill.md\n"
                    "  workflows:\n"
                    "    - workflows/local-workflow.md\n"
                    "  runbooks:\n"
                    "    - runbooks/local-runbook.yaml\n"
                    "  starter_packs:\n"
                    "    - starter-packs/local-pack.json\n"
                    "permissions:\n"
                    "  tools: [read_file]\n"
                    "  execution_boundaries: [workspace_read]\n"
                    "  data_access: [workspace_files]\n"
                    "  audit_events: [filesystem_read]\n"
                    "  network: false\n"
                ),
            },
        )
        assert manifest_response.status_code == 200
        manifest_payload = manifest_response.json()
        assert manifest_payload["extension"]["display_name"] == "Test Installable Updated"
        assert manifest_payload["validation"]["manifest"]["version"] == "2026.3.22"


@pytest.mark.asyncio
async def test_high_risk_extension_source_save_requires_lifecycle_approval(client, extension_runtime, tmp_path):
    package_dir = _write_high_risk_extension(tmp_path)

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="write_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 409
        install_approval_id = install_response.json()["detail"]["approval_id"]

        approve_install = await client.post(f"/api/approvals/{install_approval_id}/approve")
        assert approve_install.status_code == 200

        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        save_response = await client.post(
            "/api/extensions/seraph.high-risk-pack/source",
            json={
                "reference": "workflows/write-note.md",
                "content": (
                    "---\n"
                    "name: write-note\n"
                    "description: Updated high-risk workflow\n"
                    "requires:\n"
                    "  tools: [write_file]\n"
                    "steps:\n"
                    "  - id: save\n"
                    "    tool: write_file\n"
                    "    arguments:\n"
                    "      file_path: notes/high-risk-updated.md\n"
                    "      content: updated\n"
                    "---\n\n"
                    "Write an updated note.\n"
                ),
            },
        )
        assert save_response.status_code == 409
        approval_detail = save_response.json()["detail"]
        assert approval_detail["type"] == "approval_required"
        assert approval_detail["approval_scope"]["target"]["reference"] == "workflows/write-note.md"
        assert approval_detail["approval_scope"]["source_scope"]["reference"] == "workflows/write-note.md"
        assert approval_detail["approval_scope"]["source_scope"]["requested_content_hash"]
        assert approval_detail["approval_scope"]["source_scope"]["current_content_hash"]
        assert (
            approval_detail["approval_scope"]["source_scope"]["requested_content_hash"]
            != approval_detail["approval_scope"]["source_scope"]["current_content_hash"]
        )

        approve_save = await client.post(f"/api/approvals/{approval_detail['approval_id']}/approve")
        assert approve_save.status_code == 200

        save_response = await client.post(
            "/api/extensions/seraph.high-risk-pack/source",
            json={
                "reference": "workflows/write-note.md",
                "content": (
                    "---\n"
                    "name: write-note\n"
                    "description: Updated high-risk workflow\n"
                    "requires:\n"
                    "  tools: [write_file]\n"
                    "steps:\n"
                    "  - id: save\n"
                    "    tool: write_file\n"
                    "    arguments:\n"
                    "      file_path: notes/high-risk-updated.md\n"
                    "      content: updated\n"
                    "---\n\n"
                    "Write an updated note.\n"
                ),
            },
        )
        assert save_response.status_code == 200
        assert save_response.json()["validation"]["workflow"]["name"] == "write-note"


@pytest.mark.asyncio
async def test_high_risk_extension_source_save_requires_new_approval_if_package_changes(client, extension_runtime, tmp_path):
    package_dir = _write_high_risk_extension(tmp_path)

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="write_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 409
        install_approval_id = install_response.json()["detail"]["approval_id"]

        approve_install = await client.post(f"/api/approvals/{install_approval_id}/approve")
        assert approve_install.status_code == 200

        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        first_save = await client.post(
            "/api/extensions/seraph.high-risk-pack/source",
            json={
                "reference": "workflows/write-note.md",
                "content": (
                    "---\n"
                    "name: write-note\n"
                    "description: Updated high-risk workflow\n"
                    "requires:\n"
                    "  tools: [write_file]\n"
                    "steps:\n"
                    "  - id: save\n"
                    "    tool: write_file\n"
                    "    arguments:\n"
                    "      file_path: notes/high-risk-updated.md\n"
                    "      content: updated\n"
                    "---\n\n"
                    "Write an updated note.\n"
                ),
            },
        )
        assert first_save.status_code == 409
        first_approval_id = first_save.json()["detail"]["approval_id"]

        approve_save = await client.post(f"/api/approvals/{first_approval_id}/approve")
        assert approve_save.status_code == 200

        installed_root = extension_runtime / "extensions" / "seraph-high-risk-pack"
        (installed_root / "workflows" / "write-note.md").write_text(
            "---\n"
            "name: write-note\n"
            "description: Drifted high-risk workflow\n"
            "requires:\n"
            "  tools: [write_file]\n"
            "steps:\n"
            "  - id: save\n"
            "    tool: write_file\n"
            "    arguments:\n"
            "      file_path: notes/high-risk-drifted.md\n"
            "      content: drifted\n"
            "---\n\n"
            "Write a drifted note.\n",
            encoding="utf-8",
        )

        second_save = await client.post(
            "/api/extensions/seraph.high-risk-pack/source",
            json={
                "reference": "workflows/write-note.md",
                "content": (
                    "---\n"
                    "name: write-note\n"
                    "description: Updated high-risk workflow again\n"
                    "requires:\n"
                    "  tools: [write_file]\n"
                    "steps:\n"
                    "  - id: save\n"
                    "    tool: write_file\n"
                    "    arguments:\n"
                    "      file_path: notes/high-risk-updated-again.md\n"
                    "      content: updated-again\n"
                    "---\n\n"
                    "Write another updated note.\n"
                ),
            },
        )
        assert second_save.status_code == 409
        second_approval_id = second_save.json()["detail"]["approval_id"]
        assert second_approval_id != first_approval_id


@pytest.mark.asyncio
async def test_high_risk_source_save_requires_new_approval_if_requested_content_changes(client, extension_runtime, tmp_path):
    package_dir = _write_high_risk_extension(tmp_path)

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="write_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 409
        install_approval_id = install_response.json()["detail"]["approval_id"]

        approve_install = await client.post(f"/api/approvals/{install_approval_id}/approve")
        assert approve_install.status_code == 200

        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        first_save = await client.post(
            "/api/extensions/seraph.high-risk-pack/source",
            json={
                "reference": "workflows/write-note.md",
                "content": (
                    "---\n"
                    "name: write-note\n"
                    "description: Updated high-risk workflow\n"
                    "requires:\n"
                    "  tools: [write_file]\n"
                    "steps:\n"
                    "  - id: save\n"
                    "    tool: write_file\n"
                    "    arguments:\n"
                    "      file_path: notes/high-risk-updated.md\n"
                    "      content: updated\n"
                    "---\n\n"
                    "Write an updated note.\n"
                ),
            },
        )
        assert first_save.status_code == 409
        first_detail = first_save.json()["detail"]

        approve_save = await client.post(f"/api/approvals/{first_detail['approval_id']}/approve")
        assert approve_save.status_code == 200

        second_save = await client.post(
            "/api/extensions/seraph.high-risk-pack/source",
            json={
                "reference": "workflows/write-note.md",
                "content": (
                    "---\n"
                    "name: write-note\n"
                    "description: Alternate high-risk workflow\n"
                    "requires:\n"
                    "  tools: [write_file]\n"
                    "steps:\n"
                    "  - id: save\n"
                    "    tool: write_file\n"
                    "    arguments:\n"
                    "      file_path: notes/high-risk-alt.md\n"
                    "      content: alternate\n"
                    "---\n\n"
                    "Write an alternate note.\n"
                ),
            },
        )
        assert second_save.status_code == 409
        second_detail = second_save.json()["detail"]
        assert second_detail["approval_id"] != first_detail["approval_id"]
        assert (
            second_detail["approval_scope"]["source_scope"]["current_content_hash"]
            == first_detail["approval_scope"]["source_scope"]["current_content_hash"]
        )
        assert (
            second_detail["approval_scope"]["source_scope"]["requested_content_hash"]
            != first_detail["approval_scope"]["source_scope"]["requested_content_hash"]
        )


@pytest.mark.asyncio
async def test_manifest_source_save_rejects_unloadable_package_updates(client, extension_runtime, tmp_path):
    package_dir = _write_installable_extension(tmp_path)

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="read_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        installed_root = extension_runtime / "extensions" / "seraph-test-installable"
        original_manifest = (installed_root / "manifest.yaml").read_text(encoding="utf-8")

        response = await client.post(
            "/api/extensions/seraph.test-installable/source",
            json={
                "reference": "manifest.yaml",
                "content": (
                    "id: seraph.test-installable\n"
                    "version: 2026.3.22\n"
                    "display_name: Broken Installable\n"
                    "kind: capability-pack\n"
                    "compatibility:\n"
                    "  seraph: \">=9999.1.1\"\n"
                    "publisher:\n"
                    "  name: Seraph\n"
                    "trust: local\n"
                    "contributes:\n"
                    "  skills:\n"
                    "    - skills/local-skill.md\n"
                    "permissions:\n"
                    "  tools: [read_file]\n"
                    "  execution_boundaries: [workspace_read]\n"
                    "  data_access: [workspace_files]\n"
                    "  audit_events: [filesystem_read]\n"
                    "  network: false\n"
                ),
            },
        )

        assert response.status_code == 422
        assert "invalid" in response.json()["detail"]
        assert (installed_root / "manifest.yaml").read_text(encoding="utf-8") == original_manifest


@pytest.mark.asyncio
async def test_manifest_source_save_validates_manifest_yml_aliases(client, extension_runtime, tmp_path):
    package_dir = _write_installable_extension(tmp_path)
    manifest_yaml = package_dir / "manifest.yaml"
    manifest_yml = package_dir / "manifest.yml"
    manifest_yml.write_text(manifest_yaml.read_text(encoding="utf-8"), encoding="utf-8")
    manifest_yaml.unlink()

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="read_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        installed_root = extension_runtime / "extensions" / "seraph-test-installable"
        original_manifest = (installed_root / "manifest.yml").read_text(encoding="utf-8")

        response = await client.post(
            "/api/extensions/seraph.test-installable/source",
            json={
                "reference": "manifest.yaml",
                "content": (
                    "id: seraph.test-installable\n"
                    "version: 2026.3.22\n"
                    "display_name: Broken Installable\n"
                    "kind: capability-pack\n"
                    "compatibility:\n"
                    "  seraph: \">=9999.1.1\"\n"
                    "publisher:\n"
                    "  name: Seraph\n"
                    "trust: local\n"
                    "contributes:\n"
                    "  skills:\n"
                    "    - skills/local-skill.md\n"
                    "permissions:\n"
                    "  tools: [read_file]\n"
                    "  execution_boundaries: [workspace_read]\n"
                    "  data_access: [workspace_files]\n"
                    "  audit_events: [filesystem_read]\n"
                    "  network: false\n"
                ),
            },
        )

        assert response.status_code == 422
        assert "invalid" in response.json()["detail"]
        assert (installed_root / "manifest.yml").read_text(encoding="utf-8") == original_manifest


@pytest.mark.asyncio
async def test_broken_workspace_manifest_can_be_loaded_and_repaired_via_source_api(client, extension_runtime, tmp_path):
    package_dir = _write_installable_extension(tmp_path)

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="read_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        installed_root = extension_runtime / "extensions" / "seraph-test-installable"
        broken_manifest = "id: seraph.test-installable\nversion:\n  - [broken\n"
        (installed_root / "manifest.yaml").write_text(broken_manifest, encoding="utf-8")

        source_response = await client.get(
            "/api/extensions/seraph.test-installable/source",
            params={"reference": "manifest.yaml"},
        )
        assert source_response.status_code == 200
        source_payload = source_response.json()
        assert source_payload["content"] == broken_manifest
        assert source_payload["validation"]["valid"] is False

        repair_response = await client.post(
            "/api/extensions/seraph.test-installable/source",
            json={
                "reference": "manifest.yaml",
                "content": (
                    "id: seraph.test-installable\n"
                    "version: 2026.3.22\n"
                    "display_name: Repaired Installable\n"
                    "kind: capability-pack\n"
                    "compatibility:\n"
                    "  seraph: \">=2026.4.11\"\n"
                    "publisher:\n"
                    "  name: Seraph\n"
                    "trust: local\n"
                    "contributes:\n"
                    "  skills:\n"
                    "    - skills/local-skill.md\n"
                    "  workflows:\n"
                    "    - workflows/local-workflow.md\n"
                    "  runbooks:\n"
                    "    - runbooks/local-runbook.yaml\n"
                    "  starter_packs:\n"
                    "    - starter-packs/local-pack.json\n"
                    "permissions:\n"
                    "  tools: [read_file]\n"
                    "  execution_boundaries: [workspace_read]\n"
                    "  data_access: [workspace_files]\n"
                    "  audit_events: [filesystem_read]\n"
                    "  network: false\n"
                ),
            },
        )
        assert repair_response.status_code == 200
        repair_payload = repair_response.json()
        assert repair_payload["validation"]["valid"] is True
        assert repair_payload["extension"]["display_name"] == "Repaired Installable"


@pytest.mark.asyncio
async def test_workflow_source_save_rejects_cross_reference_breakage(client, extension_runtime, tmp_path):
    package_dir = _write_installable_extension(tmp_path)

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="read_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        response = await client.post(
            "/api/extensions/seraph.test-installable/source",
            json={
                "reference": "workflows/local-workflow.md",
                "content": (
                    "---\n"
                    "name: local-workflow-updated\n"
                    "description: Updated installable workflow\n"
                    "requires:\n"
                    "  tools: [read_file]\n"
                    "steps:\n"
                    "  - id: inspect\n"
                    "    tool: read_file\n"
                    "    arguments:\n"
                    "      file_path: notes/updated.md\n"
                    "---\n\n"
                    "Use the updated workflow.\n"
                ),
            },
        )

        assert response.status_code == 422
        assert "unknown workflow" in response.json()["detail"]
        assert workflow_manager.get_workflow("local-workflow-updated") is None
        assert workflow_manager.get_workflow("local-workflow") is not None


@pytest.mark.asyncio
async def test_skill_source_save_rejects_workflow_reference_breakage(client, extension_runtime, tmp_path):
    package_dir = _write_installable_extension(tmp_path)
    (package_dir / "workflows" / "local-workflow.md").write_text(
        "---\n"
        "name: local-workflow\n"
        "description: Local installable workflow\n"
        "requires:\n"
        "  tools: [read_file]\n"
        "  skills: [local-skill]\n"
        "steps:\n"
        "  - id: inspect\n"
        "    tool: read_file\n"
        "    arguments:\n"
        "      file_path: notes/test.md\n"
        "---\n\n"
        "Use the local workflow.\n",
        encoding="utf-8",
    )

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="read_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        response = await client.post(
            "/api/extensions/seraph.test-installable/source",
            json={
                "reference": "skills/local-skill.md",
                "content": (
                    "---\n"
                    "name: local-skill-updated\n"
                    "description: Local installable skill\n"
                    "requires:\n"
                    "  tools: []\n"
                    "user_invocable: true\n"
                    "---\n\n"
                    "Use the local skill.\n"
                ),
            },
        )

        assert response.status_code == 422
        assert "unknown skills" in response.json()["detail"]
        assert skill_manager.get_skill("local-skill-updated") is None
        assert skill_manager.get_skill("local-skill") is not None


@pytest.mark.asyncio
async def test_skill_source_save_rejects_external_reverse_dependencies(client, extension_runtime, tmp_path):
    package_dir = _write_installable_extension(tmp_path)
    (package_dir / "starter-packs" / "local-pack.json").write_text(
        "{\n"
        '  "name": "local-pack",\n'
        '  "label": "Local Pack",\n'
        '  "description": "Local pack without direct skill references.",\n'
        '  "skills": [],\n'
        '  "workflows": [],\n'
        '  "install_items": []\n'
        "}\n",
        encoding="utf-8",
    )

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="read_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        (extension_runtime / "workflows" / "external-dependent.md").write_text(
            "---\n"
            "name: external-dependent\n"
            "description: External workflow that depends on the packaged skill\n"
            "requires:\n"
            "  tools: [read_file]\n"
            "  skills: [local-skill]\n"
            "steps:\n"
            "  - id: inspect\n"
            "    tool: read_file\n"
            "    arguments:\n"
            "      file_path: notes/external.md\n"
            "---\n\n"
            "Use the external workflow.\n",
            encoding="utf-8",
        )
        workflow_manager.reload()

        response = await client.post(
            "/api/extensions/seraph.test-installable/source",
            json={
                "reference": "skills/local-skill.md",
                "content": (
                    "---\n"
                    "name: local-skill-updated\n"
                    "description: Local installable skill\n"
                    "requires:\n"
                    "  tools: []\n"
                    "user_invocable: true\n"
                    "---\n\n"
                    "Use the local skill.\n"
                ),
            },
        )

        assert response.status_code == 422
        assert "depends on skills removed" in response.json()["detail"]
        assert skill_manager.get_skill("local-skill-updated") is None
        assert skill_manager.get_skill("local-skill") is not None


@pytest.mark.asyncio
async def test_workflow_source_save_allows_cross_package_references(client, extension_runtime, tmp_path):
    (extension_runtime / "skills" / "external-skill.md").write_text(
        "---\n"
        "name: external-skill\n"
        "description: External skill\n"
        "requires:\n"
        "  tools: []\n"
        "user_invocable: true\n"
        "---\n\n"
        "Use the external skill.\n",
        encoding="utf-8",
    )
    (extension_runtime / "workflows" / "external-workflow.md").write_text(
        "---\n"
        "name: external-workflow\n"
        "description: External workflow\n"
        "requires:\n"
        "  tools: [read_file]\n"
        "steps:\n"
        "  - id: inspect\n"
        "    tool: read_file\n"
        "    arguments:\n"
        "      file_path: notes/external.md\n"
        "---\n\n"
        "Use the external workflow.\n",
        encoding="utf-8",
    )
    (extension_runtime / "starter-packs.json").write_text(
        "{\n"
        '  "packs": [\n'
        "    {\n"
        '      "name": "external-pack",\n'
        '      "label": "External Pack",\n'
        '      "description": "Shared external pack.",\n'
        '      "skills": ["external-skill"],\n'
        '      "workflows": ["external-workflow"],\n'
        '      "install_items": []\n'
        "    }\n"
        "  ]\n"
        "}\n",
        encoding="utf-8",
    )
    manifest_roots = default_manifest_roots_for_workspace(str(extension_runtime))
    skill_manager.reload()
    workflow_manager.reload()
    starter_pack_manager.init(str(extension_runtime / "starter-packs.json"), manifest_roots=manifest_roots)

    package_dir = _write_installable_extension(tmp_path)
    (package_dir / "runbooks" / "local-runbook.yaml").write_text(
        "id: runbook:local-runbook\n"
        "title: Local Runbook\n"
        "summary: Run the external workflow.\n"
        "workflow: external-workflow\n",
        encoding="utf-8",
    )
    (package_dir / "starter-packs" / "local-pack.json").write_text(
        "{\n"
        '  "name": "local-pack",\n'
        '  "label": "Local Pack",\n'
        '  "description": "Enable shared external capability.",\n'
        '  "skills": ["external-skill"],\n'
        '  "workflows": ["external-workflow"],\n'
        '  "install_items": []\n'
        "}\n",
        encoding="utf-8",
    )

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="read_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        response = await client.post(
            "/api/extensions/seraph.test-installable/source",
            json={
                "reference": "workflows/local-workflow.md",
                "content": (
                    "---\n"
                    "name: local-workflow\n"
                    "description: Updated installable workflow\n"
                    "requires:\n"
                    "  tools: [read_file]\n"
                    "  skills: [external-skill]\n"
                    "steps:\n"
                    "  - id: inspect\n"
                    "    tool: read_file\n"
                    "    arguments:\n"
                    "      file_path: notes/updated.md\n"
                    "---\n\n"
                    "Use the updated workflow.\n"
                ),
            },
        )

        assert response.status_code == 200
        assert response.json()["validation"]["workflow"]["name"] == "local-workflow"


@pytest.mark.asyncio
async def test_high_risk_source_save_approval_is_scoped_to_each_target(client, extension_runtime, tmp_path):
    package_dir = _write_multi_high_risk_extension(tmp_path)

    with (
        patch(
            "src.extensions.lifecycle.get_base_tools_and_active_skills",
            return_value=([SimpleNamespace(name="write_file")], [], "approval"),
        ),
        patch("src.api.extensions.log_integration_event", AsyncMock()),
    ):
        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 409
        install_approval_id = install_response.json()["detail"]["approval_id"]

        approve_install = await client.post(f"/api/approvals/{install_approval_id}/approve")
        assert approve_install.status_code == 200

        install_response = await client.post("/api/extensions/install", json={"path": str(package_dir)})
        assert install_response.status_code == 201

        primary_save = await client.post(
            "/api/extensions/seraph.multi-high-risk-pack/source",
            json={
                "reference": "workflows/write-note-a.md",
                "content": (
                    "---\n"
                    "name: write-note-a\n"
                    "description: Updated high-risk workflow A\n"
                    "requires:\n"
                    "  tools: [write_file]\n"
                    "steps:\n"
                    "  - id: save\n"
                    "    tool: write_file\n"
                    "    arguments:\n"
                    "      file_path: notes/high-risk-a-updated.md\n"
                    "      content: updated-a\n"
                    "---\n\n"
                    "Write updated note A.\n"
                ),
            },
        )
        assert primary_save.status_code == 409
        primary_approval_id = primary_save.json()["detail"]["approval_id"]

        approve_primary = await client.post(f"/api/approvals/{primary_approval_id}/approve")
        assert approve_primary.status_code == 200

        primary_save = await client.post(
            "/api/extensions/seraph.multi-high-risk-pack/source",
            json={
                "reference": "workflows/write-note-a.md",
                "content": (
                    "---\n"
                    "name: write-note-a\n"
                    "description: Updated high-risk workflow A\n"
                    "requires:\n"
                    "  tools: [write_file]\n"
                    "steps:\n"
                    "  - id: save\n"
                    "    tool: write_file\n"
                    "    arguments:\n"
                    "      file_path: notes/high-risk-a-updated.md\n"
                    "      content: updated-a\n"
                    "---\n\n"
                    "Write updated note A.\n"
                ),
            },
        )
        assert primary_save.status_code == 200

        secondary_save = await client.post(
            "/api/extensions/seraph.multi-high-risk-pack/source",
            json={
                "reference": "workflows/write-note-b.md",
                "content": (
                    "---\n"
                    "name: write-note-b\n"
                    "description: Updated high-risk workflow B\n"
                    "requires:\n"
                    "  tools: [write_file]\n"
                    "steps:\n"
                    "  - id: save\n"
                    "    tool: write_file\n"
                    "    arguments:\n"
                    "      file_path: notes/high-risk-b-updated.md\n"
                    "      content: updated-b\n"
                    "---\n\n"
                    "Write updated note B.\n"
                ),
            },
        )
        assert secondary_save.status_code == 409
        secondary_approval_id = secondary_save.json()["detail"]["approval_id"]
        assert secondary_approval_id != primary_approval_id


@pytest.mark.asyncio
async def test_remove_bundled_extension_is_rejected(client, extension_runtime):
    with patch("src.api.extensions.log_integration_event", AsyncMock()):
        response = await client.delete("/api/extensions/seraph.core-capabilities")

    assert response.status_code == 409

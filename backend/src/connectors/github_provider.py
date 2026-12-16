"""The GitHub provider wrapper (#1553 M4): the connector-facing GitHub provider that
delegates to the existing GitHub owner functions. Wrap, do not rewrite.

The wrapper is a standalone provider class (lead decision 2b). It is NOT a
``ConnectorReader``/``ConnectorSender`` implementer and it is NOT reached through the
SDK's generic ``run_read``/``send_draft`` path: those are tied to ``ConnectorConnection``
(``store.load_row``), and the migration plan (line 61) forbids moving GitHub data into
``ConnectorConnection``.

**Why the wiring differs from Gmail/Calendar.** The Gmail and Calendar wrappers are
reached through the Cordis bound adapter (``connections.invokeBoundAdapter``), because
``mail_seam``/``calendar_seam`` list their operations in ``ADAPTER_OPERATIONS``. The
GitHub seam (``github_seam``, #1335) has **no** ``ADAPTER_OPERATIONS`` — ``bound_adapters``
resolves only ``(mail_seam, calendar_seam)`` — so GitHub is not reachable through the
bound-adapter mechanism at all. GitHub work is admitted through the capability seam's
``PROVIDER_ROLES`` entry points, which the operator cockpit reaches over the HTTP routes
(``github_activity``, ``project_source``, ``github_followthrough``). The wrapper therefore
sits at those work-admitting HTTP entry points: each gated route handler delegates through
it, and it delegates to the existing owner. The exempt routes (inspection, revoke, cancel,
reconcile, capacity close) admit no new work and are untouched.

**The service-class wrinkle.** The Gmail/Calendar owners are module-level functions
(``api.mail.read_bound_message``, ``api.calendar.read_consented_events``), so their wrappers
delegate with a module import. The GitHub owners are service-class methods
(``GitHubActivityService``, ``ProjectSourceService``, ``GitHubFollowthroughService``), and
the activity/project-source services are built per request by each module's own ``_service()``
factory (which tests patch). Every wrapper method therefore resolves the owner's service or
module singleton **at call time** (``github_activity._service()``, ``project_source._service()``,
``github_followthrough.github_followthrough_service``), so an existing monkeypatch of the
factory or singleton is always honoured and the wrapper adds no second source of truth.

F3 reconciliation (token/scope import): the wrapper does NOT mint a fresh SDK token and does
NOT call ``finish_connect``/PKCE. GitHub's token is the existing connection's (the
``GitHubFollowthroughConnection`` vault reference for source/publication; the operator's own
``gh`` login for activity, never in the vault). The manifest's declared scopes are capability
declarations; the connection owner's consent and exact-action checks — not the manifest — are
the authority. Token/identity handling stays with the connection owner, so the manifest egress
lists only the data-path hosts.

``consent_as_grant`` surfaces the existing ``GitHubFollowthroughConnection`` consent as a
connector grant; the connection row and its consent columns are unchanged and no vault key,
token or digest value leaves the backend.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

import json
from typing import Any, Literal

from .grants import grant_projection


class GitHubProvider:
    """The connector-facing GitHub provider; every method delegates to an existing owner."""

    connector_id = "github"

    # -- activity role: github_activity.GitHubActivityService (the operator's gh login) --

    async def check_gh_login(self, *, gh_entry_path: str | None = None) -> dict[str, Any]:
        """The permitted ``gh --version`` + ``GET /user`` login check; stores nothing."""
        from src.integrations import github_activity
        return await github_activity._service().check_gh_login(gh_entry_path=gh_entry_path)

    async def enable_source(self, *, owner_identity_id: str, enabled_principal_id: str, owner_session_id: str,
                            expected_revision: int, scope: Any, acknowledged: bool, expected_identity_id: int,
                            expected_gh_entry_path: str, allow_model_context: bool) -> dict[str, Any]:
        """Enable the GitHub activity source behind its consent row."""
        from src.integrations import github_activity
        return await github_activity._service().enable_source(
            owner_identity_id=owner_identity_id, enabled_principal_id=enabled_principal_id,
            owner_session_id=owner_session_id, expected_revision=expected_revision, scope=scope,
            acknowledged=acknowledged, expected_identity_id=expected_identity_id,
            expected_gh_entry_path=expected_gh_entry_path, allow_model_context=allow_model_context)

    async def collect_day(self, *, owner_identity_id: str, report_day: Any, tz: Any,
                          trigger: Literal["scheduled", "manual_report", "operator"],
                          requested_by: Any = None) -> dict[str, Any]:
        """One bounded activity collection for a report day."""
        from src.integrations import github_activity
        return await github_activity._service().collect_day(
            owner_identity_id=owner_identity_id, report_day=report_day, tz=tz, trigger=trigger,
            requested_by=requested_by)

    # -- source role: project_source.ProjectSourceService (the bounded issue/PR read) --

    async def sync(self, *, owner_principal_id: str, owner_session_id: str, scope: Any) -> dict[str, Any]:
        """One bounded, consented GitHub issue/PR source sync through the existing source control."""
        from src.integrations import project_source
        return await project_source._service().sync(
            owner_principal_id=owner_principal_id, owner_session_id=owner_session_id, scope=scope)

    async def prepare_response(self, *, owner_principal_id: str, owner_session_id: str, source_ref: Any,
                               kind: str, packet_id: str, body: str, idempotency_key: str) -> dict[str, Any]:
        """Prepare a blocker/review comment through the exact GitHub follow-through."""
        from src.integrations import project_source
        return await project_source._service().prepare_response(
            owner_principal_id=owner_principal_id, owner_session_id=owner_session_id, source_ref=source_ref,
            kind=kind, packet_id=packet_id, body=body, idempotency_key=idempotency_key)

    # -- publication role: github_followthrough.GitHubFollowthroughService (the writes) --

    async def prepare(self, *, owner_principal_id: str, owner_session_id: str,
                      external_mutation_granted: bool = False, request: Any) -> dict[str, Any]:
        """Admit one durable publication job; it pauses at its exact approval."""
        from src.extensions import github_followthrough
        return await github_followthrough.github_followthrough_service.prepare(
            owner_principal_id=owner_principal_id, owner_session_id=owner_session_id,
            external_mutation_granted=external_mutation_granted, request=request)

    async def execute(self, *, owner_principal_id: str, job_id: str, owner_session_id: str | None = None,
                      external_mutation_granted: bool = False) -> dict[str, Any]:
        """Run the seam-admitted, approval-consuming publication exactly once."""
        from src.extensions import github_followthrough
        return await github_followthrough.github_followthrough_service.execute(
            owner_principal_id=owner_principal_id, job_id=job_id, owner_session_id=owner_session_id,
            external_mutation_granted=external_mutation_granted)


github_provider = GitHubProvider()


def consent_as_grant(connection: Any) -> dict[str, Any]:
    """Surface one existing ``GitHubFollowthroughConnection`` consent as a connector grant.

    Projects the connection's consent into the grant shape: identifiers, the connection
    revision the consent governs, state, and the permitted publication actions (a capability
    declaration, not a secret). The grant is ``active`` until the consent is revoked. The
    vault ``vault_key``, any token and the ``consent_payload_digest`` are never included; no
    vault key, token, fingerprint or digest value leaves the backend and the connection row
    is unchanged.
    """
    return grant_projection(GitHubProvider.connector_id, grant_id=connection.consent_id,
                            connection_id=connection.id,
                            connection_revision=connection.consent_connection_revision,
                            state="revoked" if connection.consent_revoked_at is not None else "active",
                            permitted_actions=sorted(json.loads(connection.consent_actions_json or "[]")))


__all__ = ["GitHubProvider", "consent_as_grant", "github_provider"]

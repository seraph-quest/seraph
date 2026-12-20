"""M5 Forgejo connector provider wrapper (#1553, connector-SDK migration).

The connector-facing Forgejo provider. Every method is a thin delegation to the
existing owners — it wraps, never rewrites. Forgejo reaches the browser runtime
(``ForgejoTitleBrowser`` / ``ForgejoFormBrowser``) through ``forgejo_service.native``;
this wrapper sits at the three work-admitting HTTP entry points (``prepare`` /
``execute`` / ``approve``) and resolves the owner service at call time so the existing
tests' ``forgejo.forgejo_service`` patch is honoured — the same reach-into-``src.api``
pattern as ``gmail_provider`` reaching ``src.api.mail``.

The connection controls (``configure`` / ``revoke`` / ``read-consent`` /
``form-profiles``) and the inspection routes (``snapshot`` / ``output`` / ``cancel`` /
``recover``) admit nothing and are deliberately left on the existing service, exactly
like GitHub's exempt routes.

``consent_as_grant`` surfaces the existing ``ForgejoConnection`` read consent as a
connector grant without any secret: no ``vault_key``, no binding, no digest leaves the
backend, and the connection row is unchanged.
"""
from __future__ import annotations

from typing import Any

from .grants import grant_projection


class ForgejoProvider:
    """The connector-facing Forgejo provider; every method delegates to an existing owner."""

    connector_id = "forgejo"

    async def prepare(self, owner: Any, *, operation: str, fields: Any, request_key: str,
                      goal_id: Any, goal_revision: Any, expected_revision: Any,
                      preview_job_id: Any = None, preview_digest: Any = None,
                      original_binding: Any = None) -> dict[str, Any]:
        """Admit one durable Forgejo job (provision/preview/observe/title/form-*)."""
        from src.api import forgejo
        return await forgejo.forgejo_service.native.prepare(
            owner, operation=operation, fields=fields, request_key=request_key,
            goal_id=goal_id, goal_revision=goal_revision, expected_revision=expected_revision,
            preview_job_id=preview_job_id, preview_digest=preview_digest,
            original_binding=original_binding)

    async def execute(self, owner: Any, job_id: str, *, expected_revision: Any,
                      fencing_token: str) -> dict[str, Any]:
        """Run the seam-admitted Forgejo job exactly once through the browser runtime."""
        from src.api import forgejo
        return await forgejo.forgejo_service.native.execute(
            owner, job_id, expected_revision=expected_revision, fencing_token=fencing_token)

    async def approve(self, owner: Any, job_id: str, *, approval_id: str, decision: str,
                      exact_ack: bool) -> dict[str, Any]:
        """Consume one exact approval for the write journey (prepare -> approve -> execute)."""
        from src.api import forgejo
        return await forgejo.forgejo_service.native.approve(
            owner, job_id, approval_id=approval_id, decision=decision, exact_ack=exact_ack)


forgejo_provider = ForgejoProvider()


def consent_as_grant(connection: Any) -> dict[str, Any]:
    """Surface one existing ``ForgejoConnection`` read consent as a connector grant.

    Projects the connection's read consent into the grant shape: identifiers, the
    connection revision, the read-consent revision the grant governs, and whether the
    read consent is active. The grant is ``active`` while the connection is not revoked
    and a read consent has been granted. The vault ``credential_vault_key`` /
    ``session_vault_key``, the credential/session bindings and any digest are never
    included; no secret leaves the backend and the connection row is unchanged.
    """
    return grant_projection(ForgejoProvider.connector_id, grant_id=f"forgejo.read-consent.{connection.id}",
                            connection_id=connection.id, connection_revision=connection.revision,
                            state=("active" if connection.state != "revoked"
                                   and connection.read_consent_granted_at is not None else "revoked"),
                            read_consent_revision=connection.read_consent_revision)


__all__ = ["ForgejoProvider", "consent_as_grant", "forgejo_provider"]

"""The Gmail provider wrapper (#1553 M3): the connector-facing Gmail provider that
delegates to the existing Gmail owner functions. Wrap, do not rewrite.

The wrapper is a standalone provider class. The Cordis bound adapter
(``connections.invokeBoundAdapter``) speaks the owner vocabulary, so the wrapper
takes that vocabulary directly — it does not translate an SDK ``ReadContext`` or
``GrantSnapshot``. The SDK's generic ``run_read``/``send_draft`` are tied to
``ConnectorConnection`` (``store.load_row``), and the migration plan forbids moving
Gmail data into ``ConnectorConnection``, so the Gmail wrapper is reached through the
bound adapter, not the SDK's generic read/send path.

Its methods call the existing owners:

* ``read_message`` -> ``api.mail.read_bound_message`` (the durable Gmail source
  control: source consent, label scope, binding, the encrypted artifact).
* ``send_reviewed_reply`` -> ``mail_reply_runtime.execute``, run under the bound
  adapter's ``run_owned``, for a send the operator approved in the same request.

F3 reconciliation (token/scope import): the wrapper does NOT mint a fresh SDK token
(no ``finish_connect``/PKCE). The token is imported through the existing
``GoogleServiceConnection``, whose vault token carries the exact
``{readonly|send, openid, email}`` scopes that the owner's exact-scope check
(``gmail_send.scopes`` -> ``scope_not_exact``) validates. The manifest's declared
``[gmail.readonly, gmail.send]`` are the capability scopes, deliberately different
from the imported identity-bearing token's scopes; the owner's exact-scope check —
not the manifest — is the authority. Token/identity handling stays with the
connection owner, so the manifest egress lists only the data-path host.

``consent_as_grant`` surfaces an existing ``MailReadConsent`` as a connector grant;
the consent table itself is unchanged and no vault key, token or fingerprint leaves
the backend.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable

from .grants import grant_projection


class GmailMailProvider:
    """The connector-facing Gmail provider; every method delegates to an existing owner."""

    connector_id = "gmail"

    async def read_message(self, owner: Any, message_binding_id: str, body: Any, *,
                           outer_check: Callable[[], Awaitable[None]] | None = None,
                           seam_admitted: bool = False) -> dict[str, Any]:
        """One bounded, consented Gmail body read through the existing source control."""
        from src.api.mail import read_bound_message
        return await read_bound_message(owner, message_binding_id, body,
                                        outer_check=outer_check, seam_admitted=seam_admitted)

    async def send_reviewed_reply(self, operator: Any, reply_send_job_id: str, *,
                                  report: dict, seam_admitted: bool = False) -> Any:
        """The exact reviewed reply send through the existing mail-reply runtime."""
        from src.integrations import mail_reply_runtime as runtime
        return await runtime.execute(operator, reply_send_job_id, report=report, seam_admitted=seam_admitted)


gmail_mail_provider = GmailMailProvider()


def consent_as_grant(consent: Any) -> dict[str, Any]:
    """Surface one existing ``MailReadConsent`` as a connector grant.

    Projects the consent's read permission into the grant shape: identifiers,
    revisions, state, and the ``source_read_allowed`` permission flag (not a secret).
    The grant's ``revision`` is the consent's ``source_revision``, not the model's
    ``revision`` column. No vault key, token, fingerprint or digest value is
    included; the consent table is unchanged.
    """
    return grant_projection(GmailMailProvider.connector_id, grant_id=consent.consent_id,
                            connection_id=consent.connection_id,
                            connection_revision=consent.connection_revision, state=consent.state,
                            source_read_allowed=consent.source_read_allowed, revision=consent.source_revision)


__all__ = ["GmailMailProvider", "consent_as_grant", "gmail_mail_provider"]

"""The Calendar provider wrapper (#1553 M3): the connector-facing Calendar provider that
delegates to the existing Calendar owner functions. Wrap, do not rewrite.

The wrapper is a standalone provider class. The Cordis bound adapter
(``connections.invokeBoundAdapter``) speaks the owner vocabulary, so the wrapper
takes that vocabulary directly — it does not translate an SDK ``ReadContext`` or
``GrantSnapshot``. The SDK's generic ``run_read`` is tied to ``ConnectorConnection``
(``store.load_row``), and the migration plan forbids moving Calendar data into
``ConnectorConnection``, so the Calendar wrapper is reached through the bound
adapter, not the SDK's generic read path.

Its method calls the existing owner:

* ``read_events`` -> ``api.calendar.read_consented_events`` (the durable Calendar
  source control: consent, field mask, window, the encrypted event list).

The Calendar adapter only observes (``publish_selection=False``); it never publishes
``selected`` bindings, which ``/calendar/prep`` treats as operator authority.

F3 reconciliation (token/scope import): the wrapper does NOT mint a fresh SDK token
(no ``finish_connect``/PKCE). The token is imported through the existing
``GoogleServiceConnection`` (``calendar_readonly``), whose vault token carries the
exact ``https://www.googleapis.com/auth/calendar.readonly`` scope that the owner's
exact-scope check validates. The manifest's declared
``[calendar.readonly, calendar.events.owned]`` are the capability scopes,
deliberately different from the imported identity-bearing token's scopes; the
owner's exact-scope check — not the manifest — is the authority. Token/identity
handling stays with the connection owner, so the manifest egress lists only the
data-path host (``www.googleapis.com``).

``consent_as_grant`` surfaces an existing ``CalendarReadConsent`` as a connector
grant; the consent table itself is unchanged and no vault key, token, fingerprint,
encrypted ``calendar_id`` or digest value leaves the backend.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable

from .grants import grant_projection


class CalendarProvider:
    """The connector-facing Calendar provider; every method delegates to an existing owner."""

    connector_id = "google_calendar"

    async def read_events(self, owner: Any, *, connection_id: str, consent_id: str, max_events: int,
                          outer_check: Callable[[], Awaitable[None]] | None = None,
                          expected_consent_revision: int | None = None) -> dict[str, Any]:
        """One bounded, consented Calendar event-list read through the existing source control."""
        from src.api.calendar import read_consented_events
        return await read_consented_events(owner, connection_id=connection_id, consent_id=consent_id,
                                           max_events=max_events, publish_selection=False,
                                           outer_check=outer_check,
                                           expected_consent_revision=expected_consent_revision)


calendar_provider = CalendarProvider()


def consent_as_grant(consent: Any) -> dict[str, Any]:
    """Surface one existing ``CalendarReadConsent`` as a connector grant.

    Projects the consent's read permission into the grant shape: identifiers,
    revisions, state, and the ``allow_remote_model`` permission flag (not a secret).
    The grant's ``revision`` is the consent's ``revision``. The encrypted
    ``calendar_id`` and the ``consent_digest`` are never included. No vault key,
    token, fingerprint or digest value is included; the consent table is unchanged.
    """
    return grant_projection(CalendarProvider.connector_id, grant_id=consent.consent_id,
                            connection_id=consent.connection_id,
                            connection_revision=consent.connection_revision, state=consent.state,
                            allow_remote_model=consent.allow_remote_model, revision=consent.revision)


__all__ = ["CalendarProvider", "consent_as_grant", "calendar_provider"]

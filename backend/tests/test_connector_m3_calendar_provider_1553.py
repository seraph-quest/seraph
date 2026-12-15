"""M3 (#1553): the Calendar provider's consent-as-grant adapter projects a consent
into a connector grant and leaks no vault secret.

``consent_as_grant`` is the adapter the M3 line calls for ("existing consents are
read as grants through an adapter"). Its wired consumer (the grants view / Cordis
method) is deferred with the Accounts-tab; this focused test pins the adapter's
vault-exclusion security property now, so it does not disappear silently.

Cordis-independent and database-free: ``consent_as_grant`` is a pure projection of
one ``CalendarReadConsent``'s read permission, so the test needs no fixtures and no
event loop.
"""
from __future__ import annotations

from types import SimpleNamespace

from src.connectors.calendar_provider import consent_as_grant


def test_consent_as_grant_surfaces_the_consent_and_excludes_secrets():
    # A CalendarReadConsent stand-in: the attributes consent_as_grant reads, named
    # exactly as the model names them (src/db/models.py CalendarReadConsent).
    consent = SimpleNamespace(
        consent_id="consent-1",
        connection_id="connection-1",
        connection_revision=3,
        state="active",
        allow_remote_model=True,
        revision=7,
    )

    grant = consent_as_grant(consent)

    # The grant surfaces the consent's ids, revisions, state and the remote-model
    # permission flag — and nothing else. The exact dict equality is the
    # vault-exclusion security property: no vault key, token, fingerprint, encrypted
    # calendar_id or digest value can be present, because every key the grant
    # carries is asserted.
    assert grant == {
        "grant_id": "consent-1",
        "connector_id": "google_calendar",
        "connection_id": "connection-1",
        "connection_revision": 3,
        "state": "active",
        "allow_remote_model": True,
        "revision": 7,
    }
"""M3 (#1553): the Gmail provider's consent-as-grant adapter projects a consent
into a connector grant and leaks no vault secret.

``consent_as_grant`` is the adapter the M3 line calls for ("existing consents are
read as grants through an adapter"). Its wired consumer (the grants view / Cordis
method) is deferred with the Accounts-tab; this focused test pins the adapter's
vault-exclusion security property now, so it does not disappear silently.

Cordis-independent and database-free: ``consent_as_grant`` is a pure projection of
one ``MailReadConsent``'s read permission, so the test needs no fixtures and no
event loop.
"""
from __future__ import annotations

from types import SimpleNamespace

from src.connectors.gmail_provider import consent_as_grant


def test_consent_as_grant_surfaces_the_consent_and_excludes_secrets():
    # A MailReadConsent stand-in: the attributes consent_as_grant reads, named
    # exactly as the model names them (src/db/models.py MailReadConsent).
    consent = SimpleNamespace(
        consent_id="consent-1",
        connection_id="connection-1",
        connection_revision=3,
        state="active",
        source_read_allowed=True,
        source_revision=7,
    )

    grant = consent_as_grant(consent)

    # The grant surfaces the consent's ids, revisions, state and the source-read
    # permission flag — and nothing else. The exact dict equality is the
    # vault-exclusion security property: no vault key, token, fingerprint or
    # digest value can be present, because every key the grant carries is asserted.
    assert grant == {
        "grant_id": "consent-1",
        "connector_id": "gmail",
        "connection_id": "connection-1",
        "connection_revision": 3,
        "state": "active",
        "source_read_allowed": True,
        "revision": 7,
    }
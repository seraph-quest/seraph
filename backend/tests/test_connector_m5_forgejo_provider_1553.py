"""M5 (#1553): the Forgejo provider's consent-as-grant adapter projects the connection's
read consent into a connector grant and leaks no vault secret.

``consent_as_grant`` is the adapter the M5 line calls for ("existing consents are read as
grants through an adapter"). Its wired consumer (the grants view / Cordis method) is deferred
with the Accounts-tab, consistent with M2/M3/M4; this focused test pins the adapter's
vault-exclusion security property now, so it does not disappear silently.

Cordis-independent and database-free: ``consent_as_grant`` is a pure projection of one
``ForgejoConnection``'s read-consent columns, so the test needs no fixtures and no event loop.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from src.connectors.forgejo_provider import consent_as_grant


def test_consent_as_grant_surfaces_the_read_consent_and_excludes_secrets():
    # A ForgejoConnection stand-in: the attributes consent_as_grant reads, named exactly as
    # the model names them (src/db/models.py ForgejoConnection). The vault credential/session
    # keys and bindings are present on the stand-in to prove they never leave the grant.
    connection = SimpleNamespace(
        id="connection-1",
        revision=3,
        state="configured",
        read_consent_revision=2,
        read_consent_granted_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        credential_vault_key="vault-credential-key",
        credential_binding="credential-binding",
        session_vault_key="vault-session-key",
        session_binding="session-binding",
    )

    grant = consent_as_grant(connection)

    # The grant surfaces the read consent's identifiers, the governed connection revision, the
    # read-consent revision and the active state — and nothing else. The exact dict equality is
    # the vault-exclusion security property: no vault_key, binding or digest value can be
    # present, because every key the grant carries is asserted.
    assert grant == {
        "grant_id": "forgejo.read-consent.connection-1",
        "connector_id": "forgejo",
        "connection_id": "connection-1",
        "connection_revision": 3,
        "read_consent_revision": 2,
        "state": "active",
    }


def test_consent_as_grant_marks_revoked_and_ungranted_consents_and_still_excludes_secrets():
    # A revoked connection, and a configured connection whose read consent was never granted.
    revoked = SimpleNamespace(
        id="connection-2", revision=4, state="revoked", read_consent_revision=1,
        read_consent_granted_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        credential_vault_key="vault-credential-key", credential_binding="credential-binding",
        session_vault_key="vault-session-key", session_binding="session-binding",
    )
    ungranted = SimpleNamespace(
        id="connection-3", revision=1, state="configured", read_consent_revision=0,
        read_consent_granted_at=None,
        credential_vault_key="vault-credential-key", credential_binding="credential-binding",
        session_vault_key="vault-session-key", session_binding="session-binding",
    )

    # The same closed key set: a revoked or never-granted consent flips only ``state``; no
    # secret appears.
    assert consent_as_grant(revoked) == {
        "grant_id": "forgejo.read-consent.connection-2",
        "connector_id": "forgejo",
        "connection_id": "connection-2",
        "connection_revision": 4,
        "read_consent_revision": 1,
        "state": "revoked",
    }
    assert consent_as_grant(ungranted) == {
        "grant_id": "forgejo.read-consent.connection-3",
        "connector_id": "forgejo",
        "connection_id": "connection-3",
        "connection_revision": 1,
        "read_consent_revision": 0,
        "state": "revoked",
    }
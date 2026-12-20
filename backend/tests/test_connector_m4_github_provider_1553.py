"""M4 (#1553): the GitHub provider's consent-as-grant adapter projects the connection's
consent into a connector grant and leaks no vault secret.

``consent_as_grant`` is the adapter the M4 line calls for ("existing consents are read as
grants through an adapter"). Its wired consumer (the grants view / Cordis method) is deferred
with the Accounts-tab, consistent with M2 and M3; this focused test pins the adapter's
vault-exclusion security property now, so it does not disappear silently.

Cordis-independent and database-free: ``consent_as_grant`` is a pure projection of one
``GitHubFollowthroughConnection``'s consent columns, so the test needs no fixtures and no
event loop.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

from src.connectors.github_provider import consent_as_grant


def test_consent_as_grant_surfaces_the_consent_and_excludes_secrets():
    # A GitHubFollowthroughConnection stand-in: the attributes consent_as_grant reads, named
    # exactly as the model names them (src/db/models.py GitHubFollowthroughConnection).
    connection = SimpleNamespace(
        id="connection-1",
        consent_id="consent-1",
        consent_connection_revision=3,
        consent_revoked_at=None,
        consent_actions_json=json.dumps(["github_issue_write", "github_comment_write"]),
    )

    grant = consent_as_grant(connection)

    # The grant surfaces the consent's identifiers, the governed connection revision, state
    # and the permitted publication actions — and nothing else. The exact dict equality is the
    # vault-exclusion security property: no vault_key, token, fingerprint or digest value
    # (the consent_payload_digest) can be present, because every key the grant carries is
    # asserted.
    assert grant == {
        "grant_id": "consent-1",
        "connector_id": "github",
        "connection_id": "connection-1",
        "connection_revision": 3,
        "state": "active",
        "permitted_actions": ["github_comment_write", "github_issue_write"],
    }


def test_consent_as_grant_marks_a_revoked_consent_and_still_excludes_secrets():
    connection = SimpleNamespace(
        id="connection-2",
        consent_id="consent-2",
        consent_connection_revision=4,
        consent_revoked_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        consent_actions_json=json.dumps(["github_comment_write"]),
    )

    grant = consent_as_grant(connection)

    # The same closed key set: a revoked consent flips only ``state``; no secret appears.
    assert grant == {
        "grant_id": "consent-2",
        "connector_id": "github",
        "connection_id": "connection-2",
        "connection_revision": 4,
        "state": "revoked",
        "permitted_actions": ["github_comment_write"],
    }
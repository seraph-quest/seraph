"""#1587: the four consent-as-grant adapters share one projection shape.

Each provider's ``consent_as_grant`` emits its grant through
``connectors.grants.grant_projection``, so the shared identity keys (``grant_id``,
``connector_id``, ``connection_id``, ``connection_revision``, ``state``) cannot
drift between providers. The per-provider exact-dict tests (#1553 M3/M4/M5) pin
each full key set and the vault-exclusion security property; this file adds the
cross-provider shape: one key-set test across all four, and the builder's
guarantee that ``extras`` cannot overwrite a shared identity key.

Cordis-independent and database-free: pure projections of stand-in rows named as
the models name them (src/db/models.py).
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest

from src.connectors.calendar_provider import consent_as_grant as calendar_consent_as_grant
from src.connectors.forgejo_provider import consent_as_grant as forgejo_consent_as_grant
from src.connectors.github_provider import consent_as_grant as github_consent_as_grant
from src.connectors.gmail_provider import consent_as_grant as gmail_consent_as_grant
from src.connectors.grants import grant_projection

CORE_KEYS = {"grant_id", "connector_id", "connection_id", "connection_revision", "state"}
EXTRAS = {"gmail": {"source_read_allowed", "revision"},
          "google_calendar": {"allow_remote_model", "revision"},
          "github": {"permitted_actions"},
          "forgejo": {"read_consent_revision"}}


def _projections() -> dict[str, dict]:
    gmail_consent = SimpleNamespace(consent_id="consent-1", connection_id="connection-1", connection_revision=3,
                                    state="active", source_read_allowed=True, source_revision=7)
    calendar_consent = SimpleNamespace(consent_id="consent-1", connection_id="connection-1", connection_revision=3,
                                       state="active", allow_remote_model=True, revision=7)
    github_connection = SimpleNamespace(id="connection-1", consent_id="consent-1", consent_connection_revision=3,
                                        consent_revoked_at=None,
                                        consent_actions_json=json.dumps(["github_issue_write", "github_comment_write"]))
    forgejo_connection = SimpleNamespace(id="connection-1", revision=3, state="configured", read_consent_revision=2,
                                         read_consent_granted_at=datetime(2026, 12, 1, tzinfo=timezone.utc))
    return {"gmail": gmail_consent_as_grant(gmail_consent),
            "google_calendar": calendar_consent_as_grant(calendar_consent),
            "github": github_consent_as_grant(github_connection),
            "forgejo": forgejo_consent_as_grant(forgejo_connection)}


def test_all_four_projections_share_the_core_key_set():
    projections = _projections()
    for connector_id, projection in projections.items():
        # The shared core is exactly these five keys; the extras are the provider's own.
        assert set(projection) == CORE_KEYS | EXTRAS[connector_id], connector_id
        assert projection["connector_id"] == connector_id


def test_projection_extras_cannot_overwrite_a_shared_identity_key():
    with pytest.raises(TypeError):
        grant_projection("gmail", grant_id="grant-1", connection_id="connection-1", connection_revision=3,
                         state="active", **{"grant_id": "other"})
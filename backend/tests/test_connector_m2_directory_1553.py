"""#1553 M2: the ConnectionDirectory projects the existing connection rows and the GitHub
activity source into one list of connector, connection, account label, state and revision.

Deterministic: the network is denied and the database is the per-test fixture; the
projection reads no clock, so no time is armed. The rows themselves are unchanged — this
only proves the directory wraps them, that it is scoped to the owner, and that a vault key
column can never leave the backend through this seam.
"""
from __future__ import annotations

import json

import pytest

from src.connectors.connections import ConnectionDirectory
from src.connectors.store import ConnectorOwner
from src.db.engine import get_session
from src.db.models import (ForgejoConnection, GitHubActivitySource, GitHubFollowthroughConnection,
                           GoogleServiceConnection)
from tests.support.network import deny_sockets  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("deny_sockets")

OWNER = ConnectorOwner("principal-m2", "session-m2")
OTHER_OWNER = ConnectorOwner("principal-other-m2", "session-other-m2")
IDENTITY = "identity-m2"

# Distinct sentinel values for every vault/credential column, so a leak is unmistakable.
GOOGLE_GMAIL_VAULT_KEY = "vault-secret-key-google-gmail-m2"
GOOGLE_CALENDAR_VAULT_KEY = "vault-secret-key-google-calendar-m2"
GOOGLE_FINGERPRINT = "credential-fingerprint-google-m2"
FOLLOWTHROUGH_VAULT_KEY = "vault-key-github-followthrough-m2"
FORGEJO_CRED_VAULT_KEY = "credential-vault-key-forgejo-m2"
FORGEJO_SESSION_VAULT_KEY = "session-vault-key-forgejo-m2"

# Column names that must never leave the backend through this projection.
VAULT_COLUMN_NAMES = ("vault_secret_key", "credential_fingerprint", "vault_key",
                      "credential_vault_key", "session_vault_key", "credential_binding",
                      "session_binding", "login_state_digest")
VAULT_SENTINELS = (GOOGLE_GMAIL_VAULT_KEY, GOOGLE_CALENDAR_VAULT_KEY, GOOGLE_FINGERPRINT,
                   FOLLOWTHROUGH_VAULT_KEY, FORGEJO_CRED_VAULT_KEY, FORGEJO_SESSION_VAULT_KEY)


async def _seed(db) -> None:
    async with get_session() as session:
        session.add(GoogleServiceConnection(
            connection_id="google-calendar-m2", owner_principal_id=OWNER.principal_id,
            owner_session_id=OWNER.session_id, service="calendar_readonly", label="calendar@acme.example",
            vault_secret_key=GOOGLE_CALENDAR_VAULT_KEY, credential_fingerprint=GOOGLE_FINGERPRINT,
            setup_idempotency_key="setup-calendar-m2", state="active", revision=1))
        session.add(GoogleServiceConnection(
            connection_id="google-gmail-m2", owner_principal_id=OWNER.principal_id,
            owner_session_id=OWNER.session_id, service="gmail_readonly", label="nat@acme.example",
            vault_secret_key=GOOGLE_GMAIL_VAULT_KEY, credential_fingerprint=GOOGLE_FINGERPRINT,
            setup_idempotency_key="setup-gmail-m2", state="active", revision=3))
        session.add(GitHubFollowthroughConnection(
            id="github-followthrough-m2", owner_principal_id=OWNER.principal_id,
            repository="seraph-quest/seraph", vault_key=FOLLOWTHROUGH_VAULT_KEY, mode="active", revision=2))
        session.add(GitHubActivitySource(
            id="github-activity-m2", owner_identity_id=IDENTITY, enabled_principal_id=OWNER.principal_id,
            owner_session_id=OWNER.session_id, gh_entry_path="/usr/bin/gh", gh_install_prefix="/opt/gh",
            state="active", revision=5, scope_json="{}", scope_digest="scope-digest-m2",
            identity_id=42, identity_login="nat-github"))
        session.add(ForgejoConnection(
            id="forgejo-m2", owner_principal_id=OWNER.principal_id, owner_session_id=OWNER.session_id,
            state="configured", provider_login="nat-forgejo", revision=4,
            credential_vault_key=FORGEJO_CRED_VAULT_KEY, session_vault_key=FORGEJO_SESSION_VAULT_KEY))
        # A row owned by a different principal must never appear in this owner's list.
        session.add(GoogleServiceConnection(
            connection_id="google-other-m2", owner_principal_id=OTHER_OWNER.principal_id,
            owner_session_id=OTHER_OWNER.session_id, service="gmail_readonly", label="other@acme.example",
            vault_secret_key="vault-secret-key-google-other-m2", setup_idempotency_key="setup-other-m2",
            state="active", revision=1))
        await session.commit()


async def test_list_existing_projects_the_existing_rows(db):
    await _seed(db)
    projected = await ConnectionDirectory().list_existing(OWNER, github_identity_id=IDENTITY)
    assert projected == [
        {"connector": "calendar", "connection": "google-calendar-m2",
         "account_label": "calendar@acme.example", "state": "active", "revision": 1},
        {"connector": "gmail", "connection": "google-gmail-m2",
         "account_label": "nat@acme.example", "state": "active", "revision": 3},
        {"connector": "github", "connection": "github-followthrough-m2",
         "account_label": "seraph-quest/seraph", "state": "active", "revision": 2},
        {"connector": "github", "connection": "github-activity-m2",
         "account_label": "nat-github", "state": "active", "revision": 5},
        {"connector": "forgejo", "connection": "forgejo-m2",
         "account_label": "nat-forgejo", "state": "configured", "revision": 4},
    ]


async def test_list_existing_never_surfaces_a_vault_key_column(db):
    await _seed(db)
    projected = await ConnectionDirectory().list_existing(OWNER, github_identity_id=IDENTITY)
    allowed = {"connector", "connection", "account_label", "state", "revision"}
    for entry in projected:
        assert set(entry) == allowed, f"projection surfaced an unexpected field: {sorted(entry)}"
    rendered = json.dumps(projected, sort_keys=True)
    for name in VAULT_COLUMN_NAMES:
        assert name not in rendered, f"vault column name {name!r} leaked into the projection"
    for sentinel in VAULT_SENTINELS:
        assert sentinel not in rendered, f"vault value {sentinel!r} leaked into the projection"


async def test_list_existing_projects_only_the_owner_and_the_given_identity(db):
    await _seed(db)
    # Without the operator identity the GitHub activity source is not projected.
    without_identity = await ConnectionDirectory().list_existing(OWNER)
    assert [entry["connection"] for entry in without_identity] == [
        "google-calendar-m2", "google-gmail-m2", "github-followthrough-m2", "forgejo-m2"]
    # Another principal's rows never appear.
    assert all(entry["connection"] != "google-other-m2" for entry in without_identity)
    # A different principal sees only their own rows, never this owner's.
    other = await ConnectionDirectory().list_existing(OTHER_OWNER)
    assert [entry["connection"] for entry in other] == ["google-other-m2"]

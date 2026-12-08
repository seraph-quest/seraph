"""Disconnecting a Google account removes the results its reads stored on disk."""
from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_inference_accounting import accounting_db  # noqa: F401
from tests.test_mail_reply_operator_vertical import prepared_flow
from tests.test_research_native_vertical import real_auth  # noqa: F401

PRIVATE = "artifacts/mail/private"


def stored(root) -> list[str]:
    folder = Path(root) / PRIVATE
    return sorted(path.name for path in folder.iterdir() if path.is_file()) if folder.exists() else []


@pytest.mark.asyncio
async def test_disconnecting_gmail_removes_ordinary_reads_made_through_the_real_routes(accounting_db, real_auth, monkeypatch):  # noqa: F811
    client, _post, _google, _calls, _preview, _body, _owner, source = await prepared_flow(
        accounting_db, real_auth, monkeypatch, approve=False, until="draft", near=True)
    root, connection_id = accounting_db[0], source["connection_id"]
    assert len(stored(root)) >= 3  # verify, label refresh and message scan
    listed = (await client.get("/api/capabilities/mail/connections")).json()["connections"]
    revision = next(row["revision"] for row in listed if row["connection_id"] == connection_id)
    response = await client.request("DELETE", "/api/capabilities/mail/connections/" + connection_id,
                                    json={"expected_revision": revision, "idempotency_key": "disconnect-once"})
    assert response.status_code == 200, response.text
    assert response.json()["connection"]["state"] == "revoked"
    assert stored(root) == []

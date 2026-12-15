"""M3 (#1553): the Gmail provider wrapper and the direct owner path make the same
fake-transport calls for the read path.

Cordis-independent: the wrapper (``read_message`` -> ``api.mail.read_bound_message``) does not
go through the governed native connection job, so no Cordis child is required and this test never
carries ``needs_cordis``. The ``GoogleBoundary`` fake records ``.calls``; the wrapper call and the
direct owner call, given identical arguments, must produce the same ``/messages/*`` transport
calls — the same calls, not a subset. The per-invocation ``request_uuid`` differs by design and
is not part of the ``/messages/*`` transport calls, so it is excluded from the comparison.

The send-path same-calls proof is DEFERRED from this slice. The send-once intent admits exactly
one POST per reply-send job (``mail_reply_runtime.execute`` replays once an intent exists), and the
NEAR-TEE fixture's fixed ``receipt_id`` makes two independent send jobs collide in one test's
database, so a two-job send same-calls test is infeasible here without special fixtures. The send
path is covered by ``test_mail_seam_1333.py`` (send-once intent, unchanged) and the bound-adapter
send tests in ``test_cordis_bound_adapters.py``; the PR body carries the full rationale.
"""
from __future__ import annotations

import pytest

from tests.test_inference_accounting import accounting_db  # noqa: F401
from tests.test_research_native_vertical import real_auth  # noqa: F401
from tests.test_mail_reply_operator_vertical import prepared_flow

pytestmark = [pytest.mark.asyncio]


def _message_transport_calls(google):
    """The /messages/* transport calls the fake recorded: (method, path, query)."""
    return [call for call in google.calls if "/messages/" in call[1]]


async def test_gmail_wrapper_read_and_direct_read_make_the_same_fake_transport_calls(
        accounting_db, real_auth, monkeypatch):
    from src.api.mail import MessageRead, read_bound_message
    from src.connectors.gmail_provider import gmail_mail_provider
    from src.work_board.contracts import WorkBoardOwner

    client, post, google, model_calls, preview, body, owner, source = await prepared_flow(
        accounting_db, real_auth, monkeypatch, approve=False, until="draft")

    board_owner = WorkBoardOwner(principal_id=owner["principal_id"], session_id=owner["session_id"])
    consent, message = source["consent"], source["source"]

    def read_request(request_uuid):
        return MessageRead(
            connection_id=source["connection_id"],
            expected_connection_revision=source["revision"],
            mail_consent_id=consent["consent_id"],
            expected_source_consent_revision=consent["source_revision"],
            message_binding_id=message["source_binding_id"],
            expected_message_revision=message["message_revision"],
            acknowledge_selected_body_read=True,
            request_uuid=request_uuid,
        )

    # Direct path: the owner function the HTTP route invokes.
    google.calls.clear()
    await read_bound_message(board_owner, message["source_binding_id"], read_request("same-calls-direct-read"))
    direct_calls = _message_transport_calls(google)

    # Wrapper path: the provider the bound adapter delegates through.
    google.calls.clear()
    await gmail_mail_provider.read_message(
        board_owner, message["source_binding_id"], read_request("same-calls-wrapper-read"))
    wrapper_calls = _message_transport_calls(google)

    assert direct_calls, "the direct read produced no /messages/* transport calls"
    assert wrapper_calls == direct_calls
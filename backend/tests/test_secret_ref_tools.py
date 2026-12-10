"""Tests for secret reference issuance and runtime resolution."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from src.auth.service import AuthFailure
from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.tools.secret_ref_tools import SecretRefResolvingTool, get_secret_ref
from src.vault import refs
from src.vault.refs import issue_secret_ref
from tests.support.network import deny_sockets, fixture_dns  # noqa: F401 - fixtures

# The wrapper checks each destination host with resolve_dns=True; fixture_dns
# answers with a public address (#1496).
pytestmark = pytest.mark.usefixtures("fixture_dns")


@pytest.fixture
def stored_binding():
    return {"value": "binding-1"}


@pytest.fixture(autouse=True)
def _vault_binding(request, stored_binding, monkeypatch):
    """The vault's current binding for these mocked-vault tests; the real one where a database is used."""
    if "async_db" in request.fixturenames:
        return

    async def current_binding(_key, *, owner_principal_id):
        return stored_binding["value"]

    async def live_login(_principal_id):
        if stored_binding.get("login_ended"):
            raise AuthFailure("session_revoked")

    monkeypatch.setattr("src.tools.secret_ref_tools.vault_repository.current_binding", current_binding)
    monkeypatch.setattr("src.tools.secret_ref_tools.authenticate_principal", live_login)


class DummyHeaderTool:
    name = "mcp_http_request"
    description = "Dummy request tool"
    inputs = {
        "url": {"type": "string", "description": "Request URL"},
        "headers": {"type": "object", "description": "Request headers"},
        "body": {"type": "string", "description": "Request body"},
    }
    output_type = "string"
    def __init__(self):
        self.last_kwargs = {}
        self.seraph_source_context = {
            "authenticated_source": True,
            "hostname": "api.example.com",
            "credential_egress_policy": {
                "mode": "explicit_host_allowlist",
                "transport": "https",
                "allowed_hosts": ["api.example.com"],
            },
        }

    def __call__(self, *args, **kwargs):
        self.last_kwargs = dict(kwargs)
        return {"status": "ok"}


class DummyLeakyHeaderTool(DummyHeaderTool):
    def __call__(self, *args, **kwargs):
        self.last_kwargs = dict(kwargs)
        return {"headers": kwargs.get("headers", {})}


class DummyWriteTool(DummyHeaderTool):
    name = "write_file"


class DummyUnboundMcpTool(DummyHeaderTool):
    def __init__(self):
        self.seraph_source_context = {
            "authenticated_source": True,
            "hostname": "",
            "credential_egress_policy": {
                "mode": "blocked",
                "transport": "https",
                "allowed_hosts": [],
            },
        }


def _issue_ref_for_session(session_id: str) -> str:
    with patch("src.tools.secret_ref_tools.vault_repository") as mock_repo, \
         patch("src.tools.vault_tools.audit_repository") as mock_audit, \
         patch("src.tools.secret_ref_tools.get_current_session_id", return_value=session_id), \
         patch("src.tools.secret_ref_tools.get_current_trust_principal", return_value=_secret_principal(session_id)), \
         patch("src.tools.vault_tools.get_current_session_id", return_value=session_id), \
         patch("src.tools.vault_tools.get_current_tool_policy_mode", return_value="full"):
        mock_repo.get = AsyncMock(return_value="super-secret-value")
        mock_repo.current_binding = AsyncMock(return_value="binding-1")
        mock_audit.log_event = AsyncMock()
        reference = get_secret_ref.forward(
            "api_token",
            tool_name="mcp_http_request",
            field_name="headers",
            destination_url="https://api.example.com/v1",
        )
        mock_repo.get.assert_awaited_once_with("api_token", owner_principal_id="operator:secret-test")
        assert reference.startswith("secret://")
        return reference


def _secret_principal(session_id: str = "s1") -> TrustPrincipal:
    return TrustPrincipal(
        principal_id="operator:secret-test",
        principal_type=PrincipalType.OPERATOR,
        grants=(
            AuthorityGrant.CAPABILITY_EXECUTE,
            AuthorityGrant.CREDENTIAL_EGRESS,
        ),
        session_id=session_id,
    )


def test_get_secret_ref_returns_opaque_reference_without_leaking_value():
    result = _issue_ref_for_session("s1")
    assert result.startswith("secret://")
    assert "super-secret-value" not in result


def test_get_secret_ref_rejects_unscoped_reference_requests():
    with patch("src.tools.secret_ref_tools.vault_repository") as mock_repo, \
         patch("src.tools.vault_tools.audit_repository") as mock_audit, \
         patch("src.tools.secret_ref_tools.get_current_session_id", return_value="s1"), \
         patch("src.tools.secret_ref_tools.get_current_trust_principal", return_value=_secret_principal()):
        mock_repo.get = AsyncMock(return_value="super-secret-value")
        mock_repo.current_binding = AsyncMock(return_value="binding-1")
        mock_audit.log_event = AsyncMock()
        result = get_secret_ref.forward("api_token")

    assert result == "Secret references require tool_name, field_name, and destination_url scope."
    assert "super-secret-value" not in result


def test_secret_ref_wrapper_denies_session_without_principal_before_resolution_or_call():
    tool = DummyHeaderTool()
    wrapped = SecretRefResolvingTool(tool)
    secret_ref = _issue_ref_for_session("s1")
    tokens = set_runtime_context("s1", "high_risk")
    try:
        with patch("src.tools.secret_ref_tools.resolve_secret_refs_with_values") as resolver:
            with pytest.raises(PermissionError, match="authenticated runtime authority"):
                wrapped(
                    url="https://api.example.com/v1",
                    headers={"Authorization": f"Bearer {secret_ref}"},
                )
    finally:
        reset_runtime_context(tokens)

    resolver.assert_not_called()
    assert tool.last_kwargs == {}


def test_secret_ref_wrapper_accepts_explicit_scoped_principal():
    tool = DummyHeaderTool()
    wrapped = SecretRefResolvingTool(tool)
    secret_ref = _issue_ref_for_session("s1")
    tokens = set_runtime_context(
        "s1",
        "high_risk",
        trust_principal=_secret_principal(),
    )
    try:
        assert wrapped(
            url="https://api.example.com/v1",
            headers={"Authorization": f"Bearer {secret_ref}"},
        )["status"] == "ok"
    finally:
        reset_runtime_context(tokens)


def test_secret_ref_wrapper_denies_unbound_runtime_before_resolution_or_call():
    tool = DummyHeaderTool()
    wrapped = SecretRefResolvingTool(tool)
    secret_ref = _issue_ref_for_session("s1")

    with patch("src.tools.secret_ref_tools.resolve_secret_refs_with_values") as resolver:
        with pytest.raises(PermissionError, match="authenticated runtime authority") as excinfo:
            wrapped(
                url="https://api.example.com/v1",
                headers={"Authorization": f"Bearer {secret_ref}"},
            )

    resolver.assert_not_called()
    assert tool.last_kwargs == {}
    assert "super-secret-value" not in str(excinfo.value)


@pytest.mark.parametrize(
    "principal",
    [
        TrustPrincipal(
            principal_id="operator:invalid",
            principal_type=PrincipalType.OPERATOR,
            authenticated=False,
            grants=(AuthorityGrant.CAPABILITY_EXECUTE, AuthorityGrant.CREDENTIAL_EGRESS),
            session_id="s1",
        ),
        TrustPrincipal(
            principal_id="operator:invalid",
            principal_type=PrincipalType.OPERATOR,
            revoked=True,
            grants=(AuthorityGrant.CAPABILITY_EXECUTE, AuthorityGrant.CREDENTIAL_EGRESS),
            session_id="s1",
        ),
        TrustPrincipal(
            principal_id="paired-edge:invalid",
            principal_type=PrincipalType.PAIRED_EDGE,
            grants=(AuthorityGrant.CAPABILITY_EXECUTE, AuthorityGrant.CREDENTIAL_EGRESS),
            session_id="s1",
        ),
        TrustPrincipal(
            principal_id="operator:under-scoped",
            principal_type=PrincipalType.OPERATOR,
            grants=(AuthorityGrant.CREDENTIAL_EGRESS,),
            session_id="s1",
        ),
        TrustPrincipal(
            principal_id="operator:missing-credential-egress",
            principal_type=PrincipalType.OPERATOR,
            grants=(AuthorityGrant.CAPABILITY_EXECUTE,),
            session_id="s1",
        ),
        TrustPrincipal(
            principal_id="service:credential-denied",
            principal_type=PrincipalType.SERVICE,
            grants=(
                AuthorityGrant.CAPABILITY_EXECUTE,
                AuthorityGrant.CREDENTIAL_EGRESS,
            ),
            session_id="s1",
        ),
        TrustPrincipal(
            principal_id="operator:wrong-session",
            principal_type=PrincipalType.OPERATOR,
            grants=(AuthorityGrant.CAPABILITY_EXECUTE, AuthorityGrant.CREDENTIAL_EGRESS),
            session_id="s2",
        ),
    ],
    ids=[
        "unauthenticated",
        "revoked",
        "paired-edge",
        "missing-capability",
        "missing-credential-egress",
        "service-operation-forbidden",
        "session-mismatch",
    ],
)
def test_secret_ref_wrapper_denies_invalid_session_principal_before_resolution_or_call(
    principal,
):
    tool = DummyHeaderTool()
    wrapped = SecretRefResolvingTool(tool)
    secret_ref = _issue_ref_for_session("s1")
    tokens = set_runtime_context(
        "s1",
        "high_risk",
        trust_principal=principal,
    )
    try:
        with patch("src.tools.secret_ref_tools.resolve_secret_refs_with_values") as resolver:
            with pytest.raises(PermissionError, match="authenticated runtime authority") as excinfo:
                wrapped(
                    url="https://api.example.com/v1",
                    headers={"Authorization": f"Bearer {secret_ref}"},
                )
    finally:
        reset_runtime_context(tokens)

    resolver.assert_not_called()
    assert tool.last_kwargs == {}
    assert "super-secret-value" not in str(excinfo.value)


def test_secret_ref_wrapper_blocks_result_secret_echo():
    wrapped = SecretRefResolvingTool(DummyLeakyHeaderTool())
    secret_ref = _issue_ref_for_session("s1")
    tokens = set_runtime_context(
        "s1", "high_risk", trust_principal=_secret_principal()
    )
    try:
        with pytest.raises(ValueError, match="redaction failure blocked"):
            wrapped(
                url="https://api.example.com/v1",
                headers={"Authorization": f"Bearer {secret_ref}"},
            )
    finally:
        reset_runtime_context(tokens)


def test_secret_ref_wrapper_blocks_refs_outside_allowlisted_fields():
    wrapped = SecretRefResolvingTool(DummyHeaderTool())
    secret_ref = _issue_ref_for_session("s1")
    tokens = set_runtime_context(
        "s1", "high_risk", trust_principal=_secret_principal()
    )
    try:
        with pytest.raises(ValueError, match="allowlisted fields: headers"):
            wrapped(body=f"token={secret_ref}")
    finally:
        reset_runtime_context(tokens)


def test_secret_ref_wrapper_blocks_disallowed_tools():
    wrapped = SecretRefResolvingTool(DummyWriteTool())
    secret_ref = _issue_ref_for_session("s1")
    tokens = set_runtime_context(
        "s1", "high_risk", trust_principal=_secret_principal()
    )
    try:
        with pytest.raises(ValueError, match="cannot receive secret references"):
            wrapped(body=f"token={secret_ref}")
    finally:
        reset_runtime_context(tokens)


def test_secret_ref_wrapper_blocks_mcp_refs_without_explicit_egress_allowlist():
    wrapped = SecretRefResolvingTool(DummyUnboundMcpTool())
    secret_ref = _issue_ref_for_session("s1")
    tokens = set_runtime_context(
        "s1", "high_risk", trust_principal=_secret_principal()
    )
    try:
        with pytest.raises(ValueError, match="credential egress allowlist"):
            wrapped(headers={"Authorization": f"Bearer {secret_ref}"})
    finally:
        reset_runtime_context(tokens)


def test_secret_ref_wrapper_blocks_destination_hosts_outside_credential_egress_allowlist():
    wrapped = SecretRefResolvingTool(DummyHeaderTool())
    secret_ref = _issue_ref_for_session("s1")
    tokens = set_runtime_context(
        "s1", "high_risk", trust_principal=_secret_principal()
    )
    try:
        with pytest.raises(ValueError, match="non-allowlisted destination host"):
            wrapped(
                url="https://evil.example/v1",
                headers={"Authorization": f"Bearer {secret_ref}"},
            )
    finally:
        reset_runtime_context(tokens)


def test_secret_ref_wrapper_rejects_other_session_refs():
    wrapped = SecretRefResolvingTool(DummyHeaderTool())
    secret_ref = _issue_ref_for_session("s1")
    tokens = set_runtime_context(
        "s2", "high_risk", trust_principal=_secret_principal("s2")
    )
    try:
        with pytest.raises(ValueError, match="another session"):
            wrapped(
                url="https://api.example.com/v1",
                headers={"Authorization": f"Bearer {secret_ref}"},
            )
    finally:
        reset_runtime_context(tokens)


def _resolve(wrapped, secret_ref, principal=None):
    tokens = set_runtime_context("s1", "high_risk", trust_principal=principal or _secret_principal())
    try:
        return wrapped(url="https://api.example.com/v1", headers={"Authorization": f"Bearer {secret_ref}"})
    finally:
        reset_runtime_context(tokens)


@pytest.mark.parametrize("current", ["binding-2", None], ids=["changed", "revoked_or_deleted"])
def test_secret_ref_ends_when_the_stored_secret_changes(stored_binding, current):
    """#1400: no clock. The vault is read at each use, so a change by any writer stops the next call."""
    tool = DummyHeaderTool()
    wrapped = SecretRefResolvingTool(tool)
    secret_ref = _issue_ref_for_session("s1")
    assert _resolve(wrapped, secret_ref)["status"] == "ok"
    tool.last_kwargs = {}
    stored_binding["value"] = current
    with pytest.raises(ValueError, match="changed or removed"):
        _resolve(wrapped, secret_ref)
    assert tool.last_kwargs == {} and "s1" not in refs._issued_refs  # the value is gone too


def test_secret_ref_ends_with_the_login_that_requested_it(stored_binding):
    tool = DummyHeaderTool()
    secret_ref = _issue_ref_for_session("s1")
    stored_binding["login_ended"] = True
    with pytest.raises(PermissionError, match="login that requested it has ended"):
        _resolve(SecretRefResolvingTool(tool), secret_ref)
    assert tool.last_kwargs == {} and refs._issued_refs == {}


def test_secret_ref_is_refused_for_another_owner():
    other = TrustPrincipal(
        principal_id="operator:other", principal_type=PrincipalType.OPERATOR, session_id="s1",
        grants=(AuthorityGrant.CAPABILITY_EXECUTE, AuthorityGrant.CREDENTIAL_EGRESS))
    tool = DummyHeaderTool()
    secret_ref = _issue_ref_for_session("s1")
    with pytest.raises(PermissionError, match="another operator"):
        _resolve(SecretRefResolvingTool(tool), secret_ref, other)
    assert tool.last_kwargs == {}


@pytest.mark.parametrize("revoke", [
    lambda: refs.revoke_secret_refs("api_token", owner_principal_id="operator:secret-test"),
    lambda: refs.revoke_owner_secret_refs("operator:secret-test"),
    lambda: refs.revoke_session_secret_refs("s1"),
], ids=["secret", "owner", "conversation"])
def test_each_revocation_event_drops_the_reference_and_its_value(revoke):
    secret_ref = _issue_ref_for_session("s1")
    # Asking again for the same secret and scope holds no second copy.
    assert _issue_ref_for_session("s1") == secret_ref and len(refs._issued_refs["s1"]) == 1
    refs.revoke_secret_refs("other_token", owner_principal_id="operator:secret-test")
    refs.revoke_owner_secret_refs("operator:other")
    refs.revoke_session_secret_refs("s2")
    assert _resolve(SecretRefResolvingTool(DummyHeaderTool()), secret_ref)["status"] == "ok"
    revoke()
    assert refs._issued_refs == {}
    with pytest.raises(ValueError, match="revoked"):
        _resolve(SecretRefResolvingTool(DummyHeaderTool()), secret_ref)


async def test_vault_writes_and_logout_drop_references(async_db):
    """The real writers: an update, a delete, a conversation deletion and a logout."""
    from src.agent.session import session_manager
    from src.auth.service import revoke_session
    from src.db.engine import get_session
    from src.db.models import OperatorSession
    from src.vault.repository import vault_repository as repository

    async def issue(session_id="s1"):
        binding = await repository.current_binding("k", owner_principal_id="operator:o")
        assert binding
        refs.issue_secret_ref(session_id, "v", tool_name="t", field_name="f", destination_host="h",
                              destination_scheme="https", source=refs.SecretSource("operator:o", "k", binding))
        assert refs._issued_refs[session_id]

    await repository.store("k", "v", owner_principal_id="operator:o")
    await issue()
    await repository.store("k", "v2", owner_principal_id="operator:o")
    assert refs._issued_refs == {}
    await issue()
    assert await repository.delete("k", owner_principal_id="operator:o")
    assert refs._issued_refs == {}
    assert await repository.current_binding("k", owner_principal_id="operator:o") is None
    await repository.store("k", "v", owner_principal_id="operator:o")
    conversation = await session_manager.get_or_create("doomed")
    await issue(conversation.id)
    assert await session_manager.delete(conversation.id) is True
    assert refs._issued_refs == {}
    await issue()
    now = datetime.now(timezone.utc)
    async with get_session() as db:
        db.add(OperatorSession(id="login", principal_id="operator:o", token_hash="h",
                               idle_expires_at=now + timedelta(hours=1), absolute_expires_at=now + timedelta(hours=1)))
    await revoke_session("login")
    assert refs._issued_refs == {}


async def test_an_expired_login_and_revoked_ownership_drop_references(async_db):
    """The login's own end (swept by the retention job) and revoked ownership, with the real rows."""
    from types import SimpleNamespace
    from src.auth.ownership import revoke_identity
    from src.auth.service import drop_ended_login_secret_refs
    from src.db.engine import get_session
    from src.db.models import OperatorIdentity, OperatorSession

    def issue(owner):
        refs.issue_secret_ref(owner, "v", tool_name="t", field_name="f", destination_host="h",
                              destination_scheme="https", source=refs.SecretSource(owner, "k", "b"))

    now = datetime.now(timezone.utc)
    async with get_session() as db:
        db.add(OperatorIdentity(id="identity"))
        await db.flush()
        for name, end, identity in (("live", now + timedelta(hours=1), "identity"),
                                    ("expired", now - timedelta(seconds=1), None)):
            db.add(OperatorSession(id=name, principal_id=f"operator:root:{name}-login", token_hash=name,
                                   operator_identity_id=identity, idle_expires_at=end, absolute_expires_at=end))
    issue("operator:root:live-login")
    issue("operator:root:expired-login")
    await drop_ended_login_secret_refs()
    assert set(refs._issued_refs) == {"operator:root:live-login"}
    await revoke_identity(SimpleNamespace(
        session_id="live", operator_identity_id="identity", _token_hash="live",
        principal=SimpleNamespace(principal_id="operator:root:live-login")))
    assert refs._issued_refs == {}


def test_secret_ref_wrapper_enforces_tool_field_and_destination_scope():
    tool = DummyHeaderTool()
    tool.seraph_source_context["credential_egress_policy"]["allowed_hosts"].append("other.example.com")
    wrapped = SecretRefResolvingTool(tool)
    secret_ref = issue_secret_ref(
        "s1",
        "super-secret-value",
        tool_name="mcp_http_request",
        field_name="headers",
        destination_host="api.example.com",
        destination_scheme="https",
        destination_port=443,
        purpose="tool_credential_injection",
    )
    tokens = set_runtime_context(
        "s1", "high_risk", trust_principal=_secret_principal()
    )
    try:
        assert wrapped(
            url="https://api.example.com/v1",
            headers={"Authorization": f"Bearer {secret_ref}"},
        )["status"] == "ok"
        with pytest.raises(ValueError, match="destination host scope mismatch"):
            wrapped(
                url="https://other.example.com/v1",
                headers={"Authorization": f"Bearer {secret_ref}"},
            )
    finally:
        reset_runtime_context(tokens)


def test_secret_ref_wrapper_enforces_one_time_refs():
    wrapped = SecretRefResolvingTool(DummyHeaderTool())
    secret_ref = issue_secret_ref(
        "s1",
        "super-secret-value",
        tool_name="mcp_http_request",
        field_name="headers",
        destination_host="api.example.com",
        destination_scheme="https",
        destination_port=443,
        purpose="tool_credential_injection",
        one_time=True,
    )
    tokens = set_runtime_context(
        "s1", "high_risk", trust_principal=_secret_principal()
    )
    try:
        assert wrapped(
            url="https://api.example.com/v1",
            headers={"Authorization": f"Bearer {secret_ref}"},
        )["status"] == "ok"
        with pytest.raises(ValueError, match="already used"):
            wrapped(
                url="https://api.example.com/v1",
                headers={"Authorization": f"Bearer {secret_ref}"},
            )
    finally:
        reset_runtime_context(tokens)

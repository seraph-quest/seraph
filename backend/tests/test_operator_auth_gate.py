"""The shared operator-auth gate (#1587): one typed 401, verbatim predicates.

``src.auth.service.require_authenticated_operator`` is the public gate; the
capability-execution endpoint wrapper keeps its grant requirement and the
same 401 ``{"code": "authentication_required"}`` denial.
"""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.auth.service import (
    AuthenticatedOperator,
    is_memory_operator,
    require_authenticated_operator,
)
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal


FIXED_EXPIRES = datetime(2999, 1, 1, tzinfo=timezone.utc)


def _request(operator):
    return SimpleNamespace(state=SimpleNamespace(operator=operator))


def _operator(*, grants=(AuthorityGrant.CAPABILITY_EXECUTE,), principal_type=PrincipalType.OPERATOR,
              authenticated=True, revoked=False, principal_session_id="sess-1"):
    principal = TrustPrincipal(
        principal_id="operator:root:abcdef1",
        principal_type=principal_type,
        authenticated=authenticated,
        revoked=revoked,
        grants=grants,
        session_id=principal_session_id,
    )
    return AuthenticatedOperator(session_id="sess-1", principal=principal,
                                 idle_expires_at=FIXED_EXPIRES, absolute_expires_at=FIXED_EXPIRES)


def test_a_bound_operator_passes_the_gate():
    operator = _operator()
    assert require_authenticated_operator(_request(operator),
                                          required_grant=AuthorityGrant.CAPABILITY_EXECUTE.value) is operator


def test_a_missing_operator_is_the_typed_401():
    with pytest.raises(HTTPException) as refused:
        require_authenticated_operator(_request(None))
    assert refused.value.status_code == 401
    assert refused.value.detail == {"code": "authentication_required"}


@pytest.mark.parametrize("operator", [
    _operator(grants=()),
    _operator(grants=(AuthorityGrant.ARTIFACT_TRANSFER,)),
    _operator(principal_type=PrincipalType.SERVICE),
    _operator(authenticated=False),
    _operator(revoked=True),
    _operator(principal_session_id="another-session"),
])
def test_each_unbound_principal_check_stays_verbatim(operator):
    with pytest.raises(HTTPException) as refused:
        require_authenticated_operator(_request(operator),
                                      required_grant=AuthorityGrant.CAPABILITY_EXECUTE.value)
    assert refused.value.status_code == 401
    assert refused.value.detail == {"code": "authentication_required"}


def test_the_memory_predicate_is_the_same_bound_operator_check():
    assert is_memory_operator(_operator()) is True
    assert is_memory_operator(_operator(grants=())) is False
    assert is_memory_operator(_operator(revoked=True)) is False
    assert is_memory_operator(None) is False


def test_the_capability_wrapper_delegates_to_the_owner_gate():
    from src.api.capabilities import _require_authenticated_capability_operator

    operator = _operator()
    assert _require_authenticated_capability_operator(_request(operator)) is operator
    with pytest.raises(HTTPException) as refused:
        _require_authenticated_capability_operator(_request(None))
    assert refused.value.status_code == 401
    assert refused.value.detail == {"code": "authentication_required"}

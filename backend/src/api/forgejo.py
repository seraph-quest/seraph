"""Explicit fixed-site controls; configuration/inspection never contact Forgejo."""
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool

from src.api.work_board import _operator, _owner
from src.browser.forgejo_issue_title import ForgejoError
from src.connectors.forgejo_provider import forgejo_provider
from src.integrations.forgejo_controls import forgejo_service
from src.security.trust_contract import AuthorityGrant
from src.work_board.contracts import WorkBoardOwner
from src.work_board.repository import BoardError
from src.workflows.job_runtime import DurableJobError

router = APIRouter(prefix="/capabilities/forgejo", tags=["forgejo"])


class ForgejoOwner(WorkBoardOwner):
    authenticated_token_hash: str | None = Field(default=None, exclude=True, repr=False)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Configuration(Strict):
    vault_key: str | None = Field(default=None, min_length=1, max_length=256)
    user_name: str | None = Field(default=None, min_length=1, max_length=128)
    token: SecretStr | None = Field(default=None, min_length=8, max_length=512, repr=False)
    expected_revision: int = Field(ge=0)


class Revision(Strict):
    expected_revision: int = Field(ge=1)


class ReadConsent(Revision):
    read_ack: StrictBool


class FormProfiles(Revision):
    expected_form_profiles_revision: int = Field(ge=0)
    profile_ids: list[Literal["forgejo.issue-create.v1", "forgejo.issue-comment.v1"]] = Field(max_length=2)
    profile_ack: StrictBool


class Prepare(Revision):
    operation: Literal["provision","preview","title","form-prepare","form-submit"]
    fields: dict = Field(default_factory=dict)
    request_key: str = Field(min_length=36,max_length=36)
    goal_id: str = Field(min_length=1,max_length=128)
    goal_revision: int = Field(ge=1)
    preview_job_id: str | None = Field(default=None,max_length=128)
    preview_digest: str | None = Field(default=None,pattern=r"^[a-f0-9]{64}$")


class Execute(Strict):
    expected_revision: int = Field(ge=1)
    fencing_token: int = Field(ge=0)


class Approve(Strict):
    approval_id: str = Field(min_length=1,max_length=128)
    decision: Literal["approved","denied"]
    exact_ack: StrictBool


class Recovery(Revision):
    original_job_revision: int = Field(ge=1)
    original_fencing_token: int = Field(ge=1)
    request_key: str = Field(min_length=36,max_length=36)
    read_ack: StrictBool


def owner(request):
    operator = _operator(request)
    grants = {getattr(value, "value", value) for value in operator.principal.grants}
    if AuthorityGrant.CAPABILITY_EXECUTE.value not in grants:
        raise HTTPException(403, detail={"code": "forgejo_current_operator_grant_required"})
    bound = _owner(operator)
    return ForgejoOwner(principal_id=bound.principal_id, session_id=bound.session_id,
                       authenticated_token_hash=getattr(operator, "_token_hash", None))


async def response(call, *, no_store: bool = False):
    headers = {"Cache-Control": "no-store"} if no_store else None
    try: return await call
    except ForgejoError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.reason}, headers=headers) from None
    except BoardError as exc:
        raise HTTPException(getattr(exc,"status_code",409),detail={"code":exc.code}, headers=headers) from None
    except DurableJobError:
        raise HTTPException(409,detail={"code":"forgejo_durable_job_conflict"}, headers=headers) from None


@router.get("/connection")
async def connection(request: Request):
    return await response(forgejo_service.connection(owner(request)))


@router.put("/connection")
async def configure(request: Request, http_response: Response, body: Configuration):
    no_store_headers = {"Cache-Control": "no-store"}
    http_response.headers["Cache-Control"] = "no-store"
    try:
        bound = owner(request)
    except HTTPException as exc:
        merged = {**(exc.headers or {}), **no_store_headers}
        raise HTTPException(exc.status_code, detail=exc.detail, headers=merged) from None
    has_vault_key = body.vault_key is not None
    has_direct = body.token is not None or body.user_name is not None
    if has_vault_key and has_direct:
        raise HTTPException(
            status_code=422,
            detail={"code": "forgejo_credential_source_conflict"},
            headers=no_store_headers,
        )
    if not has_vault_key and not has_direct:
        raise HTTPException(
            status_code=422,
            detail={"code": "forgejo_credential_source_required"},
            headers=no_store_headers,
        )
    if has_direct and (body.token is None or not body.user_name):
        raise HTTPException(
            status_code=422,
            detail={"code": "forgejo_user_name_and_token_required"},
            headers=no_store_headers,
        )
    if body.token is not None:
        return await response(
            forgejo_service.configure_from_credential(
                bound,
                user_name=body.user_name,
                password=body.token.get_secret_value(),
                expected_revision=body.expected_revision,
            ),
            no_store=True,
        )
    assert body.vault_key is not None
    return await response(
        forgejo_service.configure_from_vault(
            bound,
            vault_key=body.vault_key,
            expected_revision=body.expected_revision,
        ),
        no_store=True,
    )


@router.post("/connection/revoke")
async def revoke(request: Request, body: Revision):
    return await response(forgejo_service.revoke(owner(request), **body.model_dump()))


@router.put("/connection/read-consent")
async def read_consent(request: Request, body: ReadConsent):
    return await response(forgejo_service.native.consent(owner(request),**body.model_dump()))


@router.post("/jobs")
async def prepare(request: Request, body: Prepare):
    return await response(forgejo_provider.prepare(owner(request),**body.model_dump()))


@router.put("/connection/form-profiles")
async def form_profiles(request: Request, body: FormProfiles):
    return await response(forgejo_service.activate_form_profiles(owner(request), **body.model_dump()))


@router.get("/jobs/{job_id}")
async def inspect_job(request: Request, job_id: str):
    return await response(forgejo_service.native.snapshot(owner(request),job_id))


@router.get("/requests/{request_key}")
async def inspect_request(request: Request, request_key: str):
    import uuid
    from src.browser.forgejo_issue_title import digest
    try:uuid.UUID(request_key)
    except (ValueError,TypeError):raise HTTPException(422,detail={"code":"forgejo_request_uuid_required"}) from None
    bound=owner(request)
    job_id="forgejo:"+digest([bound.principal_id,bound.session_id,request_key])[:40]
    return await response(forgejo_service.native.snapshot(bound,job_id))


@router.get("/jobs/{job_id}/output")
async def output(request: Request, job_id: str):
    return await response(forgejo_service.native.output(owner(request),job_id))


@router.post("/jobs/{job_id}/approve")
async def approve(request: Request, job_id: str, body: Approve):
    return await response(forgejo_provider.approve(owner(request),job_id,**body.model_dump()))


@router.post("/jobs/{job_id}/execute")
async def execute(request: Request, job_id: str, body: Execute):
    return await response(forgejo_provider.execute(owner(request),job_id,**body.model_dump()))


@router.post("/jobs/{job_id}/cancel")
async def cancel(request: Request, job_id: str, body: Execute):
    return await response(forgejo_service.native.cancel(owner(request),job_id,**body.model_dump()))


@router.post("/jobs/{job_id}/read-only-recovery")
async def recover(request: Request, job_id: str, body: Recovery):
    return await response(forgejo_service.native.recover(owner(request),job_id,**body.model_dump()))

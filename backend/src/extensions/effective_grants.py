"""Read-only composition of adapter-owned authority; never an admission cache."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from datetime import datetime, timezone

from fastapi import HTTPException, Request
from sqlalchemy import select
from pydantic import BaseModel, ConfigDict, Field

from src.auth.service import authenticate_session, AuthFailure
import src.db.engine as database
from src.db.models import (Goal, GoogleServiceConnection, CalendarReadConsent, MailReadConsent,
    GovernedScheduleBinding, GuardianSourceWatch,
    ApprovalRequest, WorkBoardTask, TelegramTransportState, GitHubFollowthroughConnection,
    GitHubActivitySource)

LIMIT = 100
logger = logging.getLogger(__name__)

# The cockpit's grants panel (frontend/src/components/settings/
# EffectiveGrantsPanel.tsx, validInventory) discards the whole inventory when
# one row breaks these bounds. Provider rows come from another owner, so they
# are checked here against the same bounds, one row at a time (#1368).
TEXT_MAX = 2048
LIMIT_KEYS_MAX = 64
CONTROLS_MAX = 4
KNOWN_CONTROLS = frozenset({'revoke', 'deny', 'host_local_reset'})
REQUIRED_TEXT = ('grant_id', 'kind', 'record_id', 'boundary', 'purpose', 'source', 'destination', 'state', 'origin')


def _text(value):
    return isinstance(value,str) and len(value)<=TEXT_MAX


def _scalar_limit(value):
    if value is None or isinstance(value,bool):
        return True
    if isinstance(value,str):
        return len(value)<=TEXT_MAX
    return isinstance(value,(int,float)) and math.isfinite(value)


def _provider_row_problem(row):
    """Name the first panel check a provider row fails, or None if it passes."""
    if not isinstance(row,dict):
        return 'row_not_object'
    # Only the provider policy owner's own rows may come through this path;
    # any other kind would borrow its trust (#1368).
    if row.get('kind')!='provider_policy':
        return 'identity:kind'
    if not isinstance(row.get('grant_id'),str) or not row['grant_id'].startswith('provider_policy:'):
        return 'identity:grant_id'
    for key in REQUIRED_TEXT:
        if not _text(row.get(key)):
            return f'text:{key}'
    revision=row.get('revision')
    if isinstance(revision,bool) or not isinstance(revision,int) or revision<0 or revision>2**53-1:
        return 'revision'
    if row.get('expires_at') is not None and not _text(row.get('expires_at')):
        return 'text:expires_at'
    for key in ('capability_id','stored_state'):
        if key in row and not _text(row[key]):
            return f'text:{key}'
    if row.get('blocked_reason') is not None and not _text(row.get('blocked_reason')):
        return 'text:blocked_reason'
    controls=row.get('controls')
    if not isinstance(controls,list) or len(controls)>CONTROLS_MAX or not all(isinstance(c,str) and c in KNOWN_CONTROLS for c in controls):
        return 'controls'
    limits=row.get('limits')
    if not isinstance(limits,dict):
        return 'limits:not_object'
    if len(limits)>LIMIT_KEYS_MAX:
        return 'limits:too_many_keys'
    for name,value in limits.items():
        if not _text(name):
            return 'limits:name'
        if not _scalar_limit(value):
            return 'limits:value'
    jobs=row.get('affected_jobs')
    if not isinstance(jobs,list):
        return 'affected_jobs:not_list'
    if not all(isinstance(job,dict) and all(_text(job.get(k)) for k in ('job_id','state','kind')) for job in jobs[:LIMIT]):
        return 'affected_jobs:item'
    return None


def _allow_list_text(names):
    """The allow list as text inside the panel's bound (#1368): the joined names, or
    whole names from the front plus how many are left off when the list does not fit."""
    ordered=sorted(names)
    joined=', '.join(ordered)
    if len(joined)<=TEXT_MAX:
        return joined
    head=ordered[0]
    if len(head)>TEXT_MAX-40:
        return head[:TEXT_MAX-3]+'...'
    shown=[head]
    used=len(head)
    for name in ordered[1:]:
        if used+2+len(name)>TEXT_MAX-40:
            break
        shown.append(name)
        used+=2+len(name)
    return ', '.join(shown)+f'... {len(ordered)-len(shown)} more not shown'


def _mcp_row_problem(row):
    """Name the first panel check an MCP row fails, or None if it passes (#1368).

    The row is built here, but its text comes from the operator-editable config
    entry, so it is checked against the panel's bounds before it is returned.
    """
    if not isinstance(row,dict):
        return 'row_not_object'
    if row.get('kind')!='mcp_server':
        return 'identity:kind'
    if not isinstance(row.get('grant_id'),str) or not row['grant_id'].startswith('mcp_server:'):
        return 'identity:grant_id'
    for key in REQUIRED_TEXT:
        if not _text(row.get(key)):
            return f'text:{key}'
    revision=row.get('revision')
    if isinstance(revision,bool) or not isinstance(revision,int) or revision<0 or revision>2**53-1:
        return 'revision'
    controls=row.get('controls')
    if not isinstance(controls,list) or len(controls)>CONTROLS_MAX or not all(isinstance(c,str) and c in KNOWN_CONTROLS for c in controls):
        return 'controls'
    limits=row.get('limits')
    if not isinstance(limits,dict):
        return 'limits:not_object'
    if len(limits)>LIMIT_KEYS_MAX:
        return 'limits:too_many_keys'
    for name,value in limits.items():
        if not _text(name):
            return 'limits:name'
        if not _scalar_limit(value):
            return 'limits:value'
    jobs=row.get('affected_jobs')
    if not isinstance(jobs,list):
        return 'affected_jobs:not_list'
    if not all(isinstance(job,dict) and all(_text(job.get(k)) for k in ('job_id','state','kind')) for job in jobs[:LIMIT]):
        return 'affected_jobs:item'
    return None


def _mcp_allow_list_rows(manager):
    """One row per card-managed MCP server: its allow list and its persisted revision (#1553).

    A server the card does not manage has no allow list to show. The row carries no
    revoke control: its allow list is edited on the Accounts card, not here. A
    malformed stored revision reaches the row as ``None`` and the row check leaves
    it off (#1368).
    """
    rows=[]
    for name in manager.get_server_names():
        allowed=manager.allowed_tool_names(name)
        if allowed is None:
            continue
        config=manager.server_config(name) or {}
        names=sorted(allowed)
        drifts=list(manager.detect_tool_schema_drift(name)) if hasattr(manager,'detect_tool_schema_drift') else []
        drifted_names=sorted(drift.tool_name for drift in drifts)
        row=_entry('mcp_server',name,boundary='external_mutation',purpose='connector_card_allow_list',
            source='mcp_server',destination='external_service',
            state='blocked_schema_drift' if drifts else 'active',
            revision=manager.allow_list_revision(name),controls=[],
            limits={'allowed_tools':_allow_list_text(names),'allowed_tool_count':len(names),
                    'drifted_tools':_allow_list_text(drifted_names),'drifted_tool_count':len(drifted_names),
                    'requires_reallow':bool(drifts),
                    'server_enabled':bool(config.get('enabled',True)),'server_connected':bool(manager.is_connected(name))})
        row['drifted_tools']=[drift.to_dict() for drift in drifts]
        if drifts:
            row['blocked_reason']='mcp_tool_schema_drifted'
        rows.append(row)
    return rows


def _iso(value):
    if value is None:
        return None
    return value.replace(tzinfo=value.tzinfo or timezone.utc).isoformat()


def _revision(row):
    return int(getattr(row, 'revision', 1) or 1)


def _entry(kind, record_id, *, boundary, purpose, source, destination, state, revision,
           expiry=None, goal_id=None, limits=None, controls=None, jobs=None):
    capability={'calendar_consent':'calendar.observe_due_events.v1','mail_consent':'mail.read.v1','goal':'goal.proactive.v1','source_watch':'guardian.research-watch.v1','github':'github.followthrough.v1','telegram':'telegram.transport.v1','node':'paired.observation.v1','github_activity':'github.activity-read.v1','github_activity_other_identity':'github.activity-read.v1'}.get(kind.removesuffix('_model'),kind)
    return dict(grant_id=f'{kind}:{record_id}', kind=kind, capability_id=capability, record_id=record_id,
        boundary=boundary, purpose=purpose, source=source, destination=destination,
        state=state, revision=revision, expires_at=_iso(expiry), goal_id=goal_id,
        origin='current_authenticated_root', limits=limits or {},
        affected_jobs=jobs or [], controls=controls or [], authority_cache=False)


async def _operator(request):
    operator = getattr(request.state, 'operator', None)
    if operator is None:
        raise HTTPException(401, detail={'code': 'authenticated_operator_required'})
    try:
        current = await authenticate_session(operator.session_id)
    except AuthFailure as exc:
        raise HTTPException(401, detail={'code': exc.code}) from exc
    if current.principal.principal_id != operator.principal.principal_id:
        raise HTTPException(401, detail={'code': 'authenticated_operator_required'})
    return operator


async def inventory(request):
    operator = await _operator(request)
    principal, root = operator.principal.principal_id, operator.session_id
    rows, unavailable, truncated = [], [], []
    # Files that reads of a disconnected account still have on disk; an account missing here has none.
    from src.integrations.disconnected_reads import stored_read_counts
    stored_reads = await stored_read_counts()
    async with database.get_session() as db:
        tasks = (await db.execute(select(WorkBoardTask).where(
            WorkBoardTask.owner_principal_id == principal, WorkBoardTask.owner_session_id == root,
        ).limit(LIMIT + 1))).scalars().all()
        def jobs(goal_id=None):
            return [{'job_id': t.task_id, 'state': str(getattr(t.status, 'value', t.status)),
                     'kind': 'work_board_task'} for t in tasks[:LIMIT] if goal_id and t.goal_id == goal_id]
        async def owned(model, session_field='owner_session_id'):
            result = (await db.execute(select(model).where(model.owner_principal_id == principal,
                getattr(model, session_field) == root).limit(LIMIT + 1))).scalars().all()
            if len(result) > LIMIT:
                truncated.append(model.__tablename__)
            return result[:LIMIT]
        goals={g.id:g for g in await owned(Goal)}
        schedules=await owned(GovernedScheduleBinding)
        def consent_jobs(consent_id,kind):
            return [{'job_id':b.scheduled_job_id,'state':b.state,'kind':'scheduled_job'} for b in schedules
                    if b.read_consent_id==consent_id and b.consent_kind==('mail_read' if kind=='mail_consent' else 'calendar_read')]
        connections = {c.connection_id: c for c in await owned(GoogleServiceConnection)}
        for c in connections.values():
            kind = 'mail_connection' if c.service.startswith('gmail') or c.service.startswith('mail') else 'calendar_connection'
            rows.append(_entry(kind,c.connection_id,boundary='credential',purpose='adapter_connection',
                source='mail' if kind.startswith('mail') else 'calendar',destination='local_adapter',
                state=c.state,revision=c.revision,controls=['revoke'],limits={'credential_is_grant':False,
                    **({'stored_results_remaining':'unknown' if stored_reads[c.connection_id] is None else stored_reads[c.connection_id]}
                       if c.connection_id in stored_reads else {})}))
        for model, kind in ((CalendarReadConsent,'calendar_consent'),(MailReadConsent,'mail_consent')):
            for c in await owned(model):
                connection=connections.get(c.connection_id)
                effective = c.state if connection and connection.state=='active' and connection.revision==c.connection_revision else 'blocked_connection'
                goal=goals.get(c.goal_id)
                if not goal or goal.revision!=c.goal_revision or str(getattr(goal.status,'value',goal.status))!='active':
                    effective='blocked_goal'
                if c.expires_at.replace(tzinfo=c.expires_at.tzinfo or timezone.utc)<=datetime.now(timezone.utc):
                    effective='expired'
                if kind=='mail_consent':
                    limits={'max_messages':c.max_messages,'window_days':c.window_days}
                    model_allowed=c.model_egress_allowed
                    observation=c.source_read_allowed
                else:
                    limits={'max_events':c.max_events,'window_minutes':c.window_minutes}
                    model_allowed=c.allow_remote_model
                    observation=True
                rows.append(_entry(kind,c.consent_id,boundary='observation',purpose='goal_source_read',
                    source='mail' if kind.startswith('mail') else 'calendar',destination='local_private_artifact',
                    state=effective if observation else 'denied',revision=c.revision,expiry=c.expires_at,
                    goal_id=c.goal_id,limits={**limits,'affected_jobs_scope':'exact_schedule_consent_bindings'},controls=['revoke'],jobs=consent_jobs(c.consent_id,kind)))
                rows.append(_entry(kind+'_model',c.consent_id,boundary='inference_egress',purpose='goal_source_model_context',
                    source='mail' if kind.startswith('mail') else 'calendar',destination='governed_provider',
                    state=effective if model_allowed else 'denied',revision=c.revision,expiry=c.expires_at,
                    goal_id=c.goal_id,controls=['revoke'],jobs=consent_jobs(c.consent_id,kind)))
        # #1179 retired voice input: historical AudioConsentGrant rows are kept
        # unused and are no longer an effective grant or a revocable control.
        for g in goals.values():
            from src.guardian.source_watch import _goal_admission
            admitted,reason,budget=_goal_admission(g)
            if str(getattr(g.status,'value',g.status))!='active':
                admitted,reason=False,'goal_not_active'
            if admitted and (budget is None or budget.period_expires_at is None):
                admitted,reason=False,'finite_grant_period_required'
            rows.append(_entry('goal',g.id,boundary='observation',purpose='proactive_goal_work',source='goal',destination='governed_jobs',
                state='active' if admitted else 'blocked_'+reason,
                revision=g.revision,expiry=budget.period_expires_at if budget else None,goal_id=g.id,controls=['revoke'] if g.proactive_enabled else [],jobs=jobs(g.id)))
        for b in schedules:
            from src.scheduler import scheduled_jobs
            loaders={'calendar.observe_due_events.v1':scheduled_jobs._load_governed_authority,
                     'gmail.scan_metadata.v1':scheduled_jobs._load_governed_mail_authority,
                     'guardian.run_procedure.v2':scheduled_jobs._load_governed_procedure_authority}
            reason=None
            try:
                loader=loaders.get(b.action_type)
                if loader is None:
                    raise RuntimeError('schedule_action_unsupported')
                await loader(db,{'id':b.scheduled_job_id},b.binding_id)
            except Exception as exc:
                code=str(getattr(exc,'reason_code',None) or getattr(exc,'safe_code',None) or str(exc))
                reason=code if re.fullmatch(r'[a-z0-9_]{1,128}',code) else 'schedule_readiness_unavailable'
            entry=_entry('schedule',b.binding_id,boundary='observation',purpose='scheduled_source_read',source='adapter',destination='governed_jobs',
                state='blocked' if reason else 'active',revision=b.binding_revision,expiry=b.expires_at,goal_id=b.goal_id,controls=['revoke'],jobs=[
                    {'job_id':b.scheduled_job_id,'state':b.state,'kind':'scheduled_job'}])
            entry.update(stored_state=b.state,blocked_reason=reason)
            rows.append(entry)
        for w in await owned(GuardianSourceWatch):
            g=goals.get(w.goal_id)
            from src.goals.repository import deserialize_admission_budget
            budget=deserialize_admission_budget(g) if g else None
            from src.guardian.source_watch import source_watch_service
            reason=None
            try:
                await source_watch_service._assert_read_authority(w,db=db)
            except Exception as exc:
                code=str(getattr(exc,'code',None) or '')
                reason=code if re.fullmatch(r'[a-z0-9_]{1,128}',code) else 'watch_readiness_unavailable'
            entry=_entry('source_watch',w.id,boundary='observation',purpose='source_watch',source='reviewed_source_set',destination='local_evidence',
                state='blocked' if reason else 'active',revision=w.plan_revision,expiry=budget.period_expires_at if budget else None,goal_id=w.goal_id,controls=['revoke'],jobs=[
                    {'job_id':w.active_job_id or w.scheduled_job_id,'state':w.last_status or w.state,'kind':'source_watch'}])
            entry.update(stored_state=w.state,blocked_reason=reason)
            rows.append(entry)
        for a in await owned(ApprovalRequest,'operator_session_id'):
            from src.approval.repository import approval_state_revision
            rows.append(_entry('approval',a.id,boundary='external_mutation',purpose='one_exact_reviewed_action',source='operator_approval',destination='declared_tool',
                state=a.status,revision=approval_state_revision(a),expiry=a.expires_at,controls=['revoke'] if a.status in {'pending','approved'} else []))
        for t in await owned(TelegramTransportState,'operator_session_id'):
            from src.extensions.telegram_transport import telegram_state_revision
            for boundary,purpose,expiry,reference in (
                ('observation','telegram_transit',t.transit_consent_expires_at,t.transit_consent_reference),
                ('inference_egress','telegram_model_context',t.model_consent_expires_at,t.model_consent_reference)):
                active=bool(reference and expiry and expiry.replace(tzinfo=expiry.tzinfo or timezone.utc)>datetime.now(timezone.utc) and not t.revoked_at and t.pairing_state=='paired')
                rows.append(_entry('telegram_model' if boundary=='inference_egress' else 'telegram',t.id,boundary=boundary,purpose=purpose,source='telegram',destination='telegram_transit' if boundary=='observation' else 'governed_provider',
                    state='active' if active else 'denied',revision=telegram_state_revision(t),expiry=expiry,controls=['revoke']))
        # Unique principal is a current-root identity. Repository/address/key
        # remain private; this row describes reviewed mutation mode only.
        gh=(await db.execute(select(GitHubFollowthroughConnection).where(GitHubFollowthroughConnection.owner_principal_id==principal).limit(LIMIT))).scalars().all()
        for c in gh:
            from src.extensions.github_consent import projection
            consent = await projection(c, root)
            rows.append(_entry('github',c.id,boundary='external_mutation',purpose='reviewed_followthrough',source='reviewed_evidence',destination='github_repository',
                state=consent['state'],revision=c.revision,
                limits={'actions':','.join(consent['actions']),'root_bound':consent['root_bound'], 'credential_is_consent':False},
                controls=['revoke'],jobs=[{'job_id':c.active_job_id,'state':'reserved','kind':'publication'}] if c.active_job_id else []))
        # #1264: the first ambient-credential source. The local gh login holds
        # the account's full access; these rows say so and offer revoke.
        # Owned by the operator identity (survives logins), not this login's principal.
        identity_id=getattr(operator,'operator_identity_id',None)
        activity_sources=(await db.execute(select(GitHubActivitySource).where(GitHubActivitySource.owner_identity_id==identity_id).limit(LIMIT))).scalars().all() if identity_id else []
        for a in activity_sources:
            from src.integrations.github_activity import GRANT_SENTENCE
            limits={'credential':'local_gh_cli_login','credential_scope':'full_gh_scope','seraph_requests':'get_only_allowlist',
                'login':a.identity_login,'gh_entry_path':a.gh_entry_path,'statement':GRANT_SENTENCE}
            rows.append(_entry('github_activity',a.id,boundary='observation',purpose='github_activity_evidence',source='local_gh_cli_login',destination='local_evidence',
                state=a.state,revision=a.revision,limits=limits,controls=['revoke']))
            rows.append(_entry('github_activity_model',a.id,boundary='inference_egress',purpose='github_activity_model_context',source='local_gh_cli_login',destination='governed_provider',
                state=a.state if a.model_context_allowed else 'denied',revision=a.revision,limits=limits,controls=['revoke']))
        # #1270: a source of another ownership identity (a lost identity) stays
        # visible and stoppable, in neutral form: no login, gh path or scope.
        others_query=select(GitHubActivitySource)
        if identity_id:
            others_query=others_query.where(GitHubActivitySource.owner_identity_id!=identity_id)
        # Active rows first, so a bounded list never hides an active foreign source.
        from src.integrations.github_activity import active_first
        for a in (await db.execute(active_first(others_query).limit(LIMIT))).scalars().all():
            from src.integrations.github_activity import GRANT_SENTENCE
            rows.append(_entry('github_activity_other_identity',a.id,boundary='observation',purpose='github_activity_evidence',source='local_gh_cli_login',destination='local_evidence',
                state=a.state,revision=a.revision,limits={'owner':'another_ownership_identity','credential':'local_gh_cli_login','statement':GRANT_SENTENCE},
                controls=['revoke'] if a.state=='active' else []))
    # Paired inventory uses raw owner proof; foreign state yields only a neutral
    # reset requirement, never pairing ids, device names or credentials.
    from src.api.nodes import _node_inventory_for_owner
    from src.extensions.state import load_extension_state_payload
    from src.extensions.paired_edge import current_pairing, list_pairings
    payload=load_extension_state_payload()
    for adapter in _node_inventory_for_owner(principal):
        entries=[entry for entry,_ in list_pairings(payload,extension_id=adapter.extension_id,reference=adapter.reference,name=adapter.name)]
        if not entries:
            legacy_entry,_=current_pairing(payload,extension_id=adapter.extension_id,reference=adapter.reference,name=adapter.name)
            if legacy_entry:
                entries=[legacy_entry]
        multi=len(entries)>1
        for entry in entries:
            own=entry.get('owner_principal_id')==principal
            dev_id=str(entry.get('device_id') or '').strip()
            record_id=f'{adapter.reference}#{dev_id}' if (multi and own and dev_id) else adapter.reference
            limits={'extension_id':adapter.extension_id,'reference':adapter.reference}
            if multi and own and dev_id:
                limits['device_id']=dev_id
            rows.append(_entry('node',record_id,boundary='observation',purpose='paired_observation',source='paired_device',destination='local_observation',
                state=str(entry.get('lifecycle') or entry.get('pairing_state') or 'unverified') if own else 're_pair_required',
                revision=int(payload.get('revision') or 0),controls=['revoke'] if own else ['host_local_reset'],
                limits=limits))
    # #1553 (carry-over from the #1549 review): the MCP-backed connector card keeps
    # its allow list in the MCP server entry, not in grant rows (design §5 deviation
    # the lead accepted). Each card-managed server is shown with its allow list and
    # its persisted revision. Like the provider rows, each MCP row is checked on its
    # own (#1368): a row that breaks the panel's bounds is left out, named in a
    # warning, and `mcp_server` is listed as unavailable, while the other rows are
    # still returned.
    try:
        from src.tools.mcp_manager import mcp_manager
        mcp_rows=_mcp_allow_list_rows(mcp_manager)
    except Exception as exc:
        logger.warning('effective grants: MCP allow-list owner failed (%s); MCP rows omitted', type(exc).__name__)
        mcp_rows=None
    if not isinstance(mcp_rows,list):
        if mcp_rows is not None:
            logger.warning('effective grants: MCP allow-list projection is %s, not a list; MCP rows omitted', type(mcp_rows).__name__)
        unavailable.append('mcp_server')
    else:
        skipped=False
        for row in mcp_rows[:LIMIT]:
            problem=_mcp_row_problem(row)
            if problem is not None:
                name=row.get('record_id') if isinstance(row,dict) else None
                logger.warning('effective grants: MCP row %s omitted: failed check %s',
                    name[:128] if isinstance(name,str) else '<unnamed>', problem)
                skipped=True
                continue
            rows.append(row)
        if len(mcp_rows)>LIMIT:
            truncated.append('mcp_server')
        if skipped:
            unavailable.append('mcp_server')
    # #909 supplies its projection via the canonical provider owner. No import
    # fallback can authorize inference; unavailable owner is visibly degraded.
    # Each provider row is checked on its own (#1368): a row that breaks the
    # panel's bounds is left out (fail closed for that row) and named in a
    # warning, and `provider_policy` is listed as unavailable, while the other
    # rows, such as the NEAR TEE egress revoke, are still returned.
    try:
        from src.model_fabric.effective_policy import effective_policy_grants
        provider_rows=await effective_policy_grants(operator)
    except Exception as exc:
        logger.warning('effective grants: provider policy owner failed (%s); provider rows omitted', type(exc).__name__)
        provider_rows=None
    if not isinstance(provider_rows,list):
        if provider_rows is not None:
            logger.warning('effective grants: provider policy projection is %s, not a list; provider rows omitted', type(provider_rows).__name__)
        unavailable.append('provider_policy')
    else:
        skipped=False
        for provider in provider_rows[:LIMIT]:
            problem=_provider_row_problem(provider)
            if problem is not None:
                name=provider.get('grant_id') if isinstance(provider,dict) else None
                logger.warning('effective grants: provider row %s omitted: failed check %s',
                    name[:128] if isinstance(name,str) else '<unnamed>', problem)
                skipped=True
                continue
            provider=dict(provider)
            related=provider['affected_jobs']
            if len(related)>LIMIT:
                truncated.append('provider_affected_jobs')
            provider['affected_jobs']=related[:LIMIT]
            rows.append(provider)
        if len(provider_rows)>LIMIT:
            truncated.append('provider_policy')
        if skipped:
            unavailable.append('provider_policy')
    canonical=json.dumps(rows,sort_keys=True,separators=(',',':'),default=str)
    return {'grants':rows,'snapshot_digest':hashlib.sha256(canonical.encode()).hexdigest(),
        'unavailable':unavailable,'truncated':truncated,'authority_cache':False,
        'generated_at':datetime.now(timezone.utc).isoformat(),'no_learning':True}


class RevokeRequest(BaseModel):
    model_config=ConfigDict(extra='forbid')
    grant_id:str=Field(min_length=1,max_length=512)
    expected_revision:int=Field(ge=0)
    idempotency_key:str=Field(min_length=1,max_length=256)


def _with_body(request, body):
    encoded=json.dumps(body).encode()
    scope=dict(request.scope)
    scope['headers']=[(k,v) for k,v in scope.get('headers',[]) if k.lower()!=b'content-length']+[(b'content-length',str(len(encoded)).encode())]
    async def receive():
        return {'type':'http.request','body':encoded,'more_body':False}
    return Request(scope,receive)


async def revoke(request, body):
    await _operator(request)
    snapshot=await inventory(request)
    selected=next((g for g in snapshot['grants'] if g['grant_id']==body.grant_id),None)
    if not selected or ('revoke' not in selected['controls'] and 'deny' not in selected['controls'] and not (selected['kind']=='approval' and selected['state']=='consumed')):
        raise HTTPException(404,detail={'code':'effective_grant_not_found'})
    kind,record=selected['kind'],selected['record_id']
    controls={'expected_revision':body.expected_revision,'idempotency_key':body.idempotency_key}
    from src.api import calendar, mail, goals, approvals, nodes
    target=_with_body(request,controls)
    files_retried=kind in {'mail_connection','calendar_connection'} and 'stored_results_remaining' in selected['limits']
    if files_retried and selected['state']=='blocked_cleanup':
        # The account is disconnected but its credential cleanup is open. The files do not wait for
        # it, and the owner below may refuse a new request key after a page reload.
        from src.integrations.disconnected_reads import remove_after_disconnect
        left=(await remove_after_disconnect(record))['remaining']
    try:
        if kind in {'mail_connection','calendar_connection'} and selected['state']=='revoked':
            # Already disconnected: only the removal of what its reads stored is left to retry.
            from src.integrations.disconnected_reads import remove_after_disconnect
            result={'stored_results':await remove_after_disconnect(record)}
        elif kind.startswith('calendar_consent'):
            result=await calendar.revoke_consent(target,record)
        elif kind=='calendar_connection':
            result=await calendar.revoke_connection(target,record)
        elif kind.startswith('mail_consent'):
            result=await mail.revoke_consent(target,record)
        elif kind=='mail_connection':
            result=await mail.revoke_connection(target,record)
        elif kind=='goal':
            result=await goals.update_goal(record,goals.GoalUpdate(proactive_enabled=False,expected_revision=body.expected_revision),target)
        elif kind=='schedule':
            result=await calendar.revoke_schedule(_with_body(request,{'expected_binding_revision':body.expected_revision,'idempotency_key':body.idempotency_key}),record)
        elif kind=='github_activity_other_identity':
            from src.integrations.github_activity import stop_other_identity_github_activity,GitHubActivityRevokeRequest
            result=await stop_other_identity_github_activity(record,GitHubActivityRevokeRequest(expected_revision=body.expected_revision),target)
        elif kind.startswith('github_activity'):
            from src.integrations.github_activity import revoke_github_activity,GitHubActivityRevokeRequest
            result=await revoke_github_activity(GitHubActivityRevokeRequest(expected_revision=body.expected_revision),target)
        elif kind=='github':
            from src.extensions.github_followthrough import revoke_github_connection,ConnectionRevokeRequest
            result=await revoke_github_connection(ConnectionRevokeRequest(expected_revision=body.expected_revision),target)
        elif kind.startswith('telegram'):
            from src.api.telegram import default_telegram_transport
            operator=await _operator(request)
            from src.extensions.telegram_transport import TelegramTransportError
            try:
                result=await default_telegram_transport.revoke(owner_principal_id=operator.principal.principal_id,operator_session_id=operator.session_id,expected_revision=body.expected_revision)
            except TelegramTransportError as exc:
                raise HTTPException(409,detail={'code':exc.code}) from exc
        elif kind=='source_watch':
            from src.guardian.source_watch import update_source_watch, SourceWatchUpdateRequest
            result=await update_source_watch(record,SourceWatchUpdateRequest(expected_plan_revision=body.expected_revision,state='revoked'),target)
        elif kind=='approval':
            result=await approvals.revoke_unconsumed_approval(record,approvals.ApprovalRevokeRequest(expected_revision=body.expected_revision),target)
        elif kind=='node':
            result=await nodes.revoke_node_pairing(nodes.NodePairingMutationRequest(**selected['limits'],expected_revision=body.expected_revision),target)
        elif kind=='provider_policy':
            from src.model_fabric.effective_policy import revoke_effective_policy
            result=await revoke_effective_policy(request,body)
        else:
            raise HTTPException(404,detail={'code':'effective_grant_not_found'})
    except HTTPException as exc:
        files_only=exc.status_code < 500 and files_retried and selected['state']=='blocked_cleanup'
        if exc.status_code < 500 and not files_only:
            raise
        readback=await inventory(request)
        if files_only:
            # The owner refused this key, so only the files were handled; repeating it would not help the credential.
            return {'status':'partial_failure','local_state':'blocked_cleanup','local_fence_confirmed':True,
                'stored_results_remaining':'unknown' if left is None else left,
                'external_revocation':'not_confirmed','recovery_action':'remove_access_at_provider',
                'grant_id':body.grant_id,'readback':readback,'no_learning':True}
        current=next((g for g in readback['grants'] if g['grant_id']==body.grant_id),None)
        return {'status':'partial_failure','local_state':current['state'] if current else 'unconfirmed',
            'local_fence_confirmed':bool(current and current['state'] in {'revoked','blocked_cleanup','denied','paused','blocked'}),
            'external_revocation':'not_confirmed','recovery_action':'retry_same_request_and_read_owner_metadata',
            'grant_id':body.grant_id,'readback':readback,'no_learning':True}
    readback=await inventory(request)
    if isinstance(result,dict) and result.get('outcome')=='already_consumed':
        return {'status':'already_consumed','external_revocation':'not_confirmed','grant_id':body.grant_id,'readback':readback,'no_learning':True}
    stored=result.get('stored_results') if isinstance(result,dict) else None
    if stored is not None and stored['remaining']!=0:
        return {'status':'partial_failure','local_state':'revoked','local_fence_confirmed':True,
            'stored_results_remaining':'unknown' if stored['remaining'] is None else stored['remaining'],
            'external_revocation':'not_requested','recovery_action':'retry_stored_result_removal',
            'grant_id':body.grant_id,'readback':readback,'no_learning':True}
    return {'status':'local_revocation_confirmed','external_revocation':'not_requested',
        'grant_id':body.grant_id,'readback':readback,'no_learning':True}

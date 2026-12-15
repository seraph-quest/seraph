"""One checked native tool-completion call on Seraph's existing own-server lane."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress

from config.settings import settings
from src.agent.direct_chat import direct_chat_context_timeout
from src.auth.coach_phone import coach_phone_inference
from src.auth.service import AuthenticatedOperator
from src.coach.preset import RUNTIME_PATH
from src.llm_runtime import _finish_request, _own_server_completion_sync, _register_request
from src.model_fabric.caller_context import build_canonical_inference_context
from src.model_fabric.contracts import ModelCapability, OWN_SERVER_PROVIDER_KIND
from src.runtime_plugins.agent_turns import CordisTurn, TurnBlocked
from src.utils.background import track_task


async def complete_own_server_step(
    operator: AuthenticatedOperator,
    turn: CordisTurn,
    messages: list[dict],
    tools: list[dict],
    provider_block: Callable[[], str | None],
):
    output_limit = min(int(settings.model_max_tokens), 1000)
    context = build_canonical_inference_context(
        RUNTIME_PATH,
        payload={"messages": messages, "tools": tools},
        output_tokens=output_limit,
        timeout_seconds=direct_chat_context_timeout(RUNTIME_PATH),
        principal=operator.principal,
        extra_capabilities=(ModelCapability.TOOL_USE,),
    )
    if context.allowed_provider_kinds != (OWN_SERVER_PROVIDER_KIND,):
        raise TurnBlocked("coach_near_attestation_required")
    await turn.check_live()

    def before_contact() -> str | None:
        try:
            turn.run_sync(turn.check_live())
        except TurnBlocked as error:
            return error.reason_code
        return provider_block()

    _register_request(context.request_id)
    # A phone turn's model call is admitted under its pairing proof (#1478); the
    # worker thread copies this context when it starts.
    with coach_phone_inference(operator):
        worker = track_task(asyncio.to_thread(
            _own_server_completion_sync, messages=messages, temperature=0.3,
            max_tokens=output_limit, request_context=context, request_id=context.request_id,
            runtime_path=RUNTIME_PATH, tools=tools, tool_choice="auto", agent=True,
            before_provider_contact=before_contact,
        ), name="coach_own_server_step")
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        turn.cancel()
        # The existing transport uses the exact short request deadline. Reap
        # its worker before losing the turn's last accountable operation.
        with suppress(Exception):
            await asyncio.shield(worker)
        raise
    finally:
        _finish_request(context.request_id)

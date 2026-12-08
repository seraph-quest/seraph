"""Daily briefing — generates and delivers a morning briefing."""

import asyncio
import logging
from src.utils.clock import get_clock

from config.settings import settings
from src.audit.runtime import log_background_task_event, log_scheduler_job_event
from src.llm_runtime import completion_with_fallback
from src.scheduler.guardian_runtime import GuardianBlocked, guardian_completion_fn, report_guardian_blocked, report_guardian_succeeded
from src.memory.hybrid_retrieval import retrieve_hybrid_memory
from src.model_fabric.caller_context import build_canonical_inference_context
from src.models.schemas import WSResponse

logger = logging.getLogger(__name__)

_BRIEFING_PROMPT = """\
You are Seraph, a guardian intelligence. Generate a concise morning briefing for your human.

Be calm, direct, and useful. Use bullet points for clarity.

## User Identity
{soul}

## Today's Context
{context}

## Upcoming Events
{events}

## Active Goals
{goals}

## Relevant Memories
{memories}

Write a short morning briefing (3-6 sentences) covering:
1. A warm greeting appropriate to the time/day
2. Key events or deadlines today
3. Priority check-in — what should they focus on?
4. Any relevant memories or patterns worth noting

Be concise. No preamble. Just the briefing text."""


async def _get_relevant_memories() -> tuple[str, bool]:
    """Fetch canonical, tombstone-filtered memory context for the briefing."""

    retrieval = await retrieve_hybrid_memory(
        query="daily priorities and routines",
        limit=3,
    )
    if retrieval.context:
        return retrieval.context, retrieval.degraded
    if retrieval.degraded:
        reason = "canonical_memory_read_unavailable"
        if retrieval.diagnostics:
            reason = str(retrieval.diagnostics[0].get("reason") or reason)
        await log_background_task_event(
            task_name="daily_briefing_inputs",
            outcome="degraded",
            details={
                "source": "relevant_memories",
                "fallback_value": "No relevant memories yet.",
                "error": reason,
            },
        )
    return "No relevant memories yet.", retrieval.degraded


async def run_daily_briefing() -> None:
    """Generate and send the morning briefing to connected clients."""
    started_at = get_clock().perf_counter()
    try:
        from src.observer.manager import context_manager

        ctx = await context_manager.refresh()

        # Gather context data
        from src.memory.soul import read_soul
        soul = read_soul()

        events_text = ("Calendar unavailable: events could not be read, so do not assume a free day."
                       if ctx.calendar_unavailable else "No events scheduled.")
        if ctx.upcoming_events:
            lines = []
            for e in ctx.upcoming_events:
                lines.append(f"- {e.get('summary', '?')} at {e.get('start', '?')}")
            events_text = "\n".join(lines)

        goals_text = ctx.active_goals_summary or "No active goals."

        memories_text, memories_degraded = await _get_relevant_memories()
        degraded_inputs = []
        if memories_degraded:
            degraded_inputs.append("relevant_memories")
        if ctx.calendar_unavailable:
            degraded_inputs.append("calendar")
        data_quality = "degraded" if degraded_inputs else "good"

        context_text = ctx.to_prompt_block()

        prompt = _BRIEFING_PROMPT.format(
            soul=soul,
            context=context_text,
            events=events_text,
            goals=goals_text,
            memories=memories_text,
        )

        try:
            transport_messages = [{"role": "user", "content": prompt}]
            # #1020: the same call, on the guardian loop its owner row selects.
            response = await guardian_completion_fn("guardian.daily_briefing", completion_with_fallback)(
                messages=transport_messages,
                temperature=0.6,
                max_tokens=512,
                timeout=settings.agent_briefing_timeout,
                runtime_path="daily_briefing",
                request_context=build_canonical_inference_context(
                    "daily_briefing",
                    payload=transport_messages,
                    output_tokens=512,
                    timeout_seconds=settings.agent_briefing_timeout,
                ),
            )
        except asyncio.TimeoutError:
            logger.warning("daily_briefing: LLM timed out after %ds", settings.agent_briefing_timeout)
            await log_scheduler_job_event(
                job_name="daily_briefing",
                outcome="timed_out",
                details={
                    "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                    "timeout_seconds": settings.agent_briefing_timeout,
                },
            )
            return
        except GuardianBlocked as exc:
            # The guardian loop refused the call or its output: nothing is delivered.
            await report_guardian_blocked("daily_briefing", exc, started_at=started_at)
            return

        briefing_text = response.choices[0].message.content.strip()

        from src.observer.delivery import deliver_or_queue

        message = WSResponse(
            type="proactive",
            content=briefing_text,
            intervention_type="advisory",
            urgency=3,
            reasoning="Scheduled morning briefing",
        )
        await deliver_or_queue(message, is_scheduled=True)
        await log_scheduler_job_event(
            job_name="daily_briefing",
            outcome="succeeded",
            details={
                "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                "response_length": len(briefing_text),
                "upcoming_event_count": len(ctx.upcoming_events),
                "data_quality": data_quality,
                "degraded_inputs": degraded_inputs,
            },
        )
        await report_guardian_succeeded("daily_briefing")
        logger.info("daily_briefing: delivered morning briefing")

    except Exception as exc:
        await log_scheduler_job_event(
            job_name="daily_briefing",
            outcome="failed",
            details={
                "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                "error": str(exc),
            },
        )
        logger.exception("daily_briefing failed")

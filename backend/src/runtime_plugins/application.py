"""Compose the application: the activation that once ran as the FastAPI lifespan (#1211, #1026 §7 phase 3).

``create_app()`` (``src.app``) is a pure factory: it builds routes and
middleware and starts nothing. Only the worker entry (``managed_serving``)
and the management-only entry (``management_serving``) call
``compose_application``. It validates the booted profile, takes the
workspace owner lease, activates the mandatory providers first and then
starts the services of a full or a management-only boot, in the order the
lifespan used; its exit runs the #1024 shutdown order and releases the lease
last.

While an application is composed, ``app.state.composition`` names the boot
(``full`` or ``management_only``). An application that is served without it,
such as a hand-run ``uvicorn src.app:create_app --factory``, answers every
request with the typed 503 ``application_not_composed``
(``ApplicationCompositionMiddleware``) and starts nothing.

Importing this module starts nothing.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from config.settings import settings
from src.extensions.registry import default_manifest_roots_for_workspace
from src.llm_logger import init_llm_logging
from src.memory.soul import ensure_soul_exists
from src.runbooks.manager import runbook_manager
from src.runtime_plugins.bridge import CordisHost, canonical_cordis_host, cordis_host
from src.scheduler.engine import init_scheduler, shutdown_scheduler, sync_scheduled_jobs
from src.skills.manager import skill_manager
from src.starter_packs.manager import starter_pack_manager
from src.tools.mcp_manager import mcp_manager
from src.utils.background import drain_tracked_tasks, join_tracked_threads
from src.workflows.manager import workflow_manager

_IMPORTED_CORDIS_HOST = cordis_host


def _resolved_cordis_host() -> CordisHost:
    # Fall back to bridge's canonical singleton if this module was first imported
    # while bridge.cordis_host was patched, while preserving explicit
    # application.cordis_host monkeypatches in tests.
    return cordis_host if cordis_host is not _IMPORTED_CORDIS_HOST else canonical_cordis_host()

COMPOSITION_ALREADY_RUNNING = "composition_already_running"


class CompositionAlreadyRunning(RuntimeError):
    """A second ``compose_application`` in a process whose composition is live (#1026).

    One process holds one composition: its provider worker, state gate and
    booted profile are process-wide, so a second one would replace them and,
    on its exit, detach the live worker and clear the live profile.
    """

    reason_code = COMPOSITION_ALREADY_RUNNING

    def __init__(self) -> None:
        super().__init__(f"{COMPOSITION_ALREADY_RUNNING}: this process already holds a runtime composition; "
                         "run another application in its own process")


# Set while a composition runs, from its check until its profile is released (#1026). The
# attached worker alone left a window: a second composition starting on another thread
# before the first attached its worker passed the check too.
_COMPOSING_LOCK = threading.Lock()
_COMPOSING = [False]


def _claim_composition() -> None:
    from src.runtime_plugins.worker import current_worker
    with _COMPOSING_LOCK:
        if _COMPOSING[0] or current_worker() is not None:
            raise CompositionAlreadyRunning()
        _COMPOSING[0] = True


def _release_composition() -> None:
    with _COMPOSING_LOCK:
        _COMPOSING[0] = False


@asynccontextmanager
async def compose_application(app: FastAPI):
    from src.runtime_plugins.profiles import CompositionProfileInvalid, boot_profile, recovery_text, release_profile

    # #1026: refused before anything is validated, attached or released, so the live
    # composition's worker, state gate and booted profile stay exactly as they are.
    _claim_composition()
    try:
        # ADR-036 §3/§6 (#1204): validate the named profile and its patch layers
        # before any provider activates; a refused composition never boots.
        try:
            boot_profile()
        except CompositionProfileInvalid as exc:
            logging.getLogger(__name__).error(recovery_text(exc))
            raise
        try:
            async with _provider_worker(app):
                yield
        finally:
            release_profile()
    finally:
        _release_composition()


def _log_agent_command_host() -> None:
    """Say once at startup what agent command tools can do on this host (#1103, ADR-038, #1129).

    Decided without probing: Windows never provides the process sandbox, and
    a container under an AppArmor profile other than seraph-backend cannot
    mount it (#1135), so their typed reason is known. On macOS ``run_command``
    runs in the Seatbelt sandbox and ``start_process`` is always refused. Any
    other Linux host or container, and macOS, is probed at its first command
    and reports its own reason then.
    """
    from src.execution.process_isolation import (
        CONTAINER_APPARMOR_REMEDY, apparmor_label, container_apparmor_blocks, in_container)

    if sys.platform == "darwin":
        logging.getLogger(__name__).info(
            "Agent commands on macOS: run_command runs in the Seatbelt sandbox (checked at the first command); "
            "start_process is refused (process_isolation_unavailable:macos_listeners_not_supported) because the "
            "macOS sandbox cannot keep a server's port on this computer only")
    elif sys.platform != "linux":
        logging.getLogger(__name__).warning(
            "Agent command tools are blocked on this host (process_isolation_unavailable:platform_unsupported): "
            "they need the Linux bubblewrap sandbox or the macOS Seatbelt sandbox")
    elif in_container() and container_apparmor_blocks(apparmor_label()):
        logging.getLogger(__name__).warning(
            "Agent command tools are blocked in this container "
            "(process_isolation_unavailable:container_apparmor_profile_missing): %s", CONTAINER_APPARMOR_REMEDY)


async def _stop_agent_processes() -> None:
    """Stop and reap every sandboxed agent command before the owner lease is released (#1103).

    New launches are refused first, launches already past the fence are
    awaited until registered, then every child is stopped. Sandboxes also
    die with this process (``--die-with-parent``), so none outlives the
    backend; this step makes that happen while the lease is still held, so a
    maintenance command can never observe a live command's writes.
    """
    module = sys.modules.get("src.tools.process_tools")
    if module is None:
        return  # no command was ever started by this process

    def stop_all() -> None:
        manager = module.process_runtime_manager
        with manager.launches_blocked():
            receipt = manager.stop_all_processes()
        if receipt["unknown"] or receipt["failed"] or receipt["conflict"]:
            logging.getLogger(__name__).warning("Agent commands not proven stopped at shutdown: %s", receipt)

    try:
        await asyncio.to_thread(stop_all)
    except Exception:
        logging.getLogger(__name__).exception("Agent command shutdown cleanup failed")


async def _stop_local_model_packs() -> None:
    """Stop and reap every managed opt-in local llama.cpp child process on shutdown."""
    module = sys.modules.get("src.model_fabric.local_model_pack")
    if module is None:
        return
    try:
        await module.local_model_pack_manager.shutdown()
    except Exception:
        logging.getLogger(__name__).exception("Local model pack shutdown cleanup failed")


async def _create_workspace_defaults() -> None:
    """Create what every workspace has, also in a management-only start (#1138).

    A backup requires these paths, so that an empty or wrong directory is never
    archived as a workspace.
    """
    import shutil

    defaults = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "defaults")  # src/defaults
    for name in ("mcp-servers", "stdio-proxies"):
        target = os.path.join(settings.workspace_dir, f"{name}.json")
        source = os.path.join(defaults, f"{name}.default.json")
        if not os.path.exists(target) and os.path.isfile(source):
            os.makedirs(settings.workspace_dir, exist_ok=True)
            shutil.copy2(source, target)
    for name in ("artifacts", "extensions", "skills", "runbooks", "workflows"):
        os.makedirs(os.path.join(settings.workspace_dir, name), exist_ok=True)
    if settings.deployment_environment.strip().lower() not in {"prod", "production"}:
        return
    await _ensure_unused_vault_key()


async def _ensure_unused_vault_key() -> None:
    """Create the vault key while no secret is stored yet; a backup of a production root requires it."""
    try:
        from sqlalchemy import select
        from src.db.engine import get_session
        from src.db.models import Secret
        from src.vault.crypto import ensure_vault_key

        async with get_session() as db:
            has_secrets = (await db.execute(select(Secret.id).limit(1))).first() is not None
        # With stored secrets a missing key is lost, not new: backup and the vault report it.
        if not has_secrets:
            ensure_vault_key()
    except Exception:
        logging.getLogger(__name__).warning("The vault key could not be created at startup", exc_info=True)


@asynccontextmanager
async def _provider_worker(app: FastAPI):
    # Python hosts the mandatory providers (#1024): the worker takes the
    # workspace owner lease (production: the container preflight proves the
    # /app/data bind, and the same lock inode is held for the whole backend
    # lifetime so host backup/restore cannot observe or replace a live
    # generation), then activates state, authority, audit and tasks or aborts.
    from src.runtime_plugins.managed_serving import managed_listener
    from src.runtime_plugins.management_only import management_only_cause
    from src.runtime_plugins.worker import ProviderWorker, attach

    _log_agent_command_host()
    from src.model_fabric.retirement import log_retired_local_model_env  # ADR-040: names only, never blocks
    log_retired_local_model_env()
    # #1210: without the reviewed Cordis runtime the launcher asks for the management-only boot.
    cause = management_only_cause()
    # #1210: a backend a managed launcher started owns its workspace in every deployment environment.
    worker = attach(ProviderWorker(hold_workspace_lock=managed_listener() is not None or cause is not None
                                   or settings.deployment_environment.strip().lower() in {"prod", "production"}))
    app.state.provider_worker = worker
    shutdown_error: Exception | None = None
    try:
        worker.acquire_workspace()
    except BaseException:
        worker.detach()
        raise
    # One outer try/finally from here: every failure point releases the lock,
    # disposes the engine and disconnects MCP.
    try:
        await worker.activate()
        await _create_workspace_defaults()
        if cause is None:
            services = _full_services(app)
        else:
            services = _management_only_services(cause)
        from src.api.documents import document_service_lifecycle
        async with services:
            try:
                # The document read provider ran as the documents router's lifespan, which FastAPI
                # merged innermost into the application's (#1330); it keeps that place in both boots.
                async with document_service_lifecycle(app):
                    # Served from here on; the previous value (None for an application the factory
                    # just built) comes back as soon as the shutdown begins.
                    try:
                        previous = app.state.composition
                    except AttributeError:
                        previous = None
                    app.state.composition = "full" if cause is None else "management_only"
                    try:
                        yield
                    finally:
                        app.state.composition = previous
            finally:
                # First teardown step, before the services stop (#1024): a
                # maintenance step still draining is aborted, never turned into
                # a backup by the holders shutdown is about to close.
                worker.begin_shutdown()
    finally:
        try:
            # #1103: sandboxed agent commands stop first, long before the
            # workspace owner lease is released below.
            await _stop_agent_processes()
            await _stop_local_model_packs()
            try:
                from src.extensions.telegram_live_service import stop_polling_loop
                await stop_polling_loop()
            except Exception:
                logging.getLogger(__name__).exception("Telegram live polling shutdown cleanup failed")
            mcp_manager.disconnect_all()
        finally:
            try:
                await drain_tracked_tasks(timeout_seconds=5.0)
                # Sync-path audit writers run on their own threads; let them
                # finish before the engine is disposed (#1223).
                await asyncio.to_thread(join_tracked_threads, timeout_seconds=5.0)
            except Exception as exc:
                shutdown_error = exc
            finally:
                try:
                    # A running in-process maintenance step (#1024) ends before the
                    # gate closes and the lease it runs under is released.
                    try:
                        await worker.wait_maintenance()
                    finally:
                        worker.close_gate()
                finally:
                    try:
                        await worker.close_state()
                    finally:
                        try:
                            worker.release_workspace()
                        finally:
                            worker.detach()
    if shutdown_error is not None:
        raise shutdown_error


async def _reconcile_operator_auth_mode() -> None:
    """Ensure or retire the local no-login root and audit the auth mode (#1161)."""
    from src.auth.service import AUTH_MODE_LOCAL_NO_LOGIN, reconcile_local_operator_root

    from src.audit.repository import audit_repository

    status = await reconcile_local_operator_root()
    if status.get("mode") != AUTH_MODE_LOCAL_NO_LOGIN and not status.get("local_root_retired"):
        return
    local = status.get("mode") == AUTH_MODE_LOCAL_NO_LOGIN
    try:
        await audit_repository.log_event(
            event_type="operator_auth_mode",
            actor="system",
            tool_name="operator_auth",
            risk_level="high" if local else "medium",
            policy_mode="full",
            summary=(
                "Local single-operator mode without login is active (loopback only)"
                if local
                else "Local no-login operator root retired because the mode is off"
            ),
            details=status,
        )
    except Exception:
        logging.getLogger(__name__).warning("operator auth mode audit could not be recorded", exc_info=True)


@asynccontextmanager
async def _management_only_services(cause: str):
    """The services of a management-only boot (#1210, #1026 D3): management, settings and retention.

    Nothing of ``_full_services`` starts: no agent service, scheduler or
    dispatch lifecycle, capability seam, adapter or Cordis child. Every seam and
    the adapter gate stay closed for the whole boot.
    """
    from src.runtime_plugins.adapters import adapter_gate
    from src.runtime_plugins.browser_seam import browser_seam
    from src.runtime_plugins.calendar_seam import calendar_seam
    from src.runtime_plugins.coach_seam import coach_seam
    from src.runtime_plugins.connectors_seam import connectors_seam
    from src.runtime_plugins.documents import documents_seam
    from src.runtime_plugins.external_adapters import external_adapters_seam
    from src.runtime_plugins.github_seam import github_seam
    from src.runtime_plugins.interfaces import interface_gate
    from src.runtime_plugins.lifecycle import runtime_lifecycle
    from src.runtime_plugins.mail_seam import mail_seam
    from src.runtime_plugins.management_only import management_only_reason, management_only_recovery
    from src.runtime_plugins.profiles import booted_profile, record_env_base_layer
    from src.runtime_plugins.repository_seam import repository_seam
    from src.runtime_plugins.sandbox_seam import sandbox_seam

    from src.runtime_plugins.bridge import select_composition_host
    from src.runtime_plugins.native_host import native_host

    reason = management_only_reason(cause)
    resolved_cordis = _resolved_cordis_host()
    active_host = select_composition_host(override=resolved_cordis)
    seams = (browser_seam, documents_seam, sandbox_seam, repository_seam, external_adapters_seam, mail_seam,
             calendar_seam, github_seam, connectors_seam, coach_seam)
    adapter_gate.begin(declined=reason)
    for seam in seams:
        seam.begin(reason)
    resolved_cordis.decline(cause)
    if active_host is not resolved_cordis:
        active_host.decline(cause)
    elif native_host is not active_host and not native_host.admitting:
        native_host.decline(cause)
    runtime_lifecycle.decline(reason)
    logging.getLogger(__name__).error("%s", management_only_recovery(reason))
    try:
        await _reconcile_operator_auth_mode()
        await record_env_base_layer()
        ensure_soul_exists()
        from src.observer.manager import context_manager
        try:
            # The settings routes show and change the operator's persisted modes, never the defaults.
            from src.api.profile import get_or_create_profile
            profile = await get_or_create_profile()
            context_manager.use_saved_modes(profile)
        except Exception:
            # Nothing saved is not a failure: that read creates a row with the defaults.
            context_manager.use_strictest_modes()
            logging.getLogger(__name__).warning(
                "Failed to load persisted settings; using the strictest modes until they can be read", exc_info=True)
        try:
            # The startup retention pass (#1092) runs here as in a full boot.
            from src.runtime_plugins.bound_adapters import purge_cordis_mail_results
            await purge_cordis_mail_results()
        except Exception:
            logging.getLogger(__name__).warning("Cordis mail result purge deferred at startup", exc_info=True)
        try:
            # Stored reads of disconnected accounts go here as in a full boot: that never depends on Node.
            from src.integrations.disconnected_reads import remove_stored_reads
            remaining_reads = await remove_stored_reads()
            if remaining_reads:
                logging.getLogger(__name__).warning("%d stored read(s) of disconnected accounts could not be deleted", remaining_reads)
        except Exception:
            logging.getLogger(__name__).warning("Removal of disconnected accounts' stored reads deferred at startup", exc_info=True)
        init_scheduler(retention_only=True)
        booted = booted_profile()
        await interface_gate.attach(active_host, bundles=None if booted is None else booted.profile.bundles,
                                    management_only=cause)
        yield
    finally:
        interface_gate.detach()
        shutdown_scheduler()
        adapter_gate.detach()
        runtime_lifecycle.decline(None)
        resolved_cordis.decline(None)
        if active_host is not resolved_cordis:
            active_host.decline(None)
        elif native_host is not active_host and not native_host.admitting:
            native_host.decline(None)
        for seam in seams:
            await seam.detach()


async def _run_adr043_boot_recovery(source: object) -> None:
    """Record ADR-043 boot orphans and attempt fail-soft kernel-proof reconciliation.

    Runs inside ``with current_task_service():`` after
    ``repository_source_service`` is attached and strictly before
    ``init_scheduler()``. Never crashes server boot if an orphan cannot be
    proven dead or recovered.
    """
    log = logging.getLogger(__name__)
    from sqlalchemy import select
    from sqlmodel import col, desc

    from src.db.engine import get_session
    from src.db.models import WorkBoardAttempt, WorkflowRunState
    from src.execution.repo_restart_reconciler import (
        RepoRestartRecoveryError,
        repo_restart_reconciler,
    )
    from src.workflows.repo_restart_recovery import record_boot_orphans

    try:
        orphan_ids = await record_boot_orphans(source)
    except Exception:
        log.warning("ADR-043 boot orphan recording failed; continuing boot fail-soft", exc_info=True)
        return

    if not orphan_ids:
        return

    log.warning("ADR-043 boot recovery detected %d orphaned repository run(s)", len(orphan_ids))
    for job_id in sorted(orphan_ids):
        try:
            async with get_session() as db:
                run = (
                    await db.execute(
                        select(WorkflowRunState).where(col(WorkflowRunState.run_identity) == job_id)
                    )
                ).scalar_one_or_none()
                if run is None:
                    log.warning("ADR-043 boot recovery skipped missing run job_id=%s", job_id)
                    continue
                owner_principal_id = str(run.owner_principal_id or "")
                if not owner_principal_id:
                    log.warning("ADR-043 boot recovery skipped run without owner job_id=%s", job_id)
                    continue
                attempt = (
                    await db.execute(
                        select(WorkBoardAttempt)
                        .where(
                            col(WorkBoardAttempt.workflow_run_id) == job_id,
                            col(WorkBoardAttempt.ended_at).is_(None),
                        )
                        .order_by(
                            desc(col(WorkBoardAttempt.created_at)),
                            desc(col(WorkBoardAttempt.attempt_id)),
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
                task_id = attempt.task_id if attempt is not None else None
                attempt_id = attempt.attempt_id if attempt is not None else None

            receipt = await repo_restart_reconciler.reconcile_run(
                owner_principal_id=owner_principal_id,
                job_id=job_id,
                task_id=task_id,
                attempt_id=attempt_id,
                source_service=source,
                jobs=getattr(source, "jobs", None),
            )
            log.info(
                "ADR-043 boot recovery reconciled job_id=%s outcome=%s reason=%s",
                job_id,
                receipt.outcome.value,
                receipt.reason,
            )
        except RepoRestartRecoveryError as exc:
            log.warning(
                "ADR-043 boot recovery held job_id=%s code=%s message=%s",
                job_id,
                exc.code.value,
                exc.message,
            )
        except Exception:
            log.warning(
                "ADR-043 boot recovery failed unexpectedly for job_id=%s; leaving orphan visible",
                job_id,
                exc_info=True,
            )


@asynccontextmanager
async def _full_services(app: FastAPI):
    """Start and stop the services; their ``.stop()`` calls run with the gate open."""
    # #1209: from here until the adapter gate is attached, an optional adapter's job is refused
    # in this process (the boot window), never admitted by an undecided gate.
    from src.runtime_plugins.adapters import adapter_gate as _boot_adapter_gate
    _boot_adapter_gate.begin()
    # The provider worker's activation already ran init_db (#1024), so the
    # #1161 auth-mode reconcile runs here, against the open state gate.
    await _reconcile_operator_auth_mode()
    # ADR-036 §6 removal path (#1206): log and audit each deprecated or retired
    # composition env flag this boot still sees set. Best effort; never blocks boot.
    from src.runtime_plugins.profiles import record_env_base_layer
    await record_env_base_layer()
    from src.conversation.task_context import TaskContinuityService
    from src.work_board.repository import WorkBoardRepository
    from src.agent.session import session_manager
    from src.work_board.general_task import current_task_service
    from src.integrations.connection_sync import ConnectionSyncService
    from src.work_board.dispatcher import _dispatcher
    from src.guardian.goal_programmes import goal_programme_service
    from src.memory.task_methods import current_method
    continuity = None
    connection_sync_runtime = None
    try:
        connection_sync_runtime = ConnectionSyncService()
        await connection_sync_runtime.start()
        app.state.connection_sync_runtime = connection_sync_runtime
        _dispatcher.connection_sync_runtime = connection_sync_runtime
        continuity = TaskContinuityService(WorkBoardRepository())
        app.state.task_continuity = continuity
        await continuity.start()
        session_manager.bind_task_continuity(app.state.task_continuity)
        # Hydrate the trusted OpenRouter vault credential before any scheduler or
        # canonical inference path resolves a provider profile.  Failure remains
        # visible as configuration_required through the normal status surfaces;
        # the exception is never allowed to trigger a provider call.
        try:
            from src.model_fabric.configuration import hydrate_openrouter_credential

            await hydrate_openrouter_credential()
        except Exception:
            logging.getLogger(__name__).warning(
                "OpenRouter credential hydration failed; inference remains fail-closed",
                exc_info=True,
            )
        # Reload persisted scoped seraph-mcp-serve bearer tokens from vault
        # (fail-closed per vault row owner; never blocks boot on empty/degraded vault).
        try:
            from src.auth.middleware import reload_mcp_serve_tokens_from_vault

            reloaded_mcp_tokens = await reload_mcp_serve_tokens_from_vault()
            if reloaded_mcp_tokens:
                logging.getLogger(__name__).info(
                    "Reloaded %d seraph-mcp-serve token binding(s) from vault",
                    reloaded_mcp_tokens,
                )
        except Exception:
            logging.getLogger(__name__).warning(
                "seraph-mcp-serve token reload from vault failed; tokens remain fail-closed",
                exc_info=True,
            )
        # ADR-035: publish the route-scoped revoke of stored OpenRouter routes
        # once, before any scheduler or inference path runs. Idempotent; a
        # failure is logged and surfaced as degraded, never a startup crash.
        from src.model_fabric.configuration import run_openrouter_route_revoke_at_boot

        run_openrouter_route_revoke_at_boot()
        # Recover expired durable invocation leases before scheduler jobs can
        # observe an old ``running`` occurrence and incorrectly skip it.  Recovery
        # is fail-closed and operator-visible; a failed recovery is not hidden as
        # a healthy startup.
        try:
            # Retention for Cordis-originated Gmail reads (#1092): encrypted owner
            # artifacts of a revoked consent or an ended login are deleted at startup as well.
            from src.runtime_plugins.bound_adapters import purge_cordis_mail_results

            await purge_cordis_mail_results()
        except Exception:
            logging.getLogger(__name__).warning("Cordis mail result purge deferred at startup", exc_info=True)
        try:
            from src.workflows.job_runtime import durable_job_repository

            recovered_jobs = await durable_job_repository.recover_stale_jobs()
            if recovered_jobs:
                logging.getLogger(__name__).warning(
                    "Recovered %d stale durable job(s) during startup",
                    len(recovered_jobs),
                )
        except Exception:
            logging.getLogger(__name__).exception(
                "Durable job restart recovery failed; stale work remains operator-visible"
            )
        try:
            # Reads of a disconnected Google account: left by a crash, by a failed
            # deletion, or by a Disconnect from before it removed them. After job recovery, so the
            # receipts of reads it settled are marked as well.
            from src.integrations.disconnected_reads import remove_stored_reads

            remaining_reads = await remove_stored_reads()
            if remaining_reads:
                logging.getLogger(__name__).warning("%d stored read(s) of disconnected accounts could not be deleted", remaining_reads)
        except Exception:
            logging.getLogger(__name__).warning("Removal of disconnected accounts' stored reads deferred at startup", exc_info=True)
        # Routine installs stage workflow/package bytes outside discoverable roots
        # until their canonical selector transaction commits. Reconcile committed
        # staging, and remove only proven uncommitted staging, before scheduler
        # work can discover a partial procedure after a process crash.
        try:
            from src.workflows.routines import routine_service

            recovered_installs = await routine_service.recover_pending_installs()
            blocked_installs = sum(1 for item in recovered_installs if item.get("status") == "blocked")
            if recovered_installs:
                logging.getLogger(__name__).warning(
                    "Routine install restart recovery inspected %d staging tree(s); %d remain blocked",
                    len(recovered_installs),
                    blocked_installs,
                )
        except Exception:
            logging.getLogger(__name__).exception(
                "Routine install restart recovery failed; partial staging remains non-discoverable"
            )
        # #1179 retired voice input; the audio ingress worker and its restart
        # cleanup are gone. A one-shot best-effort pass removes recordings the
        # retired worker may have left in its fixed default quarantine root.
        from src.guardian.retired_audio_quarantine import cleanup_retired_audio_quarantine_at_startup
        cleanup_retired_audio_quarantine_at_startup()
        # Settled audio documentation staging (a historical liability record,
        # not voice input) is still reconciled here.
        try:
            from src.model_fabric.repository import ModelFabricRepository

            documentary_cleanup = await ModelFabricRepository().cleanup_settled_audio_documentation()
            if documentary_cleanup['inspected']:
                logging.getLogger(__name__).warning(
                    "Audio documentary cleanup inspected %d; deleted %d; unknown charged %d",
                    documentary_cleanup['inspected'], documentary_cleanup['deleted'], documentary_cleanup['unknown'],
                )
        except Exception:
            logging.getLogger(__name__).exception(
                "Audio documentary cleanup failed; private staging remains charged"
            )
        ensure_soul_exists()
        # Finish any forgotten memory's pending lance vector purge (#1119)
        # left by a failed purge or a crash after the forget committed.
        try:
            from src.memory.repository import memory_repository

            startup_purge = await memory_repository.purge_pending_derived_vectors()
            if startup_purge.get("derived_vector_purge") != "covered":
                logging.getLogger(__name__).warning(
                    "Forgotten memory vectors are still pending purge: %s",
                    startup_purge.get("reason_code"),
                )
        except Exception:
            logging.getLogger(__name__).exception("Pending memory vector purge failed at startup")
        init_llm_logging()
        # Load persisted settings before scheduler starts
        from src.observer.manager import context_manager
        try:
            from src.api.profile import get_or_create_profile
            profile = await get_or_create_profile()
            context_manager.use_saved_modes(profile)
        except Exception:
            # Nothing saved is not a failure: that read creates a row with the defaults.
            context_manager.use_strictest_modes()
            logging.getLogger(__name__).warning(
                "Failed to load persisted settings; using the strictest modes until they can be read", exc_info=True)
        mcp_config = os.path.join(settings.workspace_dir, "mcp-servers.json")
        # #1331: the MCP external-adapter seam is closed from here until it attaches
        # below, so loading the config defers every connection (no contact, no audit
        # noise); the seam connects them once it serves.
        from src.runtime_plugins.external_adapters import external_adapters_seam
        external_adapters_seam.begin()
        mcp_manager.load_config(mcp_config)
        if settings.mcp_host_url.strip():
            from src.tools.plugins_config import McpHostClient
            from src.memory.mcp_provider import sync_mcp_memory_providers
            mcp_host_client = McpHostClient(settings.mcp_host_url, settings.mcp_host_token)
            mcp_manager.configure_mcp_host(mcp_host_client)
            try:
                sync_mcp_memory_providers(mcp_host_client)
            except Exception:
                logging.getLogger(__name__).warning("Failed syncing MCP memory providers from seraph.plugins.yaml", exc_info=True)
        manifest_roots = default_manifest_roots_for_workspace(settings.workspace_dir)
        skills_dir = os.path.join(settings.workspace_dir, "skills")
        skill_manager.init(skills_dir, manifest_roots=manifest_roots)
        runbooks_dir = os.path.join(settings.workspace_dir, "runbooks")
        runbook_manager.init(runbooks_dir, manifest_roots=manifest_roots)
        workflows_dir = os.path.join(settings.workspace_dir, "workflows")
        workflow_manager.init(workflows_dir, manifest_roots=manifest_roots)
        starter_pack_manager.init(
            os.path.join(settings.workspace_dir, "starter-packs.json"),
            manifest_roots=manifest_roots,
        )
        await goal_programme_service.start()
        await current_method.start()
        from src.work_board.historical_method import historical_method_service
        await historical_method_service.start()
        # The Home read model serves only the cockpit's /api/operator/continuation: it starts only when the
        # booted profile selects the cockpit bundle (#1211), so ``headless`` never starts it.
        from src.operator.home_projection import home_projection
        from src.runtime_plugins.interfaces import COCKPIT_BUNDLE
        from src.runtime_plugins.profiles import booted_profile as _booted_profile
        _booted = _booted_profile()
        if _booted is None or COCKPIT_BUNDLE in _booted.profile.bundles:
            home_projection.start()
        # ADR-035 amendment #1178: informational background catalog reads;
        # never blocks startup or dispatch.
        from src.model_fabric.near_tee_catalog import near_tee_catalog_refresher
        near_tee_catalog_refresher.start()
        with current_task_service():
            from src.guardian.goal_discovery import current_goal_discovery
            async with current_goal_discovery():
                # #1327: the browser runtime is the seraph.browser.v1 capability seam's
                # provider; the seam activates it below, after the interface domains.
                from src.runtime_plugins.browser_seam import browser_seam
                # #1330: the documents seam gates every new document read, compare and render launch.
                from src.runtime_plugins.documents import documents_seam
                # Closed from here until they attach: nothing browser- or document-shaped runs unmanaged.
                browser_seam.begin()
                documents_seam.begin()
                # #1329: the sandbox seam is closed from here too until it attaches.
                from src.runtime_plugins.sandbox_seam import sandbox_seam
                sandbox_seam.begin()
                # #1328: repository work likewise stays closed until its seam attaches.
                from src.runtime_plugins.repository_seam import repository_seam
                repository_seam.begin()
                # #1333: the mail seam admits every new Gmail read, reply verification, preview and send.
                from src.runtime_plugins.mail_seam import mail_seam
                mail_seam.begin()
                # #1334: the calendar seam admits every new verification, event read, sync and reschedule.
                from src.runtime_plugins.calendar_seam import calendar_seam
                calendar_seam.begin()
                # #1335: the GitHub seam admits every new gh activity read, GitHub source
                # read and follow-through issue or comment publication.
                from src.runtime_plugins.github_seam import github_seam
                github_seam.begin()
                # #1309: the connector SDK seam (no provider and no admission yet).
                from src.runtime_plugins.connectors_seam import connectors_seam
                connectors_seam.begin()
                from src.runtime_plugins.coach_seam import coach_seam
                coach_seam.begin()
                from src.runtime_plugins.bridge import CordisHost, select_composition_host
                active_host = select_composition_host(override=_resolved_cordis_host())
                app.state.composition_host = active_host
                try:
                    # ADR-026 D3 (#1622): default native Python + Rust host boots
                    # without Node.js; `cordis_legacy` keeps the retired Node host.
                    try:
                        if isinstance(active_host, CordisHost) and settings.cordis_node_path and active_host.node_path is None:
                            active_host.node_path = Path(settings.cordis_node_path)
                        # Every (re)start reports what Python hosts to the facades (#1024).
                        active_host.provider_reports_source = app.state.provider_worker.current_reports
                        if hasattr(active_host, "status_reports_source"):
                            active_host.status_reports_source = app.state.provider_worker.status_reports
                        # ... then asks each Cordis-owned facade domain's facade to activate.
                        active_host.facade_activation_source = app.state.provider_worker.activate_facades
                        await active_host.start()
                        if not active_host.admitting:
                            # Said in the log too: a tree that did not start (#1211) names why on stderr just above.
                            logging.getLogger(__name__).warning("Runtime composition host blocked at boot: %s (%s)",
                                                                active_host.reason, active_host.state)
                    except Exception:
                        logging.getLogger(__name__).exception("Runtime composition host unavailable")
                    # Unprepared stays ``pending``, so status still reads a retired workspace from its database.
                    retirement_prepared = {"state": "pending", "reason": "legacy_retirement_not_prepared"}
                    try:
                        # #1211 R2/R3: before any owner moves in this start, decide whether the legacy owner can
                        # retire and take its verified backup, so the backup holds the owners as this start found them.
                        from src.runtime_plugins.cutover import prepare_legacy_retirement

                        async def pre_retirement_backup() -> dict:
                            # A fresh managed workspace outside production has no vault key until first use,
                            # and a backup refuses one without it; create it as a production start does.
                            await _ensure_unused_vault_key()
                            return await app.state.provider_worker.maintenance_backup()
                        retirement_prepared = await prepare_legacy_retirement(pre_retirement_backup, active_host)
                    except Exception:
                        logging.getLogger(__name__).exception("Legacy owner retirement not prepared")
                    cutover_ran = False
                    try:
                        # Default owner cutover (#1019/#1026): forward-only; in native mode
                        # upgraded cordis rows migrate forward to owner_kind='native'.
                        from src.runtime_plugins.cutover import FACADE_CUTOVER_DOMAINS, run_boot_cutover
                        receipts = await run_boot_cutover(active_host)
                        cutover_ran = True
                        for receipt in receipts:
                            logging.getLogger(__name__).warning("Cordis owner cutover: %s", receipt)
                        if any(receipt["runtime_domain"] in FACADE_CUTOVER_DOMAINS and "epoch" in receipt
                               for receipt in receipts):
                            # #1211: a facade domain moved in this boot, after the host asked its facades;
                            # ask again so the provider serves under the new owner now, not next start.
                            await app.state.provider_worker.activate_facades(active_host)
                            if hasattr(active_host, "refresh_status"):
                                await active_host.refresh_status()
                    except Exception:
                        logging.getLogger(__name__).exception("Cordis owner cutover deferred")
                    try:
                        # Then retire, only if the cutover ran and left every composed domain on Cordis.
                        from src.runtime_plugins.cutover import run_legacy_retirement
                        retirement = await run_legacy_retirement(retirement_prepared, cutover_ran=cutover_ran)
                        if retirement["state"] != "retired":
                            logging.getLogger(__name__).warning("Legacy owner retirement %s: %s %s",
                                                                retirement["state"], retirement["reason"],
                                                                retirement["domains"])
                    except Exception:
                        logging.getLogger(__name__).exception("Legacy owner retirement deferred")
                    # #1209: the optional observer and channel adapters are decided right after
                    # the boot cutover and before any scheduler tick can run (the screenshot
                    # jobs consult this gate), only where consented; a failure degrades them
                    # and nothing else.
                    from src.runtime_plugins.adapters import adapter_gate
                    from src.runtime_plugins.profiles import booted_profile
                    booted = booted_profile()
                    adapter_status = await adapter_gate.attach(
                        active_host, bundles=None if booted is None else booted.profile.bundles)
                    for status in (*adapter_status["domains"], *adapter_status["adapters"]):
                        if status.get("state") == "degraded":
                            logging.getLogger(__name__).warning(
                                "Runtime adapter %s degraded (%s)", status.get("adapter") or status.get("domain"),
                                status.get("reason"))
                    # ADR-043 (#1063): record boot orphans and reconcile provably dead
                    # repository runs while repository_source_service is attached and
                    # strictly before init_scheduler() starts any background tick.
                    if _dispatcher.general_tasks is not None and _dispatcher.general_tasks.repository_source_service is not None:
                        await _run_adr043_boot_recovery(_dispatcher.general_tasks.repository_source_service)
                    # #1025: the host started and the boot cutover ran first, so gated
                    # timers start only under the post-cutover epoch. The one scheduler
                    # instance runs retention jobs whatever the owner rows say; the
                    # scheduler and dispatch domains activate only on a ready owner.
                    init_scheduler()
                    await sync_scheduled_jobs()
                    from src.runtime_plugins.lifecycle import runtime_lifecycle
                    from src.runtime_plugins.profiles import scheduler_enabled as profile_scheduler_enabled
                    for status in await runtime_lifecycle.start(active_host,
                                                                scheduler_enabled=profile_scheduler_enabled()):
                        if status.get("state") != "active":
                            logging.getLogger(__name__).warning("Runtime lifecycle %s: %s (%s)", status["domain"],
                                                                status["state"], status.get("reason"))
                    # #1208: the interface domains activate last (design #1026 §3 step 7),
                    # after the boot cutover, under the booted profile's bundles.
                    from src.runtime_plugins.interfaces import interface_gate
                    for status in await interface_gate.attach(
                            active_host, bundles=None if booted is None else booted.profile.bundles):
                        if status.get("state") != "active":
                            logging.getLogger(__name__).warning("Runtime interface %s: %s (%s)", status["domain"],
                                                                status["state"], status.get("reason"))
                    # #1327/#1330 (ADR-036 §5): the optional capability seams (browser,
                    # documents) activate under their owner rows and the booted profile's
                    # bundles. A failure blocks only that capability, never chat, settings
                    # or management.
                    try:
                        seam_status = await browser_seam.attach(
                            active_host, bundles=None if booted is None else booted.profile.bundles)
                        if seam_status.get("state") != "active":
                            logging.getLogger(__name__).warning(
                                "Capability seam %s: %s (%s)", seam_status["domain"], seam_status["state"],
                                seam_status.get("reason"))
                    except Exception:
                        logging.getLogger(__name__).exception("Browser capability seam unavailable")
                    try:
                        seam_status = await documents_seam.attach(
                            active_host, bundles=None if booted is None else booted.profile.bundles)
                        if seam_status.get("state") != "active":
                            logging.getLogger(__name__).warning(
                                "Capability seam %s: %s (%s)", seam_status["domain"], seam_status["state"],
                                seam_status.get("reason"))
                    except Exception:
                        logging.getLogger(__name__).exception("Documents capability seam unavailable")
                    # #1329: the sandbox, process and tool-package seam, the same way.
                    try:
                        seam_status = await sandbox_seam.attach(
                            active_host, bundles=None if booted is None else booted.profile.bundles)
                        if seam_status.get("state") != "active":
                            logging.getLogger(__name__).warning(
                                "Capability seam %s: %s (%s)", seam_status["domain"], seam_status["state"],
                                seam_status.get("reason"))
                    except Exception:
                        logging.getLogger(__name__).exception("Sandbox capability seam unavailable")
                    # #1328 (ADR-036 §5): the optional repository-work seam, the same way.
                    try:
                        seam_status = await repository_seam.attach(
                            active_host, bundles=None if booted is None else booted.profile.bundles)
                        if seam_status.get("state") != "active":
                            logging.getLogger(__name__).warning(
                                "Capability seam %s: %s (%s)", seam_status["domain"], seam_status["state"],
                                seam_status.get("reason"))
                    except Exception:
                        logging.getLogger(__name__).exception("Repository capability seam unavailable")
                    try:
                        # #1331: attaching connects the MCP servers deferred at load. Last of the
                        # capability seams (its begin() precedes load_config, see above).
                        seam_status = await external_adapters_seam.attach(
                            active_host, bundles=None if booted is None else booted.profile.bundles)
                        if seam_status.get("state") != "active":
                            logging.getLogger(__name__).warning(
                                "Capability seam %s: %s (%s)", seam_status["domain"], seam_status["state"],
                                seam_status.get("reason"))
                        mcp_manager.start_mcp_host_watcher()
                    except Exception:
                        logging.getLogger(__name__).exception("MCP external-adapter capability seam unavailable")
                    try:
                        # #1333: the mail seam.
                        seam_status = await mail_seam.attach(
                            active_host, bundles=None if booted is None else booted.profile.bundles)
                        if seam_status.get("state") != "active":
                            logging.getLogger(__name__).warning(
                                "Capability seam %s: %s (%s)", seam_status["domain"], seam_status["state"],
                                seam_status.get("reason"))
                    except Exception:
                        logging.getLogger(__name__).exception("Mail capability seam unavailable")
                    try:
                        # #1334: the calendar seam, after the mail seam.
                        seam_status = await calendar_seam.attach(
                            active_host, bundles=None if booted is None else booted.profile.bundles)
                        if seam_status.get("state") != "active":
                            logging.getLogger(__name__).warning(
                                "Capability seam %s: %s (%s)", seam_status["domain"], seam_status["state"],
                                seam_status.get("reason"))
                    except Exception:
                        logging.getLogger(__name__).exception("Calendar capability seam unavailable")
                    try:
                        # #1335: the GitHub execution seam, last of the capability seams.
                        seam_status = await github_seam.attach(
                            active_host, bundles=None if booted is None else booted.profile.bundles)
                        if seam_status.get("state") != "active":
                            logging.getLogger(__name__).warning(
                                "Capability seam %s: %s (%s)", seam_status["domain"], seam_status["state"],
                                seam_status.get("reason"))
                    except Exception:
                        logging.getLogger(__name__).exception("GitHub capability seam unavailable")
                    try:
                        from src.extensions.telegram_bot_http import LiveTelegramHTTPTransport
                        from src.extensions.telegram_live_service import start_polling_loop
                        from src.extensions.telegram_transport import default_telegram_transport

                        if await default_telegram_transport.refresh_unattended_ready():
                            if getattr(default_telegram_transport.transport, "intercepted", False):
                                default_telegram_transport.transport = LiveTelegramHTTPTransport()
                            start_polling_loop(default_telegram_transport)
                    except Exception:
                        logging.getLogger(__name__).exception("Telegram live polling startup failed")
                    try:
                        # #1309: the connector SDK seam, last of the capability seams.
                        seam_status = await connectors_seam.attach(
                            active_host, bundles=None if booted is None else booted.profile.bundles)
                        if seam_status.get("state") != "active":
                            logging.getLogger(__name__).warning(
                                "Capability seam %s: %s (%s)", seam_status["domain"], seam_status["state"],
                                seam_status.get("reason"))
                    except Exception:
                        logging.getLogger(__name__).exception("Connectors capability seam unavailable")
                    # #1471: selection alone is inert until the reviewed Coach plugin proves this boot.
                    try:
                        await coach_seam.attach(active_host, bundles=None if booted is None else booted.profile.bundles,
                                                audit=booted is not None and coach_seam.bundle in booted.profile.bundles)
                    except Exception:
                        logging.getLogger(__name__).exception("Coach service unavailable")
                    # #1360: the initial observer context refresh runs once the adapter gate and
                    # every capability seam have attached, so seraph.observer.v1 (and, for the
                    # calendar context source, seraph.calendar.v1) decide it; it is never
                    # refused by a boot window. A blocked domain records its visible block.
                    try:
                        from src.observer.manager import context_manager
                        await context_manager.refresh()
                    except Exception:
                        logging.getLogger(__name__).warning("Initial context refresh failed", exc_info=True)
                    yield
                finally:
                    from src.runtime_plugins.interfaces import interface_gate
                    interface_gate.detach()
                    session_manager.bind_task_continuity(None)
                    try:
                        from src.runtime_plugins.lifecycle import runtime_lifecycle
                        await runtime_lifecycle.stop()
                    except Exception:
                        logging.getLogger(__name__).exception("Runtime lifecycle shutdown failed")
                    # #1209: only after the lifecycle stopped, so no tick ever meets a detached gate.
                    from src.runtime_plugins.adapters import adapter_gate
                    adapter_gate.detach()
                    active_host.provider_reports_source = None
                    if hasattr(active_host, "status_reports_source"):
                        active_host.status_reports_source = None
                    active_host.facade_activation_source = None
                    try:
                        await active_host.stop()
                    finally:
                        try:
                            await browser_seam.detach()
                        finally:
                            try:
                                await documents_seam.detach()
                            finally:
                                try:
                                    # #1329: closes new spawns only; running processes stay stoppable.
                                    await sandbox_seam.detach()
                                finally:
                                    await repository_seam.detach()  # #1328
    finally:
        # #1331: closed before the services stop; it never disconnects a session
        # (the provider-worker shutdown step does), so no admitted call is cut.
        from src.runtime_plugins.external_adapters import external_adapters_seam
        try:
            try:
                await mcp_manager.stop_mcp_host_watcher()
            finally:
                await external_adapters_seam.detach()
        finally:
            # #1333: the mail seam.
            from src.runtime_plugins.mail_seam import mail_seam
            try:
                await mail_seam.detach()
            finally:
                # #1334: the calendar seam.
                from src.runtime_plugins.calendar_seam import calendar_seam
                try:
                    await calendar_seam.detach()
                finally:
                    # #1335: the GitHub seam; it closes new admission only.
                    from src.runtime_plugins.github_seam import github_seam
                    try:
                        await github_seam.detach()
                    finally:
                        # #1309: the connector SDK seam, attached last, is detached last.
                        from src.runtime_plugins.connectors_seam import connectors_seam
                        try:
                            await connectors_seam.detach()
                        finally:
                            from src.runtime_plugins.coach_seam import coach_seam
                            await coach_seam.detach()
        from src.model_fabric.near_tee_catalog import near_tee_catalog_refresher
        await near_tee_catalog_refresher.stop()
        from src.operator.home_projection import home_projection
        home_projection.stop()
        from src.work_board.historical_method import historical_method_service
        await historical_method_service.stop()
        session_manager.bind_task_continuity(None)
        try:
            if continuity is not None:
                await continuity.stop()
        finally:
            try:
                try:
                    await current_method.stop()
                finally:
                    await goal_programme_service.stop()
            finally:
                try:
                    if connection_sync_runtime is not None:
                        await connection_sync_runtime.stop()
                finally:
                    try:
                        if connection_sync_runtime is not None and _dispatcher.connection_sync_runtime is connection_sync_runtime:
                            _dispatcher.connection_sync_runtime = None
                    finally:
                        shutdown_scheduler()
                        try:
                            from src.voice.client import voice_service_client
                            await voice_service_client.aclose()
                        except Exception:
                            logging.getLogger(__name__).exception("Voice client shutdown failed")


# ---------------------------------------------------------------- an application served without composition

NOT_COMPOSED_CODE = "application_not_composed"
NOT_COMPOSED_RECOVERY = "start_with_manage_sh"
NOT_COMPOSED_MESSAGE = ("This Seraph backend was started without its composition, so it serves nothing. "
                        "Start Seraph with ./manage.sh -e dev local up (development), ./manage.sh -e prod host up "
                        "(native host) or Compose, never with uvicorn directly.")
_NOT_COMPOSED_CLOSE = 1013


def composed(app) -> str | None:
    """Which boot composed ``app`` (``full`` or ``management_only``), or ``None``."""
    state = getattr(app, "state", None)
    return getattr(state, "composition", None) if state is not None else None


class ApplicationCompositionMiddleware:
    """Outermost pure ASGI layer: an application that is not composed answers only the typed 503.

    ``create_app()`` starts nothing, so a server that runs it by hand (for
    example ``uvicorn src.app:create_app --factory``) has no workspace lease,
    no activated provider and no service. Every HTTP request then answers
    ``503 application_not_composed``, every WebSocket is accepted and closed
    with 1013, and the server's startup event logs how to start Seraph.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        kind = scope.get("type")
        application = scope.get("app")
        if kind == "lifespan":
            return await self._lifespan(application, scope, receive, send)
        if kind not in {"http", "websocket"} or composed(application) is not None:
            return await self.app(scope, receive, send)
        if kind == "websocket":
            message = await receive()
            if message.get("type") == "websocket.connect":
                await send({"type": "websocket.accept"})
                await send({"type": "websocket.close", "code": _NOT_COMPOSED_CLOSE, "reason": NOT_COMPOSED_CODE})
            return None
        from src.auth.middleware import typed_unavailable_body
        body = json.dumps(typed_unavailable_body(NOT_COMPOSED_CODE, NOT_COMPOSED_RECOVERY),
                          separators=(",", ":")).encode()
        await send({"type": "http.response.start", "status": 503,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})
        return None

    async def _lifespan(self, application, scope, receive, send):
        async def send_and_warn(message):
            # Judged once startup is complete, so a lifespan that composes the application is not warned about.
            if message.get("type") == "lifespan.startup.complete" and composed(application) is None:
                logging.getLogger(__name__).error(NOT_COMPOSED_MESSAGE)
            await send(message)
        return await self.app(scope, receive, send_and_warn)

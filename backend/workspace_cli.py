"""Managed production backup/restore commands.

This entry point is intentionally dependency-free.  ``manage.sh`` invokes it
on the host so a backup or staged restore can be performed without starting a
provider, GPU, or backend process.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Sequence

from src.workspace import (
    ProductionWorkspace,
    InvalidWorkspaceArchiveError,
    MissingSecretMaterialError,
    ProductionWorkspaceError,
    WorkspaceLifecycleError,
    WorkspaceStateError,
    backup_workspace,
    canonical_workspace_registry,
    maintenance_fence,
    read_lifecycle_receipt,
    reconcile_production_restore,
    reconcile_production_rollback,
    recover_interrupted_restore,
    resolve_production_workspace,
    rollback_workspace,
    restore_workspace,
    write_lifecycle_receipt,
)
from src.workspace.lifecycle import interrupted_restore_root
from src.workspace.production import prepare_lifecycle_directory
from src.workspace.state_registry import (
    DEFAULT_MAX_INVENTORY_DEPTH,
    DEFAULT_MAX_INVENTORY_ENTRIES,
    DEFAULT_MAX_INVENTORY_FILE_BYTES,
    DEFAULT_MAX_INVENTORY_TOTAL_BYTES,
    UnarchivableNameError,
    UnknownWorkspacePathError,
    UnsupportedWorkspaceEntryError,
    WorkspaceInventoryLimitError,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-dir",
        type=Path,
        default=Path.cwd(),
        help="base directory for relative BACKEND_DATA_PATH_PROD values",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    backup = subparsers.add_parser("backup", help="create a verified workspace archive")
    backup.add_argument(
        "--archive",
        type=Path,
        help="optional archive name/path; relative paths stay under the derived backup sibling",
    )

    restore = subparsers.add_parser("restore", help="stage and promote a workspace archive")
    restore.add_argument("--archive", type=Path, required=True)
    restore.add_argument(
        "--confirm",
        action="store_true",
        help="explicitly authorize promotion after staging and verification",
    )
    status = subparsers.add_parser("status", help="show the durable last lifecycle result")
    status.set_defaults(command="status")
    identity = subparsers.add_parser(
        "identity",
        help="print the redacted host bind identity for container preflight",
    )
    identity.set_defaults(command="identity")
    rollback = subparsers.add_parser("rollback", help="rollback a promoted restore")
    rollback.add_argument("--restore-id", required=True)
    rollback.add_argument(
        "--confirm",
        action="store_true",
        help="explicitly authorize rollback of the named restore",
    )
    recover = subparsers.add_parser("recover", help="finish a restore or rollback that was interrupted")
    recover.add_argument("--confirm", action="store_true", help="explicitly authorize finishing it")
    accounting = subparsers.add_parser("accounting-reconcile", help="repair one retained accounting commit checkpoint under maintenance")
    accounting.add_argument("--confirm", action="store_true")
    accounting.add_argument("--policy", action="store_true", help="repair interrupted policy publication as revoked")
    rebind = subparsers.add_parser("accounting-rebind", help="retain deployment accounting before adopting a different canonical root")
    rebind.add_argument("--from-root", type=Path, required=True)
    rebind.add_argument("--confirm", action="store_true")
    return parser


_INTERRUPTED = "an interrupted restore or rollback must be finished first"
_UNRECOVERED = "the interrupted restore or rollback could not be finished"
# Consent can already be revoked when a restore or rollback fails late.
_DATA_KEPT = "Your data was not changed. After a refused restore or rollback, check the provider's consent in Settings."
_DATABASE_NEEDED = (
    "A restore or rollback keeps the current record of inference spending, so it needs this install's own readable "
    "seraph.db. Here that database is missing, damaged, an older copy or from another install, or the copy to go back "
    f"to is damaged. {_DATA_KEPT}")
_BLOCKED_DETAILS = {
    _UNRECOVERED:
        "The directories do not match the record of an interrupted restore or rollback. No generation was deleted: "
        "each is kept in '<workspace>.backups/<restore id>/' or '<workspace>.restore-staging/<restore id>/'. If you "
        "have created a new directory at BACKEND_DATA_PATH_PROD, move it away and run recover again. If nothing was "
        "interrupted and the workspace was copied here, for example from another disk, move the 'restore-*' folders "
        "out of '<workspace>.backups' instead: they describe the directories before the copy.",
    _INTERRUPTED:
        "A restore or rollback was interrupted while it was moving the workspace. Nothing was changed. Run "
        "'./manage.sh -e prod recover --confirm'. If you have created a new directory at BACKEND_DATA_PATH_PROD "
        "since then, move it away first.",
    "provider policy restore configuration unavailable":
        "That copy has no model settings, but inference has been set up since, so its consent cannot be recorded "
        "as revoked there. Nothing was changed. Use an archive made after inference was set up.",
    "model settings are missing although inference was set up":
        "model-fabric-settings.json is missing. Nothing was archived. Start Seraph and save the model settings again, "
        "or restore an earlier archive.",
    "model settings cannot be read":
        "model-fabric-settings.json, in the workspace or in that copy, cannot be read or holds a credential or an "
        "unknown provider address. Nothing was changed. Correct it, or remove it and save the model settings again.",
    **dict.fromkeys(
        ("required secret workspace path is missing: .vault-key", "active secret material is missing: .vault-key",
         "archive is missing required secret material metadata: .vault-key"),
        "There is no vault key: no archive contains it, and stored secrets cannot be read without it. Nothing was "
        "changed. Put the file .vault-key back into the workspace, or set VAULT_ENCRYPTION_KEY in .env.prod if it "
        "was set when the secrets were stored. If no secret was ever stored, starting Seraph creates the file."),
    **dict.fromkeys(
        ("accounting continuity databases unavailable", "accounting continuity ledger missing",
         "accounting continuity owner missing", "accounting continuity restore authority unavailable", "accounting continuity latest ledger unavailable"),
        _DATABASE_NEEDED),
    "workspace database is in use; its log could not be folded before backup":
        "Another program has the workspace database open. Nothing was archived. Close it and run the backup again.",
}


def _shown(logical_path: str) -> str:
    return "".join(character if character.isprintable() else "?" for character in logical_path)[:200]


def _database_detail(exc: BaseException) -> str | None:
    """What SQLite reported, also when a state error was raised from it."""
    error: BaseException | None = exc
    while error is not None and not isinstance(error, sqlite3.DatabaseError):
        error = error.__cause__
    if error is None:
        return None
    if isinstance(error, sqlite3.OperationalError):
        # A lock or a full disk: the database itself may be fine.
        return ("A workspace database could not be used: another program may have it open, the disk may be full, or "
                f"its file permissions may deny access. Correct that and try again. {_DATA_KEPT}")
    return _DATABASE_NEEDED if error is exc else f"A seraph.db is damaged: SQLite cannot read it. {_DATA_KEPT}"


def _inventory_detail(exc: BaseException) -> str | None:
    """What stops a backup in the workspace itself, so the operator can move it out."""
    if isinstance(exc, WorkspaceInventoryLimitError):
        return (f"The workspace is larger than a backup can hold: at most {DEFAULT_MAX_INVENTORY_ENTRIES} files and "
                f"folders, {DEFAULT_MAX_INVENTORY_TOTAL_BYTES >> 20} MiB in all, "
                f"{DEFAULT_MAX_INVENTORY_FILE_BYTES >> 20} MiB in one file and {DEFAULT_MAX_INVENTORY_DEPTH} levels of "
                "folders. Nothing was archived.")
    if isinstance(exc, UnarchivableNameError):
        return (f"'{_shown(exc.logical_path)}' cannot be archived: a name may not contain ':' or '\\', and two files may not have names "
                "that differ only in capital letters. Nothing was archived. Rename it and try again.")
    missing = re.fullmatch(r"workspace manifest is incomplete; missing required canonical paths: ([\w ,./-]{1,300})", str(exc))
    if missing:
        return (f"Parts of Seraph's state are missing: {missing[1]}. Nothing was changed. Check that this is the right "
                "workspace or archive. Starting Seraph creates missing parts of a workspace.")
    if isinstance(exc, UnsupportedWorkspaceEntryError):
        return "The workspace contains a symbolic link or a special file. Nothing was archived. Remove it and try again."
    found = re.fullmatch(r"unknown (?:writable )?workspace path: (.+)", str(exc), re.DOTALL)
    if isinstance(exc, UnknownWorkspacePathError) and found:
        return (f"'{_shown(found[1])}' in the workspace is not part of Seraph's state. Nothing was archived. Move it into "
                "'artifacts' or 'notes' to keep it in backups, or out of the workspace.")
    return None


def _blocked_receipt(exc: BaseException) -> dict[str, object]:
    if isinstance(exc, ProductionWorkspaceError):
        reason_code = exc.reason_code
    elif isinstance(exc, MissingSecretMaterialError):
        reason_code = "required_secret_missing"
    elif isinstance(exc, InvalidWorkspaceArchiveError):
        reason_code = "invalid_workspace_archive"
    elif isinstance(exc, WorkspaceStateError):
        reason_code = "workspace_state_invalid"
    elif isinstance(exc, OSError):
        reason_code = "workspace_io_failed"
    else:
        reason_code = "workspace_lifecycle_failed"
    receipt: dict[str, object] = {
        "schema_version": "seraph.production-workspace-lifecycle.v1",
        "status": "blocked",
        "operator_status": "production_workspace_lifecycle_blocked",
        "reason_code": reason_code,
        "secret_values_included": False,
    }
    # Fixed texts, or a plain name inside the workspace: an exception may name a private path.
    detail = _BLOCKED_DETAILS.get(str(exc)) or _inventory_detail(exc) or _database_detail(exc)
    if detail:
        receipt["detail"] = detail
    return receipt


_REASON_CODE = re.compile(r"[a-z][a-z0-9_]{0,80}")


def _continuity_reason_code(exc: ProductionWorkspaceError) -> str:
    # Continuity checks raise with a bare reason code as the message; any other
    # message is prose and is reduced to the class reason code.
    message = str(exc)
    return message if _REASON_CODE.fullmatch(message) else exc.reason_code


def _validate_restore_archive(workspace, archive: Path) -> Path:
    candidate = archive.expanduser()
    raw = str(candidate)
    if not raw or "\x00" in raw or "$" in raw:
        raise ProductionWorkspaceError("restore archive path contains unresolved syntax")
    backup_root = workspace.backup_root.resolve(strict=False)
    if not candidate.is_absolute():
        candidate = workspace.backup_root / candidate
        try:
            candidate.resolve(strict=False).relative_to(backup_root)
        except (OSError, ValueError) as exc:
            raise ProductionWorkspaceError(
                "relative restore archives must remain under the derived backup sibling"
            ) from exc
    else:
        resolved = candidate.resolve(strict=False)
        for forbidden in (workspace.host_root.resolve(strict=False), workspace.restore_staging_root.resolve(strict=False)):
            try:
                resolved.relative_to(forbidden)
            except ValueError:
                continue
            raise ProductionWorkspaceError("restore archive cannot be inside an active workspace sidecar")
    current = Path(candidate.anchor)
    for component in candidate.parts[1:-1]:
        current /= component
        try:
            if current.is_symlink():
                raise ProductionWorkspaceError("restore archive path contains a symlink component")
        except OSError as exc:
            raise ProductionWorkspaceError("restore archive path is unreadable") from exc
    return candidate


def _validate_backup_destination(workspace, archive: Path | None) -> Path | None:
    if archive is None:
        return None
    candidate = archive.expanduser()
    if "\x00" in str(candidate) or "$" in str(candidate):
        raise ProductionWorkspaceError("backup archive path contains unresolved syntax")
    if not candidate.is_absolute():
        candidate = workspace.backup_root / candidate
    try:
        resolved = candidate.resolve(strict=False)
        backup_root = workspace.backup_root.resolve(strict=False)
        resolved.relative_to(backup_root)
    except (OSError, ValueError) as exc:
        raise ProductionWorkspaceError(
            "managed backup archives must remain under the derived backup sibling"
        ) from exc
    if candidate.exists() and candidate.is_dir():
        raise ProductionWorkspaceError("backup archive destination must be a file")
    return candidate


def _status_receipt(workspace) -> dict[str, Any]:
    last = read_lifecycle_receipt(workspace)
    active_root_present = workspace.host_root.is_dir() and not workspace.host_root.is_symlink()
    last_status = str(last.get("status") or "").strip().lower() if isinstance(last, dict) else ""
    current_bind_identity = None
    if active_root_present:
        try:
            current_bind_identity = workspace.bind_identity_digest
        except ProductionWorkspaceError:
            current_bind_identity = None
    recorded_bind_identity = (
        last.get("workspace_ownership", {}).get("host_bind_identity_digest")
        if isinstance(last, dict) and isinstance(last.get("workspace_ownership"), dict)
        else None
    )
    root_identity_match = (
        recorded_bind_identity == current_bind_identity
        if recorded_bind_identity is not None and current_bind_identity is not None
        else None
    )
    root_changed = (
        active_root_present
        and last is not None
        and last_status in {"created", "restored", "rolled_back", "recovered", "ready"}
        and root_identity_match is False
    )
    if not active_root_present or last_status == "blocked" or root_changed:
        status = "blocked"
    elif last_status in {"created", "restored", "rolled_back", "recovered", "ready"}:
        status = "ready"
    elif last is None:
        status = "unknown"
    else:
        status = "unknown"
    return {
        "schema_version": "seraph.production-workspace-lifecycle.v1",
        "status": status,
        "operator_status": (
            "production_workspace_lifecycle_active_root_missing"
            if not active_root_present
            else "production_workspace_root_changed"
            if root_changed
            else "production_workspace_lifecycle_blocked"
            if status == "blocked"
            else "production_workspace_lifecycle_last_result"
            if last is not None
            else "production_workspace_lifecycle_no_result"
        ),
        "workspace_ownership": workspace.receipt(),
        "active_root_present": active_root_present,
        "root_identity_match": root_identity_match,
        "reason_code": "production_workspace_root_changed" if root_changed else None,
        "last_result": last,
        "rollback_available": bool(last and last.get("rollback_available")),
        "secret_values_included": False,
    }


def _persist_result(workspace, operation: str, receipt: dict[str, Any]) -> None:
    durable = dict(receipt)
    durable["operation"] = operation
    durable["workspace_ownership"] = workspace.receipt()
    durable["secret_values_included"] = False
    write_lifecycle_receipt(workspace, durable)


def _finish_interrupted(workspace) -> dict[str, Any]:
    try:
        return recover_interrupted_restore(
            workspace.host_root, registry=canonical_workspace_registry(workspace.host_root))
    except WorkspaceStateError as exc:
        raise WorkspaceLifecycleError(_UNRECOVERED) from exc


def _recover(workspace, *, confirm: bool) -> dict[str, Any]:
    """Finish an interrupted restore or rollback; the workspace itself may be missing."""
    if not confirm:
        raise WorkspaceLifecycleError("recovery requires explicit confirm=True")
    fenced = workspace
    if not workspace.host_root.exists():
        moved = interrupted_restore_root(workspace.host_root)
        if moved is None:
            raise WorkspaceLifecycleError("the workspace is missing and no interrupted restore was found")
        fenced = ProductionWorkspace(host_root=moved, lifecycle_path=workspace.lifecycle_path)
    with maintenance_fence(fenced):
        receipt = _finish_interrupted(workspace)
    prepare_lifecycle_directory(workspace)
    receipt["rollback_available"] = any(item["action"] in {"promoted_staging", "confirmed_promotion"}
                                        for item in receipt["recovered"])
    receipt["workspace_ownership"] = workspace.receipt()
    receipt["secret_values_included"] = False
    if receipt["recovered"]:
        _persist_result(workspace, "recover", receipt)
    return receipt


def _run(args: argparse.Namespace) -> dict[str, Any]:
    workspace = resolve_production_workspace(
        os.environ,
        base_dir=args.base_dir,
        allow_missing=True,
    )
    if args.command not in {"status", "recover"}:
        if interrupted_restore_root(workspace.host_root) is not None:
            # Starting or archiving now could take an empty replacement for the workspace.
            raise WorkspaceLifecycleError(_INTERRUPTED)
        workspace = resolve_production_workspace(os.environ, base_dir=args.base_dir)
    os.environ["SERAPH_WORKSPACE_LIFECYCLE_PATH"] = str(workspace.lifecycle_directory)
    try:
        if args.command == "status":
            return _status_receipt(workspace)
        if args.command == "recover":
            return _recover(workspace, confirm=bool(args.confirm))
        if args.command == "identity":
            accounting_reason = None
            try:
                lifecycle_directory = prepare_lifecycle_directory(workspace)
                from src.workspace.accounting_witness import assert_deployment_binding
                assert_deployment_binding(workspace)
                accounting_status = "ready"
            except ProductionWorkspaceError as exc:
                lifecycle_directory, accounting_status = workspace.lifecycle_directory, "blocked"
                accounting_reason = _continuity_reason_code(exc)
            return {
                "schema_version": "seraph.production-workspace-bind-identity.v1",
                "status": "ready",
                "bind_identity": workspace.bind_identity_digest,
                "lifecycle_directory": str(lifecycle_directory),
                "accounting_continuity_status": accounting_status,
                # A fixed reason code (never a path) so the managed launcher can
                # name the recovery, e.g. accounting-rebind after a root move.
                "accounting_continuity_reason_code": accounting_reason,
                "identity_basis": "resolved_configured_path_plus_device_inode",
                "secret_values_included": False,
            }
        registry = canonical_workspace_registry(workspace.host_root)
        prepare_lifecycle_directory(workspace)
        with maintenance_fence(workspace):
            if args.command == "backup":
                destination = _validate_backup_destination(workspace, args.archive)
                receipt = backup_workspace(
                    workspace.host_root,
                    registry=registry,
                    archive_path=destination,
                )
            elif args.command == "restore":
                archive = _validate_restore_archive(workspace, args.archive)
                if args.confirm:
                    _finish_interrupted(workspace)  # as restore_workspace does, but with a text for the operator
                receipt = restore_workspace(
                    workspace.host_root,
                    archive,
                    registry=registry,
                    confirm=bool(args.confirm),
                    reconcile_restore=reconcile_production_restore,
                )
            elif args.command == "rollback":
                if not args.confirm:
                    raise WorkspaceLifecycleError("rollback requires explicit confirm=True")
                # As restore does: discard what a restore left that was interrupted while unpacking.
                _finish_interrupted(workspace)
                receipt = rollback_workspace(
                    workspace.host_root,
                    args.restore_id,
                    registry=registry,
                    reconcile_rollback=reconcile_production_rollback,
                )
            elif args.command == "accounting-reconcile":
                if not args.confirm:
                    raise WorkspaceLifecycleError("accounting reconciliation requires explicit confirm=True")
                if args.policy:
                    from src.workspace.accounting_witness import reconcile_policy_checkpoint
                    receipt = reconcile_policy_checkpoint(workspace.host_root)
                else:
                    from src.workspace.accounting_continuity import reconcile_accounting_checkpoint
                    receipt = reconcile_accounting_checkpoint(root=workspace.host_root, registry=registry)
            elif args.command == "accounting-rebind":
                if not args.confirm:
                    raise WorkspaceLifecycleError("accounting rebind requires explicit confirm=True")
                from src.workspace.accounting_continuity import rebind_accounting_root
                source = ProductionWorkspace(host_root=args.from_root.resolve())
                with maintenance_fence(source):
                    receipt = rebind_accounting_root(active=source, target=workspace)
            else:  # pragma: no cover - argparse enforces the command set.
                raise WorkspaceLifecycleError("unsupported workspace lifecycle command")
        receipt["workspace_ownership"] = workspace.receipt()
        if args.command in {"restore", "rollback"}:
            # Atomic promotion/rollback changes the active directory inode.
            # Return the post-operation digest so direct Compose operators can
            # refresh their env file; managed ``up`` derives it automatically.
            receipt["bind_identity_refresh"] = {
                "status": "ready",
                "bind_identity": workspace.bind_identity_digest,
                "next_managed_start": "auto_refreshes",
            }
        receipt["secret_values_included"] = False
        _persist_result(workspace, args.command, receipt)
        return receipt
    except Exception as exc:
        blocked = _blocked_receipt(exc)
        blocked["operation"] = args.command
        try:
            _persist_result(workspace, args.command, blocked)
        except Exception:
            pass
        raise


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        receipt = _run(args)
    except Exception as exc:
        print(json.dumps(_blocked_receipt(exc), sort_keys=True))
        return 78
    print(json.dumps(receipt, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

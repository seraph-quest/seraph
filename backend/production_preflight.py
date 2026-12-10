"""CPU-host production preflight and readiness receipt.

This check deliberately validates only local core configuration.  Inference
targets NEAR AI TEE-hosted models (ADR-035); the NEAR credential and slot
models are set up in Settings and held in the workspace vault, so this
preflight cannot see them, never calls NEAR and never probes a local model,
CUDA device, or VLM wrapper.  Inference stays a separate receipt while the
canonical workspace and authenticated core can still start.

The module is dependency-free so the container can run it before importing the
application.  ``main`` returns a non-zero status only when production core
startup cannot be safe (for example, missing operator authentication or an
unusable workspace); inference configuration remains a separate receipt.

Native host mode (#1138, ``SERAPH_HOST_MODE=native``, set by
``manage.sh -e prod host``) replaces the container mount check with host
checks: workspace ownership and bind identity, the lifecycle directory, a free
owner lease, no ``.env.dev`` leak, a loopback-only HTTPS ingress
configuration, not inside a container, a current native build and Python
runtime. The agent-command sandbox and the Cordis runtime are reported
(``degraded`` with their typed reason) but never block startup.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import argparse
import base64
import binascii
import json
import os
from pathlib import Path
import sys
from typing import Callable, Mapping, Sequence
from urllib.parse import urlsplit

from src.workspace.production import (
    ProductionWorkspaceMountError,
    validate_container_workspace_mount,
)


SCHEMA = "seraph.cpu-host-preflight.v1"
NEAR_TEE_API_BASE = "https://cloud-api.near.ai/v1"
# The retired route's canonical base (ADR-035): checked only so it is never
# loosened, never required to be configured.
OPENROUTER_API_BASE = "https://openrouter.ai/api/v1"
# ADR-040: the retired env-driven local model path. These names are ignored
# (they create no route), so the preflight lists a set one by name and never
# fails on it. Kept equal to ``config.settings.RETIRED_LOCAL_MODEL_ENV_NAMES``
# (a test checks); this module does not import settings.
RETIRED_LOCAL_MODEL_ENV_NAMES = (
    "LOCAL_MODEL", "LOCAL_LLM_API_KEY", "LOCAL_LLM_API_BASE", "LOCAL_RUNTIME_PATHS",
    "LOCAL_RUNTIME_CONTEXT_WINDOW_TOKENS", "LOCAL_RUNTIME_PROMPT_SAFETY_RATIO",
    "LOCAL_RUNTIME_TOOL_RESERVE_TOKENS", "LOCAL_RUNTIME_MIN_SECTION_TOKENS",
    "SERAPH_VLM_MODE", "SERAPH_VLM_BASE_URL", "SERAPH_VLM_BACKEND_URL", "SERAPH_VLM_API_KEY",
    "SERAPH_VLM_FEEDER_WINDOW", "LOCAL_VLM_BASE_URL", "LOCAL_VLM_MODEL", "LOCAL_VLM_API_KEY",
    "LOCAL_VLM_TIMEOUT_SECONDS",
)
NATIVE_HOST_MODE = "native"
LOOPBACK_ADDRESSES = frozenset({"127.0.0.1", "::1"})
DEFAULT_WORKSPACE = "/app/data"
PLACEHOLDER_SECRETS = {
    "your-prod-openrouter-key",
    "your-openrouter-key",
    "your-prod-near-key",
    "your-key-here",
    "replace-me",
    "replace_with_secret",
}


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    detail: str


def _value(env: Mapping[str, str], name: str) -> str:
    return str(env.get(name, "") or "").strip().strip("'\"")


def _secret_configured(value: str) -> bool:
    return bool(value) and value.lower() not in PLACEHOLDER_SECRETS and not value.lower().startswith("your-")


def _pbkdf2_hash_shape_valid(value: str) -> bool:
    """Match the exact encoded shape consumed by ``src.auth.service``."""
    if not value or not _secret_configured(value):
        return False
    parts = value.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256" or parts[1] != "600000":
        return False
    try:
        salt = base64.b64decode(parts[2].encode("ascii"), altchars=b"-_", validate=True)
        digest = base64.b64decode(parts[3].encode("ascii"), altchars=b"-_", validate=True)
    except (UnicodeEncodeError, ValueError, binascii.Error):
        return False
    return len(salt) == 16 and len(digest) == 32


def _csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _bool(value: str, *, default: bool) -> bool:
    if not value:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


def _auth_check(env: Mapping[str, str], *, production: bool) -> Check:
    raw_secret = _secret_configured(_value(env, "OPERATOR_AUTH_SECRET"))
    encoded_hash = _value(env, "OPERATOR_AUTH_SECRET_HASH")
    hash_present = _secret_configured(encoded_hash)
    if hash_present and not _pbkdf2_hash_shape_valid(encoded_hash):
        return Check("operator_auth", "invalid", "operator PBKDF2 hash has invalid shape; "
                     "in .env.prod put it in single quotes, because it contains $")
    hashed_secret = _pbkdf2_hash_shape_valid(encoded_hash)
    configured = int(raw_secret) + int(hashed_secret)
    if not production:
        return Check("operator_auth", "not_required", "development/test auth policy owns this environment")
    if configured == 1:
        return Check("operator_auth", "ready", "one server-side operator credential is configured")
    if configured == 0:
        return Check("operator_auth", "configuration_required", "configure exactly one operator secret or PBKDF2 hash")
    return Check("operator_auth", "invalid", "configure exactly one operator secret or PBKDF2 hash")


def _workspace_check(env: Mapping[str, str]) -> Check:
    raw_path = _value(env, "WORKSPACE_DIR") or DEFAULT_WORKSPACE
    path = Path(raw_path).expanduser()
    try:
        if path.exists():
            if not path.is_dir():
                return Check("canonical_workspace", "invalid", f"workspace path is not a directory: {path}")
            if not os.access(path, os.R_OK | os.W_OK | os.X_OK):
                return Check("canonical_workspace", "unavailable", f"workspace is not readable and writable: {path}")
            return Check("canonical_workspace", "ready", f"workspace is mounted and writable: {path}")
        parent = path.parent
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
        if parent.exists() and os.access(parent, os.R_OK | os.W_OK | os.X_OK):
            return Check("canonical_workspace", "ready", f"workspace will be created below writable parent: {path}")
        return Check("canonical_workspace", "unavailable", f"workspace parent is not writable: {parent}")
    except OSError as exc:
        return Check("canonical_workspace", "unavailable", f"workspace check failed: {exc}")


def _channel_signing_check(env: Mapping[str, str]) -> Check:
    """Channel capture origins and output links need resolvable MAC material.

    An explicit raw server secret overrides; otherwise the backend derives the
    key from the vault key, which it generates on first use when absent. Only
    an unreadable, non-regular or non-private key file can leave the key
    unresolvable.
    """
    if any(_secret_configured(_value(env, name)) for name in ("CAPABILITY_JOURNAL_SECRET", "OPERATOR_AUTH_SECRET")):
        return Check("channel_signing_key", "ready", "explicit server secret signs channel origins and links")
    if _secret_configured(_value(env, "VAULT_ENCRYPTION_KEY")):
        return Check("channel_signing_key", "ready", "derived from the configured vault key")
    key = Path(_value(env, "WORKSPACE_DIR") or DEFAULT_WORKSPACE).expanduser() / ".vault-key"
    try:
        if key.is_symlink() or (key.exists() and not key.is_file()):
            return Check("channel_signing_key", "invalid", "workspace vault key is not a regular file")
        if key.exists():
            if not os.access(key, os.R_OK):
                return Check("channel_signing_key", "unavailable", "workspace vault key is not readable")
            # The rule of src.vault.crypto.key_file_is_private, which startup applies.
            info, user = key.stat(), os.geteuid()
            owned = info.st_uid == user or (user == 0 and info.st_uid == key.parent.stat().st_uid)
            if info.st_mode & 0o077 or not owned:
                return Check("channel_signing_key", "invalid",
                             "workspace vault key must be mode 0600 and owned by the backend user")
            return Check("channel_signing_key", "ready", "derived from the workspace vault key")
    except OSError as exc:
        return Check("channel_signing_key", "unavailable", f"workspace vault key check failed: {type(exc).__name__}")
    return Check("channel_signing_key", "ready", "derived from the workspace vault key, generated on first use")


def _production_mount_check(env: Mapping[str, str]) -> Check:
    """Verify the Compose backend sees the one canonical container mount."""
    try:
        validate_container_workspace_mount(env)
    except ProductionWorkspaceMountError as exc:
        return Check("canonical_workspace_mount", "invalid", exc.reason_code)
    return Check(
        "canonical_workspace_mount",
        "ready",
        "production workspace is mounted at /app/data",
    )


def _retired_names_set(env: Mapping[str, str]) -> list[str]:
    """Retired local-model names that carry a value, matched case-insensitively
    like settings loading and the runtime notice. Names only, never values."""
    present = {str(name).upper() for name in env if _value(env, str(name))}
    return [name for name in RETIRED_LOCAL_MODEL_ENV_NAMES if name in present]


def _inference_receipt(env: Mapping[str, str]) -> dict[str, object]:
    """NEAR TEE inference receipt (ADR-035, #1398).

    The NEAR credential (``vault:near_api_key``) and each slot's model are
    operator Settings, not deployment env, so this offline check reports them
    as Settings-owned and never as live. It still fails the static
    configuration on every env value that could add a route besides NEAR TEE:
    a fallback route, or any of the retired OpenRouter route's pins being
    loosened (provider-only, fallbacks, required parameters, data collection,
    API base). It no longer requires OpenRouter to be configured (#1398).
    Retired local-model variables (ADR-040) create no route: a set one is
    listed by name under ``ignored_retired_env`` and never fails the check.
    """
    reasons: list[str] = []
    if _value(env, "FALLBACK_MODEL") or _value(env, "FALLBACK_MODELS") or _value(env, "FALLBACK_LLM_API_BASE"):
        reasons.append("fallback_route_configured")
    # Retired route pins (ADR-035): OpenRouter is not contacted, and these
    # must never be loosened while its settings still exist.
    if not _bool(_value(env, "OPENROUTER_PROVIDER_ONLY"), default=True):
        reasons.append("openrouter_only_mode_disabled")
    if _bool(_value(env, "OPENROUTER_ALLOW_FALLBACKS"), default=False):
        reasons.append("openrouter_fallbacks_enabled")
    if not _bool(_value(env, "OPENROUTER_REQUIRE_PARAMETERS"), default=True):
        reasons.append("openrouter_parameter_requirement_disabled")
    if (_value(env, "OPENROUTER_DATA_COLLECTION") or "deny").lower() != "deny":
        reasons.append("openrouter_data_policy_not_deny")
    # LLM_API_BASE still names the retired route's base; unset is the
    # canonical default, anything else is an unreviewed endpoint.
    api_base = _value(env, "LLM_API_BASE")
    if api_base and api_base.rstrip("/") != OPENROUTER_API_BASE:
        reasons.append("openrouter_api_base_not_canonical")
    if api_base:
        try:
            parsed = urlsplit(api_base)
            if parsed.scheme != "https" or parsed.netloc != "openrouter.ai":
                reasons.append("openrouter_route_not_https")
        except ValueError:
            reasons.append("openrouter_api_base_invalid")

    deduped_reasons = list(dict.fromkeys(reasons))
    # This offline check cannot establish a live provider receipt.  Keep the
    # readiness status gated until the authenticated runtime has its own
    # provider proof, even when the static environment is complete.
    return {
        "provider": "near_tee",
        "route": NEAR_TEE_API_BASE,
        "slots": "settings_owned",
        "credential": "settings_owned",
        "status": "configuration_required",
        "configuration_status": "configuration_required" if deduped_reasons else "settings_owned",
        "reasons": deduped_reasons,
        "ignored_retired_env": _retired_names_set(env),
        "live_proof": "unknown",
        "probe_performed": False,
        "local_fallback": "disabled",
    }



# --------------------------------------------------------------- native host (#1138)


@dataclass(frozen=True)
class NativeProbes:
    """Host facts the native checks read; injectable so tests need no real host.

    Each default is the real reader, imported lazily so the Docker path keeps
    importing nothing beyond the workspace module.
    """

    in_container: Callable[[], bool]
    build_stamp: Callable[[], tuple[str, str]]
    lease_free: Callable[[Mapping[str, str]], tuple[bool, str]]
    python_version: tuple[int, int]
    venv_python: Path
    process_sandbox: Callable[[], Mapping[str, object]]
    cordis_runtime: Callable[[Mapping[str, str]], tuple[str, str]]
    uid: int


def _default_in_container() -> bool:
    from src.execution.process_isolation import in_container
    return in_container()


def _default_build_stamp() -> tuple[str, str]:
    from native_host import stamp_status
    return stamp_status()


def _default_lease_free(env: Mapping[str, str]) -> tuple[bool, str]:
    from native_host import workspace_lease_free
    return workspace_lease_free(env)


def _default_process_sandbox() -> Mapping[str, object]:
    # The same probe the runtime runs before any agent command (#1103,
    # ADR-038): exact flags, a synthetic view, no workspace effect.
    from src.tools.process_tools import process_sandbox_report
    return process_sandbox_report()


def _default_cordis_runtime(env: Mapping[str, str]) -> tuple[str, str]:
    from src.runtime_plugins.composition import CompositionBlocked, reviewed_composition
    node = _value(env, "CORDIS_NODE_PATH")
    try:
        reviewed = reviewed_composition(node_path=Path(node) if node else None)
    except CompositionBlocked as exc:
        return "blocked", exc.reason
    return "ready", f"reviewed package available (Node {reviewed.node_version})"


def default_native_probes() -> NativeProbes:
    return NativeProbes(
        in_container=_default_in_container,
        build_stamp=_default_build_stamp,
        lease_free=_default_lease_free,
        python_version=(sys.version_info.major, sys.version_info.minor),
        venv_python=Path(__file__).resolve().parent / ".venv" / "bin" / "python",
        process_sandbox=_default_process_sandbox,
        cordis_runtime=_default_cordis_runtime,
        uid=os.getuid(),
    )


def _chown_hint(path: Path, *, chmod: str = "go-w") -> str:
    # Printed for the operator to run; manage.sh never runs sudo or chown.
    return f"fix as the owner: sudo chown -R \"$(id -u):$(id -g)\" {path} && chmod {chmod} {path}"


def _private_directory_problem(path: Path, *, uid: int, private_mask: int) -> str | None:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return "is missing"
    except OSError as exc:
        return f"is not readable ({type(exc).__name__})"
    import stat as stat_module
    if stat_module.S_ISLNK(metadata.st_mode):
        return "is a symlink"
    if not stat_module.S_ISDIR(metadata.st_mode):
        return "is not a directory"
    if metadata.st_uid != uid:
        return "is not owned by the user running Seraph"
    if metadata.st_mode & private_mask:
        return "is writable by group or others" if private_mask == 0o022 else "is not private to its owner"
    return None


def _native_workspace_check(env: Mapping[str, str], probes: NativeProbes) -> Check:
    name = "canonical_workspace_host"
    raw_bind = _value(env, "BACKEND_DATA_PATH_PROD")
    raw_workspace = _value(env, "WORKSPACE_DIR")
    if not raw_bind or not Path(raw_bind).is_absolute():
        return Check(name, "configuration_required", "BACKEND_DATA_PATH_PROD must be an absolute host path")
    if raw_workspace != raw_bind:
        return Check(name, "invalid", "WORKSPACE_DIR must equal BACKEND_DATA_PATH_PROD in native mode")
    from src.workspace.production import ProductionWorkspace, ProductionWorkspaceError, _existing_directory
    path = Path(raw_bind)
    try:
        _existing_directory(path, label="BACKEND_DATA_PATH_PROD")
    except ProductionWorkspaceError as exc:
        return Check(name, "invalid", f"{exc}")
    problem = _private_directory_problem(path, uid=probes.uid, private_mask=0o022)
    if problem:
        return Check(name, "invalid", f"the workspace {problem}; {_chown_hint(path)}")
    expected = _value(env, "SERAPH_PRODUCTION_BIND_IDENTITY")
    try:
        observed = ProductionWorkspace(host_root=path).bind_identity_digest
    except ProductionWorkspaceError as exc:
        return Check(name, "invalid", exc.reason_code)
    if not expected or observed != expected:
        return Check(name, "invalid", "the workspace device/inode does not match the bind identity derived at start")
    return Check(name, "ready", "the workspace is a private host directory owned by this user and matches its bind identity")


def _native_lifecycle_check(env: Mapping[str, str], probes: NativeProbes) -> Check:
    raw = _value(env, "SERAPH_WORKSPACE_LIFECYCLE_PATH")
    if not raw or not Path(raw).is_absolute():
        return Check("lifecycle_directory", "configuration_required", "SERAPH_WORKSPACE_LIFECYCLE_PATH must be absolute")
    problem = _private_directory_problem(Path(raw), uid=probes.uid, private_mask=0o077)
    if problem:
        return Check("lifecycle_directory", "invalid", f"the lifecycle directory {problem}; {_chown_hint(Path(raw), chmod='700')}")
    return Check("lifecycle_directory", "ready", "the lifecycle directory is private to this user")


def _native_owner_check(env: Mapping[str, str], probes: NativeProbes) -> Check:
    try:
        free, reason = probes.lease_free(env)
    except Exception as exc:  # a reader failure is never a free lease
        return Check("workspace_owner_free", "unavailable", f"owner lease check failed: {type(exc).__name__}")
    if free:
        return Check("workspace_owner_free", "ready", "no backend or maintenance command holds the workspace")
    return Check("workspace_owner_free", "unavailable",
                 f"{reason}: another backend (Compose or native) or a maintenance command holds the workspace")


def _native_settings_env_check(env: Mapping[str, str]) -> Check:
    if "SERAPH_SETTINGS_ENV_FILE" in env and env["SERAPH_SETTINGS_ENV_FILE"] == "":
        return Check("settings_env_file", "ready", "the backend loads no dotenv file (.env.dev cannot leak in)")
    return Check("settings_env_file", "invalid", "SERAPH_SETTINGS_ENV_FILE must be set and empty in native mode")


def _host_of(authority: str) -> str | None:
    """The host of one allowlist entry, or None where ``auth.middleware._hostname`` would not accept it."""
    raw = authority.rstrip("/")
    try:
        parsed = urlsplit("//" + raw)
        parsed.port  # validates the port
    except ValueError:
        return None
    if parsed.netloc != raw or "@" in raw or raw.endswith(":") or any(character.isspace() for character in raw):
        return None
    if not raw.startswith("[") and raw.count(":") > 1:
        return None
    return parsed.hostname


def _browser_origin(origin: str) -> str | None:
    """The exact text a browser sends as Origin for this https origin; the backend compares it as text."""
    scheme, separator, authority = origin.partition("://")
    host = _host_of(authority)
    if scheme.lower() != "https" or not separator or not host or not host.isascii():
        return None
    port = urlsplit("//" + authority).port
    return f"https://{f'[{host}]' if ':' in host else host}{'' if port in (None, 443) else f':{port}'}"


def _native_ingress_check(env: Mapping[str, str]) -> Check:
    name = "https_ingress_config"
    problems: list[str] = []
    if not _bool(_value(env, "OPERATOR_AUTH_COOKIE_SECURE"), default=False):
        problems.append("OPERATOR_AUTH_COOKIE_SECURE must be true")
    if _bool(_value(env, "OPERATOR_AUTH_LOCAL_NO_LOGIN"), default=False):
        problems.append("OPERATOR_AUTH_LOCAL_NO_LOGIN must be off")
    origins = _csv(_value(env, "OPERATOR_AUTH_ALLOWED_ORIGINS"))
    hosts = {_host_of(item) for item in _csv(_value(env, "OPERATOR_AUTH_ALLOWED_HOSTS"))} - {None}
    if not origins:
        problems.append("OPERATOR_AUTH_ALLOWED_ORIGINS is empty")
    for origin in origins:
        expected = _browser_origin(origin.rstrip("/"))
        if expected is None:
            problems.append("an allowed origin is not an https:// origin (write an international name in its xn-- form)")
        elif origin.rstrip("/") != expected:
            problems.append(f"write the allowed origin as {expected}, as browsers send it")
        elif urlsplit(expected).hostname not in hosts:
            problems.append(f"OPERATOR_AUTH_ALLOWED_HOSTS does not cover {urlsplit(expected).hostname}")
    for variable in ("BACKEND_BIND_HOST", "OPERATOR_AUTH_TRUSTED_PROXY_IPS", "FORWARDED_ALLOW_IPS"):
        values = _csv(_value(env, variable))
        if not values or any(item not in LOOPBACK_ADDRESSES for item in values):
            problems.append(f"{variable} must list loopback addresses only")
    if problems:
        return Check(name, "invalid", "; ".join(problems))
    return Check(name, "ready", "secure cookie, https:// origins covered by the host list, loopback-only bind and proxy trust")


def _native_container_check(probes: NativeProbes) -> Check:
    if probes.in_container():
        return Check("not_in_container", "invalid", "native host mode refuses to run in a container; use ./manage.sh -e prod up -d")
    return Check("not_in_container", "ready", "running on the host")


def _native_build_check(probes: NativeProbes) -> Check:
    status, detail = probes.build_stamp()
    return Check("host_build", "ready" if status == "ready" else "configuration_required", detail)


def _native_python_check(probes: NativeProbes) -> Check:
    if not probes.venv_python.is_file() or not os.access(probes.venv_python, os.X_OK):
        return Check("python_runtime", "configuration_required",
                     "backend/.venv is missing; run ./manage.sh -e prod host build")
    if probes.python_version < (3, 12):
        return Check("python_runtime", "invalid", "the backend needs Python 3.12 or newer")
    return Check("python_runtime", "ready", "backend/.venv with Python {}.{}".format(*probes.python_version))


def _native_sandbox_check(probes: NativeProbes) -> Check:
    try:
        report = probes.process_sandbox()
    except Exception as exc:  # reported, never blocking (operator decision Q4)
        return Check("process_sandbox", "degraded",
                     f"process_isolation_unavailable:probe_failed ({type(exc).__name__}); agent command tools are blocked")
    if report.get("available"):
        return Check("process_sandbox", "ready", "agent commands run in the bubblewrap workspace view; "
                     + _agent_internet_detail(report.get("agent_network")))
    code = report.get("code") or "process_isolation_unavailable:probe_failed"
    remedy = report.get("remedy") or ""
    return Check("process_sandbox", "degraded",
                 f"{code}: agent command tools are blocked, everything else runs" + (f"; fix: {remedy}" if remedy else ""))


# Set by backend/Dockerfile: this preflight runs inside the backend image (#1135).
CONTAINER_IMAGE_ENV = "SERAPH_CONTAINER_IMAGE"
CONTAINER_OWNERSHIP_REMEDY = (
    "start with ./manage.sh -e prod up -d (or docker compose up), which runs the one-shot backend-prod-ownership "
    "service first, or run it alone: docker compose -f docker-compose.prod.yaml run --rm backend-prod-ownership")


def _container_ownership_check(values: Mapping[str, str], *, uid: int | None = None) -> Check:
    """Every writable mount belongs to the image's runtime user (#1135).

    The image runs as uid 10001; a root-owned entry left by the earlier root
    image would fail the backend's first write there, so the start is refused
    instead. Compose's ownership service changes them before every start.
    """
    from container_ownership import migrate

    uid = os.getuid() if uid is None else uid
    if uid == 0:
        return Check("container_ownership", "ready", "the backend runs as root; nothing to migrate")
    roots = [_value(values, "WORKSPACE_DIR") or DEFAULT_WORKSPACE, _value(values, "SERAPH_WORKSPACE_LIFECYCLE_PATH"),
             _value(values, "LLM_LOG_DIR")]
    problems = []
    for root in dict.fromkeys(root for root in roots if root):
        path = Path(root)
        try:
            path.lstat()
        except FileNotFoundError:
            continue  # only a truly missing mount is skipped
        except OSError:
            pass  # unreadable (e.g. an unsearchable parent): migrate refuses it with the reason
        except ValueError:  # an env-file value with a NUL byte
            problems.append(f"{root!r}: not a valid path")
            continue
        receipt = migrate(path, uid=uid, gid=os.getgid(), dry_run=True)
        if "detail" in receipt:
            # Refused before the walk (unreadable, symlinked or not a directory).
            problems.append(f"{root}: {receipt['detail']}")
        elif receipt["status"] != "ready" or receipt["changed"]:
            problems.append(f"{root}: {receipt['changed']} entries not owned by {uid}:{os.getgid()}"
                            + (f" ({receipt['failed_count']} failed: {', '.join(receipt['failed'][:3])})"
                               if receipt["status"] != "ready" else ""))
    if problems:
        return Check("container_ownership", "invalid",
                     "container_ownership_mismatch: " + "; ".join(problems) + f"; fix: {CONTAINER_OWNERSHIP_REMEDY}")
    return Check("container_ownership", "ready", f"every writable mount belongs to uid {uid}")


_SANDBOX_REPORT = ("import json, sys; sys.path.insert(0, sys.argv[1]); "
                   "from src.tools.process_tools import process_sandbox_report; "
                   "print(json.dumps(process_sandbox_report()))")


def _container_sandbox_report() -> Mapping[str, object]:
    """The runtime's own sandbox report, from the image's backend environment.

    The container runs this preflight with the image's plain Python, without
    the backend's packages, so the probe runs in ``.venv``'s interpreter: the
    one the backend launches agent commands with. It has no deadline, like
    the probe the backend runs before a first command.
    """
    import subprocess

    backend = Path(__file__).resolve().parent
    completed = subprocess.run([str(backend / ".venv" / "bin" / "python"), "-I", "-B", "-c", _SANDBOX_REPORT,
                                str(backend)], cwd=backend, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if completed.returncode != 0:
        raise RuntimeError(f"sandbox report exited {completed.returncode}")
    return json.loads(completed.stdout.strip().splitlines()[-1])


def _container_sandbox_check() -> Check:
    """The agent command sandbox, probed in this container (#1135); a block never stops the backend."""
    return _native_sandbox_check(_SandboxOnly(_container_sandbox_report))


@dataclass(frozen=True)
class _SandboxOnly:
    """The one probe ``_native_sandbox_check`` reads."""

    process_sandbox: Callable[[], Mapping[str, object]]


def _agent_internet_detail(network: object) -> str:
    """The agent network's internet state for the preflight line (#1130 slice 2); reports, never blocks."""
    if isinstance(network, Mapping) and network.get("egress") == "pasta":
        return "internet: allowed through pasta (local network, cloud metadata and this host's addresses blocked)"
    if isinstance(network, Mapping) and network.get("egress_code"):
        remedy = network.get("egress_remedy") or ""
        return f"internet: off ({network['egress_code']})" + (f"; fix: {remedy}" if remedy else "")
    return "internet: unknown"


def _native_cordis_check(env: Mapping[str, str], probes: NativeProbes) -> Check:
    try:
        status, detail = probes.cordis_runtime(env)
    except Exception as exc:
        return Check("cordis_runtime", "degraded", f"Cordis status failed: {type(exc).__name__}")
    if status == "ready":
        return Check("cordis_runtime", "ready", detail)
    if detail == "node_probe_unresponsive":
        # Not management-only (#1210): Node is there, it only answered slowly.
        return Check("cordis_runtime", "degraded", f"{detail}: the start checks Node again and waits for its answer")
    return Check("cordis_runtime", "degraded",
                 f"{detail}: Seraph starts management-only (sign-in, status, settings and the vault); "
                 "fix: npm ci --prefix runtime/cordis --ignore-scripts, then ./manage.sh -e prod host build "
                 "(needs Node 24.13.1 with its npm 11.8.0, first on PATH and in CORDIS_NODE_PATH)")


def native_host_checks(env: Mapping[str, str], probes: NativeProbes) -> list[Check]:
    return [
        _native_container_check(probes),
        _native_workspace_check(env, probes),
        _native_lifecycle_check(env, probes),
        _native_owner_check(env, probes),
        _native_settings_env_check(env),
        _native_ingress_check(env),
        _native_build_check(probes),
        _native_python_check(probes),
        _native_sandbox_check(probes),
        _native_cordis_check(env, probes),
    ]


def build_preflight_report(env: Mapping[str, str] | None = None, *,
                           native_probes: NativeProbes | None = None) -> dict[str, object]:
    """Build a local-only CPU-host readiness receipt.

    ``env`` is injectable for deterministic tests.  No function in this module
    opens a socket, inspects a GPU, or contacts a provider.
    """

    values = env if env is not None else os.environ
    production = _value(values, "DEPLOYMENT_ENVIRONMENT").lower() in {"prod", "production"}
    native = _value(values, "SERAPH_HOST_MODE").lower() == NATIVE_HOST_MODE
    checks = [_auth_check(values, production=production), _workspace_check(values)]
    if _value(values, CONTAINER_IMAGE_ENV) == "backend":
        checks.extend([_container_ownership_check(values), _container_sandbox_check()])
    if production:
        checks.append(_channel_signing_check(values))
        if native:
            # The native host replaces the container-only mount check (#1138).
            checks.extend(native_host_checks(values, native_probes or default_native_probes()))
        elif _bool(_value(values, "SERAPH_PRODUCTION_MOUNT_CHECK"), default=False):
            checks.append(_production_mount_check(values))
        else:
            # The documented host invocation cannot inspect a container's
            # /proc/self/mountinfo. Keep that limitation explicit instead of
            # silently presenting a host-static receipt as mount proof. The
            # production Compose command sets this flag and fails closed in
            # the container before the backend starts.
            checks.append(
                Check(
                    "canonical_workspace_mount",
                    "deferred",
                    "container startup performs the /app/data bind identity check",
                )
            )
    core_status = "ready"
    if any(check.status == "invalid" for check in checks):
        core_status = "invalid"
    elif any(check.status == "unavailable" for check in checks):
        core_status = "unavailable"
    elif any(check.status == "configuration_required" for check in checks):
        core_status = "configuration_required"

    inference = _inference_receipt(values)
    return {
        "schema": SCHEMA,
        "host_profile": "cpu",
        "host_mode": NATIVE_HOST_MODE if native and production else "container",
        "core": {
            "status": core_status,
            "checks": [asdict(check) for check in checks],
            "health_route": "/health",
            "canonical_state": "local_workspace",
        },
        "inference": inference,
        "dependencies": {
            "cuda": "not_required",
            "gpu_device": "not_required",
            "model_weights": "not_required",
            "local_model_server": "not_required",
            "vlm_wrapper": "not_required",
        },
        "private_listener_contract": {
            "status": "managed_configuration",
            "local_frontend_bind": "127.0.0.1",
            "local_backend_bind": "127.0.0.1",
            "container_backend_host_publication": "disabled",
            "native_backend_bind": "127.0.0.1",
        },
        "overall_status": "ready" if core_status == "ready" else core_status,
    }


def _format_text(report: Mapping[str, object]) -> str:
    core = report["core"]
    inference = report["inference"]
    assert isinstance(core, Mapping)
    assert isinstance(inference, Mapping)
    reasons = ", ".join(str(item) for item in inference.get("reasons") or ()) or "none"
    lines = [f"CPU-host core: {core.get('status')} ({report.get('host_mode')})"]
    for check in core.get("checks") or ():
        lines.append(f"  {check['name']}: {check['status']} - {check['detail']}")
    lines.extend((
        f"NEAR TEE inference: {inference.get('status')} (set up in Settings; live proof: {inference.get('live_proof')})",
        f"Inference reasons: {reasons}",
        "GPU/CUDA/model weights/local model server/VLM wrapper: not required",
    ))
    if ignored := list(inference.get("ignored_retired_env") or ()):
        lines.append("Ignored retired local-model settings (ADR-040, they create no route): "
                     + ", ".join(str(item) for item in ignored))
    return "\n".join(lines)


def _read_env_file(path: Path) -> dict[str, str]:
    """Read the small ``KEY=value`` subset used by the deployment examples."""

    values: dict[str, str] = {}
    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"invalid env file line {line_number}: expected KEY=value")
        name, value = line.split("=", 1)
        name = name.strip()
        if not name or not name.replace("_", "").isalnum() or name[0].isdigit():
            raise ValueError(f"invalid env file key on line {line_number}")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[name] = value
    return values


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--format", choices=("json", "text"), default="text")
    parser.add_argument(
        "--env-file",
        type=Path,
        help="read deployment values from a KEY=value file before evaluating readiness",
    )
    args = parser.parse_args(argv)
    values = dict(os.environ)
    if args.env_file is not None:
        values.update(_read_env_file(args.env_file))
    report = build_preflight_report(values)
    if args.format == "json":
        print(json.dumps(report, sort_keys=True))
    else:
        print(_format_text(report))
    return 0 if report["overall_status"] == "ready" else 78


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env bash
set -euo pipefail
umask 077

# ==============================================================================
# Seraph Local Installer / Upgrader / Uninstaller (#1323)
#
# Safety guarantees:
# - Never prints, echoes, or sources secret values from .env* files.
# - Never overwrites an existing .env / .env.dev without --yes-overwrite-env
#   (and always writes atomically via temp file + chmod 600 + mv).
# - Always creates a timestamped pre-upgrade backup using atomic SQLite
#   Connection.backup() + canonical workspace metadata files before --upgrade.
# - Always preserves operator workspace data and env files on --upgrade and
#   --uninstall.
# - Rejects symlinks on workspace, backup root/dir, env file, env parent,
#   custom venv dir, launchd dir, launchd plist, and logs dir.
# - Never silently installs curl-piped binaries when prerequisites are missing.
# - --dry-run performs zero disk mutations and zero network/sync invocations.
# - --install-launchd writes an XML-escaped loopback-only (127.0.0.1) LaunchAgent
#   plist with zero embedded secrets or ambient environment values.
# ==============================================================================

PROG_NAME="$(basename "$0")"
SCRIPT_DIR="$(cd -- "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_REPO_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
LAUNCHD_LABEL="quest.seraph.local"

MODE="install"
MODE_EXPLICIT=0
DRY_RUN=0
YES_OVERWRITE_ENV=0
SKIP_NODE_CHECK=0
SKIP_FRONTEND=0
REPO_DIR="${DEFAULT_REPO_DIR}"
WORKSPACE_DIR=""
WORKSPACE_DIR_EXPLICIT=0
ENV_FILE=""
ENV_FILE_EXPLICIT=0
VENV_DIR=""
LAUNCHD_DIR=""
LAUNCHD_DIR_CUSTOM=0
TMP_PLIST=""

usage() {
    cat <<EOF
Seraph local profile installer
Usage: ${PROG_NAME} [OPTIONS]

Modes (mutually exclusive; default: --install):
  --install               Verify prerequisites, initialize env/workspace, sync backend
  --upgrade               Backup workspace DB/metadata, preserve env/data, sync backend
  --uninstall             Remove managed local runtime caches while preserving workspace data & env
  --install-launchd       Generate (and on macOS load) loopback-only LaunchAgent (${LAUNCHD_LABEL}.plist)
  --uninstall-launchd     Unload (on macOS) and remove LaunchAgent while preserving workspace data & env

Options:
  --dry-run               Validate prerequisites, paths, and .env policy with zero mutations/network
  --repo-dir <path>       Seraph repository root (default: ${DEFAULT_REPO_DIR})
  --workspace-dir <path>  Operator workspace directory (default: <repo-dir>/docker-data/dev/backend/data)
  --env-file <path>       Target env file path (default: <repo-dir>/.env.dev)
  --venv-dir <path>       Writable Python virtualenv path (exported as UV_PROJECT_ENVIRONMENT;
                          required when <repo-dir> is read-only such as AppImage or Homebrew Cellar)
  --launchd-dir <path>    Override macOS LaunchAgents directory (default: ~/Library/LaunchAgents;
                          skips launchctl load/unload when overridden)
  --skip-node-check       Skip Node.js and npm prerequisite checks (backend-only headless installs)
  --skip-frontend         Skip frontend/ dependency install and production build
  --yes-overwrite-env     Explicit consent to overwrite an existing env file from env.dev.example
  -h, --help              Show this help message
EOF
}

die() {
    printf 'Error: %s\n' "$1" >&2
    exit 1
}

strip_trailing_slashes() {
    local value="$1"
    while [ "${#value}" -gt 1 ] && [ "${value%/}" != "${value}" ]; do
        value="${value%/}"
    done
    printf '%s' "${value}"
}

set_mode() {
    local requested="$1"
    if [ "${MODE_EXPLICIT}" -eq 1 ] && [ "${MODE}" != "${requested}" ]; then
        die "Conflicting mode flags: --${MODE} and --${requested} cannot be combined"
    fi
    MODE="${requested}"
    MODE_EXPLICIT=1
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --install)
            set_mode "install"
            shift
            ;;
        --upgrade)
            set_mode "upgrade"
            shift
            ;;
        --uninstall)
            set_mode "uninstall"
            shift
            ;;
        --install-launchd)
            set_mode "install-launchd"
            shift
            ;;
        --uninstall-launchd)
            set_mode "uninstall-launchd"
            shift
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        --skip-node-check)
            SKIP_NODE_CHECK=1
            shift
            ;;
        --skip-frontend)
            SKIP_FRONTEND=1
            shift
            ;;
        --yes-overwrite-env)
            YES_OVERWRITE_ENV=1
            shift
            ;;
        --repo-dir)
            [ "$#" -ge 2 ] || die "--repo-dir requires a path argument"
            REPO_DIR="$2"
            shift 2
            ;;
        --workspace-dir)
            [ "$#" -ge 2 ] || die "--workspace-dir requires a path argument"
            WORKSPACE_DIR="$2"
            WORKSPACE_DIR_EXPLICIT=1
            shift 2
            ;;
        --env-file)
            [ "$#" -ge 2 ] || die "--env-file requires a path argument"
            ENV_FILE="$2"
            ENV_FILE_EXPLICIT=1
            shift 2
            ;;
        --venv-dir)
            [ "$#" -ge 2 ] || die "--venv-dir requires a path argument"
            VENV_DIR="$2"
            shift 2
            ;;
        --launchd-dir)
            [ "$#" -ge 2 ] || die "--launchd-dir requires a path argument"
            [ -n "$2" ] || die "--launchd-dir cannot be empty"
            LAUNCHD_DIR="$2"
            LAUNCHD_DIR_CUSTOM=1
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "Unknown option: $1 (use --help for usage)"
            ;;
    esac
done

[ -n "${REPO_DIR}" ] || die "--repo-dir cannot be empty"
REPO_DIR="$(strip_trailing_slashes "${REPO_DIR}")"
[ -d "${REPO_DIR}" ] || die "Repository directory does not exist: ${REPO_DIR}"
REPO_DIR="$(cd -- "${REPO_DIR}" && pwd -P)"

if [ -z "${WORKSPACE_DIR}" ]; then
    WORKSPACE_DIR="${REPO_DIR}/docker-data/dev/backend/data"
else
    WORKSPACE_DIR="$(strip_trailing_slashes "${WORKSPACE_DIR}")"
fi

if [ -z "${ENV_FILE}" ]; then
    ENV_FILE="${REPO_DIR}/.env.dev"
else
    ENV_FILE="$(strip_trailing_slashes "${ENV_FILE}")"
fi

if [ -n "${VENV_DIR}" ]; then
    VENV_DIR="$(strip_trailing_slashes "${VENV_DIR}")"
fi

ENV_TEMPLATE="${REPO_DIR}/env.dev.example"
BACKEND_DIR="${REPO_DIR}/backend"

check_node_version() {
    local raw="${1%$'\r'}"
    local major minor
    if [[ ! "${raw}" =~ ^v?(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})$ ]]; then
        return 1
    fi
    major=$((10#${BASH_REMATCH[1]}))
    minor=$((10#${BASH_REMATCH[2]}))
    if [ "${major}" -ge 24 ]; then
        return 0
    fi
    if [ "${major}" -eq 22 ] && [ "${minor}" -ge 12 ]; then
        return 0
    fi
    if [ "${major}" -eq 20 ] && [ "${minor}" -ge 19 ]; then
        return 0
    fi
    return 1
}

check_prerequisites() {
    local missing=0

    if ! command -v python3 >/dev/null 2>&1; then
        printf 'Missing prerequisite: python3 (>= 3.12 required). Install Python 3.12+ via your OS package manager.\n' >&2
        missing=1
    else
        if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' >/dev/null 2>&1; then
            local py_ver
            py_ver="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")' 2>/dev/null || printf 'unknown')"
            printf 'Unsupported Python version: %s (>= 3.12 required).\n' "${py_ver}" >&2
            missing=1
        fi
    fi

    if ! command -v uv >/dev/null 2>&1; then
        printf 'Missing prerequisite: uv. Install uv explicitly from your trusted package manager (Seraph will not curl-pipe installers automatically).\n' >&2
        missing=1
    fi

    if [ "${SKIP_NODE_CHECK}" -eq 0 ]; then
        if ! command -v node >/dev/null 2>&1; then
            printf 'Missing prerequisite: node (^20.19.0 || ^22.12.0 || >=24.0.0 required for the cockpit). Install Node.js via your package manager or pass --skip-node-check for backend-only headless installs.\n' >&2
            missing=1
        else
            local node_ver
            if ! node_ver="$(node --version 2>/dev/null)" || [ -z "${node_ver}" ]; then
                printf 'Failed to determine Node.js version from node --version (^20.19.0 || ^22.12.0 || >=24.0.0 required). Upgrade Node.js via your package manager or pass --skip-node-check for backend-only headless installs.\n' >&2
                missing=1
            else
                node_ver="${node_ver%$'\r'}"
                if ! check_node_version "${node_ver}"; then
                    printf 'Unsupported Node.js version: %s (^20.19.0 || ^22.12.0 || >=24.0.0 required). Upgrade Node.js via your package manager or pass --skip-node-check for backend-only headless installs.\n' "${node_ver}" >&2
                    missing=1
                fi
            fi
        fi

        if ! command -v npm >/dev/null 2>&1; then
            printf 'Missing prerequisite: npm. Install Node.js (which bundles npm) via your package manager or pass --skip-node-check for backend-only headless installs.\n' >&2
            missing=1
        fi
    fi

    if [ "${missing}" -ne 0 ]; then
        die "Prerequisites check failed; install required tools and re-run."
    fi
}

validate_repo_layout() {
    [ -f "${BACKEND_DIR}/pyproject.toml" ] || die "Missing backend/pyproject.toml in ${REPO_DIR}"
    [ -f "${BACKEND_DIR}/uv.lock" ] || die "Missing backend/uv.lock in ${REPO_DIR}"
    [ -f "${ENV_TEMPLATE}" ] || die "Missing env.dev.example in ${REPO_DIR}"
}

assert_not_symlink() {
    local target="$1"
    local label="$2"
    if [ -L "${target}" ]; then
        die "Refusing to operate on symlinked ${label}: ${target}"
    fi
}

write_env_atomically() {
    local env_parent tmp_env
    env_parent="$(dirname "${ENV_FILE}")"
    assert_not_symlink "${env_parent}" "env parent directory"
    mkdir -p -- "${env_parent}"
    assert_not_symlink "${env_parent}" "env parent directory"
    tmp_env="$(mktemp "${env_parent}/.seraph-env.tmp.XXXXXX")"
    if ! cp -- "${ENV_TEMPLATE}" "${tmp_env}" || ! chmod 600 "${tmp_env}" || ! mv -f -- "${tmp_env}" "${ENV_FILE}"; then
        rm -f -- "${tmp_env}"
        die "Failed to write env file atomically: ${ENV_FILE}"
    fi
}

handle_env_file() {
    local env_parent
    env_parent="$(dirname "${ENV_FILE}")"
    assert_not_symlink "${env_parent}" "env parent directory"
    assert_not_symlink "${ENV_FILE}" "env file"

    if [ -e "${ENV_FILE}" ] && [ ! -f "${ENV_FILE}" ]; then
        die "Refusing to operate on non-regular env path: ${ENV_FILE}"
    fi

    if [ -f "${ENV_FILE}" ]; then
        if [ "${YES_OVERWRITE_ENV}" -eq 1 ]; then
            if [ "${DRY_RUN}" -eq 1 ]; then
                printf 'Dry run: would overwrite existing env file %s from %s (mode 0600, --yes-overwrite-env)\n' "${ENV_FILE}" "${ENV_TEMPLATE}"
            else
                write_env_atomically
                printf 'Overwrote env file from template (mode 0600): %s\n' "${ENV_FILE}"
            fi
        else
            printf 'Preserving existing env file (pass --yes-overwrite-env to overwrite): %s\n' "${ENV_FILE}"
        fi
    else
        if [ "${DRY_RUN}" -eq 1 ]; then
            printf 'Dry run: would create env file %s from %s (mode 0600)\n' "${ENV_FILE}" "${ENV_TEMPLATE}"
        else
            write_env_atomically
            printf 'Created env file from template (mode 0600): %s\n' "${ENV_FILE}"
        fi
    fi
}

backup_sqlite_online_safe() {
    local src_db="$1"
    local dst_db="$2"
    python3 -c '
import os, sqlite3, sys
from urllib.parse import quote

src_path, dst_path = sys.argv[1], sys.argv[2]
if os.path.islink(src_path):
    raise SystemExit("Refusing to back up symlinked SQLite file")
uri = "file:" + quote(os.path.abspath(src_path), safe="/:") + "?mode=ro"
src_conn = sqlite3.connect(uri, uri=True)
try:
    dst_conn = sqlite3.connect(dst_path)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
finally:
    src_conn.close()
os.chmod(dst_path, 0o600)
' "${src_db}" "${dst_db}"
}

create_pre_upgrade_backup() {
    local timestamp backup_root backup_dir copied_count
    timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
    backup_root="${WORKSPACE_DIR}/backups"

    assert_not_symlink "${WORKSPACE_DIR}" "workspace directory"
    assert_not_symlink "${backup_root}" "backups directory"

    if [ "${DRY_RUN}" -eq 1 ]; then
        printf 'Dry run: would create pre-upgrade backup under %s/pre-upgrade-<timestamp>/\n' "${backup_root}"
        return 0
    fi

    if [ -e "${WORKSPACE_DIR}" ] && [ ! -d "${WORKSPACE_DIR}" ]; then
        die "Workspace path exists and is not a directory: ${WORKSPACE_DIR}"
    fi
    if [ ! -d "${WORKSPACE_DIR}" ]; then
        mkdir -p -- "${WORKSPACE_DIR}"
        chmod 700 "${WORKSPACE_DIR}"
    fi
    assert_not_symlink "${WORKSPACE_DIR}" "workspace directory"

    if [ -e "${backup_root}" ] && [ ! -d "${backup_root}" ]; then
        die "Backups path exists and is not a directory: ${backup_root}"
    fi
    if [ ! -d "${backup_root}" ]; then
        mkdir "${backup_root}"
        chmod 700 "${backup_root}"
    fi
    assert_not_symlink "${backup_root}" "backups directory"

    backup_dir="${backup_root}/pre-upgrade-${timestamp}"
    assert_not_symlink "${backup_dir}" "pre-upgrade backup directory"
    if ! mkdir "${backup_dir}" 2>/dev/null; then
        backup_dir="${backup_root}/pre-upgrade-${timestamp}-$$"
        assert_not_symlink "${backup_dir}" "pre-upgrade backup directory"
        mkdir "${backup_dir}" || die "Unable to create unique pre-upgrade backup directory: ${backup_dir}"
    fi
    chmod 700 "${backup_dir}"

    copied_count=0
    local manifest_file="${backup_dir}/backup-manifest.txt"
    {
        printf 'seraph_backup_schema=1\n'
        printf 'timestamp_utc=%s\n' "${timestamp}"
        printf 'mode=upgrade\n'
    } > "${manifest_file}"
    chmod 600 "${manifest_file}"

    # Enumerate SQLite database files at depth 1-2 excluding backups/ cleanly (fail loud on find error).
    local db_list_file
    db_list_file="$(mktemp "${backup_dir}/.db-list.tmp.XXXXXX")"
    if ! find "${WORKSPACE_DIR}" -maxdepth 2 \
        -path "${backup_root}" -prune -o \
        -type f \( -name '*.db' -o -name '*.sqlite' -o -name '*.sqlite3' \) \
        -print0 > "${db_list_file}"; then
        rm -f -- "${db_list_file}"
        die "Failed to scan workspace for SQLite databases: ${WORKSPACE_DIR}"
    fi

    local db_file rel_name dest_path dest_parent
    while IFS= read -r -d '' db_file; do
        [ -n "${db_file}" ] || continue
        [ -f "${db_file}" ] || continue
        [ ! -L "${db_file}" ] || continue
        rel_name="${db_file#"${WORKSPACE_DIR}"/}"
        dest_path="${backup_dir}/${rel_name}"
        dest_parent="$(dirname "${dest_path}")"
        mkdir -p -- "${dest_parent}"
        backup_sqlite_online_safe "${db_file}" "${dest_path}"
        printf 'backed_up=%s\n' "${rel_name}" >> "${manifest_file}"
        copied_count=$((copied_count + 1))
    done < "${db_list_file}"
    rm -f -- "${db_list_file}"

    # Copy canonical non-secret workspace metadata files (per backend/src/workspace/state_registry.py).
    local meta_name meta_src
    for meta_name in \
        model-fabric-settings.json \
        mcp-servers.json \
        seraph.plugins.yaml \
        stdio-proxies.json \
        extensions-state.json \
        starter-packs.json \
        screen-analysis-settings.json \
        background-inference-settings.json \
        agent-network-settings.json \
        skills-config.json \
        workflows-config.json \
        near-tee-credential-binding.json \
        composition.patch.json \
        own-server-endpoint.json; do
        meta_src="${WORKSPACE_DIR}/${meta_name}"
        if [ -f "${meta_src}" ] && [ ! -L "${meta_src}" ]; then
            cp -p -- "${meta_src}" "${backup_dir}/${meta_name}"
            chmod 600 "${backup_dir}/${meta_name}"
            printf 'backed_up=%s\n' "${meta_name}" >> "${manifest_file}"
            copied_count=$((copied_count + 1))
        fi
    done

    printf 'backed_up_count=%d\n' "${copied_count}" >> "${manifest_file}"
    printf 'Created pre-upgrade backup: %s\n' "${backup_dir}"
}

sync_backend_env() {
    if [ -n "${VENV_DIR}" ]; then
        local venv_parent
        venv_parent="$(dirname "${VENV_DIR}")"
        assert_not_symlink "${venv_parent}" "venv parent directory"
        assert_not_symlink "${VENV_DIR}" "venv directory"
        if [ "${DRY_RUN}" -eq 1 ]; then
            printf 'Dry run: would run UV_PROJECT_ENVIRONMENT=%s uv --directory=%s sync --locked\n' "${VENV_DIR}" "${BACKEND_DIR}"
            return 0
        fi
        mkdir -p -- "${venv_parent}"
        UV_PROJECT_ENVIRONMENT="${VENV_DIR}" uv --directory="${BACKEND_DIR}" sync --locked
        return 0
    fi

    if [ "${DRY_RUN}" -eq 1 ]; then
        printf 'Dry run: would run uv --directory=%s sync --locked\n' "${BACKEND_DIR}"
        return 0
    fi
    uv --directory="${BACKEND_DIR}" sync --locked
}

build_frontend() {
    local frontend_dir="${REPO_DIR}/frontend"
    if [ "${SKIP_FRONTEND}" -eq 1 ] || [ "${SKIP_NODE_CHECK}" -eq 1 ]; then
        printf 'Skipping frontend build (--skip-frontend or --skip-node-check).\n'
        return 0
    fi
    if [ ! -f "${frontend_dir}/package.json" ]; then
        return 0
    fi
    assert_not_symlink "${frontend_dir}" "frontend directory"
    if [ "${DRY_RUN}" -eq 1 ]; then
        printf 'Dry run: would run npm --prefix %s ci && npm --prefix %s run build\n' "${frontend_dir}" "${frontend_dir}"
        return 0
    fi
    npm --prefix "${frontend_dir}" ci
    npm --prefix "${frontend_dir}" run build
}

run_install() {
    check_prerequisites
    validate_repo_layout
    assert_not_symlink "${WORKSPACE_DIR}" "workspace directory"
    printf 'Seraph local install (%s)\n' "${REPO_DIR}"
    if [ "${DRY_RUN}" -eq 1 ]; then
        printf 'Dry run: would ensure workspace directory %s (mode 0700)\n' "${WORKSPACE_DIR}"
    else
        mkdir -p -- "${WORKSPACE_DIR}"
        chmod 700 "${WORKSPACE_DIR}"
        printf 'Workspace directory ready: %s\n' "${WORKSPACE_DIR}"
    fi
    handle_env_file
    sync_backend_env
    build_frontend
    printf 'Install complete. Operator data lives in %s (env: %s).\n' "${WORKSPACE_DIR}" "${ENV_FILE}"
    printf 'Next steps:\n'
    printf '  ./manage.sh -e dev local up\n'
    printf '  Open UI:  http://127.0.0.1:3001\n'
    printf '  API URL:  http://127.0.0.1:8004\n'
}

run_upgrade() {
    check_prerequisites
    validate_repo_layout
    printf 'Seraph local upgrade (%s)\n' "${REPO_DIR}"
    create_pre_upgrade_backup
    handle_env_file
    sync_backend_env
    build_frontend
    printf 'Upgrade complete. Workspace operator data preserved at %s.\n' "${WORKSPACE_DIR}"
    printf 'Restart with:\n'
    printf '  ./manage.sh -e dev local up\n'
    printf '  Open UI:  http://127.0.0.1:3001\n'
    printf '  API URL:  http://127.0.0.1:8004\n'
}

run_uninstall() {
    validate_repo_layout
    printf 'Seraph local uninstall (%s)\n' "${REPO_DIR}"
    local venv_target
    if [ -n "${VENV_DIR}" ]; then
        venv_target="${VENV_DIR}"
    else
        venv_target="${BACKEND_DIR}/.venv"
    fi
    local runtime_target
    for runtime_target in "${REPO_DIR}/pids" "${REPO_DIR}/logs" "${venv_target}"; do
        if [ -e "${runtime_target}" ] && [ ! -L "${runtime_target}" ]; then
            if [ "${DRY_RUN}" -eq 1 ]; then
                printf 'Dry run: would remove managed runtime directory %s\n' "${runtime_target}"
            else
                rm -rf -- "${runtime_target}"
                printf 'Removed managed runtime directory: %s\n' "${runtime_target}"
            fi
        fi
    done
    printf 'Preserved workspace operator data: %s\n' "${WORKSPACE_DIR}"
    printf 'Preserved env file: %s\n' "${ENV_FILE}"
}

resolve_launchd_dir() {
    if [ -z "${LAUNCHD_DIR}" ]; then
        [ -n "${HOME:-}" ] || die "HOME is unset; pass --launchd-dir <path>"
        LAUNCHD_DIR="${HOME}/Library/LaunchAgents"
    else
        LAUNCHD_DIR="$(strip_trailing_slashes "${LAUNCHD_DIR}")"
    fi
}

canonicalize_path_no_follow_leaf() {
    local target="$1"
    python3 -c '
import os, sys

abs_path = os.path.abspath(sys.argv[1])
if os.path.islink(abs_path):
    raise SystemExit(1)
parts = []
cur = abs_path
while not os.path.exists(cur):
    parent, leaf = os.path.split(cur)
    if parent == cur:
        break
    parts.append(leaf)
    cur = parent
resolved = os.path.realpath(cur)
for part in reversed(parts):
    resolved = os.path.join(resolved, part)
print(resolved)
' "${target}"
}

write_launchd_plist_atomically() {
    local plist_path="$1"
    local log_dir="$2"
    local workspace_abs="$3"
    local launchd_path="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    if [ -n "${HOME:-}" ]; then
        launchd_path="${HOME}/.local/bin:${HOME}/.cargo/bin:${launchd_path}"
    fi
    TMP_PLIST="$(mktemp "${LAUNCHD_DIR}/.${LAUNCHD_LABEL}.tmp.XXXXXX")"
    trap 'if [ -n "${TMP_PLIST}" ]; then rm -f -- "${TMP_PLIST}"; fi; exit 130' INT
    trap 'if [ -n "${TMP_PLIST}" ]; then rm -f -- "${TMP_PLIST}"; fi; exit 143' TERM
    if ! python3 -c '
import os, plistlib, sys

label, repo_dir, log_dir, workspace_abs, launchd_path, out_path = sys.argv[1:7]
env_vars = {
    "BACKEND_BIND_HOST": "127.0.0.1",
    "LOCAL_WORKSPACE_DIR": workspace_abs,
    "PATH": launchd_path,
}

payload = {
    "Label": label,
    "ProgramArguments": [
        "/bin/bash",
        os.path.join(repo_dir, "manage.sh"),
        "-e",
        "dev",
        "local",
        "run",
    ],
    "WorkingDirectory": repo_dir,
    "EnvironmentVariables": env_vars,
    "RunAtLoad": True,
    "KeepAlive": {"SuccessfulExit": False},
    "StandardOutPath": os.path.join(log_dir, "launchd-stdout.log"),
    "StandardErrorPath": os.path.join(log_dir, "launchd-stderr.log"),
}
with open(out_path, "wb") as fh:
    plistlib.dump(payload, fh, fmt=plistlib.FMT_XML, sort_keys=True)
os.chmod(out_path, 0o600)
' "${LAUNCHD_LABEL}" "${REPO_DIR}" "${log_dir}" "${workspace_abs}" "${launchd_path}" "${TMP_PLIST}" \
        || ! chmod 600 "${TMP_PLIST}" \
        || ! mv -f -- "${TMP_PLIST}" "${plist_path}"; then
        rm -f -- "${TMP_PLIST}"
        TMP_PLIST=""
        trap - INT TERM
        die "Failed to write launchd plist atomically: ${plist_path}"
    fi
    TMP_PLIST=""
    trap - INT TERM
}

run_install_launchd() {
    command -v python3 >/dev/null 2>&1 || die "Missing prerequisite: python3 (required to emit XML-escaped launchd plist)."
    [ -f "${REPO_DIR}/manage.sh" ] || die "Missing manage.sh in ${REPO_DIR}"
    resolve_launchd_dir

    if [ "${ENV_FILE_EXPLICIT}" -eq 1 ]; then
        assert_not_symlink "${ENV_FILE}" "env file"
        local env_abs
        env_abs="$(canonicalize_path_no_follow_leaf "${ENV_FILE}")" || die "Refusing to operate on symlinked env file: ${ENV_FILE}"
        if [ "${env_abs}" != "${REPO_DIR}/.env.dev" ]; then
            die "--install-launchd does not support a non-default --env-file (${ENV_FILE}); manage.sh -e dev local always loads ${REPO_DIR}/.env.dev."
        fi
    fi

    local plist_path="${LAUNCHD_DIR}/${LAUNCHD_LABEL}.plist"
    local log_dir="${REPO_DIR}/logs"
    local workspace_abs

    assert_not_symlink "${LAUNCHD_DIR}" "launchd directory"
    assert_not_symlink "${plist_path}" "launchd plist"
    assert_not_symlink "${WORKSPACE_DIR}" "workspace directory"
    assert_not_symlink "${log_dir}" "logs directory"

    workspace_abs="$(canonicalize_path_no_follow_leaf "${WORKSPACE_DIR}")" || die "Refusing to operate on symlinked workspace directory: ${WORKSPACE_DIR}"
    assert_not_symlink "${workspace_abs}" "workspace directory"

    if [ -e "${LAUNCHD_DIR}" ] && [ ! -d "${LAUNCHD_DIR}" ]; then
        die "LaunchAgents path exists and is not a directory: ${LAUNCHD_DIR}"
    fi
    if [ -e "${plist_path}" ] && [ ! -f "${plist_path}" ]; then
        die "Refusing to operate on non-regular launchd plist path: ${plist_path}"
    fi
    if [ -e "${log_dir}" ] && [ ! -d "${log_dir}" ]; then
        die "Logs path exists and is not a directory: ${log_dir}"
    fi

    printf 'Seraph macOS LaunchAgent install (%s)\n' "${LAUNCHD_LABEL}"
    if [ "${DRY_RUN}" -eq 1 ]; then
        printf 'Dry run: would write loopback-only (127.0.0.1) plist to %s (mode 0600, workspace %s, no secrets embedded)\n' "${plist_path}" "${workspace_abs}"
        if [ "${LAUNCHD_DIR_CUSTOM}" -eq 0 ] && [ "$(uname -s)" = "Darwin" ]; then
            printf 'Dry run: would load LaunchAgent via launchctl bootstrap gui/<uid> %s\n' "${plist_path}"
        fi
        return 0
    fi

    mkdir -p -- "${LAUNCHD_DIR}"
    mkdir -p -- "${log_dir}"
    assert_not_symlink "${LAUNCHD_DIR}" "launchd directory"
    assert_not_symlink "${plist_path}" "launchd plist"
    assert_not_symlink "${log_dir}" "logs directory"

    write_launchd_plist_atomically "${plist_path}" "${log_dir}" "${workspace_abs}"
    printf 'Wrote loopback-only LaunchAgent plist (mode 0600): %s\n' "${plist_path}"

    if [ "${LAUNCHD_DIR_CUSTOM}" -eq 1 ]; then
        local quoted_plist
        printf -v quoted_plist '%q' "${plist_path}"
        printf 'Skipped launchctl load because --launchd-dir was overridden.\n'
        printf 'To load on macOS: launchctl bootstrap gui/$(id -u) %s\n' "${quoted_plist}"
        return 0
    fi
    if [ "$(uname -s)" = "Darwin" ] && command -v launchctl >/dev/null 2>&1; then
        local uid
        uid="$(id -u)"
        launchctl bootout "gui/${uid}/${LAUNCHD_LABEL}" 2>/dev/null || true
        launchctl bootstrap "gui/${uid}" "${plist_path}" || die "Failed to load LaunchAgent with launchctl bootstrap (plist written at ${plist_path})."
        printf 'Loaded LaunchAgent: gui/%s/%s\n' "${uid}" "${LAUNCHD_LABEL}"
    else
        printf 'Skipped launchctl load (not running on macOS with launchctl).\n'
    fi
}

run_uninstall_launchd() {
    resolve_launchd_dir
    local plist_path="${LAUNCHD_DIR}/${LAUNCHD_LABEL}.plist"

    assert_not_symlink "${LAUNCHD_DIR}" "launchd directory"
    assert_not_symlink "${plist_path}" "launchd plist"
    if [ -e "${plist_path}" ] && [ ! -f "${plist_path}" ]; then
        die "Refusing to remove non-regular launchd plist path: ${plist_path}"
    fi

    printf 'Seraph macOS LaunchAgent uninstall (%s)\n' "${LAUNCHD_LABEL}"
    if [ "${DRY_RUN}" -eq 1 ]; then
        if [ "${LAUNCHD_DIR_CUSTOM}" -eq 0 ] && [ "$(uname -s)" = "Darwin" ]; then
            printf 'Dry run: would unload gui/<uid>/%s via launchctl bootout and run manage.sh -e dev local down\n' "${LAUNCHD_LABEL}"
        fi
        printf 'Dry run: would remove LaunchAgent plist %s (if present)\n' "${plist_path}"
        printf 'Preserved workspace operator data: %s\n' "${WORKSPACE_DIR}"
        printf 'Preserved env file: %s\n' "${ENV_FILE}"
        return 0
    fi

    if [ "${LAUNCHD_DIR_CUSTOM}" -eq 0 ] && [ "$(uname -s)" = "Darwin" ] && command -v launchctl >/dev/null 2>&1; then
        local uid
        uid="$(id -u)"
        launchctl bootout "gui/${uid}/${LAUNCHD_LABEL}" 2>/dev/null || true
        if [ -f "${REPO_DIR}/manage.sh" ]; then
            /bin/bash "${REPO_DIR}/manage.sh" -e dev local down || true
        fi
        printf 'Unloaded LaunchAgent (if loaded): gui/%s/%s\n' "${uid}" "${LAUNCHD_LABEL}"
    fi

    if [ -f "${plist_path}" ]; then
        rm -f -- "${plist_path}"
        printf 'Removed LaunchAgent plist: %s\n' "${plist_path}"
    else
        printf 'LaunchAgent plist not present: %s\n' "${plist_path}"
    fi
    printf 'Preserved workspace operator data: %s\n' "${WORKSPACE_DIR}"
    printf 'Preserved env file: %s\n' "${ENV_FILE}"
}

case "${MODE}" in
    install)
        run_install
        ;;
    upgrade)
        run_upgrade
        ;;
    uninstall)
        run_uninstall
        ;;
    install-launchd)
        run_install_launchd
        ;;
    uninstall-launchd)
        run_uninstall_launchd
        ;;
    *)
        die "Unsupported mode: ${MODE}"
        ;;
esac

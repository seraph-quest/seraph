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
# - Rejects symlinks on workspace, backup root/dir, env file, env parent, and
#   custom venv dir.
# - Never silently installs curl-piped binaries when prerequisites are missing.
# - --dry-run performs zero disk mutations and zero network/sync invocations.
# ==============================================================================

PROG_NAME="$(basename "$0")"
SCRIPT_DIR="$(cd -- "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_REPO_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

MODE="install"
MODE_EXPLICIT=0
DRY_RUN=0
YES_OVERWRITE_ENV=0
REPO_DIR="${DEFAULT_REPO_DIR}"
WORKSPACE_DIR=""
ENV_FILE=""
VENV_DIR=""

usage() {
    cat <<EOF
Seraph local profile installer
Usage: ${PROG_NAME} [OPTIONS]

Modes (mutually exclusive; default: --install):
  --install               Verify prerequisites, initialize env/workspace, sync backend
  --upgrade               Backup workspace DB/metadata, preserve env/data, sync backend
  --uninstall             Remove managed local runtime caches while preserving workspace data & env

Options:
  --dry-run               Validate prerequisites, paths, and .env policy with zero mutations/network
  --repo-dir <path>       Seraph repository root (default: ${DEFAULT_REPO_DIR})
  --workspace-dir <path>  Operator workspace directory (default: <repo-dir>/docker-data/dev/backend/data)
  --env-file <path>       Target env file path (default: <repo-dir>/.env.dev)
  --venv-dir <path>       Writable Python virtualenv path (exported as UV_PROJECT_ENVIRONMENT;
                          required when <repo-dir> is read-only such as AppImage or Homebrew Cellar)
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
        --dry-run)
            DRY_RUN=1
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
            shift 2
            ;;
        --env-file)
            [ "$#" -ge 2 ] || die "--env-file requires a path argument"
            ENV_FILE="$2"
            shift 2
            ;;
        --venv-dir)
            [ "$#" -ge 2 ] || die "--venv-dir requires a path argument"
            VENV_DIR="$2"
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
    printf 'Install complete. Operator data lives in %s (env: %s).\n' "${WORKSPACE_DIR}" "${ENV_FILE}"
}

run_upgrade() {
    check_prerequisites
    validate_repo_layout
    printf 'Seraph local upgrade (%s)\n' "${REPO_DIR}"
    create_pre_upgrade_backup
    handle_env_file
    sync_backend_env
    printf 'Upgrade complete. Workspace operator data preserved at %s.\n' "${WORKSPACE_DIR}"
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
    *)
        die "Unsupported mode: ${MODE}"
        ;;
esac

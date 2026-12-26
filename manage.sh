#!/bin/bash

# ==============================================================================
#
#         Unified Environment Management Script for the MESH Project
#
# ==============================================================================
#
# This script is the single entry point for managing all Docker environments
# and the native macOS screen daemon.
#
#
# Usage:
#   ./manage.sh -e [dev|prod] up -d     - Start Docker services (+ daemon if DAEMON_ENABLED=true).
#   ./manage.sh -e [dev|prod] down      - Stop Docker services + daemon.
#   ./manage.sh -e [dev|prod] logs      - View Docker logs.
#   ./manage.sh -e [dev|prod] build     - Build or rebuild Docker services.
#   ./manage.sh -e dev local up|down|status|logs|run - Manage the direct local frontend/backend stack.
#   ./manage.sh -e dev local identity|workspace-status - Local accounting binding and lifecycle receipts.
#   ./manage.sh -e dev local accounting-rebind --from-root /prior/root --confirm - Rebind local accounting after a workspace root move (stack stopped).
#   ./manage.sh -e dev cordis status|build|probe [--node /absolute/node] - Reviewed Cordis host (goal research).
#   ./manage.sh -e dev composition dump [--node /absolute/node] - Read-only, secret-free composition dump.
#   ./manage.sh -e prod host build|preflight|up|run|down|status|logs|unit - Native host production (#1138).
#   ./manage.sh -e prod health --format json - Emit a redacted Epic #736 health receipt.
#   ./manage.sh -e [dev|prod] daemon start|stop|status|logs - Manage screen daemon.
#   ./manage.sh -e [dev|prod] proxy start|stop|status|logs  - Manage stdio MCP proxy.
#   ./manage.sh -e [dev|prod] mcp-serve [stdio|http|build|write-token-file|config] [options] - Build, configure, or run scoped bidirectional seraph-mcp-serve (tokens via env/file/stdin only).
#
# Examples:
#   ./manage.sh -e dev up -d            - Starts the development stack.
#   ./manage.sh -e dev daemon status    - Check if daemon is running.
#   ./manage.sh -e dev daemon logs      - Tail daemon log file.
#   ./manage.sh -e dev proxy start      - Start stdio-to-HTTP MCP proxy.
#   ./manage.sh -e dev proxy logs       - Tail proxy log file.
#   ./manage.sh -e prod down            - Stop everything.
#   ./manage.sh -e prod backup          - Create a verified workspace archive.
#   ./manage.sh -e prod accounting-reconcile --confirm - Repair a retained accounting commit checkpoint.
#   ./manage.sh -e prod accounting-reconcile --policy --confirm - Recover provider policy revoked.
#   ./manage.sh -e prod accounting-rebind --from-root /prior/root --confirm - Retain deployment accounting before root adoption.
#   ./manage.sh -e prod restore --archive <archive> --confirm
#   ./manage.sh -e prod status          - Show the durable lifecycle result.
#   ./manage.sh -e prod identity        - Print the redacted host bind identity.
#   ./manage.sh -e prod rollback --restore-id <id> --confirm
#   ./manage.sh -e prod recover --confirm   # after an interrupted restore or rollback
#
# ==============================================================================

# --- Configuration ---
PROG_NAME=$(basename "$0")
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Without symbolic links, so a PID check through another path to this checkout agrees.
REAL_SCRIPT_DIR="$(cd "$SCRIPT_DIR" && pwd -P)"
DAEMON_DIR="$REAL_SCRIPT_DIR/daemon"
DAEMON_PID_FILE="$DAEMON_DIR/.seraph-daemon.pid"
DAEMON_LOG_FILE="$DAEMON_DIR/seraph-daemon.log"
PROXY_DIR="$REAL_SCRIPT_DIR/seraph-rs"
PROXY_PID_FILE="$PROXY_DIR/.seraph-proxy.pid"
PROXY_LOG_FILE="$PROXY_DIR/seraph-proxy.log"
PID_DIR="$SCRIPT_DIR/pids"
LOG_DIR="$SCRIPT_DIR/logs"
LOCAL_BACKEND_PID_FILE="$PID_DIR/seraph-local-backend.pid"
LOCAL_FRONTEND_PID_FILE="$PID_DIR/seraph-local-frontend.pid"
LOCAL_BACKEND_LOG_FILE="$LOG_DIR/seraph-local-backend.log"
LOCAL_FRONTEND_LOG_FILE="$LOG_DIR/seraph-local-frontend.log"

# --- Helper Functions ---
function display_help() {
    echo "Usage: $PROG_NAME -e [dev|prod] [COMMAND] [ARGS...]"
    echo
    echo "This script is the official entry point for managing the project's Docker environments"
    echo "and the native macOS screen daemon."
    echo
    echo "Options:"
    echo "  -e      Specify the environment (dev or prod). Required."
    echo "  -h      Display this help message."
    echo
    echo "Commands:"
    echo "  up      Create and start containers (e.g., 'up -d' to detach)."
    echo "          Also starts daemon if DAEMON_ENABLED=true in .env file."
    echo "  down    Stop and remove containers, networks, and volumes."
    echo "          Also stops daemon if running."
    echo "  logs    Follow log output (e.g., 'logs -f backend')."
    echo "  build   Build or rebuild services."
    echo "  local   Manage the direct local frontend/backend stack (dev only): up, down, status, logs, run."
    echo "          Local workspace lifecycle: identity, workspace-status, accounting-rebind --from-root <prior root> --confirm."
    echo "  cordis  Reviewed lifecycle host: status, build, probe; optional --node /absolute/node. No dependency installation."
    echo "  composition dump  Read-only, secret-free dump of the profile, bundles, patch rows, domain owners, epochs, digests and pins (dev only)."
    echo "  host    Native host production (prod only, recommended): build, preflight [--format json], up, run,"
    echo "          down [--force], status, logs, unit. Loopback backend behind your HTTPS ingress; agent"
    echo "          commands run in the bubblewrap sandbox. Only 'host build' installs anything."
    echo "  health  Emit the redacted Epic #736 health receipt (prod only)."
    echo "  daemon  Manage screen daemon: start, stop, status, logs."
    echo "  proxy   Manage stdio-to-HTTP MCP proxy: start, stop, status, logs."
    echo "  mcp-serve  Build, configure, or run scoped seraph-mcp-serve (stdio|http|build|write-token-file|config; tokens via env/file/stdin only)."
    echo
    echo "Examples:"
    echo "  $PROG_NAME -e dev up -d"
    echo "  $PROG_NAME -e prod down"
    echo "  $PROG_NAME -e dev logs -f backend"
    echo "  $PROG_NAME -e dev local up"
    echo "  $PROG_NAME -e dev local run"
    echo "  $PROG_NAME -e dev local status"
    echo "  $PROG_NAME -e dev local identity"
    echo "  $PROG_NAME -e dev local accounting-rebind --from-root /absolute/prior/root --confirm"
    echo "  $PROG_NAME -e dev daemon start"
    echo "  $PROG_NAME -e dev daemon status"
    echo "  $PROG_NAME -e dev daemon logs"
    echo "  $PROG_NAME -e dev proxy start"
    echo "  $PROG_NAME -e dev proxy status"
    echo "  $PROG_NAME -e dev proxy logs"
    echo "  $PROG_NAME -e prod host build"
    echo "  $PROG_NAME -e prod host up"
    echo "  $PROG_NAME -e prod host status"
    echo "  $PROG_NAME -e prod host down"
    echo "  $PROG_NAME -e prod backup"
    echo "  $PROG_NAME -e prod restore --archive <archive> --confirm"
    echo "  $PROG_NAME -e prod status"
    echo "  $PROG_NAME -e prod identity"
    echo "  $PROG_NAME -e prod rollback --restore-id <id> --confirm"
    echo "  $PROG_NAME -e prod recover --confirm"
}

function error_exit() {
    echo "Error: $1" >&2
    echo "See '$PROG_NAME -h' for usage."
    exit 1
}

function ensure_runtime_dirs() {
    mkdir -p "$PID_DIR" "$LOG_DIR"
}

function process_command() {
    local pid="$1"
    # -ww: Linux ps otherwise cuts the line at an exported COLUMNS.
    ps -ww -p "$pid" -o command= 2>/dev/null || true
}

function process_command_with_env() {
    local pid="$1"
    ps eww -p "$pid" -o command= 2>/dev/null || true
}

function process_cwd() {
    local pid="$1"
    lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -n 1
}

function command_matches_marker() {
    local pid="$1"
    local marker="$2"
    if echo "$marker" | grep -F "cwd:" >/dev/null 2>&1; then
        local expected_cwd="${marker#cwd:}"
        [ "$(process_cwd "$pid")" = "$expected_cwd" ]
        return $?
    fi
    local command
    command=$(process_command "$pid")
    [ -n "$marker" ] && echo "$command" | grep -F -- "$marker" >/dev/null 2>&1
}

function pid_is_running() {
    local pid_file="$1"
    local marker="${2:-}"
    if [ -f "$pid_file" ]; then
        local pid
        pid=$(cat "$pid_file")
        if kill -0 "$pid" 2>/dev/null; then
            if [ -z "$marker" ] || command_matches_marker "$pid" "$marker"; then
                return 0
            fi
            echo "Ignoring stale PID file $pid_file: PID $pid is not $marker"
            rm -f "$pid_file"
            return 1
        fi
        rm -f "$pid_file"
    fi
    return 1
}

function collect_process_tree() {
    local root_pid="$1"
    local child
    echo "$root_pid"
    for child in $(pgrep -P "$root_pid" 2>/dev/null || true); do
        collect_process_tree "$child"
    done
}

function any_pid_running() {
    local pid
    for pid in "$@"; do
        if kill -0 "$pid" 2>/dev/null; then
            return 0
        fi
    done
    return 1
}

function kill_process_tree() {
    local root_pid="$1"
    local label="$2"
    local signal="${3:-TERM}"
    local pids
    pids=$(collect_process_tree "$root_pid" | awk '!seen[$0]++')
    if [ -z "$pids" ]; then
        return 0
    fi

    local pid
    # Children first, then the recorded parent. This catches uvicorn --reload and Vite workers
    # before they can become orphaned listeners.
    for pid in $(echo "$pids" | awk '{ values[NR] = $0 } END { for (idx = NR; idx >= 1; idx--) print values[idx] }'); do
        if kill -0 "$pid" 2>/dev/null; then
            kill "-$signal" "$pid" 2>/dev/null || true
        fi
    done

    if [ "$signal" = "KILL" ]; then
        echo "$label process tree force-killed: $(echo "$pids" | tr '\n' ' ')"
    fi
}

function stop_pid() {
    local pid_file="$1"
    local label="$2"
    local marker="${3:-}"
    if ! pid_is_running "$pid_file" "$marker"; then
        echo "$label is not running"
        rm -f "$pid_file"
        return 0
    fi

    local pid
    pid=$(cat "$pid_file")
    echo "Stopping $label (PID $pid)..."
    local captured_pids
    captured_pids=$(collect_process_tree "$pid" | awk '!seen[$0]++')
    kill_process_tree "$pid" "$label" TERM

    local waited=0
    while any_pid_running $captured_pids && [ $waited -lt 10 ]; do
        sleep 1
        waited=$((waited + 1))
    done

    if any_pid_running $captured_pids; then
        echo "$label did not stop gracefully, sending SIGKILL..."
        local child_pid
        for child_pid in $captured_pids; do
            if kill -0 "$child_pid" 2>/dev/null; then
                kill -KILL "$child_pid" 2>/dev/null || true
            fi
        done
        sleep 1
        if any_pid_running $captured_pids; then
            echo "$label may still have live process(es): $(echo "$captured_pids" | tr '\n' ' ')" >&2
            return 1
        fi
    fi

    rm -f "$pid_file"
    echo "$label stopped"
}

function pids_listening_on_port() {
    local port="$1"
    lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null | awk '!seen[$0]++'
}

# Whether the managed supervisor with this PID reported its worker ready (#1210). It writes
# the ready file (beside the PID file) once the worker listens, and removes it when the worker
# is gone; only a file that names the running PID counts. On Linux the worker is not dumpable,
# so lsof cannot show which process owns its listener and this is the answer instead.
function managed_worker_ready() {
    local pid="$1" ready_file="$2"
    [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && grep -q "^{\"supervisor\":$pid," "$ready_file" 2>/dev/null
}

# Something accepts connections on this loopback port, whoever owns it.
function port_answers() {
    (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null
}

function seraph_local_port_owner() {
    local pid="$1"
    local service="$2"
    if process_command_with_env "$pid" | grep -F "SERAPH_LOCAL_SERVICE=$service" >/dev/null 2>&1; then
        return 0
    fi
    # The managed worker starts with a closed environment; its supervisor's ready file names it.
    [ "$service" = backend ] && grep -q "\"worker\":$pid," "${LOCAL_BACKEND_PID_FILE%.pid}.ready" 2>/dev/null \
        && process_command "$pid" | grep -F "src.runtime_plugins.worker" >/dev/null 2>&1
}

function pid_is_descendant_of() {
    local needle="$1"
    local root="$2"
    collect_process_tree "$root" | awk -v needle="$needle" '$0 == needle { found = 1 } END { exit found ? 0 : 1 }'
}

function stop_port_listeners() {
    local port="$1"
    local label="$2"
    local service="$3"
    local pids
    pids=$(pids_listening_on_port "$port")
    if [ -z "$pids" ]; then
        return 0
    fi

    local owned_pids=""
    local pid
    for pid in $pids; do
        if seraph_local_port_owner "$pid" "$service"; then
            owned_pids="$owned_pids $pid"
        fi
    done

    if [ -z "$owned_pids" ]; then
        echo "$label port $port is still in use by a non-Seraph process; leaving it untouched." >&2
        lsof -nP -iTCP:"$port" -sTCP:LISTEN >&2 || true
        return 1
    fi

    echo "Stopping stale $label listener(s) on port $port:$owned_pids"
    for pid in $owned_pids; do
        kill_process_tree "$pid" "$label listener" TERM
    done

    local waited=0
    while [ -n "$(pids_listening_on_port "$port")" ] && [ $waited -lt 10 ]; do
        sleep 1
        waited=$((waited + 1))
    done

    pids=$(pids_listening_on_port "$port")
    if [ -n "$pids" ]; then
        echo "Stale $label listener(s) did not stop gracefully, sending SIGKILL..."
        for pid in $pids; do
            if seraph_local_port_owner "$pid" "$service"; then
                kill_process_tree "$pid" "$label listener" KILL
            fi
        done
    fi

    if [ -n "$(pids_listening_on_port "$port")" ]; then
        echo "$label port $port is still in use after cleanup." >&2
        lsof -nP -iTCP:"$port" -sTCP:LISTEN >&2 || true
        return 1
    fi
}

function require_free_port() {
    local port="$1"
    local label="$2"
    if lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1 || port_answers "$port"; then
        error_exit "$label port $port is already in use"
    fi
}

function wait_for_pid_and_port() {
    local pid_file="$1"
    local port="$2"
    local label="$3"
    local log_file="$4"
    local marker="$5"
    local service="$6"
    local timeout="${7:-20}"
    local waited=0

    while [ $waited -lt "$timeout" ]; do
        if ! pid_is_running "$pid_file" "$marker"; then
            echo "$label exited during startup. Last log lines:" >&2
            tail -n 60 "$log_file" >&2 2>/dev/null || true
            return 1
        fi
        local supervisor_pid listener_pid listener_pids owned_listener_found
        supervisor_pid=$(cat "$pid_file")
        listener_pids=$(pids_listening_on_port "$port")
        owned_listener_found=false
        for listener_pid in $listener_pids; do
            if pid_is_descendant_of "$listener_pid" "$supervisor_pid" || seraph_local_port_owner "$listener_pid" "$service"; then
                owned_listener_found=true
            else
                echo "$label port $port was taken by an unrelated process during startup:" >&2
                lsof -nP -iTCP:"$port" -sTCP:LISTEN >&2 || true
                return 1
            fi
        done
        if [ "$owned_listener_found" = true ] || managed_worker_ready "$supervisor_pid" "${pid_file%.pid}.ready"; then
            echo "$label is listening on http://127.0.0.1:$port"
            return 0
        fi
        sleep 1
        waited=$((waited + 1))
    done

    echo "$label did not begin listening on port $port within ${waited}s. Last log lines:" >&2
    tail -n 60 "$log_file" >&2 2>/dev/null || true
    return 1
}

function service_readiness() {
    local pid_file="$1"
    local port="$2"
    local service="$3"
    local marker="${4:-}"

    local pid_ready=false
    local port_ready=false
    local supervisor_pid=""
    if pid_is_running "$pid_file" "$marker"; then
        pid_ready=true
        supervisor_pid=$(cat "$pid_file")
    fi

    local listener_pid listener_pids
    listener_pids=$(pids_listening_on_port "$port")
    for listener_pid in $listener_pids; do
        if { [ -n "$supervisor_pid" ] && pid_is_descendant_of "$listener_pid" "$supervisor_pid"; } || seraph_local_port_owner "$listener_pid" "$service"; then
            port_ready=true
            break
        fi
    done

    if [ "$pid_ready" = true ] && managed_worker_ready "$supervisor_pid" "${pid_file%.pid}.ready"; then
        port_ready=true
    fi

    if [ "$pid_ready" = true ] && [ "$port_ready" = true ]; then
        echo "ready"
    elif [ "$pid_ready" = true ]; then
        echo "pid_only"
    elif [ "$port_ready" = true ]; then
        echo "listener_only"
    else
        echo "stopped"
    fi
}

function print_local_service_status() {
    local label="$1"
    local pid_file="$2"
    local port="$3"
    local service="$4"
    local readiness
    readiness=$(service_readiness "$pid_file" "$port" "$service")

    case "$readiness" in
        ready)
            echo "$label: running (PID $(cat "$pid_file")) -> http://127.0.0.1:$port"
            ;;
        pid_only)
            echo "$label: degraded (PID $(cat "$pid_file"), port $port not listening)"
            ;;
        listener_only)
            echo "$label: degraded (port $port has Seraph listener, PID file missing/stale)"
            ;;
        *)
            echo "$label: stopped"
            ;;
    esac
}

function verify_local_stack_ready() {
    local backend_ready frontend_ready
    backend_ready=$(service_readiness "$LOCAL_BACKEND_PID_FILE" "$LOCAL_BACKEND_PORT" backend)
    frontend_ready=$(service_readiness "$LOCAL_FRONTEND_PID_FILE" "$LOCAL_FRONTEND_PORT" frontend)

    if [ "$backend_ready" = ready ] && [ "$frontend_ready" = ready ]; then
        return 0
    fi

    echo "Local stack readiness check failed after startup:" >&2
    echo "  backend=$backend_ready (pid_file=$LOCAL_BACKEND_PID_FILE, port=$LOCAL_BACKEND_PORT)" >&2
    echo "  frontend=$frontend_ready (pid_file=$LOCAL_FRONTEND_PID_FILE, port=$LOCAL_FRONTEND_PORT)" >&2
    echo "Use './manage.sh -e $ENV local run' for managed-shell live observation." >&2
    return 1
}

# --- Daemon Functions ---
# The PID file can outlive its process, so the process must be this checkout's
# run.sh or the program it execs; an unrelated one is never signalled.
function daemon_is_running() {
    pid_is_running "$DAEMON_PID_FILE" "$DAEMON_DIR/"
}

function start_daemon() {
    if daemon_is_running; then
        local pid
        pid=$(cat "$DAEMON_PID_FILE")
        echo "Daemon already running (PID $pid)"
        return 0
    fi

    local daemon_args="${DAEMON_ARGS:-}"
    echo "Starting screen daemon... (args: ${daemon_args:-none})"

    # shellcheck disable=SC2086
    nohup "$DAEMON_DIR/run.sh" $daemon_args >> "$DAEMON_LOG_FILE" 2>&1 &
    local pid=$!
    echo "$pid" > "$DAEMON_PID_FILE"
    sleep 1
    if ! kill -0 "$pid" 2>/dev/null; then
        rm -f "$DAEMON_PID_FILE"
        echo "Daemon failed to stay running; recent log output:"
        tail -n 40 "$DAEMON_LOG_FILE" 2>/dev/null || true
        return 1
    fi
    echo "Daemon started (PID $pid), logging to $DAEMON_LOG_FILE"
}

function stop_daemon() {
    if ! daemon_is_running; then
        echo "Daemon is not running"
        rm -f "$DAEMON_PID_FILE"
        return 0
    fi

    local pid
    pid=$(cat "$DAEMON_PID_FILE")
    echo "Stopping daemon (PID $pid)..."
    kill "$pid" 2>/dev/null

    # Wait up to 5 seconds for graceful shutdown
    local waited=0
    while kill -0 "$pid" 2>/dev/null && [ $waited -lt 5 ]; do
        sleep 1
        waited=$((waited + 1))
    done

    if kill -0 "$pid" 2>/dev/null; then
        echo "Daemon didn't stop gracefully, sending SIGKILL..."
        kill -9 "$pid" 2>/dev/null
    fi

    rm -f "$DAEMON_PID_FILE"
    echo "Daemon stopped"
}

function daemon_status() {
    if daemon_is_running; then
        local pid
        pid=$(cat "$DAEMON_PID_FILE")
        echo "Daemon is running (PID $pid)"
    else
        echo "Daemon is not running"
    fi

    if [ "${DAEMON_ENABLED:-false}" != "true" ]; then
        echo "Daemon configured off: set DAEMON_ENABLED=true in $ENV_FILE to enable native desktop presence."
        return 0
    fi

    if [ -f "$SERAPH_DAEMON_STATUS_FILE" ]; then
        local status_summary
        status_summary=$(grep -E '"(state|last_error_kind|last_error|updated_at)"' "$SERAPH_DAEMON_STATUS_FILE" | sed 's/^[[:space:]]*//' || true)
        if [ -n "$status_summary" ]; then
            echo "Status file: $SERAPH_DAEMON_STATUS_FILE"
            echo "$status_summary"
        fi
        if grep -Eiq '(-1743|-10827|not authori[sz]ed to send apple events|system events got an error)' "$SERAPH_DAEMON_STATUS_FILE"; then
            echo "Recovery: grant Automation permission for the terminal running Seraph to control System Events in System Settings > Privacy & Security > Automation, then restart with ./manage.sh -e $ENV daemon start."
        fi
    elif [ -f "$DAEMON_LOG_FILE" ] && grep -Eiq '(-1743|-10827|not authori[sz]ed to send apple events|system events got an error)' "$DAEMON_LOG_FILE"; then
        echo "Recovery: daemon logs show macOS Automation permission denial for System Events."
        echo "Grant Automation permission for the terminal running Seraph, then restart with ./manage.sh -e $ENV daemon start."
    else
        echo "Status file: $SERAPH_DAEMON_STATUS_FILE (not found yet)"
    fi
}

function daemon_logs() {
    if [ ! -f "$DAEMON_LOG_FILE" ]; then
        echo "No daemon log file found at $DAEMON_LOG_FILE"
        return 1
    fi
    tail -f "$DAEMON_LOG_FILE"
}

# --- Proxy Functions ---
function proxy_is_running() {
    pid_is_running "$PROXY_PID_FILE" "$PROXY_DIR/"
}

function start_proxy() {
    if proxy_is_running; then
        local pid
        pid=$(cat "$PROXY_PID_FILE")
        echo "Stdio proxy already running (PID $pid)"
        return 0
    fi

    local proxy_args="${PROXY_ARGS:-}"
    local mcp_host_bin="$PROXY_DIR/target/release/seraph-mcp-host"
    if [ ! -x "$mcp_host_bin" ]; then
        echo "Building seraph-mcp-host..."
        cargo build --manifest-path "$PROXY_DIR/Cargo.toml" --release -p seraph-mcp-host || return 1
    fi
    echo "Starting Rust seraph-mcp-host... (args: ${proxy_args:-none})"

    # shellcheck disable=SC2086
    nohup "$mcp_host_bin" $proxy_args >> "$PROXY_LOG_FILE" 2>&1 &
    local pid=$!
    echo "$pid" > "$PROXY_PID_FILE"
    echo "Proxy started (PID $pid), logging to $PROXY_LOG_FILE"
}

function stop_proxy() {
    if ! proxy_is_running; then
        echo "Proxy is not running"
        rm -f "$PROXY_PID_FILE"
        return 0
    fi

    local pid
    pid=$(cat "$PROXY_PID_FILE")
    echo "Stopping proxy (PID $pid)..."
    kill "$pid" 2>/dev/null

    # Wait up to 5 seconds for graceful shutdown
    local waited=0
    while kill -0 "$pid" 2>/dev/null && [ $waited -lt 5 ]; do
        sleep 1
        waited=$((waited + 1))
    done

    if kill -0 "$pid" 2>/dev/null; then
        echo "Proxy didn't stop gracefully, sending SIGKILL..."
        kill -9 "$pid" 2>/dev/null
    fi

    rm -f "$PROXY_PID_FILE"
    echo "Proxy stopped"
}

function proxy_status() {
    if proxy_is_running; then
        local pid
        pid=$(cat "$PROXY_PID_FILE")
        echo "Proxy is running (PID $pid)"
    else
        echo "Proxy is not running"
    fi
}

function run_mcp_serve() {
    # Disable xtrace around token handling, env scrubbing, and exec (mirrors env sourcing).
    local trace_was_enabled=false
    case "$-" in
        *x*)
            trace_was_enabled=true
            set +x
            ;;
    esac

    local transport="stdio"
    local host="127.0.0.1"
    local port="${SERAPH_MCP_SERVE_PORT:-7224}"
    local default_backend_port="8004"
    if [ "$ENV" = "prod" ]; then
        default_backend_port="8003"
    fi
    local backend_url="${SERAPH_MCP_SERVE_BACKEND_URL:-http://127.0.0.1:$default_backend_port}"
    local scopes="${SERAPH_MCP_SERVE_SCOPES:-}"
    local allow_tailscale_url="${SERAPH_MCP_SERVE_ALLOW_TAILSCALE_URL:-false}"
    local token_file="${SERAPH_MCP_SERVE_TOKEN_FILE:-}"
    local backend_token_file="${SERAPH_MCP_SERVE_BACKEND_TOKEN_FILE:-}"
    local token_stdin=false
    local backend_token_stdin=false
    local mcp_serve_bin="$PROXY_DIR/target/release/seraph-mcp-serve"
    local helper_script="$SCRIPT_DIR/scripts/mcp_serve_client_config.py"
    local helper_python="python3"
    if [ -x "$SCRIPT_DIR/backend/.venv/bin/python" ]; then
        helper_python="$SCRIPT_DIR/backend/.venv/bin/python"
    fi

    case "${1:-}" in
        build)
            shift
            if [ "${1:-}" = "--help" ] || [ "${1:-}" = "-h" ]; then
                echo "Usage: $PROG_NAME -e $ENV mcp-serve build"
                echo "Prebuild seraph-rs/target/release/seraph-mcp-serve with ambient token env vars cleared."
                [ "$trace_was_enabled" = true ] && set -x
                return 0
            fi
            if [ $# -gt 0 ]; then
                error_exit "Unknown mcp-serve build option '${1%%=*}'. Usage: $PROG_NAME -e $ENV mcp-serve build"
            fi
            echo "Building seraph-mcp-serve (release)..." >&2
            env -u SERAPH_MCP_SERVE_TOKEN -u SERAPH_MCP_SERVE_BACKEND_TOKEN \
                cargo build --manifest-path "$PROXY_DIR/Cargo.toml" --release -p seraph-mcp-host --bin seraph-mcp-serve
            local build_status=$?
            [ "$trace_was_enabled" = true ] && set -x
            return "$build_status"
            ;;
        write-token-file)
            shift
            local arg
            for arg in "$@"; do
                case "$arg" in
                    --token|--token=*|--backend-token|--backend-token=*)
                        error_exit "Refusing to accept mcp-serve tokens on CLI argv. Pipe the token via stdin to 'mcp-serve write-token-file'."
                        ;;
                esac
            done
            env -i PATH="${PATH:-}" HOME="${HOME:-}" LANG="${LANG:-C.UTF-8}" \
                "$helper_python" -I -B "$helper_script" write-token-file "$@"
            local write_status=$?
            [ "$trace_was_enabled" = true ] && set -x
            return "$write_status"
            ;;
        config)
            shift
            local arg
            local has_env_arg=false
            local has_repo_root_arg=false
            for arg in "$@"; do
                case "$arg" in
                    --token|--token=*|--backend-token|--backend-token=*)
                        error_exit "Refusing to accept mcp-serve tokens on CLI argv. Pass --token-file instead."
                        ;;
                    --env|--env=*)
                        has_env_arg=true
                        ;;
                    --repo-root|--repo-root=*)
                        has_repo_root_arg=true
                        ;;
                esac
            done
            local config_args=()
            [ "$has_env_arg" = false ] && config_args+=("--env" "$ENV")
            [ "$has_repo_root_arg" = false ] && config_args+=("--repo-root" "$REAL_SCRIPT_DIR")
            env -i PATH="${PATH:-}" HOME="${HOME:-}" LANG="${LANG:-C.UTF-8}" \
                "$helper_python" -I -B "$helper_script" render-config "${config_args[@]}" "$@"
            local config_status=$?
            [ "$trace_was_enabled" = true ] && set -x
            return "$config_status"
            ;;
    esac

    if [ "${1:-}" = "stdio" ] || [ "${1:-}" = "http" ]; then
        transport="$1"
        shift
    fi

    while [ $# -gt 0 ]; do
        case "$1" in
            --transport)
                [ $# -ge 2 ] || error_exit "mcp-serve --transport requires stdio or http"
                transport="$2"
                shift 2
                ;;
            --transport=*)
                transport="${1#--transport=}"
                shift
                ;;
            --host)
                [ $# -ge 2 ] || error_exit "mcp-serve --host requires a loopback address"
                host="$2"
                shift 2
                ;;
            --host=*)
                host="${1#--host=}"
                shift
                ;;
            --port)
                [ $# -ge 2 ] || error_exit "mcp-serve --port requires a port number"
                port="$2"
                shift 2
                ;;
            --port=*)
                port="${1#--port=}"
                shift
                ;;
            --backend-url)
                [ $# -ge 2 ] || error_exit "mcp-serve --backend-url requires a URL"
                backend_url="$2"
                shift 2
                ;;
            --backend-url=*)
                backend_url="${1#--backend-url=}"
                shift
                ;;
            --scopes)
                [ $# -ge 2 ] || error_exit "mcp-serve --scopes requires a comma-separated list"
                scopes="$2"
                shift 2
                ;;
            --scopes=*)
                scopes="${1#--scopes=}"
                shift
                ;;
            --allow-tailscale-url)
                allow_tailscale_url=true
                shift
                ;;
            --token-file)
                [ $# -ge 2 ] || error_exit "mcp-serve --token-file requires a file path"
                token_file="$2"
                shift 2
                ;;
            --token-file=*)
                token_file="${1#--token-file=}"
                shift
                ;;
            --backend-token-file)
                [ $# -ge 2 ] || error_exit "mcp-serve --backend-token-file requires a file path"
                backend_token_file="$2"
                shift 2
                ;;
            --backend-token-file=*)
                backend_token_file="${1#--backend-token-file=}"
                shift
                ;;
            --token-stdin)
                token_stdin=true
                shift
                ;;
            --backend-token-stdin)
                backend_token_stdin=true
                shift
                ;;
            --token|--token=*|--backend-token|--backend-token=*)
                error_exit "Refusing to accept mcp-serve tokens on CLI argv. Pass tokens via SERAPH_MCP_SERVE_TOKEN / SERAPH_MCP_SERVE_BACKEND_TOKEN env vars, --token-file / --backend-token-file, or --token-stdin / --backend-token-stdin (http mode only)."
                ;;
            *)
                error_exit "Unknown mcp-serve option '${1%%=*}'. Use: stdio|http [--port N] [--backend-url URL] [--scopes CSV] [--token-file PATH] [--backend-token-file PATH] [--token-stdin] [--backend-token-stdin] [--allow-tailscale-url]"
                ;;
        esac
    done

    case "$transport" in
        stdio|http) ;;
        *) error_exit "Invalid mcp-serve transport '$transport'. Expected 'stdio' or 'http'." ;;
    esac

    if [ "$transport" = "http" ]; then
        case "$host" in
            127.0.0.1|::1) ;;
            *) error_exit "Refusing non-loopback mcp-serve bind host '$host'. Use 127.0.0.1 or ::1." ;;
        esac
        if ! [[ "$port" =~ ^[0-9]+$ ]] || [ "$((10#$port))" -lt 1 ] || [ "$((10#$port))" -gt 65535 ]; then
            error_exit "Invalid mcp-serve port '$port'. Expected an integer between 1 and 65535."
        fi
        port="$((10#$port))"
    else
        if [ "$token_stdin" = true ] || [ "$backend_token_stdin" = true ]; then
            error_exit "--token-stdin and --backend-token-stdin cannot be used with stdio transport (stdin carries JSON-RPC 2.0). Use env vars or --token-file."
        fi
    fi

    if [ "$token_stdin" = true ] && [ "$backend_token_stdin" = true ]; then
        error_exit "Cannot read both inbound and backend tokens from stdin simultaneously; pass one via env var or --*-token-file."
    fi

    local inbound_token="${SERAPH_MCP_SERVE_TOKEN:-}"
    local backend_token="${SERAPH_MCP_SERVE_BACKEND_TOKEN:-}"
    if [ "$token_stdin" = true ]; then
        if [ -n "$inbound_token" ] || [ -n "$token_file" ]; then
            error_exit "Specify only one inbound token source (env, --token-file, or --token-stdin)."
        fi
        IFS= read -r -s inbound_token || [ -n "$inbound_token" ] || error_exit "Failed reading inbound token from stdin."
    fi
    if [ "$backend_token_stdin" = true ]; then
        if [ -n "$backend_token" ] || [ -n "$backend_token_file" ]; then
            error_exit "Specify only one backend token source (env, --backend-token-file, or --backend-token-stdin)."
        fi
        IFS= read -r -s backend_token || [ -n "$backend_token" ] || error_exit "Failed reading backend token from stdin."
    fi

    if [ ! -x "$mcp_serve_bin" ]; then
        echo "Building seraph-mcp-serve..." >&2
        if ! env -u SERAPH_MCP_SERVE_TOKEN -u SERAPH_MCP_SERVE_BACKEND_TOKEN \
            cargo build --manifest-path "$PROXY_DIR/Cargo.toml" --release -p seraph-mcp-host --bin seraph-mcp-serve; then
            [ "$trace_was_enabled" = true ] && set -x
            return 1
        fi
    fi

    local saved_path="$PATH"
    local saved_home="${HOME:-}"
    local saved_user="${USER:-$(id -un)}"
    local saved_lang="${LANG:-C.UTF-8}"
    local saved_rust_log="${RUST_LOG:-}"

    local mcp_args=(
        "--transport" "$transport"
        "--backend-url" "$backend_url"
    )
    if [ "$transport" = "http" ]; then
        mcp_args+=("--host" "$host" "--port" "$port")
    fi
    if [ "$allow_tailscale_url" = true ] || [ "$allow_tailscale_url" = "1" ]; then
        mcp_args+=("--allow-tailscale-url")
    fi

    # Scrub exported ambient environment in-process and export only allowlisted vars
    # directly before exec so plaintext tokens never appear on any command argv (/proc/<pid>/cmdline).
    local var_name
    while IFS= read -r var_name; do
        case "$var_name" in
            PATH|HOME|USER|LANG|RUST_LOG) ;;
            *) unset "$var_name" 2>/dev/null || true ;;
        esac
    done < <(compgen -e)

    export PATH="$saved_path"
    export HOME="$saved_home"
    export USER="$saved_user"
    export LANG="$saved_lang"
    [ -n "$saved_rust_log" ] && export RUST_LOG="$saved_rust_log"
    [ -n "$inbound_token" ] && export SERAPH_MCP_SERVE_TOKEN="$inbound_token"
    [ -n "$backend_token" ] && export SERAPH_MCP_SERVE_BACKEND_TOKEN="$backend_token"
    [ -n "$token_file" ] && export SERAPH_MCP_SERVE_TOKEN_FILE="$token_file"
    [ -n "$backend_token_file" ] && export SERAPH_MCP_SERVE_BACKEND_TOKEN_FILE="$backend_token_file"
    [ -n "$scopes" ] && export SERAPH_MCP_SERVE_SCOPES="$scopes"

    exec "$mcp_serve_bin" "${mcp_args[@]}"
}

function proxy_logs() {
    if [ ! -f "$PROXY_LOG_FILE" ]; then
        echo "No proxy log file found at $PROXY_LOG_FILE"
        return 1
    fi
    tail -f "$PROXY_LOG_FILE"
}

# --- Production workspace lifecycle ---
# The dependency-free CLI resolves BACKEND_DATA_PATH_PROD on the host, verifies
# the one canonical owner, and keeps backup/restore sidecars next to that bind.
# It deliberately does not start Docker or contact a provider. The first
# argument is the interpreter: the checkout's own backend environment when it
# exists, because the python3 on PATH may be too old (#1138), else python3.
function run_workspace_cli() {
    local interpreter="$1"
    shift
    PYTHONPATH="$SCRIPT_DIR/backend${PYTHONPATH:+:$PYTHONPATH}" \
        "$interpreter" -B "$SCRIPT_DIR/backend/workspace_cli.py" \
        --base-dir "$SCRIPT_DIR" "$@"
}

function production_workspace_lifecycle() {
    local lifecycle_command="$1"
    shift
    if [ "$ENV" != "prod" ]; then
        echo "Error: production workspace lifecycle commands are production-only." >&2
        if [ "$lifecycle_command" = "identity" ] || [ "$lifecycle_command" = "status" ] || [ "$lifecycle_command" = "accounting-rebind" ]; then
            local local_command="$lifecycle_command"
            [ "$local_command" = "status" ] && local_command="workspace-status"
            echo "For the managed local stack use '$PROG_NAME -e $ENV local $local_command'." >&2
        fi
        return 1
    fi
    run_workspace_cli "$(host_python)" "$lifecycle_command" "$@"
}

function refresh_production_bind_identity() {
    # A restore or rollback atomically replaces the workspace directory and
    # therefore changes its inode. Derive the current redacted identity on
    # every managed production start so the container check remains strict
    # without leaving operators to edit a stale env value by hand.
    local identity_json identity interpreter
    interpreter="$(host_python)"
    if ! identity_json=$(run_workspace_cli "$interpreter" identity); then
        echo "Error: unable to derive the production bind identity; workspace startup is blocked." >&2
        printf '%s' "$identity_json" | "$interpreter" -B -c \
            'import json, sys; print(json.load(sys.stdin).get("detail", ""))' >&2 2>/dev/null || true
        return 1
    fi
    identity=$(printf '%s' "$identity_json" | "$interpreter" -B -c \
        'import json, sys; print(json.load(sys.stdin).get("bind_identity", ""))')
    if [[ ! "$identity" =~ ^[0-9a-f]{24}$ ]]; then
        echo "Error: production bind identity receipt is invalid; workspace startup is blocked." >&2
        return 1
    fi
    export SERAPH_PRODUCTION_BIND_IDENTITY="$identity"
    SERAPH_WORKSPACE_LIFECYCLE_PATH=$(printf '%s' "$identity_json" | "$interpreter" -B -c \
        'import json, sys; print(json.load(sys.stdin).get("lifecycle_directory", ""))')
    if [[ ! -d "$SERAPH_WORKSPACE_LIFECYCLE_PATH" ]]; then
        echo "Error: production accounting continuity descriptor is unavailable." >&2
        return 1
    fi
    export SERAPH_WORKSPACE_LIFECYCLE_PATH
    echo "Production bind identity refreshed for managed startup."
}

# --- Native host production (#1138) ---
# `./manage.sh -e prod host ...` runs the production backend on this host
# instead of in Docker, so agent commands get the bubblewrap process sandbox
# (ADR-038). One managed backend on 127.0.0.1 behind the operator's
# own HTTPS ingress on the same host. It serves the built cockpit itself.
# Only `host build` installs anything. No step waits on a clock: `up` waits
# for /health or for the process to exit, `down` waits for the process to exit.
# Fixed locations. The main script re-asserts them right after sourcing the
# env file, so a value in .env.prod can never redirect them.
function host_constants() {
    HOST_BACKEND_PID_FILE="$SCRIPT_DIR/pids/seraph-host-backend.pid"
    HOST_BACKEND_READY_FILE="$SCRIPT_DIR/pids/seraph-host-backend.ready"
    HOST_BACKEND_LOG_FILE="$SCRIPT_DIR/logs/seraph-host-backend.log"
    HOST_VENV_PYTHON="$SCRIPT_DIR/backend/.venv/bin/python"
    HOST_FRONTEND_DIST="$SCRIPT_DIR/frontend/dist"
    HOST_UNIT_NAME="seraph-host.service"
    HOST_LOOPBACK_TRUST="127.0.0.1,::1"
    # Why this start is management-only (#1210); decided by the launcher's own check, never by an env file.
    MANAGEMENT_ONLY_REASON=""
    HOST_MANAGEMENT_ONLY_FILE="$SCRIPT_DIR/pids/seraph-host-management-only"
    LOCAL_MANAGEMENT_ONLY_FILE="$SCRIPT_DIR/pids/seraph-local-management-only"
    # Why the last `host build` refused the Cordis build (npm or a busy machine); a later build replaces it.
    HOST_CORDIS_BUILD_REASON_FILE="$SCRIPT_DIR/pids/seraph-host-cordis-build-reason"
}
host_constants

# --- Management-only start (#1210) ---
# The typed reason in a failed `cordis status` receipt; empty when it names none.
function cordis_status_reason() {
    printf '%s' "$1" | sed -n 's/.*"reason": "\([a-z_]*\)".*/\1/p'
}

# The plain operator text a blocked check adds (the npm version found, a shim), or nothing.
# Plain sed: a path with a quote or non-ASCII letters prints shortened or escaped.
function cordis_status_detail() {
    printf '%s' "$1" | sed -n 's/.*"detail": "\([^"]*\)".*/\1/p'
}

# Whether a build refusal says more than the missing or stale package it leaves behind.
function cordis_build_refusal() {
    case "$1" in
        npm_*|build_timed_out) return 0 ;;
    esac
    return 1
}

# The fix for a shim, an npm or a busy-machine reason; $2 is how to try again.
function cordis_specific_fix() {
    case "$1" in
        node_is_version_manager_shim)
            echo "  Fix: set CORDIS_NODE_PATH in $ENV_FILE to the real node binary (what your version manager's 'which node' prints, for asdf 'asdf which node')$2" >&2 ;;
        npm_check_timed_out|build_timed_out)
            echo "  Fix: the machine was too busy for the build to finish in time; rerun when it is less busy$2" >&2 ;;
        npm_version_mismatch)
            echo "  Fix: install Node 24.13.1 (it bundles npm 11.8.0, the exact npm the build needs) and set CORDIS_NODE_PATH in $ENV_FILE to its node binary$2" >&2 ;;
        *) return 1 ;;
    esac
}

# Sets MANAGEMENT_ONLY_REASON for a runtime that is known to be missing or not
# the reviewed one. An unknown reason (the check itself could not run) and a
# Node that only answered slowly are not that: the managed entry checks again and
# waits for Node's answer.
function set_management_only_reason() {
    case "$1" in
        ""|node_probe_unresponsive) MANAGEMENT_ONLY_REASON="" ;;
        *) MANAGEMENT_ONLY_REASON="$1" ;;
    esac
}

# Keeps what this start decided for `status`; a full start removes it.
function record_management_only() {
    if [ -n "$MANAGEMENT_ONLY_REASON" ]; then
        printf '%s\n' "$MANAGEMENT_ONLY_REASON" >"$1"
    else
        rm -f "$1"
    fi
}

function print_management_only_status() {
    if [ -s "$1" ]; then
        echo "Mode: management-only ($(cat "$1")): sign-in, status, settings and the vault only; chat, scheduled work, channels and agent work are off"
    fi
}

# The backend's own interpreter once `host build` made it, else python3.
function host_python() {
    if [ -x "$HOST_VENV_PYTHON" ]; then
        printf '%s\n' "$HOST_VENV_PYTHON"
    else
        command -v python3
    fi
}

function host_usage() {
    echo "Use: $PROG_NAME -e prod host build|preflight [--format json]|up|run|down [--force]|status|logs|unit"
}

function reject_non_prod_host() {
    if [ "$ENV" != "prod" ]; then
        echo "Error: '$PROG_NAME -e $ENV host' is production-only; for development use '$PROG_NAME -e dev local up'." >&2
        return 1
    fi
    return 0
}

# Absolute path for a configured (possibly repo-relative) production path.
function host_absolute_path() {
    local raw="$1"
    if [[ "$raw" == /* ]]; then
        printf '%s\n' "$raw"
    else
        printf '%s\n' "$SCRIPT_DIR/${raw#./}"
    fi
}

function host_backend_port() {
    printf '%s\n' "${PROD_HOST_BACKEND_PORT:-8003}"
}

# The keys the env file defines (names only; values come from the sourced file).
function host_env_file_keys() {
    grep -oE '^[[:space:]]*(export[[:space:]]+)?[A-Za-z_][A-Za-z0-9_]*=' "$ENV_FILE" \
        | sed -E 's/^[[:space:]]*(export[[:space:]]+)?//; s/=$//' | awk '!seen[$0]++'
}

# ADR-026 D3 (#1622): default native Python + Rust composition host does not
# require Node.js or runtime/cordis/dist. Set SERAPH_RUNTIME_COMPOSITION_MODE=cordis_legacy
# (or pin CORDIS_NODE_PATH without SERAPH_RUNTIME_COMPOSITION_MODE=native) for
# the deprecated Node.js Cordis child supervisor.
function runtime_composition_mode() {
    local raw="${SERAPH_RUNTIME_COMPOSITION_MODE:-${RUNTIME_COMPOSITION_MODE:-}}"
    raw="$(printf '%s' "$raw" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//' | tr '[:upper:]' '[:lower:]')"
    case "$raw" in
        native) echo "native" ;;
        cordis_legacy) echo "cordis_legacy" ;;
        "")
            if [ -n "${CORDIS_NODE_PATH:-}" ]; then
                echo "cordis_legacy"
            else
                echo "native"
            fi
            ;;
        *)
            echo "Error: invalid SERAPH_RUNTIME_COMPOSITION_MODE='$raw' (expected 'native' or 'cordis_legacy')." >&2
            return 1
            ;;
    esac
}

# Builds HOST_BACKEND_ENV, the complete environment of the backend (and of its
# preflight): a small base, the keys .env.prod defines, then fixed overrides
# that mirror docker-compose.prod.yaml's `environment:` block. Nothing else
# from the operator's shell reaches the backend (host_exec). Never printed.
function host_backend_env() {
    local data_path logs_path port name comp_mode
    comp_mode="$(runtime_composition_mode)" || return 1
    data_path="$(host_absolute_path "${BACKEND_DATA_PATH_PROD:-./docker-data/prod/backend/data}")"
    logs_path="$(host_absolute_path "${BACKEND_LOGS_PATH_PROD:-./docker-data/prod/backend/logs}")"
    port="$(host_backend_port)"
    HOST_BACKEND_ENV=("PATH=$PATH" "HOME=${HOME:-}" "USER=${USER:-$(id -un)}" "LANG=${LANG:-C.UTF-8}")
    [ -n "${TZ:-}" ] && HOST_BACKEND_ENV+=("TZ=$TZ")
    # Only pass CORDIS_NODE_PATH when cordis_legacy mode is active (avoid split-brain in native mode).
    if [ "$comp_mode" = "cordis_legacy" ] && [ -n "${CORDIS_NODE_PATH:-}" ]; then
        HOST_BACKEND_ENV+=("CORDIS_NODE_PATH=$CORDIS_NODE_PATH")
    fi
    while IFS= read -r name; do
        case "$name" in
            # Loader and interpreter injection, and the base set above, never come from the env file.
            PATH|HOME|USER|LANG|TZ|ENV|BASH_ENV|IFS|LD_*|DYLD_*|PYTHON*|NODE_OPTIONS|GCONV_PATH) continue ;;
            CORDIS_NODE_PATH)
                [ "$comp_mode" = "native" ] && continue
                ;;
        esac
        HOST_BACKEND_ENV+=("$name=${!name-}")
    done < <(host_env_file_keys)
    HOST_BACKEND_ENV+=(
        "DEPLOYMENT_ENVIRONMENT=production"
        # The env file read above; the backend refuses a profile that names another (#1417).
        "SERAPH_LAUNCHER_ENV_FILE=.env.prod"
        "BACKEND_DATA_PATH_PROD=$data_path"
        "WORKSPACE_DIR=$data_path"
        "BACKEND_LOGS_PATH_PROD=$logs_path"
        "LLM_LOG_DIR=$logs_path"
        "SERAPH_WORKSPACE_LIFECYCLE_PATH=${SERAPH_WORKSPACE_LIFECYCLE_PATH:-}"
        "SERAPH_PRODUCTION_BIND_IDENTITY=${SERAPH_PRODUCTION_BIND_IDENTITY:-}"
        # Retired-route lock, identical to Compose (ADR-035; #1398): OpenRouter is
        # never contacted; these keep its retained settings at their strict defaults.
        "LLM_API_BASE=https://openrouter.ai/api/v1"
        "OPENROUTER_PROVIDER_ONLY=true"
        "OPENROUTER_ALLOW_FALLBACKS=false"
        # Native host: loopback listener, loopback-only proxy trust, no dotenv.
        "BACKEND_BIND_HOST=127.0.0.1"
        "OPERATOR_AUTH_TRUSTED_PROXY_IPS=$HOST_LOOPBACK_TRUST"
        "FORWARDED_ALLOW_IPS=$HOST_LOOPBACK_TRUST"
        "SERAPH_SETTINGS_ENV_FILE="
        "SERAPH_HOST_MODE=native"
        "SERAPH_FRONTEND_DIST=$HOST_FRONTEND_DIST"
        "PROD_HOST_BACKEND_PORT=$port"
        "SERAPH_HOST_SERVICE=backend"
        "SERAPH_RUNTIME_COMPOSITION_MODE=$comp_mode"
        # Empty for a full start; only this launcher's own runtime check sets it (#1210).
        "SERAPH_MANAGEMENT_ONLY=$MANAGEMENT_ONLY_REASON"
    )
}

# The one place the server command line is decided: in ADR-026 D3 native mode
# (#1622), the pure Python + Rust managed server runs directly without Node.js.
# In cordis_legacy mode, the managed entry (#1210) becomes the Node supervisor
# of the Python worker and keeps the PID. The management-only server (#1211)
# runs only management-only: when the runtime check above said so, or when the
# managed entry finds the runtime unavailable after all (--otherwise). Either
# way: fixed loopback bind, one process, forwarded headers trusted from loopback
# only (FORWARDED_ALLOW_IPS).
function host_backend_argv() {
    local comp_mode
    comp_mode="$(runtime_composition_mode)" || return 1
    local direct=(
        "$HOST_VENV_PYTHON" -B -m src.runtime_plugins.management_serving --launcher host
        --host 127.0.0.1 --port "$(host_backend_port)"
    )
    if [ -n "$MANAGEMENT_ONLY_REASON" ]; then
        HOST_BACKEND_ARGV=("${direct[@]}")
        return 0
    fi
    if [ "$comp_mode" != "cordis_legacy" ]; then
        HOST_BACKEND_ARGV=(
            "$HOST_VENV_PYTHON" -B -m src.runtime_plugins.managed_serving --launcher host
            --host 127.0.0.1 --port "$(host_backend_port)" --ready-file "$HOST_BACKEND_READY_FILE"
        )
        return 0
    fi
    HOST_BACKEND_ARGV=(
        "$HOST_VENV_PYTHON" -I -B "$SCRIPT_DIR/backend/managed_entry.py"
        --host 127.0.0.1 --port "$(host_backend_port)" --ready-file "$HOST_BACKEND_READY_FILE"
        --management-only-file "$HOST_MANAGEMENT_ONLY_FILE" --otherwise "${direct[@]}"
    )
}

# Replaces this (sub)shell with a command whose environment is exactly
# HOST_BACKEND_ENV. `env -i NAME=value` would show every secret in the process
# list, and bash cannot drop exported names that are no shell identifiers, so a
# small Python step passes on only the listed names: names are arguments, values
# never are.
function host_exec() {
    local entry names=()
    for entry in "${HOST_BACKEND_ENV[@]}"; do
        export "$entry"
        names+=("${entry%%=*}")
    done
    exec "$(host_python)" -I -S -B -c '
import os, signal, sys
count = int(sys.argv[1])
names, command = sys.argv[2:2 + count], sys.argv[2 + count:]
signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # Python ignores it, and exec would pass that on
os.execvpe(command[0], command, {name: os.environ[name] for name in names})
' "${#names[@]}" "${names[@]}" "$@"
}

# The ready file or the flags name this launcher's server: the development backend
# has others, so a reused PID is never taken for it.
function host_backend_running() {
    local directory marker
    # Three lines, any of which may match (grep -F): the native server, the managed entry, or the management-only server.
    marker="/pids/seraph-host-backend.ready
src.runtime_plugins.managed_serving --launcher host --host
src.runtime_plugins.management_serving --launcher host "
    pid_is_running "$HOST_BACKEND_PID_FILE" "$marker" || return 1
    # Nor is the backend of another checkout (where lsof can tell).
    directory="$(process_cwd "$(cat "$HOST_BACKEND_PID_FILE")")"
    # lsof may escape a name it cannot print; then the flags above decide alone.
    [ ! -d "$directory" ] || [ "$directory" -ef "$SCRIPT_DIR/backend" ]
}

# Whether the workspace owner lease is held right now (by any backend: this
# PID file's, the systemd unit's `host run`, Compose, or a maintenance command).
function host_lease_held() {
    host_backend_env
    local status=0
    (host_exec "$(host_python)" -B "$SCRIPT_DIR/backend/native_host.py" lease) >/dev/null 2>&1 || status=$?
    [ "$status" -eq 3 ]
}

# Prints why a production backend is active ("pid <n>", "systemd unit", "owner
# lease held") and succeeds, or fails when none is. `host run` under systemd
# writes no PID file, so the unit and the lease are checked too.
function host_backend_active() {
    if host_backend_running; then
        echo "PID $(cat "$HOST_BACKEND_PID_FILE")"
    elif host_unit_active; then
        echo "systemd unit $HOST_UNIT_NAME"
    elif host_lease_held; then
        echo "workspace owner lease held"
    else
        return 1
    fi
}

function host_inside_container() {
    [ -f /.dockerenv ] || [ -f /run/.containerenv ] || [ -n "${container:-}" ] || [ -n "${KUBERNETES_SERVICE_HOST:-}" ]
}

function host_compose_backend_running() {
    command -v docker >/dev/null 2>&1 || return 1
    [ "$(docker inspect -f '{{.State.Running}}' backend-prod 2>/dev/null)" = "true" ]
}

function host_unit_active() {
    command -v systemctl >/dev/null 2>&1 || return 1
    systemctl --user is-active --quiet "$HOST_UNIT_NAME" 2>/dev/null
}

function host_refuse_when_unit_active() {
    local verb="$1"
    if host_unit_active; then
        echo "Error: the systemd user unit $HOST_UNIT_NAME is active; use 'systemctl --user $verb $HOST_UNIT_NAME' so a manual $verb is not undone by its restart policy." >&2
        return 1
    fi
    return 0
}

function host_require_venv() {
    if [ ! -x "$HOST_VENV_PYTHON" ]; then
        echo "Error: $HOST_VENV_PYTHON is missing; run '$PROG_NAME -e prod host build' first." >&2
        return 1
    fi
}

# A workspace the Docker backend (root) wrote holds files this user cannot
# change, which stops the steps below with a less helpful error. This only
# prints the command; manage.sh never runs sudo or chown.
function host_require_owned_files() {
    local data lifecycle logs path found failed=0
    logs="$(host_absolute_path "${BACKEND_LOGS_PATH_PROD:-./docker-data/prod/backend/logs}")"
    data="$(host_absolute_path "${BACKEND_DATA_PATH_PROD:-./docker-data/prod/backend/data}")"
    data="${data%/}"
    lifecycle="$(host_absolute_path "${SERAPH_WORKSPACE_LIFECYCLE_PATH:-./docker-data/prod/workspace-lifecycle}")"
    for path in "$data" "$data.backups" "$data.restore-staging" "$data.lifecycle" "$lifecycle" "$logs"; do
        [ -e "$path" ] || continue
        found="$(find "$path" ! -user "$(id -u)" -print 2>/dev/null | head -n 1)" || true
        [ -n "$found" ] || continue
        echo "Error: $found does not belong to the user running Seraph. Run this yourself, then try again:" >&2
        printf '  sudo chown -R "$(id -u):$(id -g)" %q\n' "$path" >&2
        failed=1
    done
    return "$failed"
}

# Runs production_preflight.py with exactly the backend's environment.
function host_run_preflight() {
    host_require_venv || return 1
    host_backend_env
    (cd "$SCRIPT_DIR/backend" && host_exec "$HOST_VENV_PYTHON" -B production_preflight.py "$@")
}

function host_start_checks() {
    if host_inside_container; then
        echo "Error: native host mode refuses to run inside a container; use '$PROG_NAME -e prod up -d'." >&2
        return 1
    fi
    if host_compose_backend_running; then
        echo "Error: the Compose backend-prod container is running; stop it with '$PROG_NAME -e prod down' first." >&2
        return 1
    fi
    host_require_venv || return 1
    host_require_owned_files || return 1
    refresh_production_bind_identity || return 1
    echo "Running the native production preflight ..."
    if ! host_run_preflight --format text; then
        echo "Error: the native production preflight failed; nothing was started." >&2
        return 1
    fi
}

# Whether the reviewed Cordis runtime is there (#1210). It never builds:
# `host build` is the only step that does. Missing means management-only.
function host_check_cordis() {
    local status detail node_args=()
    MANAGEMENT_ONLY_REASON=""
    [ -n "${CORDIS_NODE_PATH:-}" ] && node_args=(--node "$CORDIS_NODE_PATH")
    local refused=""
    if status="$(cordis_cli status "${node_args[@]}" 2>/dev/null)"; then
        # Built since, by any route: an old refusal no longer explains anything.
        rm -f "$HOST_CORDIS_BUILD_REASON_FILE"
    else
        set_management_only_reason "$(cordis_status_reason "$status")"
        # The package is missing or stale because the last `host build` was refused: name that cause.
        case "$MANAGEMENT_ONLY_REASON" in
            runtime_package_missing|runtime_build_stale|runtime_package_invalid_or_missing)
                refused="$(cat "$HOST_CORDIS_BUILD_REASON_FILE" 2>/dev/null || true)"
                if cordis_build_refusal "$refused"; then MANAGEMENT_ONLY_REASON="$refused"; else refused=""; fi ;;
        esac
    fi
    record_management_only "$HOST_MANAGEMENT_ONLY_FILE"
    if [ -n "$MANAGEMENT_ONLY_REASON" ]; then
        echo "Cordis runtime unavailable ($MANAGEMENT_ONLY_REASON); Seraph starts management-only: sign-in, status, settings and the vault work; chat, scheduled work, channels and agent work are off. The cockpit shows this." >&2
        detail="$(cordis_status_detail "$status")"
        [ -n "$detail" ] && [ -z "$refused" ] && echo "  $detail" >&2
        local again=", stop the backend, run '$PROG_NAME -e prod host build', then start again."
        [ "$MANAGEMENT_ONLY_REASON" = node_is_version_manager_shim ] && again=", then start again."
        cordis_specific_fix "$MANAGEMENT_ONLY_REASON" "$again" ||
        case "$MANAGEMENT_ONLY_REASON" in
            node_*) echo "  Fix: install Node 22.12+ or 24.x (24.13.1 bundles the npm 11.8.0 the build needs), set CORDIS_NODE_PATH in $ENV_FILE, stop the backend, with your Node's directory first on PATH run npm ci --prefix runtime/cordis --ignore-scripts and '$PROG_NAME -e prod host build', then start again." >&2 ;;
            build_dependencies_missing|package_pin_mismatch) echo "  Fix: stop the backend, with your Node's directory first on PATH (npm 11.8.0) run npm ci --prefix runtime/cordis --ignore-scripts and '$PROG_NAME -e prod host build', then start again." >&2 ;;
            *) echo "  Fix: stop the backend, with your Node's directory first on PATH (npm 11.8.0) run '$PROG_NAME -e prod host build', then start again." >&2 ;;
        esac
    fi
    return 0
}

function host_print_origins() {
    echo "Loopback upstream for your HTTPS ingress: http://127.0.0.1:$(host_backend_port)"
    echo "Configured HTTPS origin(s): ${OPERATOR_AUTH_ALLOWED_ORIGINS:-none}"
}

function host_up() {
    reject_non_prod_host || return 1
    host_refuse_when_unit_active start || return 1
    local tool
    for tool in lsof curl; do
        if ! command -v "$tool" >/dev/null 2>&1; then
            echo "Error: '$tool' is not installed; 'host up' needs it to see that the backend is ready." >&2
            return 1
        fi
    done
    host_require_venv || return 1
    ensure_runtime_dirs
    host_take_start_lock || return 1
    if host_backend_running; then
        echo "Native production backend already running (PID $(cat "$HOST_BACKEND_PID_FILE"))"
        return 0
    fi
    host_start_checks || return 1
    require_free_port "$(host_backend_port)" "Native production backend"
    local comp_mode
    comp_mode="$(runtime_composition_mode)" || return 1
    if [ "$comp_mode" = "cordis_legacy" ]; then
        host_check_cordis
    else
        MANAGEMENT_ONLY_REASON=""
    fi
    host_backend_env || return 1
    host_backend_argv || return 1
    echo "Starting the native production backend on http://127.0.0.1:$(host_backend_port) ..."
    # HUP is ignored like under nohup; the start lock stays with this shell.
    (trap '' HUP; cd "$SCRIPT_DIR/backend" && host_exec "${HOST_BACKEND_ARGV[@]}") \
        </dev/null >>"$HOST_BACKEND_LOG_FILE" 2>&1 9>&- &
    local pid=$!
    echo "$pid" >"$HOST_BACKEND_PID_FILE"
    disown "$pid" 2>/dev/null || true
    host_wait_ready "$pid" || return 1
    # A status or down during the start may have dropped the file: until the
    # server's exec its command line was not yet the one they look for.
    echo "$pid" >"$HOST_BACKEND_PID_FILE"
    exec 9>&-
    echo "Native production backend started (PID $pid), logging to $HOST_BACKEND_LOG_FILE"
    host_print_origins
    # The managed entry may have found the runtime unavailable after the check above.
    MANAGEMENT_ONLY_REASON="$(cat "$HOST_MANAGEMENT_ONLY_FILE" 2>/dev/null || true)"
    if [ -n "$MANAGEMENT_ONLY_REASON" ]; then
        echo "Screen daemon and stdio proxy not started: Seraph is management-only"
        return 0
    fi
    if [ "${DAEMON_ENABLED:-false}" = "true" ]; then
        start_daemon || echo "Warning: screen daemon did not start; Settings will show daemon offline." >&2
    fi
    if [ "${PROXY_ENABLED:-false}" = "true" ]; then
        start_proxy
    fi
}

# Whether the backend's /health answers. The Host allowlist covers /health too,
# so the probe names the host of the first allowed origin, as a request from the
# ingress does (the preflight checked that the allowlist covers it); a proxy from
# the shell or the env file is never used for loopback.
function host_health_ok() {
    local host="${OPERATOR_AUTH_ALLOWED_ORIGINS:-}"
    host="${host//[[:space:]]/}"
    while [ "${host#,}" != "$host" ]; do host="${host#,}"; done
    host="${host%%,*}"
    host="${host#*://}"
    host="${host%%/*}"
    curl --fail --silent --max-redirs 0 --noproxy '*' --output /dev/null \
        --header "Host: ${host:-127.0.0.1}" "http://127.0.0.1:$(host_backend_port)/health"
}

# One `host up`, `host run` start or `host build` at a time. The lock belongs to descriptor 9 of this shell, so it
# is free again as soon as this command ends, however it ends.
function host_take_start_lock() {
    local status=0
    if ! { exec 9>>"$PID_DIR/seraph-host-start.lock"; } 2>/dev/null; then
        echo "Error: cannot open $PID_DIR/seraph-host-start.lock; check who owns $PID_DIR." >&2
        return 1
    fi
    "$(host_python)" -I -S -B -c '
import fcntl, sys
try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(3)
' || status=$?
    if [ "$status" -eq 3 ]; then
        echo "Error: another '$PROG_NAME -e prod host' start, build or foreground 'host run' is active; wait for it or stop it." >&2
    elif [ "$status" -ne 0 ]; then
        echo "Error: cannot lock $PID_DIR/seraph-host-start.lock." >&2
    fi
    return "$status"
}

# Waits for one of two real events: /health answers, or the process exits.
# Only the recorded process may answer: it must own the listening socket, or be
# the supervisor whose own worker reported ready.
# The pause between probes only paces polling; it never decides the outcome.
function host_wait_ready() {
    local pid="$1"
    while kill -0 "$pid" 2>/dev/null; do
        if { managed_worker_ready "$pid" "$HOST_BACKEND_READY_FILE" || pids_listening_on_port "$(host_backend_port)" | grep -qx "$pid"; } \
                && host_health_ok; then
            return 0
        fi
        sleep 1
    done
    echo "The native production backend exited during startup. Last log lines:" >&2
    tail -n 60 "$HOST_BACKEND_LOG_FILE" >&2 2>/dev/null || true
    if [ "$(cat "$HOST_BACKEND_PID_FILE" 2>/dev/null)" = "$pid" ]; then
        rm -f "$HOST_BACKEND_PID_FILE"
    fi
    return 1
}

function host_run() {
    reject_non_prod_host || return 1
    ensure_runtime_dirs
    if host_backend_running; then
        echo "Error: a managed native production backend is already running (PID $(cat "$HOST_BACKEND_PID_FILE"))." >&2
        return 1
    fi
    host_take_start_lock || return 1
    host_start_checks || return 1
    local comp_mode
    comp_mode="$(runtime_composition_mode)" || return 1
    if [ "$comp_mode" = "cordis_legacy" ]; then
        host_check_cordis
    else
        MANAGEMENT_ONLY_REASON=""
    fi
    host_backend_env || return 1
    host_backend_argv || return 1
    cd "$SCRIPT_DIR/backend" || return 1
    # The server keeps descriptor 9, so no build or second start runs beside it.
    host_exec "${HOST_BACKEND_ARGV[@]}"
}

# SIGTERM to the server only, so the backend's own shutdown stops sandboxed
# commands and releases the owner lease in order; then wait, with no deadline,
# for it to exit. --force is the operator's explicit SIGKILL of the tree; it waits
# for every process of it, because the worker holds the lease, not its supervisor.
function host_down() {
    reject_non_prod_host || return 1
    local force=false
    [ "${1:-}" = "--force" ] && force=true
    host_refuse_when_unit_active stop || return 1
    if host_backend_running; then
        local pid child children pids
        pid="$(cat "$HOST_BACKEND_PID_FILE")"
        pids="$pid"
        if [ "$force" = true ]; then
            children="$(pgrep -P "$pid" 2>/dev/null || true)"
            # Everything waited for below is killed first: once the worker is dead, what it
            # started in other sessions is no longer in the tree.
            pids="$(collect_process_tree "$pid")"
            # shellcheck disable=SC2086
            kill -KILL $pids 2>/dev/null || true
            # The managed worker leads its own process group: take what had left the tree too.
            for child in $children; do
                kill -KILL -- "-$child" 2>/dev/null || true
            done
            echo "Native production backend process tree force-killed: $(echo "$pids" | tr '\n' ' ')"
        else
            echo "Stopping the native production backend (PID $pid); waiting for its shutdown to finish ..."
            kill -TERM "$pid" 2>/dev/null || true
        fi
        # shellcheck disable=SC2086
        while any_pid_running $pids; do
            sleep 1
        done
        rm -f "$HOST_BACKEND_PID_FILE" "$HOST_BACKEND_READY_FILE" "$HOST_MANAGEMENT_ONLY_FILE"
        echo "Native production backend stopped"
    else
        echo "Native production backend is not running"
    fi
    if daemon_is_running; then
        stop_daemon
    fi
    if proxy_is_running; then
        stop_proxy
    fi
    host_report_lease
}

function host_report_lease() {
    host_backend_env
    local receipt status=0
    receipt="$(host_exec "$(host_python)" -B "$SCRIPT_DIR/backend/native_host.py" lease 2>/dev/null)" || status=$?
    if [ "$status" -eq 0 ]; then
        echo "Workspace owner lease: free"
    else
        echo "Workspace owner lease: held or unavailable ($(printf '%s' "$receipt" | sed -n 's/.*"reason": "\([a-z_]*\)".*/\1/p'))"
    fi
    return 0
}

function host_status() {
    reject_non_prod_host || return 1
    local port
    port="$(host_backend_port)"
    echo "Environment: prod (native host)"
    local active
    if active="$(host_backend_active)"; then
        echo "Backend: running ($active) -> http://127.0.0.1:$port"
    else
        echo "Backend: stopped"
    fi
    # Compose can hold the lease too; the marker speaks only for a native start.
    if host_backend_running || host_unit_active; then
        print_management_only_status "$HOST_MANAGEMENT_ONLY_FILE"
    fi
    if host_health_ok; then
        echo "Health: ok (http://127.0.0.1:$port/health)"
    else
        echo "Health: not answering on 127.0.0.1:$port"
    fi
    host_report_lease
    echo "Build: $("$(host_python)" -B "$SCRIPT_DIR/backend/native_host.py" stamp-check 2>/dev/null | sed -n 's/.*"status": "\([a-z]*\)".*/\1/p')"
    if [ -x "$HOST_VENV_PYTHON" ]; then
        host_backend_env
        echo "Agent command sandbox: $( (cd "$SCRIPT_DIR/backend" && host_exec "$HOST_VENV_PYTHON" -B -c \
            'from src.tools.process_tools import process_sandbox_report as r; p = r(); n = p.get("agent_network") or {}; print(p.get("status") + "; internet: " + ("allowed (pasta)" if n.get("egress") == "pasta" else "off (" + str(n.get("egress_code", "unknown")) + ")"))') 2>/dev/null || echo unknown)"
    else
        echo "Agent command sandbox: unknown (no backend environment; run host build)"
    fi
    if command -v systemctl >/dev/null 2>&1; then
        echo "systemd user unit $HOST_UNIT_NAME: $(systemctl --user is-active "$HOST_UNIT_NAME" 2>/dev/null || true)"
    fi
    host_print_origins
}

function host_logs() {
    reject_non_prod_host || return 1
    ensure_runtime_dirs
    touch "$HOST_BACKEND_LOG_FILE"
    tail -f "$HOST_BACKEND_LOG_FILE"
}

function host_unit() {
    reject_non_prod_host || return 1
    if [ "$(uname -s)" != "Linux" ]; then
        echo "Error: the systemd user unit is Linux-only; a launchd agent for macOS is not provided yet." >&2
        return 1
    fi
    "$(host_python)" -B "$SCRIPT_DIR/backend/native_host.py" unit
}

# The only step that installs anything. Builds into this checkout and records
# a content stamp that `host up` checks; never runs while the backend runs.
function host_build() {
    reject_non_prod_host || return 1
    ensure_runtime_dirs
    # Nothing can start before the first build has made the environment, whose
    # Python takes the lock, so that build locks right after making it.
    local locked=false
    if [ -x "$HOST_VENV_PYTHON" ]; then
        host_take_start_lock || return 1
        locked=true
    fi
    local active
    if active="$(host_backend_active)"; then
        echo "Error: a production backend is running ($active); stop it first ('$PROG_NAME -e prod host down', 'systemctl --user stop $HOST_UNIT_NAME' or '$PROG_NAME -e prod down') before 'host build'." >&2
        return 1
    fi
    local stray
    stray="$(cd "$SCRIPT_DIR/frontend" && ls -1a 2>/dev/null | grep -E '^\.env' | grep -vE '\.example$' | tr '\n' ' ')"
    if [ -n "$stray" ]; then
        echo "Error: frontend env file(s) present: ${stray}; Vite would build their values into the cockpit. Remove them; the production build passes only VITE_API_URL=/api." >&2
        return 1
    fi
    local base_env=("PATH=$PATH" "HOME=${HOME:-}" "USER=${USER:-$(id -un)}" "LANG=${LANG:-C.UTF-8}")
    echo "Installing the backend environment (uv sync --locked --no-dev) ..."
    (cd "$SCRIPT_DIR/backend" && env -i "${base_env[@]}" uv sync --locked --no-dev) || return 1
    if [ "$locked" = false ]; then
        host_take_start_lock || return 1
    fi
    echo "Building the cockpit (npm ci && npm run build, VITE_API_URL=/api) ..."
    (cd "$SCRIPT_DIR/frontend" && env -i "${base_env[@]}" npm ci && env -i "${base_env[@]}" VITE_API_URL=/api npm run build) || return 1
    local comp_mode
    comp_mode="$(runtime_composition_mode)" || return 1
    if [ "$comp_mode" != "cordis_legacy" ]; then
        echo "Skipping legacy Node.js Cordis runtime build (ADR-026 D3 native Python + Rust mode active)."
        "$HOST_VENV_PYTHON" -B "$SCRIPT_DIR/backend/native_host.py" stamp-write || return 1
        exec 9>&-
        return 0
    fi
    echo "Building the reviewed Cordis runtime ..."
    local node_args=()
    [ -n "${CORDIS_NODE_PATH:-}" ] && node_args=(--node "$CORDIS_NODE_PATH")
    local build_output build_reason
    mkdir -p "$(dirname "$HOST_CORDIS_BUILD_REASON_FILE")"
    rm -f "$HOST_CORDIS_BUILD_REASON_FILE"
    # Captured to read the refusal; printed when the build ends.
    build_output="$(cordis_cli build "${node_args[@]}")"
    local built=$?
    printf '%s\n' "$build_output"
    build_reason="$(cordis_status_reason "$(printf '%s\n' "$build_output" | tail -n 1)")"
    if [ "$built" -ne 0 ] && cordis_build_refusal "$build_reason"; then
        # `host up` reads this, so the cockpit names the cause, not the missing package.
        printf '%s\n' "$build_reason" >"$HOST_CORDIS_BUILD_REASON_FILE"
        echo "Warning: the Cordis build was refused ($build_reason); Seraph starts management-only (sign-in, status, settings and the vault) until it builds." >&2
        cordis_specific_fix "$build_reason" ", then run '$PROG_NAME -e prod host build' again."
    elif [ "$built" -ne 0 ]; then
        echo "Warning: the Cordis build did not complete (after a fresh checkout run npm ci --prefix runtime/cordis --ignore-scripts with npm 11.8.0 first, then repeat 'host build'); Seraph starts management-only (sign-in, status, settings and the vault) until it does (see '$PROG_NAME -e prod cordis status')." >&2
    fi
    "$HOST_VENV_PYTHON" -B "$SCRIPT_DIR/backend/native_host.py" stamp-write || return 1
    exec 9>&-
}

# Mutating lifecycle commands refuse while any production backend holds the
# workspace (#1138, operator decision Q7): the CLI would refuse anyway.
function host_lifecycle_guard() {
    local lifecycle_command="$1" active
    if [ "$ENV" != "prod" ] || [ "$lifecycle_command" = "status" ] || [ "$lifecycle_command" = "identity" ]; then
        return 0
    fi
    if active="$(host_backend_active)"; then
        echo "Error: a production backend is running ($active) and holds the workspace; stop it first ('$PROG_NAME -e prod host down', 'systemctl --user stop $HOST_UNIT_NAME' or '$PROG_NAME -e prod down')." >&2
        if [ "$lifecycle_command" = "backup" ]; then
            echo "To back up while it runs, use the in-process backup of the running backend (POST /api/runtime/maintenance/backup)." >&2
        fi
        return 1
    fi
    return 0
}

function host_command() {
    local sub="${1:-}"
    shift || true
    case "$sub" in
        build) host_build ;;
        preflight)
            reject_non_prod_host || return 1
            host_require_venv || return 1
            host_require_owned_files || return 1
            refresh_production_bind_identity >&2 || return 1
            host_run_preflight "$@"
            ;;
        up) host_up ;;
        run) host_run ;;
        down) host_down "$@" ;;
        status) host_status ;;
        logs) host_logs ;;
        unit) host_unit ;;
        *)
            echo "Error: unknown host subcommand '$sub'." >&2
            host_usage >&2
            return 1
            ;;
    esac
}

# --- Local Stack Functions ---
function local_backend_is_running() {
    pid_is_running "$LOCAL_BACKEND_PID_FILE"
}

function local_frontend_is_running() {
    pid_is_running "$LOCAL_FRONTEND_PID_FILE"
}

function reject_prod_local_stack() {
    if [ "$ENV" = "prod" ]; then
        echo "Error: '$PROG_NAME -e prod local' is unsupported: production authentication requires HTTPS, while the managed local stack is plain HTTP." >&2
        echo "Use '$PROG_NAME -e prod host up' (native host, recommended; agent commands run sandboxed) or '$PROG_NAME -e prod up -d' (Docker; agent commands need the seraph-backend AppArmor profile on AppArmor hosts), each behind a configured HTTPS ingress after the production preflight passes." >&2
        return 1
    fi
    return 0
}

# --- Local workspace lifecycle (#1277) ---
# The managed local stack has no Docker bind, so the lifecycle CLI is pointed
# at LOCAL_WORKSPACE_DIR and the descriptor exported in
# SERAPH_WORKSPACE_LIFECYCLE_PATH, both resolved once by
# resolve_local_workspace_paths exactly as `local up` uses them. The backend's
# own interpreter runs it (like the Cordis CLI), falling back to python3.
function local_workspace_cli() {
    local interpreter
    interpreter="$(cordis_cli_python)"
    BACKEND_DATA_PATH_PROD="$LOCAL_WORKSPACE_DIR" WORKSPACE_DIR="$LOCAL_WORKSPACE_DIR" \
        SERAPH_WORKSPACE_LIFECYCLE_PATH="$SERAPH_WORKSPACE_LIFECYCLE_PATH" \
        run_workspace_cli "$interpreter" "$@"
}

function local_accounting_rebind_command() {
    printf '%s\n' "$PROG_NAME -e $ENV local accounting-rebind --from-root /absolute/prior/root --confirm"
}

# Reads a redacted identity receipt on stdin and, when the accounting
# descriptor is bound to a different root, names the recovery command.
function print_local_accounting_binding_hint() {
    local receipt reason
    receipt="$(cat)"
    reason="$(printf '%s' "$receipt" | sed -n 's/.*"accounting_continuity_reason_code": "\([a-z_]*\)".*/\1/p')"
    if [ "$reason" = "accounting_deployment_binding_unavailable" ]; then
        echo "Accounting continuity blocked (accounting_deployment_binding_unavailable): the deployment descriptor is bound to a different workspace root than $LOCAL_WORKSPACE_DIR; inference stays off until you rebind and give your OK again, so a revoked consent cannot come back with a moved or restored workspace." >&2
        echo "  Fix: if the workspace root moved, run '$PROG_NAME -e $ENV local down', then '$(local_accounting_rebind_command)', then '$PROG_NAME -e $ENV local up' and re-consent to provider policy in Settings." >&2
    fi
}

function local_workspace_lifecycle() {
    local lifecycle_command="$1"
    shift
    if ! reject_prod_local_stack; then
        return 1
    fi
    if [ "$lifecycle_command" != "status" ]; then
        # identity prepares the lifecycle descriptor and accounting-rebind
        # rewrites it. A running backend holds the workspace lease, which would
        # refuse them too; this names the command that stops it.
        local backend_state
        backend_state="$(service_readiness "$LOCAL_BACKEND_PID_FILE" "$LOCAL_BACKEND_PORT" backend)"
        if [ "$backend_state" != "stopped" ]; then
            echo "Error: the local backend is running ($backend_state); stop it with '$PROG_NAME -e $ENV local down' before 'local $lifecycle_command'." >&2
            return 1
        fi
    fi
    local receipt status=0
    receipt="$(local_workspace_cli "$lifecycle_command" "$@")" || status=$?
    printf '%s\n' "$receipt"
    if [ "$lifecycle_command" = "identity" ]; then
        printf '%s' "$receipt" | print_local_accounting_binding_hint
    elif [ "$lifecycle_command" = "accounting-rebind" ] && [ "$status" -eq 0 ]; then
        echo "Accounting rebound: spend history was retained and provider policy was revoked. Start with '$PROG_NAME -e $ENV local up', then give your OK again in Settings before any inference." >&2
    fi
    return "$status"
}

function check_local_accounting_binding() {
    # Boot-time hint only: startup continues either way and inference stays
    # off (a consent fence) by the backend's own continuity check.
    local receipt
    receipt="$(local_workspace_cli identity 2>/dev/null)" || return 0
    printf '%s' "$receipt" | print_local_accounting_binding_hint
}

# The local backend's complete environment, built like host_backend_env and passed the
# same way (host_exec): a small base, the keys the env file defines and this launcher's
# own values. Other variables of the operator's shell do not reach the backend (#1210).
function local_backend_env() {
    local name comp_mode venv="$SCRIPT_DIR/backend/.venv"
    comp_mode="$(runtime_composition_mode)" || return 1
    HOST_BACKEND_ENV=("PATH=$venv/bin:$PATH" "VIRTUAL_ENV=$venv" "HOME=${HOME:-}" "USER=${USER:-$(id -un)}" "LANG=${LANG:-C.UTF-8}")
    # Only pass CORDIS_NODE_PATH when cordis_legacy mode is active (avoid split-brain in native mode).
    for name in TZ TMPDIR SSL_CERT_FILE SSL_CERT_DIR COMPOSITION_PROFILE DEPLOYMENT_ENVIRONMENT; do
        [ -n "${!name:-}" ] && HOST_BACKEND_ENV+=("$name=${!name}")
    done
    if [ "$comp_mode" = "cordis_legacy" ] && [ -n "${CORDIS_NODE_PATH:-}" ]; then
        HOST_BACKEND_ENV+=("CORDIS_NODE_PATH=$CORDIS_NODE_PATH")
    fi
    while IFS= read -r name; do
        case "$name" in
            # Loader and interpreter injection, and the base set above, never come from the env file.
            PATH|VIRTUAL_ENV|HOME|USER|LANG|TZ|TMPDIR|ENV|BASH_ENV|IFS|LD_*|DYLD_*|PYTHON*|NODE_OPTIONS|GCONV_PATH) continue ;;
            CORDIS_NODE_PATH)
                [ "$comp_mode" = "native" ] && continue
                ;;
        esac
        HOST_BACKEND_ENV+=("$name=${!name-}")
    done < <(host_env_file_keys)
    HOST_BACKEND_ENV+=(
        # The env file sourced above; the backend refuses a profile that names another (#1417).
        "SERAPH_LAUNCHER_ENV_FILE=$(basename "$ENV_FILE")"
        "WORKSPACE_DIR=$LOCAL_WORKSPACE_DIR"
        "SERAPH_WORKSPACE_LIFECYCLE_PATH=${SERAPH_WORKSPACE_LIFECYCLE_PATH:-}"
        "LLM_LOG_DIR=$LOCAL_LLM_LOG_DIR"
        "UV_CACHE_DIR=$LOCAL_UV_CACHE_DIR"
        "DEFAULT_MODEL=$LOCAL_DEFAULT_MODEL"
        "SCREEN_CAPTURE_ARCHIVE_DIR=${SCREEN_CAPTURE_ARCHIVE_DIR:-}"
        "SERAPH_SCREEN_CAPTURE_ARCHIVE_DIR=${SERAPH_SCREEN_CAPTURE_ARCHIVE_DIR:-}"
        "SERAPH_DAEMON_STATUS_FILE=${SERAPH_DAEMON_STATUS_FILE:-}"
        "REPORT_ARCHIVE_DIR=${REPORT_ARCHIVE_DIR:-}"
        "SERAPH_LOCAL_SERVICE=backend"
        # BACKEND_BIND_HOST states the listener below; local no-login mode
        # (OPERATOR_AUTH_LOCAL_NO_LOGIN) refuses to start unless it is loopback.
        "BACKEND_BIND_HOST=127.0.0.1"
        # The ports that reach this backend (the Vite dev server proxies /api and /ws to
        # it): the agent-network allow-list always refuses them (#1130 slice 3).
        "LOCAL_BACKEND_PORT=$LOCAL_BACKEND_PORT"
        "LOCAL_FRONTEND_PORT=$LOCAL_FRONTEND_PORT"
        "SERAPH_RUNTIME_COMPOSITION_MODE=$comp_mode"
        # Empty for a full start; only prepare_local_cordis decides it (#1210).
        "SERAPH_MANAGEMENT_ONLY=$MANAGEMENT_ONLY_REASON"
    )
}

# The native server, managed entry, or management-only server (see host_backend_argv).
function local_backend_argv() {
    local comp_mode
    comp_mode="$(runtime_composition_mode)" || return 1
    local python="$SCRIPT_DIR/backend/.venv/bin/python"
    local direct=("$python" -B -m src.runtime_plugins.management_serving
                  --launcher local --host 127.0.0.1 --port "$LOCAL_BACKEND_PORT")
    if [ -n "$MANAGEMENT_ONLY_REASON" ]; then
        HOST_BACKEND_ARGV=("${direct[@]}")
        return 0
    fi
    if [ "$comp_mode" != "cordis_legacy" ]; then
        HOST_BACKEND_ARGV=(
            "$python" -B -m src.runtime_plugins.managed_serving --launcher local
            --host 127.0.0.1 --port "$LOCAL_BACKEND_PORT"
            --ready-file "${LOCAL_BACKEND_PID_FILE%.pid}.ready"
        )
        return 0
    fi
    HOST_BACKEND_ARGV=(
        "$python" -I -B "$SCRIPT_DIR/backend/managed_entry.py" --host 127.0.0.1 --port "$LOCAL_BACKEND_PORT"
        --ready-file "${LOCAL_BACKEND_PID_FILE%.pid}.ready" --management-only-file "$LOCAL_MANAGEMENT_ONLY_FILE"
        --otherwise "${direct[@]}"
    )
}

function start_local_backend() {
    python3 -B "$SCRIPT_DIR/scripts/operator_schema_guard.py" "$LOCAL_WORKSPACE_DIR/seraph.db" || return 1
    if local_backend_is_running; then
        local pid
        pid=$(cat "$LOCAL_BACKEND_PID_FILE")
        echo "Local backend already running (PID $pid)"
        # A running backend keeps the mode it started in, whatever the check above found now.
        local now="$MANAGEMENT_ONLY_REASON"
        MANAGEMENT_ONLY_REASON="$(cat "$LOCAL_MANAGEMENT_ONLY_FILE" 2>/dev/null || true)"
        if [ "$now" != "$MANAGEMENT_ONLY_REASON" ]; then
            echo "It keeps the mode it started in ($([ -n "$MANAGEMENT_ONLY_REASON" ] && echo management-only || echo full)); run '$PROG_NAME -e $ENV local down' and '$PROG_NAME -e $ENV local up' to change it." >&2
        fi
        return 0
    fi

    require_free_port "$LOCAL_BACKEND_PORT" "Local backend"
    record_management_only "$LOCAL_MANAGEMENT_ONLY_FILE"
    # A newly-created local workspace is a private operator store.  ``-m``
    # applies only to directories created by this command; it deliberately
    # does not chmod an existing workspace or any shared ancestor.  The
    # backend's trusted-directory reader will keep rejecting an existing
    # broad workspace rather than silently repairing its root.
    mkdir -p -m 700 "$LOCAL_WORKSPACE_DIR" "$LOCAL_LLM_LOG_DIR"
    PYTHONPATH="$SCRIPT_DIR/backend${PYTHONPATH:+:$PYTHONPATH}" python3 -B -c \
        'import sys; from pathlib import Path; from src.workspace.production import ProductionWorkspace, prepare_lifecycle_directory; prepare_lifecycle_directory(ProductionWorkspace(host_root=Path(sys.argv[1]).resolve()))' \
        "$LOCAL_WORKSPACE_DIR" || echo "Accounting continuity unavailable; inference stays off until the workspace binding is restored." >&2
    check_local_accounting_binding
    echo "Starting local backend on http://127.0.0.1:$LOCAL_BACKEND_PORT ..."
    # `uv run` did this itself; the managed entry starts the environment's own Python.
    if ! (cd "$SCRIPT_DIR/backend" && UV_CACHE_DIR="$LOCAL_UV_CACHE_DIR" uv sync --inexact) >>"$LOCAL_BACKEND_LOG_FILE" 2>&1; then
        echo "The backend's Python environment could not be prepared (uv sync). Last log lines:" >&2
        tail -n 20 "$LOCAL_BACKEND_LOG_FILE" >&2
        return 1
    fi
    local_backend_env || return 1
    local_backend_argv || return 1
    # HUP is ignored like under nohup.
    (trap '' HUP; cd "$SCRIPT_DIR/backend" && host_exec "${HOST_BACKEND_ARGV[@]}") \
        </dev/null >>"$LOCAL_BACKEND_LOG_FILE" 2>&1 &
    local pid=$!
    echo "$pid" > "$LOCAL_BACKEND_PID_FILE"
    disown "$pid" 2>/dev/null || true
    if wait_for_pid_and_port "$LOCAL_BACKEND_PID_FILE" "$LOCAL_BACKEND_PORT" "Local backend" "$LOCAL_BACKEND_LOG_FILE" "" backend 75; then
        echo "Local backend started (PID $pid), logging to $LOCAL_BACKEND_LOG_FILE"
        # The managed entry may have found the runtime unavailable after the check above.
        MANAGEMENT_ONLY_REASON="$(cat "$LOCAL_MANAGEMENT_ONLY_FILE" 2>/dev/null || true)"
        return 0
    fi
    stop_pid "$LOCAL_BACKEND_PID_FILE" "Local backend"
    return 1
}

function start_local_frontend() {
    if local_frontend_is_running; then
        local pid
        pid=$(cat "$LOCAL_FRONTEND_PID_FILE")
        echo "Local frontend already running (PID $pid)"
        return 0
    fi

    require_free_port "$LOCAL_FRONTEND_PORT" "Local frontend"
    # The dev server looks `node` up on PATH (#1210): when PATH has none, give it the
    # directory of CORDIS_NODE_PATH. That works only for a file named `node`.
    local frontend_path="$PATH"
    if ! command -v node >/dev/null 2>&1 && [ -x "${CORDIS_NODE_PATH:-}" ]; then
        frontend_path="$(dirname "$CORDIS_NODE_PATH"):$PATH"
    fi
    echo "Starting local frontend on http://127.0.0.1:$LOCAL_FRONTEND_PORT ..."
    PATH="$frontend_path" nohup /bin/bash -c '
        cd "$1" || exit 1
        export VITE_API_URL="$2" VITE_WS_URL="$3" VITE_API_PROXY_TARGET="$5" SERAPH_LOCAL_SERVICE=frontend
        if [ -x ./node_modules/.bin/vite ]; then
            exec ./node_modules/.bin/vite --host 127.0.0.1 --port "$4"
        fi
        exec npm run dev -- --host 127.0.0.1 --port "$4"
    ' seraph-local-frontend "$SCRIPT_DIR/frontend" "/api" "ws://127.0.0.1:$LOCAL_BACKEND_PORT/ws/chat" "$LOCAL_FRONTEND_PORT" "http://127.0.0.1:$LOCAL_BACKEND_PORT" </dev/null >> "$LOCAL_FRONTEND_LOG_FILE" 2>&1 &
    local pid=$!
    echo "$pid" > "$LOCAL_FRONTEND_PID_FILE"
    disown "$pid" 2>/dev/null || true
    if wait_for_pid_and_port "$LOCAL_FRONTEND_PID_FILE" "$LOCAL_FRONTEND_PORT" "Local frontend" "$LOCAL_FRONTEND_LOG_FILE" "" frontend; then
        echo "Local frontend started (PID $pid), logging to $LOCAL_FRONTEND_LOG_FILE"
        return 0
    fi
    stop_pid "$LOCAL_FRONTEND_PID_FILE" "Local frontend"
    return 1
}

function cordis_cli_python() {
    # The keyless Cordis CLI runs under env -i, so a version-manager shim
    # (asdf/pyenv: needs $HOME) or an old system python3 must not be used.
    # The backend's own uv environment is the supported interpreter (#1168).
    if [ -x "$SCRIPT_DIR/backend/.venv/bin/python" ]; then
        printf '%s\n' "$SCRIPT_DIR/backend/.venv/bin/python"
    else
        command -v python3
    fi
}

# The version manager whose shim this path is (asdf, mise, nodenv, volta),
# "version manager" for another `shims` directory, or nothing for a real binary.
# The same rule as composition.version_manager_shim.
function node_shim_manager() {
    local parent above
    parent="$(dirname "$1")"
    above="$(dirname "$parent" | tr '[:upper:]' '[:lower:]')"
    case "$1" in
        */volta-shim|*/.volta/bin/*) echo volta; return 0 ;;
    esac
    [ "$(basename "$parent")" = shims ] || return 0
    case "$above" in
        *asdf*) echo asdf ;;
        *mise*|*rtx*) echo mise ;;
        *nodenv*) echo nodenv ;;
        *) echo "version manager" ;;
    esac
}

# A version-manager shim needs the manager's shell environment, so it fails in
# the keyless (env -i) Cordis checks and under the managed entry. When
# CORDIS_NODE_PATH is unset and `node` on PATH is a shim, ask the manager here,
# in the operator's shell, which real binary it runs, and use that as
# CORDIS_NODE_PATH. The shim itself is never run in a closed environment, and
# the resolved binary gets every usual check (trusted file, owner, version).
# Unresolved, the checks report node_is_version_manager_shim with the fix.
function resolve_node_shim() {
    [ -z "${CORDIS_NODE_PATH:-}" ] || return 0
    local found manager real=""
    found="$(command -v node 2>/dev/null)" || return 0
    case "$found" in /*) ;; *) return 0 ;; esac
    manager="$(node_shim_manager "$found")"
    [ -n "$manager" ] || return 0
    case "$manager" in
        asdf|mise|nodenv|volta)
            if command -v "$manager" >/dev/null 2>&1; then
                # From the repository, so the version chosen does not depend on where manage.sh was run.
                real="$(cd "$SCRIPT_DIR" && "$manager" which node 2>/dev/null </dev/null | head -n 1)" || real=""
            fi ;;
    esac
    if [[ "$real" == /* ]] && [ -f "$real" ] && [ -x "$real" ] && [ -z "$(node_shim_manager "$real")" ]; then
        CORDIS_NODE_PATH="$real"
        export CORDIS_NODE_PATH
        echo "Node on PATH ($found) is a version-manager shim ($manager); Seraph uses the Node it runs: $real (pin it with CORDIS_NODE_PATH=$real in ${ENV_FILE:-the env file})." >&2
        return 0
    fi
    echo "Node on PATH ($found) is a version-manager shim ($manager) that Seraph could not resolve (node_is_version_manager_shim). Fix: set CORDIS_NODE_PATH in ${ENV_FILE:-the env file} to the real node binary$([ "$manager" = "version manager" ] || echo " (the path '$manager which node' prints)")." >&2
}

function cordis_cli() {
    # Same keyless path as `./manage.sh cordis`: no operator env, credentials or workspace.
    env -i PATH="$PATH" PYTHONPATH="$SCRIPT_DIR/backend" LANG=C.UTF-8 TZ=UTC \
        "$(cordis_cli_python)" -m src.runtime_plugins.cli "$@"
}

# Goal discovery plans and extracts only through the reviewed Cordis host (#1008).
# Node is CORDIS_NODE_PATH from the env file when set, else `node` on PATH; the
# backend starts the host with the same Node. This preflight runs the reviewed
# build when the package is missing or stale; like the frontend, it never
# installs dependencies. A missing runtime starts the backend management-only
# (#1210), with its fix shown here and in the cockpit, never a Python fallback.
function prepare_local_cordis() {
    local status reason node_args=()
    MANAGEMENT_ONLY_REASON=""
    if [ -n "${CORDIS_NODE_PATH:-}" ]; then
        node_args=(--node "$CORDIS_NODE_PATH")
    fi
    if status="$(cordis_cli status "${node_args[@]}" 2>/dev/null)"; then
        echo "Cordis research runtime: package available (live readiness: Settings > Diagnostics > Runtime host)"
        return 0
    fi
    reason="$(cordis_status_reason "$status")"
    local detail build_output build_reason
    detail="$(cordis_status_detail "$status")"
    case "$reason" in
        node_missing|node_unavailable|node_unsupported|node_probe_unresponsive|node_is_version_manager_shim|build_dependencies_missing) ;;
        *)
            echo "Building the reviewed Cordis research runtime ($reason) ..."
            build_output="$(cordis_cli build "${node_args[@]}" 2>>"$LOCAL_BACKEND_LOG_FILE")"
            local built=$?
            printf '%s\n' "$build_output" >>"$LOCAL_BACKEND_LOG_FILE"
            if [ "$built" -eq 0 ] && status="$(cordis_cli status "${node_args[@]}" 2>/dev/null)"; then
                echo "Cordis research runtime: package built and available"
                return 0
            fi
            status="$(cordis_cli status "${node_args[@]}" 2>/dev/null)"
            reason="$(cordis_status_reason "$status")"
            detail="$(cordis_status_detail "$status")"
            # A build refused for its npm says why the package is missing: report that, not the missing package.
            build_reason="$(cordis_status_reason "$(printf '%s\n' "$build_output" | tail -n 1)")"
            if [ -n "$reason" ] && cordis_build_refusal "$build_reason"; then
                reason="$build_reason"
                detail="$(cordis_status_detail "$(printf '%s\n' "$build_output" | tail -n 1)")"
            fi
            ;;
    esac
    set_management_only_reason "$reason"
    if [ -n "$MANAGEMENT_ONLY_REASON" ]; then
        echo "Cordis runtime unavailable ($reason); Seraph starts management-only: sign-in, status, settings and the vault work; chat, scheduled work, channels and agent work are off. The cockpit shows this." >&2
    else
        echo "Cordis runtime check did not finish (${reason:-unknown}); the start checks it again and waits for Node's answer." >&2
    fi
    # `local up` leaves a running backend as it is, so it is stopped first.
    local again="; then run '$PROG_NAME -e $ENV local down' and '$PROG_NAME -e $ENV local up', which builds the package."
    [ -n "$detail" ] && echo "  $detail" >&2
    cordis_specific_fix "$reason" "$again" ||
    case "$reason" in
        node_missing|node_unavailable|node_unsupported|node_probe_unresponsive)
            echo "  Fix: install Node 22.12+ or 24.x (24.13.1 bundles the npm 11.8.0 the build needs), set CORDIS_NODE_PATH in $ENV_FILE (or put it first on PATH) and with your Node's directory first on PATH run npm ci --prefix runtime/cordis --ignore-scripts$again" >&2 ;;
        build_dependencies_missing|package_pin_mismatch)
            echo "  Fix: with your Node's directory first on PATH (Node 24.13.1, npm 11.8.0) run npm ci --prefix runtime/cordis --ignore-scripts$again" >&2 ;;
        *)
            echo "  Fix: run ./manage.sh -e $ENV cordis build (npm 11.8.0; add --node with your CORDIS_NODE_PATH if you set one; see $LOCAL_BACKEND_LOG_FILE)$again" >&2 ;;
    esac
    return 0
}

function local_up() {
    if ! reject_prod_local_stack; then
        return 1
    fi
    ensure_runtime_dirs
    local comp_mode
    comp_mode="$(runtime_composition_mode)" || return 1
    if [ "$comp_mode" = "cordis_legacy" ]; then
        prepare_local_cordis
    else
        MANAGEMENT_ONLY_REASON=""
    fi
    if ! start_local_backend; then
        echo "Local stack failed: backend did not start cleanly." >&2
        return 1
    fi
    if ! start_local_frontend; then
        if [[ "$MANAGEMENT_ONLY_REASON" == node_* ]]; then
            # The cockpit's dev server needs Node too, so a missing Node must not take the backend down.
            echo "The cockpit did not start (its dev server needs Node as well). The management-only backend keeps running on http://127.0.0.1:$LOCAL_BACKEND_PORT; apply the fix above, then run '$PROG_NAME -e $ENV local down' and '$PROG_NAME -e $ENV local up'." >&2
            return 0
        fi
        echo "Local stack failed: frontend did not start cleanly; stopping backend." >&2
        stop_pid "$LOCAL_BACKEND_PID_FILE" "Local backend"
        stop_port_listeners "$LOCAL_BACKEND_PORT" "Local backend" backend || true
        return 1
    fi
    if ! verify_local_stack_ready; then
        return 1
    fi
    echo "Local stack is running: frontend http://127.0.0.1:$LOCAL_FRONTEND_PORT, backend http://127.0.0.1:$LOCAL_BACKEND_PORT"
    if [ -n "$MANAGEMENT_ONLY_REASON" ]; then
        echo "Screen daemon not started: Seraph is management-only"
    elif [ "${DAEMON_ENABLED:-false}" = "true" ]; then
        if ! start_daemon; then
            echo "Local stack warning: screen daemon did not start; Settings will show daemon offline." >&2
        fi
    else
        echo "Screen daemon disabled (set DAEMON_ENABLED=true in $ENV_FILE to enable)"
    fi
}

function local_down() {
    stop_daemon
    stop_pid "$LOCAL_FRONTEND_PID_FILE" "Local frontend"
    stop_pid "$LOCAL_BACKEND_PID_FILE" "Local backend"
    stop_port_listeners "$LOCAL_FRONTEND_PORT" "Local frontend" frontend
    local status=0
    stop_port_listeners "$LOCAL_BACKEND_PORT" "Local backend" backend || status=$?
    # A backend that survived keeps the mode it started in.
    if [ "$status" -eq 0 ] && ! local_backend_is_running; then
        rm -f "$LOCAL_MANAGEMENT_ONLY_FILE"
    fi
    return "$status"
}

function local_status() {
    if ! reject_prod_local_stack; then
        return 1
    fi
    echo "Environment: $ENV"
    echo "Env file: $ENV_FILE"
    echo "Default model: ${DEFAULT_MODEL:-openrouter/anthropic/claude-sonnet-4}"
    echo "Workspace dir: $LOCAL_WORKSPACE_DIR"
    echo "LLM log dir: $LOCAL_LLM_LOG_DIR"
    print_local_service_status "Local backend" "$LOCAL_BACKEND_PID_FILE" "$LOCAL_BACKEND_PORT" backend
    if local_backend_is_running; then
        print_management_only_status "$LOCAL_MANAGEMENT_ONLY_FILE"
    fi
    print_local_service_status "Local frontend" "$LOCAL_FRONTEND_PID_FILE" "$LOCAL_FRONTEND_PORT" frontend
    if daemon_is_running; then
        echo "Screen daemon: running (PID $(cat "$DAEMON_PID_FILE"))"
    else
        echo "Screen daemon: stopped"
    fi
}

function local_logs() {
    local target="${1:-all}"
    ensure_runtime_dirs
    case "$target" in
        backend)
            touch "$LOCAL_BACKEND_LOG_FILE"
            tail -f "$LOCAL_BACKEND_LOG_FILE"
            ;;
        frontend)
            touch "$LOCAL_FRONTEND_LOG_FILE"
            tail -f "$LOCAL_FRONTEND_LOG_FILE"
            ;;
        daemon)
            touch "$DAEMON_LOG_FILE"
            tail -f "$DAEMON_LOG_FILE"
            ;;
        all)
            touch "$LOCAL_BACKEND_LOG_FILE" "$LOCAL_FRONTEND_LOG_FILE" "$DAEMON_LOG_FILE"
            tail -f "$LOCAL_BACKEND_LOG_FILE" "$LOCAL_FRONTEND_LOG_FILE" "$DAEMON_LOG_FILE"
            ;;
        *)
            error_exit "Unknown local logs target '$target'. Use: backend, frontend, daemon, all"
            ;;
    esac
}

function local_run() {
    local _stopped=0
    _local_run_cleanup() {
        if [ "${_stopped}" -eq 0 ]; then
            _stopped=1
            local_down || true
        fi
    }
    trap '_local_run_cleanup; exit 143' TERM
    trap '_local_run_cleanup; exit 130' INT
    if ! local_up; then
        trap - TERM INT
        return 1
    fi
    local rc=0
    local_logs all || rc=$?
    trap - TERM INT
    return "$rc"
}

# The one resolution of the local workspace and its lifecycle descriptor. `local
# up` and the local lifecycle commands both read the values this sets (#1277).
function resolve_local_workspace_paths() {
    export SERAPH_WORKSPACE_LIFECYCLE_PATH="$SCRIPT_DIR/docker-data/$ENV/workspace-lifecycle"
    SERAPH_DEFAULT_TMP_ROOT="$(default_tmp_root /tmp)"
    if [ "$COMMAND" = "local" ] || [ "$COMMAND" = "composition" ]; then
        # `composition dump` reads the same workspace the managed local stack uses.
        LOCAL_WORKSPACE_DIR="${LOCAL_WORKSPACE_DIR:-$SERAPH_DEFAULT_TMP_ROOT/seraph-dev-data}"
    else
        LOCAL_WORKSPACE_DIR="${LOCAL_WORKSPACE_DIR:-${BACKEND_DATA_PATH_DEV:-$SERAPH_DEFAULT_TMP_ROOT/seraph-dev-data}}"
    fi
    if [[ "$LOCAL_WORKSPACE_DIR" != /* ]]; then
        LOCAL_WORKSPACE_DIR="$SCRIPT_DIR/$LOCAL_WORKSPACE_DIR"
    fi
}

# Physical path of the system temp base.  On macOS /tmp is a symlink to
# /private/tmp and the backend rejects symlinked runtime roots, so built-in
# defaults are derived from the resolved directory.  Explicitly configured
# values are never rewritten.
function default_tmp_root() {
    local base="${1:-/tmp}"
    local resolved
    if resolved="$(cd -P -- "$base" 2>/dev/null && pwd -P)" && [ -n "$resolved" ]; then
        printf '%s\n' "$resolved"
    else
        printf '%s\n' "$base"
    fi
}

if [ "${SERAPH_MANAGE_SOURCE_ONLY:-false}" = "true" ]; then
    return 0 2>/dev/null || exit 0
fi

# --- Main Script Logic ---

# Argument parsing
ENV=""
while getopts ":e:h" opt; do
  case ${opt} in
    e)
      ENV=$OPTARG
      ;;
    h)
      display_help
      exit 0
      ;;
    \?)
      error_exit "Invalid option: -$OPTARG"
      ;;
    :)
      error_exit "Option -$OPTARG requires an argument."
      ;;
  esac
done
shift "$((OPTIND-1))"

COMMAND=$1
if [[ -z "$COMMAND" ]]; then
    error_exit "No command specified."
fi
shift

# --- Environment Setup ---
if [ -z "$ENV" ]; then
    error_exit "No environment specified. You must use '-e dev' or '-e prod'."
fi

if [ "$ENV" != "dev" ] && [ "$ENV" != "prod" ]; then
    error_exit "Invalid environment '$ENV'. Please use 'dev' or 'prod'."
fi

ENV_FILE="$SCRIPT_DIR/.env.$ENV"
if [ "$COMMAND" = "cordis" ]; then
    echo "Deprecation notice: '$PROG_NAME cordis' targets the retired Node.js Cordis runtime (ADR-026 D3 / #1622) and is kept for legacy diagnostics only." >&2
    # This finite keyless path never reads operator env, credentials or workspace.
    # Build uses already installed pins; probe launches/reaps the production host.
    # A node shim on PATH is resolved here, in the operator's shell, unless --node is given.
    case " $* " in
        *" --node "*|*" --node="*) ;;
        *) resolve_node_shim
           # env -i drops the shell's CORDIS_NODE_PATH, so pass it (set or just resolved) as --node.
           [ -n "${CORDIS_NODE_PATH:-}" ] && [ "$#" -gt 0 ] && set -- "$@" --node "$CORDIS_NODE_PATH" ;;
    esac
    exec env -i PATH="$PATH" PYTHONPATH="$SCRIPT_DIR/backend" LANG=C.UTF-8 TZ=UTC \
        "$(cordis_cli_python)" -B -m src.runtime_plugins.cli "$@"
fi
if [ "$COMMAND" = "mcp-serve" ]; then
    # Runs with a minimal env (-i) before sourcing .env.*, so no ambient secrets
    # or provider credentials reach seraph-mcp-serve.
    run_mcp_serve "$@"
    exit $?
fi
if [ "$COMMAND" = "composition" ] && [ "$ENV" != "dev" ]; then
    # Refused before any env file is required or sourced (#1201).
    error_exit "'composition' is supported only with '-e dev'; in production read /api/runtime/status.composition."
fi
COMPOSE_FILES=(
    -f "$SCRIPT_DIR/docker-compose.$ENV.yaml"
)

if [ ! -f "$ENV_FILE" ]; then
    error_exit "$ENV_FILE not found. Please create it by copying from $SCRIPT_DIR/env.$ENV.example and filling in the values."
fi

if grep -E "^[[:space:]]*[A-Za-z_][A-Za-z0-9_]*=[^\"'][^#]*;" "$ENV_FILE" >/dev/null 2>&1; then
    error_exit "Env values containing semicolons must be quoted in $ENV_FILE because manage.sh sources the env file."
fi

# Source env file for daemon config without leaking values when bash xtrace is enabled.
TRACE_WAS_ENABLED=false
case "$-" in
    *x*)
        TRACE_WAS_ENABLED=true
        set +x
        ;;
esac
set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a
if [ "$TRACE_WAS_ENABLED" = true ]; then
    set -x
fi
# Before any legacy Cordis check or backend start: a version-manager shim becomes the real Node.
# Only when legacy Node Cordis mode is active (default native Python + Rust mode needs no Node).
case "$COMMAND" in
    local|host|composition)
        RESOLVED_COMPOSITION_MODE="$(runtime_composition_mode)" || exit 1
        if [ "$RESOLVED_COMPOSITION_MODE" = "cordis_legacy" ]; then
            resolve_node_shim
        fi
        ;;
esac

host_constants
LOCAL_BACKEND_PORT="${LOCAL_BACKEND_PORT:-8004}"
LOCAL_FRONTEND_PORT="${LOCAL_FRONTEND_PORT:-3001}"
resolve_local_workspace_paths
LOCAL_LLM_LOG_DIR="${LOCAL_LLM_LOG_DIR:-$SERAPH_DEFAULT_TMP_ROOT/seraph-dev-logs}"
LOCAL_UV_CACHE_DIR="${LOCAL_UV_CACHE_DIR:-$SERAPH_DEFAULT_TMP_ROOT/uv-cache}"
LOCAL_DEFAULT_MODEL="${LOCAL_DEFAULT_MODEL:-${DEFAULT_MODEL:-openrouter/anthropic/claude-sonnet-4}}"
SCREEN_CAPTURE_ARCHIVE_DIR="${SCREEN_CAPTURE_ARCHIVE_DIR:-$LOCAL_WORKSPACE_DIR/artifacts/screen-captures}"
SERAPH_SCREEN_CAPTURE_ARCHIVE_DIR="${SERAPH_SCREEN_CAPTURE_ARCHIVE_DIR:-$SCREEN_CAPTURE_ARCHIVE_DIR}"
SERAPH_DAEMON_STATUS_FILE="${SERAPH_DAEMON_STATUS_FILE:-$LOCAL_WORKSPACE_DIR/daemon-status.json}"
REPORT_ARCHIVE_DIR="${REPORT_ARCHIVE_DIR:-$LOCAL_WORKSPACE_DIR/artifacts/reports}"
export SCREEN_CAPTURE_ARCHIVE_DIR SERAPH_SCREEN_CAPTURE_ARCHIVE_DIR SERAPH_DAEMON_STATUS_FILE REPORT_ARCHIVE_DIR
if [ "$COMMAND" = "local" ]; then
    DEFAULT_MODEL="$LOCAL_DEFAULT_MODEL"
fi

# The health collector is intentionally outside Docker Compose.  It reads
# deployment configuration/source contracts and writes through the canonical
# production workspace resolver; it never contacts OpenRouter, the GPU/VLM
# edge, or a connector.
if [ "$COMMAND" = "health" ]; then
    if [ "$ENV" != "prod" ]; then
        error_exit "'health' is supported only with '-e prod'."
    fi
    exec python3 -B "$SCRIPT_DIR/scripts/epic_736_health.py" "$@"
fi

# --- Execution ---

# ADR-036 §6 (#1198): read-only, secret-free composition dump. It opens the
# workspace database read-only, never starts the Cordis child, and runs keyless
# (env -i): only the workspace path, the non-secret profile selection
# (COMPOSITION_PROFILE, DEPLOYMENT_ENVIRONMENT; #1204) and an optional --node
# are passed in.
if [ "$COMMAND" = "composition" ]; then
    if [ "${1:-}" != "dump" ]; then
        error_exit "Unknown composition subcommand '${1:-}'. Use: dump"
    fi
    shift
    RESOLVED_COMPOSITION_MODE="$(runtime_composition_mode)" || exit 1
    exec env -i PATH="$PATH" PYTHONPATH="$SCRIPT_DIR/backend" LANG=C.UTF-8 TZ=UTC \
        SERAPH_RUNTIME_COMPOSITION_MODE="$RESOLVED_COMPOSITION_MODE" \
        "$(cordis_cli_python)" -B -m src.runtime_plugins.composition_dump dump \
        --workspace "$LOCAL_WORKSPACE_DIR" --profile "${COMPOSITION_PROFILE:-}" \
        --deployment-environment "${DEPLOYMENT_ENVIRONMENT-development}" "$@"
fi

if [ "$COMMAND" = "local" ]; then
    LOCAL_SUB="${1:-}"
    LOCAL_EXIT_STATUS=0
    case "$LOCAL_SUB" in
        up)
            local_up || LOCAL_EXIT_STATUS=$?
            ;;
        run)
            local_run || LOCAL_EXIT_STATUS=$?
            ;;
        down)
            local_down || LOCAL_EXIT_STATUS=$?
            ;;
        status)
            local_status || LOCAL_EXIT_STATUS=$?
            ;;
        logs)
            shift || true
            local_logs "${1:-all}" || LOCAL_EXIT_STATUS=$?
            ;;
        identity|accounting-rebind)
            shift || true
            local_workspace_lifecycle "$LOCAL_SUB" "$@" || LOCAL_EXIT_STATUS=$?
            ;;
        workspace-status)
            shift || true
            local_workspace_lifecycle status "$@" || LOCAL_EXIT_STATUS=$?
            ;;
        *)
            error_exit "Unknown local subcommand '$LOCAL_SUB'. Use: up, down, status, logs, run, identity, workspace-status, accounting-rebind"
            ;;
    esac
    exit "$LOCAL_EXIT_STATUS"
fi

if [ "$COMMAND" = "host" ]; then
    HOST_EXIT_STATUS=0
    host_command "$@" || HOST_EXIT_STATUS=$?
    exit "$HOST_EXIT_STATUS"
fi

if [ "$ENV" = "prod" ] && [ "$COMMAND" = "up" ]; then
    refresh_production_bind_identity || exit $?
fi

if [ "$COMMAND" = "backup" ] || [ "$COMMAND" = "restore" ] || [ "$COMMAND" = "status" ] || [ "$COMMAND" = "identity" ] || [ "$COMMAND" = "rollback" ] || [ "$COMMAND" = "recover" ] || [ "$COMMAND" = "accounting-reconcile" ] || [ "$COMMAND" = "accounting-rebind" ]; then
    host_lifecycle_guard "$COMMAND" || exit 1
    production_workspace_lifecycle "$COMMAND" "$@"
    exit $?
fi

# Handle proxy subcommand
if [ "$COMMAND" = "proxy" ]; then
    PROXY_SUB="${1:-}"
    case "$PROXY_SUB" in
        start)
            start_proxy
            ;;
        stop)
            stop_proxy
            ;;
        status)
            proxy_status
            ;;
        logs)
            proxy_logs
            ;;
        *)
            error_exit "Unknown proxy subcommand '$PROXY_SUB'. Use: start, stop, status, logs"
            ;;
    esac
    exit 0
fi

# Handle daemon subcommand
if [ "$COMMAND" = "daemon" ]; then
    DAEMON_SUB="${1:-}"
    case "$DAEMON_SUB" in
        start)
            start_daemon
            ;;
        stop)
            stop_daemon
            ;;
        status)
            daemon_status
            ;;
        logs)
            daemon_logs
            ;;
        *)
            error_exit "Unknown daemon subcommand '$DAEMON_SUB'. Use: start, stop, status, logs"
            ;;
    esac
    exit 0
fi

# Agent command sandbox AppArmor profile (#1135): referenced only when this
# host has it loaded, because a missing profile stops the container starting.
# Without it agent commands get a typed block and the rest of the backend runs.
# Only Docker Compose commands reach this point (local and host exit above).
APPARMOR_OVERRIDE="$SCRIPT_DIR/docker-compose.$ENV.apparmor.yaml"
if [ -f "$APPARMOR_OVERRIDE" ] && [ "$(cat /sys/module/apparmor/parameters/enabled 2>/dev/null)" = "Y" ]; then
    if compgen -G "/sys/kernel/security/apparmor/policy/profiles/seraph-backend.*" >/dev/null; then
        COMPOSE_FILES+=(-f "$APPARMOR_OVERRIDE")
    elif [ "$COMMAND" = "up" ] || [ "$COMMAND" = "start" ] || [ "$COMMAND" = "restart" ] || [ "$COMMAND" = "run" ]; then
        echo "Warning: the seraph-backend AppArmor profile is not loaded, so agent commands in the backend container" >&2
        echo "         are blocked (container_apparmor_profile_missing). Install it (kept across reboots) with:" >&2
        echo "         sudo $SCRIPT_DIR/deploy/apparmor/load.sh" >&2
    fi
fi

echo "=========================================================="
echo "          Running command '$COMMAND' in '$ENV' environment"
echo "=========================================================="
echo "Using env file: $ENV_FILE"
echo "Using compose files: ${COMPOSE_FILES[*]}"
echo "----------------------------------------------------------"

# Execute docker compose
docker compose --env-file "$ENV_FILE" "${COMPOSE_FILES[@]}" "$COMMAND" "$@"

# After docker compose up: optionally start daemon and proxy
if [ "$COMMAND" = "up" ]; then
    if [ "${DAEMON_ENABLED:-false}" = "true" ]; then
        echo "----------------------------------------------------------"
        start_daemon
    else
        echo "----------------------------------------------------------"
        echo "Screen daemon disabled (set DAEMON_ENABLED=true in $ENV_FILE to enable)"
    fi
    if [ "${PROXY_ENABLED:-false}" = "true" ]; then
        echo "----------------------------------------------------------"
        start_proxy
    else
        echo "----------------------------------------------------------"
        echo "Stdio proxy disabled (set PROXY_ENABLED=true in $ENV_FILE to enable)"
    fi
fi

# After docker compose down: stop daemon and proxy if running
if [ "$COMMAND" = "down" ]; then
    if daemon_is_running; then
        echo "----------------------------------------------------------"
        stop_daemon
    fi
    if proxy_is_running; then
        echo "----------------------------------------------------------"
        stop_proxy
    fi
fi

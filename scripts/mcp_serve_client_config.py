#!/usr/bin/env python3
"""Turnkey client configuration and scoped token-file helper for ``seraph-mcp-serve``.

Supports optional external MCP clients (Claude Code, Codex, Antigravity) calling
Seraph's governed memory, facts, work-board, and local-draft MCP layer.

Security guarantees:
- Plaintext tokens are accepted strictly from stdin (never CLI argv).
- Token files are written atomically with ``O_CREAT | O_EXCL | O_NOFOLLOW``,
  mode ``0o600``, ``fsync``, and ``os.replace``.
- Rendered client configs never embed plaintext bearer tokens.
"""

from __future__ import annotations

import argparse
from enum import Enum
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import stat
import sys
from typing import Any, Sequence
from urllib.parse import urlsplit

MAX_TOKEN_FILE_BYTES = 8 * 1024
MIN_BEARER_TOKEN_BYTES = 16
DEFAULT_HTTP_BIND = "127.0.0.1:7224"
_REFUSED_TOKEN_FLAGS = ("--token", "--backend-token")
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


class McpClientTarget(str, Enum):
    """Supported optional external MCP client configuration targets."""

    CLAUDE_CODE = "claude-code"
    CODEX = "codex"
    ANTIGRAVITY = "antigravity"


class McpTransport(str, Enum):
    """Supported ``seraph-mcp-serve`` transports."""

    STDIO = "stdio"
    HTTP = "http"


class McpEnv(str, Enum):
    """Supported ``manage.sh`` environments."""

    DEV = "dev"
    PROD = "prod"


class McpScope(str, Enum):
    """Closed scope allowlist matching ``seraph-mcp-serve`` and backend middleware."""

    MEMORY_READ = "memory:read"
    FACTS_READ = "facts:read"
    TASKS_READ = "tasks:read"
    TASKS_WRITE = "tasks:write"
    DRAFTS_CREATE = "drafts:create"


def _repo_root_default() -> Path:
    return Path(__file__).resolve().parents[1]


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _reject_control_chars(value: str, *, label: str) -> str:
    if _has_control_chars(value):
        raise ValueError(f"{label} must not contain control characters.")
    return value


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key '{key}' is not allowed.")
        obj[key] = value
    return obj


def _reject_argv_tokens(argv: Sequence[str]) -> None:
    """Fail closed before argparse if any plaintext token flag appears on argv."""
    for arg in argv:
        flag = arg.split("=", 1)[0]
        if flag in _REFUSED_TOKEN_FLAGS:
            raise ValueError(
                "Refusing to accept plaintext tokens on CLI argv. "
                "Pipe tokens via stdin to 'write-token-file' or pass --token-file."
            )


def parse_scopes_csv(raw: str) -> list[McpScope]:
    """Parse and validate a non-empty comma-separated scope list against ``McpScope``."""
    allowed = ", ".join(scope.value for scope in McpScope)
    if not raw or not raw.strip():
        raise ValueError(f"At least one scope is required. Allowed scopes: {allowed}")
    parsed: set[McpScope] = set()
    invalid: list[str] = []
    for segment in raw.split(","):
        candidate = segment.strip()
        if not candidate:
            continue
        try:
            parsed.add(McpScope(candidate))
        except ValueError:
            invalid.append(candidate)
    if invalid:
        raise ValueError(
            f"Unknown scope(s): {', '.join(invalid)}. Allowed scopes: {allowed}"
        )
    if not parsed:
        raise ValueError(f"At least one scope is required. Allowed scopes: {allowed}")
    return sorted(parsed, key=lambda scope: scope.value)


def validate_token_value(raw: str) -> str:
    """Validate token material without echoing the secret value in error messages."""
    token = raw.strip()
    if not token:
        raise ValueError("Token from stdin is empty.")
    if _has_control_chars(token):
        raise ValueError("Token must be a single line with no control characters.")
    if len(token.encode("utf-8")) < MIN_BEARER_TOKEN_BYTES:
        raise ValueError(
            f"Token must be at least {MIN_BEARER_TOKEN_BYTES} bytes."
        )
    return token


def _fsync_parent_dir(parent: Path) -> None:
    if os.name != "posix":
        return
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    try:
        dir_fd = os.open(parent, flags)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _check_not_existing_symlink_or_non_regular(path: Path) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"Refusing symlink token file path: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Token file path must be a regular file: {path}")


def write_token_file(path: Path, scopes: Sequence[McpScope], token: str) -> Path:
    """Atomically write ``{"token": ..., "scopes": [...]}`` with mode ``0o600``."""
    clean_token = validate_token_value(token)
    if not scopes:
        raise ValueError("At least one valid McpScope is required.")
    unique_scopes = sorted({McpScope(scope).value for scope in scopes})
    payload_bytes = (
        json.dumps({"token": clean_token, "scopes": unique_scopes}, indent=2) + "\n"
    ).encode("utf-8")
    if len(payload_bytes) > MAX_TOKEN_FILE_BYTES:
        raise ValueError(
            f"Token file payload exceeds {MAX_TOKEN_FILE_BYTES} byte limit."
        )

    target = Path(os.path.abspath(str(path)))
    _reject_control_chars(str(target), label="Token file path")
    _check_not_existing_symlink_or_non_regular(target)

    parent = target.parent
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    parent_stat = os.lstat(parent)
    if stat.S_ISLNK(parent_stat.st_mode):
        raise ValueError(f"Refusing token file inside symlinked parent directory: {parent}")
    if not stat.S_ISDIR(parent_stat.st_mode):
        raise ValueError(f"Token file parent is not a directory: {parent}")

    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        open_flags |= os.O_NOFOLLOW

    tmp_path: Path | None = None
    fd: int | None = None
    try:
        # Allocate a collision-free name in the same directory so os.replace is atomic.
        for _ in range(16):
            candidate = parent / f".{target.name}.tmp-{os.getpid()}-{secrets.token_hex(8)}"
            try:
                fd = os.open(candidate, open_flags, 0o600)
                tmp_path = candidate
                break
            except FileExistsError:
                continue
        if fd is None or tmp_path is None:
            raise OSError(f"Failed to allocate temporary token file in {parent}")

        if os.name == "posix":
            os.fchmod(fd, 0o600)
        view = memoryview(payload_bytes)
        written = 0
        while written < len(view):
            chunk = os.write(fd, view[written:])
            if chunk <= 0:
                raise OSError("Short write while writing token file.")
            written += chunk
        os.fsync(fd)
        os.close(fd)
        fd = None

        # Re-check destination right before atomic replace.
        _check_not_existing_symlink_or_non_regular(target)
        os.replace(tmp_path, target)
        tmp_path = None
        _fsync_parent_dir(parent)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass

    return target


def validate_token_file(path: Path) -> tuple[Path, str]:
    """Validate an existing token file and return ``(abs_path, sha256_hex)``.

    Never returns or prints plaintext token material.
    """
    abs_path = Path(os.path.abspath(str(path)))
    _reject_control_chars(str(abs_path), label="Token file path")
    try:
        st = os.lstat(abs_path)
    except FileNotFoundError as exc:
        raise ValueError(f"Token file does not exist: {abs_path}") from exc
    except OSError as exc:
        raise ValueError(f"Cannot inspect token file {abs_path}: {exc}") from exc

    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"Refusing symlink token file: {abs_path}")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Token file must be a regular file: {abs_path}")
    if os.name == "posix":
        mode = stat.S_IMODE(st.st_mode)
        if mode != 0o600:
            raise ValueError(
                f"Token file {abs_path} must have mode 0600 (found {mode:04o})."
            )
        if st.st_uid != os.getuid():
            raise ValueError(f"Token file {abs_path} must be owned by the current user.")

    open_flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        open_flags |= os.O_NOFOLLOW
    try:
        fd = os.open(abs_path, open_flags)
    except OSError as exc:
        raise ValueError(f"Cannot open token file {abs_path}: {exc}") from exc
    try:
        opened_stat = os.fstat(fd)
        if not stat.S_ISREG(opened_stat.st_mode):
            raise ValueError(f"Token file must be a regular file: {abs_path}")
        if os.name == "posix":
            opened_mode = stat.S_IMODE(opened_stat.st_mode)
            if opened_mode != 0o600:
                raise ValueError(
                    f"Token file {abs_path} must have mode 0600 (found {opened_mode:04o})."
                )
            if opened_stat.st_uid != os.getuid():
                raise ValueError(
                    f"Token file {abs_path} must be owned by the current user."
                )
        chunks: list[bytes] = []
        total = 0
        while total <= MAX_TOKEN_FILE_BYTES:
            data = os.read(fd, MAX_TOKEN_FILE_BYTES + 1 - total)
            if not data:
                break
            chunks.append(data)
            total += len(data)
    finally:
        os.close(fd)

    if total > MAX_TOKEN_FILE_BYTES:
        raise ValueError(f"Token file exceeds {MAX_TOKEN_FILE_BYTES} byte limit: {abs_path}")
    try:
        raw_text = b"".join(chunks).decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise ValueError(f"Token file is not valid UTF-8: {abs_path}") from exc
    if not raw_text:
        raise ValueError(f"Token file is empty: {abs_path}")

    if raw_text.startswith("{"):
        try:
            parsed = json.loads(raw_text, object_pairs_hook=_reject_duplicate_json_keys)
        except ValueError as exc:
            raise ValueError(f"Token file contains invalid JSON ({exc}): {abs_path}") from exc
        if not isinstance(parsed, dict):
            raise ValueError(f"Token file JSON must be an object: {abs_path}")
        unknown_keys = set(parsed.keys()) - {"token", "scopes"}
        if unknown_keys:
            raise ValueError(
                f"Token file contains unexpected field(s): {', '.join(sorted(unknown_keys))}"
            )
        raw_token = parsed.get("token")
        if not isinstance(raw_token, str):
            raise ValueError(f"Token file JSON missing string 'token' field: {abs_path}")
        token = validate_token_value(raw_token)
        raw_scopes = parsed.get("scopes")
        if raw_scopes is not None:
            if (
                not isinstance(raw_scopes, list)
                or not raw_scopes
                or not all(isinstance(s, str) for s in raw_scopes)
            ):
                raise ValueError(
                    f"Token file 'scopes' must be a non-empty list of strings: {abs_path}"
                )
            for item in raw_scopes:
                try:
                    McpScope(item.strip())
                except ValueError as exc:
                    raise ValueError(
                        f"Token file contains unknown scope '{item.strip()}': {abs_path}"
                    ) from exc
    else:
        token = validate_token_value(raw_text)

    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return abs_path, digest


def parse_http_bind(raw: str) -> tuple[str, int]:
    """Parse and enforce a loopback ``host:port`` (strictly ``127.0.0.1`` or ``::1``)."""
    _reject_control_chars(raw, label="HTTP bind address")
    value = raw.strip()
    if not value:
        raise ValueError("HTTP bind address must not be empty.")
    if value.startswith("["):
        end_bracket = value.find("]")
        if end_bracket == -1 or end_bracket + 1 >= len(value) or value[end_bracket + 1] != ":":
            raise ValueError(f"Invalid IPv6 HTTP bind address '{raw}'. Use [::1]:PORT.")
        host_str = value[1:end_bracket]
        port_str = value[end_bracket + 2 :]
    else:
        if value.count(":") != 1:
            raise ValueError(
                f"Invalid HTTP bind address '{raw}'. Use 127.0.0.1:PORT or [::1]:PORT."
            )
        host_str, port_str = value.split(":", 1)

    try:
        ip = ipaddress.ip_address(host_str)
    except ValueError as exc:
        raise ValueError(
            f"Refusing non-loopback HTTP bind host '{host_str}'. Use 127.0.0.1 or ::1."
        ) from exc
    canonical_host = str(ip)
    if canonical_host not in {"127.0.0.1", "::1"}:
        raise ValueError(
            f"Refusing HTTP bind host '{host_str}'. Only 127.0.0.1 or ::1 is permitted."
        )

    if not (port_str.isascii() and port_str.isdigit()):
        raise ValueError(f"Invalid HTTP port '{port_str}'. Expected 1..65535.")
    port = int(port_str)
    if port < 1 or port > 65535:
        raise ValueError(f"Invalid HTTP port '{port}'. Expected 1..65535.")
    return canonical_host, port


def is_tailscale_hostname(host: str | None) -> bool:
    """Mirror ``backend/src/auth/tailscale_transport.py::is_tailscale_hostname``."""
    normalized = str(host or "").strip().lower()
    if normalized.endswith("."):
        normalized = normalized[:-1]
    if not normalized or len(normalized) > 253:
        return False
    labels = normalized.split(".")
    if len(labels) < 4 or labels[-2:] != ["ts", "net"]:
        return False
    return all(_HOST_LABEL.fullmatch(label) for label in labels[:-2])


def validate_backend_url(raw: str) -> tuple[str, bool]:
    """Validate backend URL against strict loopback or HTTPS Tailscale rules.

    Returns ``(normalized_url, is_tailscale)``.
    """
    _reject_control_chars(raw, label="Backend URL")
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        raise ValueError("Backend URL must not be empty.")
    if "?" in cleaned or "#" in cleaned:
        raise ValueError("Backend URL must not include query parameters or fragments.")

    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"Invalid backend URL '{raw}'. Expected http(s)://HOST[:PORT].")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Refusing backend URL containing embedded credentials.")
    try:
        parsed_port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid port in backend URL '{raw}'.") from exc
    if parsed_port is not None and not (1 <= parsed_port <= 65535):
        raise ValueError(f"Invalid port '{parsed_port}' in backend URL '{raw}'.")

    host = parsed.hostname.lower()
    canonical_host = host
    if host == "localhost" or host == "localhost.":
        canonical_host = "localhost"
        is_loopback = True
    else:
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            is_loopback = False
        else:
            canonical_host = str(ip)
            is_loopback = canonical_host in {"127.0.0.1", "::1"}

    if is_loopback:
        return cleaned, False
    if parsed.scheme != "https" or not is_tailscale_hostname(canonical_host):
        raise ValueError(
            "Backend URL must target loopback (127.0.0.1, localhost, ::1) "
            "or https://<node>.<tailnet>.ts.net."
        )
    return cleaned, True


def _format_http_url(host: str, port: int) -> str:
    formatted_host = f"[{host}]" if ":" in host else host
    return f"http://{formatted_host}:{port}/mcp"


def _toml_quote(value: str) -> str:
    """Encode a valid UTF-8 string as a TOML 1.0 basic double-quoted string."""
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise ValueError("TOML string value must be valid UTF-8.") from exc
    escaped: list[str] = ['"']
    for ch in value:
        code = ord(ch)
        if ch == "\\":
            escaped.append("\\\\")
        elif ch == '"':
            escaped.append('\\"')
        elif ch == "\b":
            escaped.append("\\b")
        elif ch == "\f":
            escaped.append("\\f")
        elif ch == "\n":
            escaped.append("\\n")
        elif ch == "\r":
            escaped.append("\\r")
        elif ch == "\t":
            escaped.append("\\t")
        elif code < 0x20 or code == 0x7F:
            escaped.append(f"\\u{code:04x}")
        else:
            escaped.append(ch)
    escaped.append('"')
    return "".join(escaped)


def render_client_config(
    *,
    client: McpClientTarget,
    env: McpEnv,
    transport: McpTransport,
    token_file: Path,
    backend_url: str | None = None,
    http_bind: str = DEFAULT_HTTP_BIND,
    backend_token_file: Path | None = None,
    repo_root: Path | None = None,
) -> str:
    """Validate token files and render a secret-free config snippet for ``client``."""
    abs_token_file, inbound_digest = validate_token_file(token_file)
    abs_backend_token_file: Path | None = None
    backend_digest: str | None = None
    if backend_token_file is not None:
        abs_backend_token_file, backend_digest = validate_token_file(backend_token_file)

    resolved_backend_url: str | None = None
    is_tailscale = False
    if backend_url is not None:
        resolved_backend_url, is_tailscale = validate_backend_url(backend_url)

    resolved_root = Path(os.path.abspath(str(repo_root or _repo_root_default())))
    _reject_control_chars(str(resolved_root), label="Repository root path")
    manage_sh = str(resolved_root / "manage.sh")

    if transport == McpTransport.HTTP:
        host, port = parse_http_bind(http_bind)
        if abs_backend_token_file is None:
            raise ValueError(
                "HTTP mode requires --backend-token-file (distinct from --token-file)."
            )
        if backend_digest == inbound_digest:
            raise ValueError(
                "HTTP mode requires distinct inbound --token-file and --backend-token-file values."
            )
        endpoint_url = _format_http_url(host, port)
        if client == McpClientTarget.CLAUDE_CODE:
            payload = {
                "mcpServers": {
                    "seraph": {
                        "type": "http",
                        "url": endpoint_url,
                        "headers": {
                            "Authorization": "Bearer ${SERAPH_MCP_SERVE_TOKEN}",
                        },
                    }
                }
            }
            return json.dumps(payload, indent=2) + "\n"
        if client == McpClientTarget.ANTIGRAVITY:
            payload = {
                "mcpServers": {
                    "seraph": {
                        "serverUrl": endpoint_url,
                        "headers": {
                            "Authorization": "Bearer ${SERAPH_MCP_SERVE_TOKEN}",
                        },
                    }
                }
            }
            return json.dumps(payload, indent=2) + "\n"
        if client == McpClientTarget.CODEX:
            server_cmd = [
                manage_sh,
                "-e",
                env.value,
                "mcp-serve",
                "http",
                "--host",
                host,
                "--port",
                str(port),
                "--token-file",
                str(abs_token_file),
                "--backend-token-file",
                str(abs_backend_token_file),
            ]
            if resolved_backend_url is not None:
                server_cmd.extend(["--backend-url", resolved_backend_url])
            if is_tailscale:
                server_cmd.append("--allow-tailscale-url")
            quoted_cmd = " ".join(shlex.quote(part) for part in server_cmd)
            lines = [
                f"# Start server first: {quoted_cmd}",
                "# Export SERAPH_MCP_SERVE_TOKEN in your environment before launching Codex.",
                "[mcp_servers.seraph]",
                f"url = {_toml_quote(endpoint_url)}",
                f"bearer_token_env_var = {_toml_quote('SERAPH_MCP_SERVE_TOKEN')}",
            ]
            return "\n".join(lines) + "\n"
        raise ValueError(f"Unsupported client target: {client!r}")

    args: list[str] = [
        "-e",
        env.value,
        "mcp-serve",
        "stdio",
        "--token-file",
        str(abs_token_file),
    ]
    if abs_backend_token_file is not None:
        args.extend(["--backend-token-file", str(abs_backend_token_file)])
    if resolved_backend_url is not None:
        args.extend(["--backend-url", resolved_backend_url])
    if is_tailscale:
        args.append("--allow-tailscale-url")

    if client == McpClientTarget.CLAUDE_CODE:
        payload = {
            "mcpServers": {
                "seraph": {
                    "type": "stdio",
                    "command": manage_sh,
                    "args": args,
                }
            }
        }
        return json.dumps(payload, indent=2) + "\n"
    if client == McpClientTarget.ANTIGRAVITY:
        payload = {
            "mcpServers": {
                "seraph": {
                    "command": manage_sh,
                    "args": args,
                }
            }
        }
        return json.dumps(payload, indent=2) + "\n"
    if client == McpClientTarget.CODEX:
        rendered_args = ", ".join(_toml_quote(item) for item in args)
        lines = [
            "[mcp_servers.seraph]",
            f"command = {_toml_quote(manage_sh)}",
            f"args = [{rendered_args}]",
        ]
        return "\n".join(lines) + "\n"
    raise ValueError(f"Unsupported client target: {client!r}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Write 0600 scoped token files from stdin and render secret-free "
            "MCP client configs for Seraph's seraph-mcp-serve server."
        )
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    write_cmd = subparsers.add_parser(
        "write-token-file",
        help="Read a bearer token from stdin and atomically write a 0600 JSON token file.",
    )
    write_cmd.add_argument(
        "--path",
        required=True,
        type=Path,
        help="Destination path for the scoped token JSON file.",
    )
    write_cmd.add_argument(
        "--scopes",
        required=True,
        help=(
            "Comma-separated scope allowlist "
            f"({', '.join(scope.value for scope in McpScope)})."
        ),
    )

    render_cmd = subparsers.add_parser(
        "render-config",
        help="Validate token file(s) and print a secret-free client configuration snippet.",
    )
    render_cmd.add_argument(
        "--client",
        required=True,
        choices=[target.value for target in McpClientTarget],
        help="Target external MCP client.",
    )
    render_cmd.add_argument(
        "--env",
        required=True,
        choices=[item.value for item in McpEnv],
        help="Seraph environment passed to manage.sh.",
    )
    render_cmd.add_argument(
        "--transport",
        default=McpTransport.STDIO.value,
        choices=[item.value for item in McpTransport],
        help="MCP transport mode (default: stdio).",
    )
    render_cmd.add_argument(
        "--token-file",
        required=True,
        type=Path,
        help="Path to an existing mode-0600 token file.",
    )
    render_cmd.add_argument(
        "--backend-url",
        default=None,
        help="Optional backend URL override (loopback or HTTPS *.ts.net).",
    )
    render_cmd.add_argument(
        "--http-bind",
        default=DEFAULT_HTTP_BIND,
        help=f"Loopback host:port for HTTP transport (default: {DEFAULT_HTTP_BIND}).",
    )
    render_cmd.add_argument(
        "--backend-token-file",
        default=None,
        type=Path,
        help="Mode-0600 backend token file (required and distinct from --token-file in HTTP mode).",
    )
    render_cmd.add_argument(
        "--repo-root",
        default=None,
        type=Path,
        help="Optional repository root containing manage.sh (defaults to this checkout).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        _reject_argv_tokens(raw_argv)
        args = build_parser().parse_args(raw_argv)
        if args.command == "write-token-file":
            scopes = parse_scopes_csv(args.scopes)
            if sys.stdin.isatty():
                raise ValueError(
                    "Refusing interactive tty read; pipe the bearer token via stdin."
                )
            raw_token = sys.stdin.read(MAX_TOKEN_FILE_BYTES + 1)
            if len(raw_token.encode("utf-8")) > MAX_TOKEN_FILE_BYTES:
                raise ValueError(
                    f"Token input from stdin exceeds {MAX_TOKEN_FILE_BYTES} byte limit."
                )
            written_path = write_token_file(args.path, scopes, raw_token)
            scope_list = ",".join(scope.value for scope in scopes)
            print(f"Wrote scoped token file {written_path} (mode 0600, scopes: {scope_list})")
            return 0
        if args.command == "render-config":
            output = render_client_config(
                client=McpClientTarget(args.client),
                env=McpEnv(args.env),
                transport=McpTransport(args.transport),
                token_file=args.token_file,
                backend_url=args.backend_url,
                http_bind=args.http_bind,
                backend_token_file=args.backend_token_file,
                repo_root=args.repo_root,
            )
            sys.stdout.write(output)
            return 0
        raise ValueError(f"Unknown command: {args.command}")
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

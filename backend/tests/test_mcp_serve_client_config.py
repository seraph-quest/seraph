"""Tests for scripts/mcp_serve_client_config.py and manage.sh mcp-serve client helpers."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tomllib
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
HELPER_PATH = REPO_ROOT / "scripts" / "mcp_serve_client_config.py"
MANAGE_SH = REPO_ROOT / "manage.sh"
GUIDE_DOC = REPO_ROOT / "docs" / "implementation" / "12-current-app-guide.md"
SAMPLE_TOKEN = "seraph_mcp_test_token_0123456789abcdef"
SAMPLE_BACKEND_TOKEN = "seraph_mcp_backend_token_fedcba9876543210"
EXPECTED_TOOLS = {
    "seraph_memory_search",
    "seraph_facts_read",
    "seraph_workboard_tasks",
    "seraph_create_local_draft",
}


@contextmanager
def _load_helper() -> Iterator[ModuleType]:
    module_name = "mcp_serve_client_config"
    previous = sys.modules.get(module_name)
    spec = importlib.util.spec_from_file_location(module_name, HELPER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        if previous is None:
            sys.modules.pop(module_name, None)
        else:
            sys.modules[module_name] = previous


def _find_mcp_serve_binary() -> Path | None:
    for candidate in (
        REPO_ROOT / "seraph-rs" / "target" / "release" / "seraph-mcp-serve",
        REPO_ROOT / "seraph-rs" / "target" / "debug" / "seraph-mcp-serve",
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def test_write_token_file_atomic_mode_and_no_secret_echo(tmp_path: Path) -> None:
    token_path = tmp_path / "creds" / "mcp-token.json"
    result = subprocess.run(
        [
            sys.executable,
            str(HELPER_PATH),
            "write-token-file",
            "--path",
            str(token_path),
            "--scopes",
            "tasks:read,memory:read,memory:read",
        ],
        input=SAMPLE_TOKEN + "\n",
        capture_output=True,
        text=True,
        check=False,
        cwd=str(REPO_ROOT),
    )
    assert result.returncode == 0, result.stderr
    assert SAMPLE_TOKEN not in result.stdout
    assert SAMPLE_TOKEN not in result.stderr
    assert token_path.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(os.lstat(token_path).st_mode) == 0o600
    payload = json.loads(token_path.read_text(encoding="utf-8"))
    assert payload == {
        "token": SAMPLE_TOKEN,
        "scopes": ["memory:read", "tasks:read"],
    }


def test_write_token_file_refuses_invalid_inputs_and_symlinks(tmp_path: Path) -> None:
    target = tmp_path / "real.json"
    target.write_text("placeholder", encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(target)

    # Symlink refusal
    symlink_res = subprocess.run(
        [
            sys.executable,
            str(HELPER_PATH),
            "write-token-file",
            "--path",
            str(link),
            "--scopes",
            "memory:read",
        ],
        input=SAMPLE_TOKEN,
        capture_output=True,
        text=True,
        check=False,
        cwd=str(REPO_ROOT),
    )
    assert symlink_res.returncode != 0
    assert SAMPLE_TOKEN not in symlink_res.stderr
    assert target.read_text(encoding="utf-8") == "placeholder"

    # Invalid scope refusal
    bad_scope_path = tmp_path / "bad-scope.json"
    bad_scope_res = subprocess.run(
        [
            sys.executable,
            str(HELPER_PATH),
            "write-token-file",
            "--path",
            str(bad_scope_path),
            "--scopes",
            "memory:read,drafts:write",
        ],
        input=SAMPLE_TOKEN,
        capture_output=True,
        text=True,
        check=False,
        cwd=str(REPO_ROOT),
    )
    assert bad_scope_res.returncode != 0
    assert SAMPLE_TOKEN not in bad_scope_res.stderr
    assert not bad_scope_path.exists()

    # Empty, short, and control-char token refusal
    for bad_token in (
        "   \n",
        "short",
        "seraph_mcp_ctrl_char\x1b_0123456789",
        "seraph_mcp_two_lines\nsecond_line_1234",
        "seraph_mcp_tab\tinside_0123456789",
    ):
        res = subprocess.run(
            [
                sys.executable,
                str(HELPER_PATH),
                "write-token-file",
                "--path",
                str(tmp_path / "empty.json"),
                "--scopes",
                "memory:read",
            ],
            input=bad_token,
            capture_output=True,
            text=True,
            check=False,
            cwd=str(REPO_ROOT),
        )
        assert res.returncode != 0, repr(bad_token)
        if bad_token.strip():
            assert bad_token.strip() not in res.stderr

    # Refuses --token on CLI argv without echoing the value
    argv_res = subprocess.run(
        [
            sys.executable,
            str(HELPER_PATH),
            "write-token-file",
            "--path",
            str(tmp_path / "argv.json"),
            "--scopes",
            "memory:read",
            "--token",
            SAMPLE_TOKEN,
        ],
        input=SAMPLE_TOKEN,
        capture_output=True,
        text=True,
        check=False,
        cwd=str(REPO_ROOT),
    )
    assert argv_res.returncode != 0
    assert SAMPLE_TOKEN not in argv_res.stdout
    assert SAMPLE_TOKEN not in argv_res.stderr


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_render_config_all_clients_valid_and_secret_free(
    tmp_path: Path, transport: str
) -> None:
    with _load_helper() as helper:
        inbound_file = helper.write_token_file(
            tmp_path / "inbound.json",
            [helper.McpScope.MEMORY_READ, helper.McpScope.FACTS_READ],
            SAMPLE_TOKEN,
        )
        backend_file = helper.write_token_file(
            tmp_path / "backend.json",
            [helper.McpScope.MEMORY_READ, helper.McpScope.FACTS_READ],
            SAMPLE_BACKEND_TOKEN,
        )

        for target in helper.McpClientTarget:
            cmd = [
                sys.executable,
                str(HELPER_PATH),
                "render-config",
                "--client",
                target.value,
                "--env",
                helper.McpEnv.DEV.value,
                "--transport",
                transport,
                "--token-file",
                str(inbound_file),
                "--repo-root",
                str(REPO_ROOT),
            ]
            if transport == "http":
                cmd.extend(
                    [
                        "--http-bind",
                        "127.0.0.1:7224",
                        "--backend-token-file",
                        str(backend_file),
                        "--backend-url",
                        "http://127.0.0.1:8004",
                    ]
                )
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                cwd=str(REPO_ROOT),
            )
            assert res.returncode == 0, (target, transport, res.stderr)
            assert SAMPLE_TOKEN not in res.stdout
            assert SAMPLE_BACKEND_TOKEN not in res.stdout
            assert SAMPLE_TOKEN not in res.stderr
            assert SAMPLE_BACKEND_TOKEN not in res.stderr

            if target == helper.McpClientTarget.CODEX:
                parsed_toml = tomllib.loads(res.stdout)
                server = parsed_toml["mcp_servers"]["seraph"]
                if transport == "stdio":
                    assert server["command"] == str(REPO_ROOT / "manage.sh")
                    assert server["args"][:4] == ["-e", "dev", "mcp-serve", "stdio"]
                    assert "--token-file" in server["args"]
                    assert str(inbound_file) in server["args"]
                else:
                    assert "SERAPH_MCP_SERVE_TOKEN" in res.stdout
                    assert "--backend-token-file" in res.stdout
                    assert server["url"] == "http://127.0.0.1:7224/mcp"
                    assert server["bearer_token_env_var"] == "SERAPH_MCP_SERVE_TOKEN"
            else:
                parsed_json = json.loads(res.stdout)
                server = parsed_json["mcpServers"]["seraph"]
                if transport == "stdio":
                    assert server["command"] == str(REPO_ROOT / "manage.sh")
                    assert server["args"][:4] == ["-e", "dev", "mcp-serve", "stdio"]
                    assert "--token-file" in server["args"]
                    assert str(inbound_file) in server["args"]
                    if target == helper.McpClientTarget.CLAUDE_CODE:
                        assert server["type"] == "stdio"
                else:
                    url_key = (
                        "url"
                        if target == helper.McpClientTarget.CLAUDE_CODE
                        else "serverUrl"
                    )
                    assert server[url_key] == "http://127.0.0.1:7224/mcp"
                    assert server["headers"]["Authorization"] == "Bearer ${SERAPH_MCP_SERVE_TOKEN}"


def test_render_config_tailscale_flag_and_shlex_quote(tmp_path: Path) -> None:
    with _load_helper() as helper:
        special_dir = tmp_path / "dir with space;id"
        special_dir.mkdir()
        inbound = helper.write_token_file(
            special_dir / "in token.json",
            [helper.McpScope.MEMORY_READ],
            SAMPLE_TOKEN,
        )
        backend = helper.write_token_file(
            special_dir / "back token.json",
            [helper.McpScope.MEMORY_READ],
            SAMPLE_BACKEND_TOKEN,
        )

        # Tailscale backend URL adds --allow-tailscale-url in stdio mode
        stdio_out = helper.render_client_config(
            client=helper.McpClientTarget.CLAUDE_CODE,
            env=helper.McpEnv.PROD,
            transport=helper.McpTransport.STDIO,
            token_file=inbound,
            backend_url="https://seraph-core.tailnet-abc.ts.net",
            repo_root=special_dir,
        )
        stdio_args = json.loads(stdio_out)["mcpServers"]["seraph"]["args"]
        assert "--allow-tailscale-url" in stdio_args
        assert "https://seraph-core.tailnet-abc.ts.net" in stdio_args

        # Tailscale + shlex.quote in Codex HTTP launch comment
        codex_http = helper.render_client_config(
            client=helper.McpClientTarget.CODEX,
            env=helper.McpEnv.PROD,
            transport=helper.McpTransport.HTTP,
            token_file=inbound,
            backend_token_file=backend,
            backend_url="https://seraph-core.tailnet-abc.ts.net/",
            repo_root=special_dir,
        )
        parsed = tomllib.loads(codex_http)
        assert parsed["mcp_servers"]["seraph"]["url"] == "http://127.0.0.1:7224/mcp"
        first_line = codex_http.splitlines()[0]
        assert first_line.startswith("# Start server first: ")
        assert "'--allow-tailscale-url'" in first_line or "--allow-tailscale-url" in first_line
        assert "'"+str(special_dir / "manage.sh")+"'" in first_line
        assert "'" + str(inbound) + "'" in first_line
        assert SAMPLE_TOKEN not in codex_http
        assert SAMPLE_BACKEND_TOKEN not in codex_http


def test_validation_rejects_injection_invalid_urls_binds_and_token_edge_cases(
    tmp_path: Path,
) -> None:
    with _load_helper() as helper:
        token_file = helper.write_token_file(
            tmp_path / "tok.json",
            [helper.McpScope.MEMORY_READ],
            SAMPLE_TOKEN,
        )
        backend_file = helper.write_token_file(
            tmp_path / "backend.json",
            [helper.McpScope.MEMORY_READ],
            SAMPLE_BACKEND_TOKEN,
        )

        # Control chars / newline injection in backend_url
        for bad_url in (
            "https://node.tailnet.ts.net\n[evil]",
            "http://127.0.0.1:8004\r\nfoo=bar",
            "   ",
            "http://127.0.0.1:8004?",
            "http://127.0.0.1:8004#",
            "http://user:pass@127.0.0.1:8004",
            "http://127.0.0.1:99999",
            "http://127.0.0.1:abc",
            "http://127.0.0.2:8004",
            "http://node.tailnet.ts.net",
            "https://-bad.tailnet.ts.net",
            "https://bad-.tailnet.ts.net",
            "https://node..tailnet.ts.net",
            "https://only.ts.net",
            "http://localhost..:8004",
        ):
            with pytest.raises(ValueError, match="."):
                helper.validate_backend_url(bad_url)

        # Strict HTTP bind checks (reject 127.0.0.2, non-ASCII digits, control chars)
        for bad_bind in ("127.0.0.2:7224", "0.0.0.0:7224", "127.0.0.1:١٢٣", "127.0.0.1:7224\n"):
            with pytest.raises(ValueError, match="."):
                helper.parse_http_bind(bad_bind)

        # Unpaired surrogate rejected in TOML quoting
        with pytest.raises(ValueError, match="UTF-8"):
            helper._toml_quote("bad-\ud800-value")

        # Missing --backend-token-file rejected in HTTP mode
        with pytest.raises(ValueError, match="backend-token-file"):
            helper.render_client_config(
                client=helper.McpClientTarget.CODEX,
                env=helper.McpEnv.DEV,
                transport=helper.McpTransport.HTTP,
                token_file=token_file,
                backend_token_file=None,
            )

        # Distinct files with identical token bytes rejected in HTTP mode
        dup_copy = helper.write_token_file(
            tmp_path / "tok-copy.json",
            [helper.McpScope.MEMORY_READ],
            SAMPLE_TOKEN,
        )
        with pytest.raises(ValueError, match="distinct"):
            helper.render_client_config(
                client=helper.McpClientTarget.CLAUDE_CODE,
                env=helper.McpEnv.DEV,
                transport=helper.McpTransport.HTTP,
                token_file=token_file,
                backend_token_file=dup_copy,
            )

        # Duplicate JSON keys rejected
        dup_keys = tmp_path / "dup-keys.json"
        dup_keys.write_text(
            '{"token":"' + SAMPLE_TOKEN + '","token":"' + SAMPLE_BACKEND_TOKEN + '"}',
            encoding="utf-8",
        )
        os.chmod(dup_keys, 0o600)
        with pytest.raises(ValueError, match="Duplicate"):
            helper.validate_token_file(dup_keys)

        # Empty scopes array rejected
        empty_scopes = tmp_path / "empty-scopes.json"
        empty_scopes.write_text(
            json.dumps({"token": SAMPLE_TOKEN, "scopes": []}),
            encoding="utf-8",
        )
        os.chmod(empty_scopes, 0o600)
        with pytest.raises(ValueError, match="non-empty"):
            helper.validate_token_file(empty_scopes)

        # Control char in repo_root rejected
        with pytest.raises(ValueError, match="control"):
            helper.render_client_config(
                client=helper.McpClientTarget.CODEX,
                env=helper.McpEnv.DEV,
                transport=helper.McpTransport.HTTP,
                token_file=token_file,
                backend_token_file=backend_file,
                repo_root=Path("/tmp/bad\nrepo"),
            )


def test_render_config_refuses_loose_mode_and_symlink(tmp_path: Path) -> None:
    with _load_helper() as helper:
        token_file = helper.write_token_file(
            tmp_path / "token.json",
            [helper.McpScope.MEMORY_READ],
            SAMPLE_TOKEN,
        )
        symlink = tmp_path / "token-link.json"
        symlink.symlink_to(token_file)

        symlink_res = subprocess.run(
            [
                sys.executable,
                str(HELPER_PATH),
                "render-config",
                "--client",
                "claude-code",
                "--env",
                "dev",
                "--transport",
                "stdio",
                "--token-file",
                str(symlink),
            ],
            capture_output=True,
            text=True,
            check=False,
            cwd=str(REPO_ROOT),
        )
        assert symlink_res.returncode != 0
        assert "symlink" in symlink_res.stderr.lower()

        if os.name == "posix":
            os.chmod(token_file, 0o644)
            loose_res = subprocess.run(
                [
                    sys.executable,
                    str(HELPER_PATH),
                    "render-config",
                    "--client",
                    "antigravity",
                    "--env",
                    "dev",
                    "--transport",
                    "stdio",
                    "--token-file",
                    str(token_file),
                ],
                capture_output=True,
                text=True,
                check=False,
                cwd=str(REPO_ROOT),
            )
            assert loose_res.returncode != 0
            assert "0600" in loose_res.stderr
            os.chmod(token_file, 0o600)


def test_manage_sh_mcp_serve_scrubs_env_and_runs_isolated_python(tmp_path: Path) -> None:
    help_res = subprocess.run(
        ["bash", str(MANAGE_SH), "-e", "dev", "mcp-serve", "build", "--help"],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(REPO_ROOT),
    )
    assert help_res.returncode == 0, help_res.stderr
    assert "mcp-serve build" in help_res.stdout

    # Plant PYTHONPATH / PYTHONSTARTUP markers that would leave a file if not scrubbed/isolated.
    marker = tmp_path / "injected.txt"
    startup = tmp_path / "startup.py"
    startup.write_text(f"open({str(marker)!r}, 'w').write('startup')\n", encoding="utf-8")
    poison_dir = tmp_path / "poison"
    poison_dir.mkdir()
    (poison_dir / "sitecustomize.py").write_text(
        f"open({str(marker)!r}, 'w').write('sitecustomize')\n", encoding="utf-8"
    )
    hostile_env = {
        **os.environ,
        "PYTHONPATH": str(poison_dir),
        "PYTHONSTARTUP": str(startup),
        "SERAPH_MCP_SERVE_TOKEN": "ambient_secret_should_be_scrubbed",
    }

    token_file = tmp_path / "managed-token.json"
    write_res = subprocess.run(
        [
            "bash",
            str(MANAGE_SH),
            "-e",
            "dev",
            "mcp-serve",
            "write-token-file",
            "--path",
            str(token_file),
            "--scopes",
            "memory:read,tasks:read",
        ],
        input=SAMPLE_TOKEN + "\n",
        capture_output=True,
        text=True,
        check=False,
        env=hostile_env,
        cwd=str(REPO_ROOT),
    )
    assert write_res.returncode == 0, write_res.stderr
    assert SAMPLE_TOKEN not in write_res.stdout
    assert SAMPLE_TOKEN not in write_res.stderr
    assert not marker.exists()

    config_res = subprocess.run(
        [
            "bash",
            str(MANAGE_SH),
            "-e",
            "dev",
            "mcp-serve",
            "config",
            "--client",
            "codex",
            "--transport",
            "stdio",
            "--token-file",
            str(token_file),
        ],
        capture_output=True,
        text=True,
        check=False,
        env=hostile_env,
        cwd=str(REPO_ROOT),
    )
    assert config_res.returncode == 0, config_res.stderr
    assert SAMPLE_TOKEN not in config_res.stdout
    assert not marker.exists()
    parsed = tomllib.loads(config_res.stdout)
    assert parsed["mcp_servers"]["seraph"]["args"][:4] == [
        "-e",
        "dev",
        "mcp-serve",
        "stdio",
    ]

    refused_res = subprocess.run(
        [
            "bash",
            str(MANAGE_SH),
            "-e",
            "dev",
            "mcp-serve",
            "config",
            "--token",
            SAMPLE_TOKEN,
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(REPO_ROOT),
    )
    assert refused_res.returncode != 0
    assert SAMPLE_TOKEN not in refused_res.stdout
    assert SAMPLE_TOKEN not in refused_res.stderr


def test_docs_refresh_wording_matches_in_place_session_update() -> None:
    text = GUIDE_DOC.read_text(encoding="utf-8")
    section = text.split("{#external-mcp-clients-seraph-mcp-serve}", 1)[1]
    assert "updates that `OperatorSession` row in place" in section
    assert "in-place refresh keeps" in section
    assert "mcp_serve_owner_unavailable" in section
    assert "O_CREAT | O_EXCL | O_NOFOLLOW" in section
    assert "--allow-tailscale-url" in section


def test_stdio_wire_initialize_and_tools_list_when_binary_built(tmp_path: Path) -> None:
    binary = _find_mcp_serve_binary()
    if binary is None:
        pytest.skip("seraph-mcp-serve binary is not built in seraph-rs/target/{release,debug}")

    with _load_helper() as helper:
        token_file = helper.write_token_file(
            tmp_path / "stdio-token.json",
            list(helper.McpScope),
            SAMPLE_TOKEN,
        )
    wire_requests = "\n".join(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        ]
    ) + "\n"
    clean_env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "LANG": "C.UTF-8",
    }
    res = subprocess.run(
        [
            str(binary),
            "--transport",
            "stdio",
            "--backend-url",
            "http://127.0.0.1:8004",
            "--token-file",
            str(token_file),
        ],
        input=wire_requests,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
        env=clean_env,
        cwd=str(tmp_path),
    )
    assert res.returncode == 0, res.stderr
    lines = [line for line in res.stdout.splitlines() if line.strip()]
    assert len(lines) == 2, (res.stdout, res.stderr)
    init_resp = json.loads(lines[0])
    tools_resp = json.loads(lines[1])
    assert init_resp["id"] == 1
    assert init_resp["result"]["serverInfo"]["name"] == "seraph-mcp-serve"
    assert tools_resp["id"] == 2
    tool_names = {tool["name"] for tool in tools_resp["result"]["tools"]}
    assert tool_names == EXPECTED_TOOLS

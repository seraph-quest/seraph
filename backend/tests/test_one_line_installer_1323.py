"""Offline deterministic tests for issue #1323 local installer extensions.

Covers:
- Temp-root fresh ``--install`` with mocked ``uv`` / ``node`` / ``npm`` stubs (zero network)
- Missing prerequisite failures (``uv``, ``node``, ``npm``) and unsupported Node.js versions
- ``--skip-node-check`` for backend-only headless installs
- ``.env`` non-overwrite guarantee + ``--yes-overwrite-env`` atomic ``0600`` write
- Zero secret leakage on stdout/stderr (sentinel secret in existing ``.env.dev``)
- ``--upgrade`` online-safe SQLite backup created before sync
- ``--uninstall`` preserves workspace DB & ``.env.dev``
- ``--install-launchd`` / ``--uninstall-launchd`` via ``--launchd-dir`` (valid XML via
  ``plistlib.loads``, XML escaping, loopback ``127.0.0.1`` only, zero secrets inside plist,
  ``--dry-run`` writes nothing, preserves workspace & ``.env.dev``)
- Symlink rejection across workspace, env, venv, launchd dir, launchd plist, and logs dir
- Clean ADR-035 ``env.dev.example`` defaults with zero OpenRouter references
"""

from __future__ import annotations

import os
from pathlib import Path
import plistlib
import shlex
import shutil
import sqlite3
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
INSTALLER_SRC = REPO_ROOT / "scripts" / "install_local.sh"
ENV_TEMPLATE_SRC = REPO_ROOT / "env.dev.example"


def _write_exec(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def _stage_repo_and_bin(
    tmp_path: Path,
    *,
    repo_name: str = "repo",
    include_uv: bool = True,
    node_version: str | None = "v24.13.1",
    include_npm: bool = True,
) -> tuple[Path, Path, Path, Path, Path, Path, dict[str, str]]:
    repo = tmp_path / repo_name
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    (repo / "backend").mkdir(parents=True, exist_ok=True)
    installer = repo / "scripts" / "install_local.sh"
    shutil.copyfile(INSTALLER_SRC, installer)
    os.chmod(installer, 0o755)
    shutil.copyfile(ENV_TEMPLATE_SRC, repo / "env.dev.example")
    (repo / "backend" / "pyproject.toml").write_text('[project]\nname = "seraph-test"\n', encoding="utf-8")
    (repo / "backend" / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    _write_exec(repo / "manage.sh", "#!/usr/bin/env bash\nexit 0\n")

    fake_bin = tmp_path / "fake-bin"
    if fake_bin.exists():
        shutil.rmtree(fake_bin)
    fake_bin.mkdir()
    (fake_bin / "python3").symlink_to(sys.executable)

    uv_log = tmp_path / "uv.log"
    if include_uv:
        _write_exec(
            fake_bin / "uv",
            (
                "#!/usr/bin/env bash\n"
                f"printf 'VENV=%s ARGS=%s\\n' \"${{UV_PROJECT_ENVIRONMENT:-}}\" \"$*\" >> {shlex.quote(str(uv_log))}\n"
            ),
        )
    if node_version is not None:
        _write_exec(
            fake_bin / "node",
            f"#!/usr/bin/env bash\nprintf '%s\\n' {shlex.quote(node_version)}\n",
        )
    if include_npm:
        _write_exec(
            fake_bin / "npm",
            "#!/usr/bin/env bash\nprintf '11.8.0\\n'\n",
        )

    workspace = tmp_path / "workspace"
    env_file = tmp_path / "config" / ".env.dev"
    launchd_dir = tmp_path / "launch-agents"
    env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "LC_ALL": "C",
    }
    return repo, installer, workspace, env_file, launchd_dir, uv_log, env


def _run(installer: Path, args: list[str], *, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(installer), *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_fresh_install_env_overwrite_secret_non_leak_upgrade_backup_and_uninstall(tmp_path: Path) -> None:
    repo, installer, workspace, env_file, _launchd_dir, uv_log, env = _stage_repo_and_bin(tmp_path)
    venv_dir = tmp_path / "venv"

    # 1. Fresh --install creates workspace (0700), .env.dev (0600), and calls uv sync --locked.
    res = _run(
        installer,
        [
            "--install",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(env_file),
            "--venv-dir",
            str(venv_dir),
        ],
        cwd=tmp_path,
        env=env,
    )
    assert res.returncode == 0, res.stderr
    assert (workspace.stat().st_mode & 0o777) == 0o700
    assert (env_file.stat().st_mode & 0o777) == 0o600
    assert env_file.read_bytes() == ENV_TEMPLATE_SRC.read_bytes()
    assert f"VENV={venv_dir}" in uv_log.read_text(encoding="utf-8")
    assert "sync --locked" in uv_log.read_text(encoding="utf-8")

    # 2. Seed sentinel secret; default --install preserves it and leaks zero bytes.
    sentinel = "SERAPH_INSTALLER_1323_SENTINEL_884422"
    env_file.write_text(f"NEAR_API_KEY={sentinel}\n", encoding="utf-8")
    os.chmod(env_file, 0o600)
    r_preserve = _run(
        installer,
        [
            "--install",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(env_file),
            "--venv-dir",
            str(venv_dir),
        ],
        cwd=tmp_path,
        env=env,
    )
    assert r_preserve.returncode == 0, r_preserve.stderr
    assert sentinel in env_file.read_text(encoding="utf-8")
    assert sentinel not in r_preserve.stdout
    assert sentinel not in r_preserve.stderr

    # 3. Create live WAL SQLite DB and verify --upgrade backs it up online-safely BEFORE uv sync.
    db_path = workspace / "seraph.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, text TEXT)")
        conn.execute("INSERT INTO notes (text) VALUES ('operator-record')")
        conn.commit()
    finally:
        conn.close()

    uv_check_marker = tmp_path / "backup-existed-before-sync"
    _write_exec(
        tmp_path / "fake-bin" / "uv",
        (
            "#!/usr/bin/env bash\n"
            f"if ls {shlex.quote(str(workspace))}/backups/pre-upgrade-*/seraph.db >/dev/null 2>&1; then\n"
            f"  printf 'ok\\n' > {shlex.quote(str(uv_check_marker))}\n"
            "fi\n"
        ),
    )
    r_upgrade = _run(
        installer,
        [
            "--upgrade",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(env_file),
            "--venv-dir",
            str(venv_dir),
        ],
        cwd=tmp_path,
        env=env,
    )
    assert r_upgrade.returncode == 0, r_upgrade.stderr
    assert uv_check_marker.is_file(), "pre-upgrade SQLite backup must complete before uv sync"
    assert sentinel not in r_upgrade.stdout and sentinel not in r_upgrade.stderr
    backups = sorted((workspace / "backups").glob("pre-upgrade-*"))
    assert len(backups) == 1
    bconn = sqlite3.connect(str(backups[0] / "seraph.db"))
    try:
        assert bconn.execute("SELECT text FROM notes").fetchall() == [("operator-record",)]
    finally:
        bconn.close()

    # 4. --yes-overwrite-env atomically replaces env file with mode 0600.
    r_overwrite = _run(
        installer,
        [
            "--install",
            "--yes-overwrite-env",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(env_file),
            "--venv-dir",
            str(venv_dir),
        ],
        cwd=tmp_path,
        env=env,
    )
    assert r_overwrite.returncode == 0, r_overwrite.stderr
    assert (env_file.stat().st_mode & 0o777) == 0o600
    assert env_file.read_bytes() == ENV_TEMPLATE_SRC.read_bytes()
    assert sentinel not in r_overwrite.stdout and sentinel not in r_overwrite.stderr

    # 5. --uninstall removes venv/logs while strictly preserving workspace DB and .env.dev.
    env_file.write_text(f"KEEP_ME={sentinel}\n", encoding="utf-8")
    venv_dir.mkdir(parents=True, exist_ok=True)
    (repo / "logs").mkdir(parents=True, exist_ok=True)
    r_uninstall = _run(
        installer,
        [
            "--uninstall",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(env_file),
            "--venv-dir",
            str(venv_dir),
        ],
        cwd=tmp_path,
        env=env,
    )
    assert r_uninstall.returncode == 0, r_uninstall.stderr
    assert not venv_dir.exists()
    assert not (repo / "logs").exists()
    assert db_path.is_file()
    assert sentinel in env_file.read_text(encoding="utf-8")
    assert sentinel not in r_uninstall.stdout and sentinel not in r_uninstall.stderr


@pytest.mark.parametrize(
    "include_uv,node_version,include_npm,expected_fragment",
    [
        (False, "v24.13.1", True, "Missing prerequisite: uv"),
        (True, None, True, "Missing prerequisite: node"),
        (True, "v18.20.0", True, "Unsupported Node.js version: v18.20.0"),
        (True, "v20.18.9", True, "Unsupported Node.js version: v20.18.9"),
        (True, "v21.7.0", True, "Unsupported Node.js version: v21.7.0"),
        (True, "v22.11.0", True, "Unsupported Node.js version: v22.11.0"),
        (True, "v23.5.0", True, "Unsupported Node.js version: v23.5.0"),
        (True, "v24.0.0-rc.1", True, "Unsupported Node.js version: v24.0.0-rc.1"),
        (True, "v24.0.0 extra", True, "Unsupported Node.js version: v24.0.0 extra"),
        (True, "v99999999999999999999.0.0", True, "Unsupported Node.js version: v99999999999999999999.0.0"),
        (True, "", True, "Failed to determine Node.js version"),
        (True, "v24.13.1", False, "Missing prerequisite: npm"),
    ],
)
def test_prerequisite_failures_fail_closed(
    tmp_path: Path,
    include_uv: bool,
    node_version: str | None,
    include_npm: bool,
    expected_fragment: str,
) -> None:
    repo, installer, workspace, env_file, _launchd_dir, uv_log, env = _stage_repo_and_bin(
        tmp_path,
        include_uv=include_uv,
        node_version=node_version,
        include_npm=include_npm,
    )
    res = _run(
        installer,
        [
            "--install",
            "--dry-run",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(env_file),
        ],
        cwd=tmp_path,
        env=env,
    )
    assert res.returncode != 0
    assert expected_fragment in res.stderr
    assert not uv_log.exists()


def test_prerequisite_rejects_failing_node_that_prints_stdout(tmp_path: Path) -> None:
    repo, installer, workspace, env_file, _launchd_dir, uv_log, env = _stage_repo_and_bin(tmp_path)
    _write_exec(
        tmp_path / "fake-bin" / "node",
        "#!/usr/bin/env bash\nprintf 'v24.13.1\\n'\nexit 1\n",
    )
    res = _run(
        installer,
        [
            "--install",
            "--dry-run",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(env_file),
        ],
        cwd=tmp_path,
        env=env,
    )
    assert res.returncode != 0
    assert "Failed to determine Node.js version" in res.stderr
    assert not uv_log.exists()


@pytest.mark.parametrize("node_version", ["v20.19.0", "v22.12.0", "v24.0.0", "v25.8.1", "v24.13.1\r"])
def test_supported_node_versions_and_skip_node_check(tmp_path: Path, node_version: str) -> None:
    repo, installer, workspace, env_file, _launchd_dir, _uv_log, env = _stage_repo_and_bin(
        tmp_path,
        node_version=node_version,
    )
    res = _run(
        installer,
        [
            "--install",
            "--dry-run",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(env_file),
        ],
        cwd=tmp_path,
        env=env,
    )
    assert res.returncode == 0, res.stderr

    # Headless --skip-node-check passes even when both node and npm are absent.
    repo2, installer2, ws2, env2, _ld2, _uv2, child_env2 = _stage_repo_and_bin(
        tmp_path / "headless",
        node_version=None,
        include_npm=False,
    )
    r_skip = _run(
        installer2,
        [
            "--install",
            "--dry-run",
            "--skip-node-check",
            "--repo-dir",
            str(repo2),
            "--workspace-dir",
            str(ws2),
            "--env-file",
            str(env2),
        ],
        cwd=tmp_path,
        env=child_env2,
    )
    assert r_skip.returncode == 0, r_skip.stderr


def test_launchd_install_dry_run_xml_escaping_loopback_no_secrets_and_uninstall(tmp_path: Path) -> None:
    # Include XML-special characters and spaces in repo path to verify strict escaping.
    repo, installer, workspace, _custom_env_file, launchd_dir, _uv_log, env = _stage_repo_and_bin(
        tmp_path,
        repo_name="seraph & <dev> 'repo'",
    )
    secret_sentinel = "SUPER_SECRET_PLIST_SENTINEL_559911"
    default_env_file = repo / ".env.dev"
    default_env_file.write_text(f"NEAR_API_KEY={secret_sentinel}\n", encoding="utf-8")
    os.chmod(default_env_file, 0o600)
    env_with_secret = {**env, "NEAR_API_KEY": secret_sentinel, "OPENROUTER_API_KEY": secret_sentinel}

    workspace.mkdir(parents=True)
    db_path = workspace / "seraph.db"
    db_path.write_bytes(b"db-bytes")

    plist_path = launchd_dir / "quest.seraph.local.plist"

    # 0. Non-default --env-file is refused on --install-launchd.
    r_bad_env = _run(
        installer,
        [
            "--install-launchd",
            "--dry-run",
            "--repo-dir",
            str(repo),
            "--env-file",
            str(tmp_path / "non-default.env"),
            "--launchd-dir",
            str(launchd_dir),
        ],
        cwd=tmp_path,
        env=env_with_secret,
    )
    assert r_bad_env.returncode != 0
    assert "non-default --env-file" in r_bad_env.stderr

    # 1. --dry-run prints target path and writes nothing.
    r_dry = _run(
        installer,
        [
            "--install-launchd",
            "--dry-run",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(default_env_file),
            "--launchd-dir",
            str(launchd_dir),
        ],
        cwd=tmp_path,
        env=env_with_secret,
    )
    assert r_dry.returncode == 0, r_dry.stderr
    assert str(plist_path) in r_dry.stdout
    assert "127.0.0.1" in r_dry.stdout
    assert not plist_path.exists()
    assert not launchd_dir.exists()
    assert not (repo / "logs").exists()
    assert secret_sentinel not in r_dry.stdout and secret_sentinel not in r_dry.stderr

    # 2. Real --install-launchd with --launchd-dir creates valid XML plist, mode 0600, zero secrets.
    r_inst = _run(
        installer,
        [
            "--install-launchd",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--launchd-dir",
            str(launchd_dir),
        ],
        cwd=tmp_path,
        env=env_with_secret,
    )
    assert r_inst.returncode == 0, r_inst.stderr
    assert plist_path.is_file()
    assert (plist_path.stat().st_mode & 0o777) == 0o600
    assert "Skipped launchctl load because --launchd-dir was overridden" in r_inst.stdout

    raw_bytes = plist_path.read_bytes()
    raw_text = raw_bytes.decode("utf-8")
    assert secret_sentinel not in raw_text
    assert "NEAR_API_KEY" not in raw_text
    assert "OPENROUTER_API_KEY" not in raw_text
    assert "&amp;" in raw_text and "&lt;dev&gt;" in raw_text

    parsed = plistlib.loads(raw_bytes)
    assert parsed["Label"] == "quest.seraph.local"
    assert parsed["WorkingDirectory"] == str(repo.resolve())
    assert parsed["ProgramArguments"] == [
        "/bin/bash",
        str(repo.resolve() / "manage.sh"),
        "-e",
        "dev",
        "local",
        "run",
    ]
    assert parsed["EnvironmentVariables"]["BACKEND_BIND_HOST"] == "127.0.0.1"
    assert parsed["EnvironmentVariables"]["LOCAL_WORKSPACE_DIR"] == str(workspace.resolve())
    plist_path_entries = parsed["EnvironmentVariables"]["PATH"].split(":")
    assert f"{tmp_path}/.local/bin" in plist_path_entries
    assert f"{tmp_path}/.cargo/bin" in plist_path_entries
    assert set(parsed["EnvironmentVariables"]) == {"BACKEND_BIND_HOST", "PATH", "LOCAL_WORKSPACE_DIR"}
    assert parsed["RunAtLoad"] is True
    assert parsed["KeepAlive"] == {"SuccessfulExit": False}

    # 2b. Default (omitted) --workspace-dir emits absolute <repo>/docker-data/dev/backend/data.
    r_def_ws = _run(
        installer,
        ["--install-launchd", "--repo-dir", str(repo), "--launchd-dir", str(launchd_dir)],
        cwd=tmp_path,
        env=env_with_secret,
    )
    assert r_def_ws.returncode == 0, r_def_ws.stderr
    parsed_def_ws = plistlib.loads(plist_path.read_bytes())
    assert parsed_def_ws["EnvironmentVariables"]["LOCAL_WORKSPACE_DIR"] == str(
        repo.resolve() / "docker-data" / "dev" / "backend" / "data"
    )

    # 2c. Relative --workspace-dir resolves to an absolute LOCAL_WORKSPACE_DIR.
    r_rel_ws = _run(
        installer,
        [
            "--install-launchd",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            "rel-ws",
            "--launchd-dir",
            str(launchd_dir),
        ],
        cwd=tmp_path,
        env=env_with_secret,
    )
    assert r_rel_ws.returncode == 0, r_rel_ws.stderr
    parsed_rel_ws = plistlib.loads(plist_path.read_bytes())
    assert parsed_rel_ws["EnvironmentVariables"]["LOCAL_WORKSPACE_DIR"] == str((tmp_path / "rel-ws").resolve())

    # 3. --uninstall-launchd --dry-run keeps plist intact.
    r_un_dry = _run(
        installer,
        [
            "--uninstall-launchd",
            "--dry-run",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(default_env_file),
            "--launchd-dir",
            str(launchd_dir),
        ],
        cwd=tmp_path,
        env=env_with_secret,
    )
    assert r_un_dry.returncode == 0, r_un_dry.stderr
    assert plist_path.is_file()

    # 4. --uninstall-launchd removes plist while preserving workspace DB and .env.dev.
    r_un = _run(
        installer,
        [
            "--uninstall-launchd",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(default_env_file),
            "--launchd-dir",
            str(launchd_dir),
        ],
        cwd=tmp_path,
        env=env_with_secret,
    )
    assert r_un.returncode == 0, r_un.stderr
    assert not plist_path.exists()
    assert db_path.is_file()
    assert secret_sentinel in default_env_file.read_text(encoding="utf-8")
    assert secret_sentinel not in r_un.stdout and secret_sentinel not in r_un.stderr


def test_launchd_and_install_symlink_rejections(tmp_path: Path) -> None:
    repo, installer, workspace, env_file, _launchd_dir, _uv_log, env = _stage_repo_and_bin(tmp_path)
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    outside_plist = outside_dir / "target.plist"
    outside_plist.write_text("keep", encoding="utf-8")

    # Symlinked launchd dir rejected on both install and uninstall.
    sym_launchd = tmp_path / "sym-launchd"
    sym_launchd.symlink_to(outside_dir)
    for mode in ("--install-launchd", "--uninstall-launchd"):
        res = _run(
            installer,
            [mode, "--repo-dir", str(repo), "--launchd-dir", str(sym_launchd)],
            cwd=tmp_path,
            env=env,
        )
        assert res.returncode != 0
        assert "symlink" in res.stderr.lower()

    # Symlinked plist rejected on both install and uninstall without touching target.
    real_launchd = tmp_path / "real-launchd"
    real_launchd.mkdir()
    (real_launchd / "quest.seraph.local.plist").symlink_to(outside_plist)
    for mode in ("--install-launchd", "--uninstall-launchd"):
        res = _run(
            installer,
            [mode, "--repo-dir", str(repo), "--launchd-dir", str(real_launchd)],
            cwd=tmp_path,
            env=env,
        )
        assert res.returncode != 0
        assert "symlink" in res.stderr.lower()
    assert outside_plist.read_text(encoding="utf-8") == "keep"

    # Symlinked logs dir rejected on --install-launchd.
    (repo / "logs").symlink_to(outside_dir)
    fresh_launchd = tmp_path / "fresh-launchd"
    r_logs = _run(
        installer,
        ["--install-launchd", "--repo-dir", str(repo), "--launchd-dir", str(fresh_launchd)],
        cwd=tmp_path,
        env=env,
    )
    assert r_logs.returncode != 0
    assert "symlink" in r_logs.stderr.lower()
    (repo / "logs").unlink()

    # Symlinked env file rejected on --install.
    sym_env = tmp_path / "sym.env"
    sym_env.symlink_to(tmp_path / "nonexistent.env")
    r_env = _run(
        installer,
        [
            "--install",
            "--yes-overwrite-env",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(sym_env),
        ],
        cwd=tmp_path,
        env=env,
    )
    assert r_env.returncode != 0
    assert "symlink" in r_env.stderr.lower()
    assert not env_file.exists()


def test_env_dev_example_has_zero_openrouter_references() -> None:
    content = ENV_TEMPLATE_SRC.read_text(encoding="utf-8")
    kv = {
        line.split("=", 1)[0].strip(): line.split("=", 1)[1].strip()
        for line in content.splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    assert "openrouter" not in content.lower()
    assert "LLM_API_BASE" not in kv
    assert "DEFAULT_MODEL" not in kv
    assert "OPENROUTER_API_KEY" not in kv
    for fallback_key in ("FALLBACK_MODEL", "FALLBACK_MODELS", "FALLBACK_LLM_API_KEY", "FALLBACK_LLM_API_BASE"):
        assert kv.get(fallback_key, "") == "", f"{fallback_key} must remain empty"
    assert "OPERATOR_AUTH_LOCAL_NO_LOGIN=false" in content
    assert "VITE_API_URL=http://localhost:8004" in content
    assert "VITE_WS_URL=ws://localhost:8004/ws/chat" in content

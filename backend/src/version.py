"""Single-source release version helpers for the Seraph backend."""

from __future__ import annotations

from importlib import metadata
from pathlib import Path
import re
import tomllib

_SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


def _read_version_file(version_file: Path) -> str | None:
    if not version_file.is_file():
        return None
    raw = version_file.read_text(encoding="utf-8").strip()
    if not _SEMVER_RE.fullmatch(raw):
        raise ValueError(f"Malformed VERSION file at {version_file}: {raw!r}")
    return raw


def _read_pyproject_version(pyproject_file: Path) -> str | None:
    if not pyproject_file.is_file():
        return None
    data = tomllib.loads(pyproject_file.read_text(encoding="utf-8"))
    version = data.get("project", {}).get("version")
    if isinstance(version, str) and _SEMVER_RE.fullmatch(version):
        return version
    raise ValueError(f"Malformed [project].version in {pyproject_file}: {version!r}")


def resolve_seraph_version(
    *,
    repo_root: Path | None = None,
    backend_root: Path | None = None,
) -> str:
    """Resolve the canonical Seraph version from VERSION, backend/pyproject.toml, or package metadata."""
    resolved_backend = backend_root if backend_root is not None else Path(__file__).resolve().parents[1]
    resolved_repo = repo_root if repo_root is not None else resolved_backend.parent

    repo_version = _read_version_file(resolved_repo / "VERSION")
    if repo_version is not None:
        return repo_version

    pyproject_version = _read_pyproject_version(resolved_backend / "pyproject.toml")
    if pyproject_version is not None:
        return pyproject_version

    return metadata.version("backend")


SERAPH_VERSION: str = resolve_seraph_version()
SERAPH_RELEASE_TAG: str = f"v{SERAPH_VERSION}"
SERAPH_BUILD_ID: str = f"SERAPH_PRIME_{SERAPH_RELEASE_TAG}"

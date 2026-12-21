"""SKILL.md loader — parses markdown files with YAML frontmatter into Skill objects."""

import errno
import hashlib
import logging
import os
from pathlib import Path
import stat
from dataclasses import dataclass, field

import yaml

logger = logging.getLogger(__name__)

MAX_SKILL_FILE_BYTES = 256 * 1024


@dataclass
class Skill:
    name: str
    description: str
    instructions: str  # markdown body
    requires_tools: list[str] = field(default_factory=list)
    user_invocable: bool = False
    enabled: bool = True
    file_path: str = ""
    source: str = "legacy"
    extension_id: str | None = None
    content_sha256: str = ""


def _record_skill_error(
    errors: list[dict[str, str]] | None,
    *,
    path: str,
    message: str,
) -> None:
    logger.warning(message)
    if errors is not None:
        errors.append({"file_path": path, "message": message})


def parse_skill_content(
    content: str,
    *,
    path: str = "<draft>",
    errors: list[dict[str, str]] | None = None,
) -> Skill | None:
    """Parse SKILL markdown content. Returns None on validation failure."""
    # Split YAML frontmatter from body
    if not content.startswith("---"):
        _record_skill_error(errors, path=path, message=f"Skill file {path} missing YAML frontmatter")
        return None

    parts = content.split("---", 2)
    if len(parts) < 3:
        _record_skill_error(errors, path=path, message=f"Skill file {path} has malformed frontmatter")
        return None

    frontmatter_str = parts[1].strip()
    body = parts[2].strip()

    try:
        frontmatter = yaml.safe_load(frontmatter_str)
    except yaml.YAMLError as e:
        _record_skill_error(errors, path=path, message=f"Skill file {path} has invalid YAML: {e}")
        return None

    if not isinstance(frontmatter, dict):
        _record_skill_error(errors, path=path, message=f"Skill file {path} frontmatter is not a mapping")
        return None

    # Validate required fields
    name = frontmatter.get("name")
    description = frontmatter.get("description")
    if not name or not isinstance(name, str):
        _record_skill_error(errors, path=path, message=f"Skill file {path} missing required 'name' field")
        return None
    if not description or not isinstance(description, str):
        _record_skill_error(errors, path=path, message=f"Skill file {path} missing required 'description' field")
        return None

    # Optional fields
    requires = frontmatter.get("requires", {})
    requires_tools = requires.get("tools", []) if isinstance(requires, dict) else []
    if not isinstance(requires_tools, list) or not all(isinstance(item, str) for item in requires_tools):
        _record_skill_error(errors, path=path, message=f"Skill file {path} has invalid requires.tools")
        return None
    user_invocable = bool(frontmatter.get("user_invocable", False))
    enabled = bool(frontmatter.get("enabled", True))

    return Skill(
        name=name,
        description=description,
        instructions=body,
        requires_tools=requires_tools if isinstance(requires_tools, list) else [],
        user_invocable=user_invocable,
        enabled=enabled,
        file_path=path,
    )


def _assert_skill_path_within_roots(
    path: str,
    allowed_roots: tuple[str | os.PathLike[str], ...],
) -> None:
    candidate = Path(path)
    if ".." in candidate.parts:
        raise PermissionError("skill_path_outside_root")
    if candidate.is_symlink():
        raise OSError(errno.ELOOP, "skill_symlink_forbidden", path)

    # Check lexical relative path before resolve() so symlinked subdirs cannot hide behind '..'.
    lexical_match_root: Path | None = None
    for raw_root in allowed_roots:
        if not raw_root:
            continue
        root_path = Path(raw_root)
        try:
            lexical_rel = candidate.relative_to(root_path)
            lexical_match_root = root_path
            current = root_path
            for part in lexical_rel.parts:
                current = current / part
                if current.is_symlink():
                    raise OSError(errno.ELOOP, "skill_symlink_forbidden", str(current))
            break
        except ValueError:
            continue

    resolved_candidate = candidate.resolve()
    matched_root: Path | None = None
    for raw_root in allowed_roots:
        if not raw_root:
            continue
        root_resolved = Path(raw_root).resolve()
        try:
            resolved_candidate.relative_to(root_resolved)
            matched_root = root_resolved
            break
        except ValueError:
            continue

    if matched_root is None:
        raise PermissionError("skill_path_outside_root")

    if lexical_match_root is None:
        rel_parts = resolved_candidate.relative_to(matched_root).parts
        current = matched_root
        for part in rel_parts:
            current = current / part
            if current.is_symlink():
                raise OSError(errno.ELOOP, "skill_symlink_forbidden", str(current))


def read_skill_file_safely(
    path: str,
    *,
    max_bytes: int = MAX_SKILL_FILE_BYTES,
    allowed_roots: tuple[str | os.PathLike[str], ...] | None = None,
) -> tuple[str, str]:
    """Read a regular SKILL.md file with O_NOFOLLOW, optional root containment, and a byte cap.

    Returns ``(decoded_utf8_text, sha256_hex_digest)`` computed from the exact bytes read.
    """
    if allowed_roots:
        _assert_skill_path_within_roots(path, allowed_roots)
    elif os.path.islink(path):
        raise OSError(errno.ELOOP, "skill_symlink_forbidden", path)

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, os.O_RDONLY | nofollow)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("skill_not_regular_file")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError("skill_file_too_large")
            chunks.append(chunk)
    finally:
        os.close(fd)

    raw_bytes = b"".join(chunks)
    content = raw_bytes.decode("utf-8")
    digest = hashlib.sha256(raw_bytes).hexdigest()
    return content, digest


def _parse_skill_file(path: str) -> Skill | None:
    """Parse a single SKILL.md file. Returns None on validation failure."""
    try:
        content, digest = read_skill_file_safely(path)
    except (OSError, ValueError, UnicodeDecodeError) as e:
        logger.warning("Failed to read skill file %s: %s", path, e)
        return None

    skill = parse_skill_content(content, path=path)
    if skill is not None:
        skill.content_sha256 = digest
    return skill


_loaded_skills: list[Skill] = []


def scan_skill_paths(
    skill_paths: list[str],
    *,
    allowed_roots: tuple[str | os.PathLike[str], ...] | None = None,
) -> tuple[list[Skill], list[dict[str, str]]]:
    """Parse an explicit set of skill file paths with structured errors."""
    global _loaded_skills
    skills: list[Skill] = []
    errors: list[dict[str, str]] = []

    for path in sorted(skill_paths):
        try:
            content, digest = read_skill_file_safely(path, allowed_roots=allowed_roots)
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            _record_skill_error(errors, path=path, message=f"Failed to read skill file {path}: {exc}")
            continue
        skill = parse_skill_content(content, path=path, errors=errors)
        if skill:
            skill.content_sha256 = digest
            skills.append(skill)
            logger.info("Loaded skill: %s from %s", skill.name, os.path.basename(path))

    _loaded_skills = skills
    return skills, errors


def load_skills(skills_dir: str) -> list[Skill]:
    """Scan directory for *.md files and parse them as skills."""
    skills, _ = scan_skills(skills_dir)
    return skills


def scan_skills(skills_dir: str) -> tuple[list[Skill], list[dict[str, str]]]:
    """Scan directory for *.md files and parse them as skills with structured errors."""
    global _loaded_skills
    skills: list[Skill] = []
    errors: list[dict[str, str]] = []

    if not os.path.isdir(skills_dir):
        logger.info("Skills directory %s does not exist, skipping", skills_dir)
        _loaded_skills = []
        return [], []

    skill_paths = [
        os.path.join(skills_dir, filename)
        for filename in sorted(os.listdir(skills_dir))
        if filename.endswith(".md")
    ]
    return scan_skill_paths(skill_paths)


def reload_skills(skills_dir: str) -> list[Skill]:
    """Force re-scan of the skills directory."""
    return load_skills(skills_dir)


def get_loaded_skills() -> list[Skill]:
    """Return the cached loaded skills."""
    return list(_loaded_skills)

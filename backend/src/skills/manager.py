"""Skill manager — singleton that wraps the loader with runtime state."""

import hashlib
import hmac
import json
import logging
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import uuid

from src.extensions.permissions import evaluate_tool_permissions
from src.extensions.registry import ExtensionRegistry, ExtensionRegistrySnapshot
from src.native_tools.registry import canonical_tool_name
from src.skills.loader import Skill, parse_skill_content, scan_skill_paths

logger = logging.getLogger(__name__)
_CONTROL_CHAR_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]"
)
_PIN_DIGEST_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_MAX_CONFIG_FILE_BYTES = 256 * 1024


class SkillManager:
    def __init__(self) -> None:
        self._skills: list[Skill] = []
        self._load_errors: list[dict[str, str]] = []
        self._skills_dir: str = ""
        self._manifest_roots: list[str] = []
        self._config_path: str = ""
        self._disabled: set[str] = set()
        self._pinned_digests: dict[str, str] = {}
        self._quarantined_skills: dict[str, dict[str, str]] = {}
        self._config_load_error: str | None = None
        self._registry: ExtensionRegistry | None = None

    def init(self, skills_dir: str, *, manifest_roots: list[str] | None = None) -> None:
        """Load skills from disk and restore disabled state from config."""
        self._skills_dir = skills_dir
        self._manifest_roots = list(manifest_roots or [os.path.join(os.path.dirname(skills_dir), "extensions")])
        self._config_path = os.path.join(
            os.path.dirname(skills_dir), "skills-config.json"
        )
        self._registry = ExtensionRegistry(
            manifest_roots=self._manifest_roots,
            skill_dirs=[skills_dir],
            workflow_dirs=[],
            mcp_runtime=None,
        )
        self._load_config()
        self._reload_from_registry()
        self._apply_disabled()
        logger.info(
            "SkillManager initialized: %d skills loaded", len(self._skills)
        )

    def _reload_from_registry(self) -> None:
        if self._config_load_error is not None:
            self._skills = []
            self._quarantined_skills = {}
            self._load_errors = [
                {
                    "file_path": self._config_path,
                    "message": self._config_load_error,
                    "phase": "skills-config-error",
                }
            ]
            logger.warning("Fail-closed reload: %s", self._config_load_error)
            return

        snapshot = self._snapshot()
        contribution_paths: list[str] = []
        contribution_index: dict[str, tuple[str, str | None, int]] = {}
        for contribution in snapshot.list_contributions("skills"):
            resolved_path = contribution.metadata.get("resolved_path")
            path = str(resolved_path) if isinstance(resolved_path, str) and resolved_path else contribution.reference
            normalized_path = os.path.abspath(path)
            contribution_paths.append(path)
            contribution_index[normalized_path] = (
                contribution.source,
                contribution.extension_id,
                int(contribution.metadata.get("manifest_root_index", len(self._manifest_roots))),
            )

        allowed_roots = tuple(
            root for root in (self._skills_dir, *self._manifest_roots) if root
        )
        skills, parse_errors = scan_skill_paths(
            contribution_paths,
            allowed_roots=allowed_roots or None,
        )
        manifest_priority_by_path: dict[str, int] = {}
        for skill in skills:
            source, extension_id, manifest_root_index = contribution_index.get(
                os.path.abspath(skill.file_path),
                ("legacy", None, len(self._manifest_roots)),
            )
            skill.source = source
            skill.extension_id = extension_id
            manifest_priority_by_path[os.path.abspath(skill.file_path)] = manifest_root_index

        load_errors = [
            {
                "file_path": error.source,
                "message": error.message,
                "phase": error.phase,
            }
            for error in snapshot.load_errors
            if self._error_affects_skills(error.source, error.phase)
        ]
        for error in parse_errors:
            path = str(error.get("file_path") or "")
            source = contribution_index.get(
                os.path.abspath(path),
                ("legacy", None, len(self._manifest_roots)),
            )[0]
            load_errors.append(
                {
                    "file_path": path,
                    "message": str(error.get("message") or "skill parse error"),
                    "phase": "manifest-skills" if source == "manifest" else "legacy-skills",
                }
            )

        deduped_skills: list[Skill] = []
        by_name: dict[str, Skill] = {}
        for skill in sorted(
            skills,
            key=lambda item: (
                0 if item.source == "manifest" else 1,
                manifest_priority_by_path.get(os.path.abspath(item.file_path), len(self._manifest_roots)),
                item.file_path,
            ),
        ):
            existing = by_name.get(skill.name)
            if existing is not None:
                load_errors.append(
                    {
                        "file_path": skill.file_path,
                        "message": (
                            f"Duplicate skill name '{skill.name}' from {skill.file_path}; "
                            f"keeping {existing.file_path}"
                        ),
                        "phase": "duplicate-skill-name",
                    }
                )
                continue
            by_name[skill.name] = skill
            deduped_skills.append(skill)

        verified_skills: list[Skill] = []
        quarantined_skills: dict[str, dict[str, str]] = {}
        for skill in deduped_skills:
            pinned = self._pinned_digests.get(skill.name)
            if pinned is not None:
                actual = str(skill.content_sha256 or "").lower()
                expected = pinned.lower()
                if not actual or not hmac.compare_digest(actual, expected):
                    diag = {
                        "file_path": skill.file_path,
                        "message": (
                            f"Pinned skill '{skill.name}' failed SHA-256 verification and was quarantined"
                        ),
                        "phase": "skill-digest-mismatch",
                        "skill_name": skill.name,
                        "expected_digest": expected,
                        "actual_digest": actual,
                    }
                    load_errors.append(diag)
                    quarantined_skills[skill.name] = diag
                    logger.warning(
                        "Quarantined skill %s (%s): pinned digest mismatch (expected=%s actual=%s)",
                        skill.name,
                        skill.file_path,
                        expected,
                        actual or "<missing>",
                    )
                    continue
            verified_skills.append(skill)

        self._skills = verified_skills
        self._load_errors = load_errors
        self._quarantined_skills = quarantined_skills

    def _snapshot(self) -> ExtensionRegistrySnapshot:
        if self._registry is None:
            self._registry = ExtensionRegistry(
                manifest_roots=self._manifest_roots,
                skill_dirs=[self._skills_dir] if self._skills_dir else [],
                workflow_dirs=[],
                mcp_runtime=None,
            )
        return self._registry.snapshot()

    def _error_affects_skills(self, source: str, phase: str) -> bool:
        if phase == "legacy-skills":
            return True
        if phase not in {"manifest", "compatibility", "layout"}:
            return False
        package_root = source
        if os.path.basename(source) in {"manifest.yaml", "manifest.yml"}:
            package_root = os.path.dirname(source)
        return os.path.isdir(os.path.join(package_root, "skills"))

    def _load_config(self) -> None:
        """Load disabled skill names and pinned digests from config file (fail-closed on error)."""
        if not self._config_path:
            self._disabled = set()
            self._pinned_digests = {}
            self._config_load_error = None
            return
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self._config_path, os.O_RDONLY | nofollow)
        except FileNotFoundError:
            self._disabled = set()
            self._pinned_digests = {}
            self._config_load_error = None
            return
        except OSError as e:
            self._config_load_error = f"Failed to load skills config: {e}"
            logger.warning("%s", self._config_load_error)
            return
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                self._config_load_error = f"Skills config is not a regular file: {self._config_path}"
                logger.warning("%s", self._config_load_error)
                return
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(fd, 8192)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_CONFIG_FILE_BYTES:
                    self._config_load_error = f"Skills config exceeds max size: {self._config_path}"
                    logger.warning("%s", self._config_load_error)
                    return
                chunks.append(chunk)
            data = json.loads(b"".join(chunks).decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
            self._config_load_error = f"Failed to load skills config: {e}"
            logger.warning("%s", self._config_load_error)
            return
        finally:
            os.close(fd)

        if not isinstance(data, dict):
            self._config_load_error = "Skills config root must be a JSON object"
            logger.warning("%s", self._config_load_error)
            return
        raw_disabled = data.get("disabled", [])
        if not isinstance(raw_disabled, list) or not all(isinstance(item, str) for item in raw_disabled):
            self._config_load_error = "Skills config 'disabled' must be a list of strings"
            logger.warning("%s", self._config_load_error)
            return
        raw_pins = data.get("pinned_digests", {})
        if not isinstance(raw_pins, dict):
            self._config_load_error = "Skills config 'pinned_digests' must be a mapping"
            logger.warning("%s", self._config_load_error)
            return
        parsed_pins: dict[str, str] = {}
        for skill_name, digest in raw_pins.items():
            if (
                not isinstance(skill_name, str)
                or not skill_name.strip()
                or not isinstance(digest, str)
                or not _PIN_DIGEST_RE.fullmatch(digest.strip())
            ):
                self._config_load_error = (
                    f"Skills config has malformed pinned_digests entry for {skill_name!r}"
                )
                logger.warning("%s", self._config_load_error)
                return
            parsed_pins[skill_name] = digest.strip().lower()
        self._disabled = set(raw_disabled)
        self._pinned_digests = parsed_pins
        self._config_load_error = None

    def _save_config_strict(self) -> None:
        """Atomically persist disabled skills and pinned digests (0o600, O_NOFOLLOW, fsync)."""
        if self._config_load_error is not None:
            raise ValueError("skills_config_unreadable")
        config_path = Path(self._config_path)
        parent = config_path.parent
        config_name = config_path.name
        if parent.is_symlink():
            raise ValueError("skill_symlink_forbidden")
        parent.mkdir(parents=True, exist_ok=True)
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        odir = getattr(os, "O_DIRECTORY", 0)
        dir_fd = os.open(parent, os.O_RDONLY | odir | nofollow)
        try:
            if not stat.S_ISDIR(os.fstat(dir_fd).st_mode):
                raise ValueError("skill_symlink_forbidden")
            payload: dict[str, object] = {"disabled": sorted(self._disabled)}
            if self._pinned_digests:
                payload["pinned_digests"] = dict(sorted(self._pinned_digests.items()))
            encoded = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
            tmp_name = f".{config_name}.{uuid.uuid4().hex}.tmp"
            descriptor = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow,
                0o600,
                dir_fd=dir_fd,
            )
            tmp_created = True
            try:
                os.fchmod(descriptor, 0o600)
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                descriptor = -1
                try:
                    pre_replace = os.lstat(config_name, dir_fd=dir_fd)
                    if stat.S_ISLNK(pre_replace.st_mode):
                        raise ValueError("skill_symlink_forbidden")
                except FileNotFoundError:
                    pass
                os.replace(tmp_name, config_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                tmp_created = False
            except Exception:
                if descriptor >= 0:
                    os.close(descriptor)
                if tmp_created:
                    try:
                        os.unlink(tmp_name, dir_fd=dir_fd)
                    except OSError:
                        pass
                raise
        finally:
            os.close(dir_fd)

    def _save_config(self) -> None:
        """Persist disabled skill names and pinned digests to config file."""
        try:
            self._save_config_strict()
        except (OSError, ValueError) as e:
            logger.warning("Failed to save skills config: %s", e)

    def get_pinned_digest(self, name: str) -> str | None:
        """Return the pinned SHA-256 hex digest for a skill, if any."""
        return self._pinned_digests.get(name)

    def pin_skill_digest(self, name: str, digest: str) -> None:
        """Persist a SHA-256 content pin for an activated skill (fail-closed)."""
        clean_name = str(name or "").strip()
        clean_digest = str(digest or "").strip().lower()
        if not clean_name:
            raise ValueError("skill_pin_name_invalid")
        if not _PIN_DIGEST_RE.fullmatch(clean_digest):
            raise ValueError("skill_pin_digest_invalid")
        had_prior = clean_name in self._pinned_digests
        prior_value = self._pinned_digests.get(clean_name)
        self._pinned_digests[clean_name] = clean_digest
        try:
            self._save_config_strict()
        except Exception:
            if had_prior and prior_value is not None:
                self._pinned_digests[clean_name] = prior_value
            else:
                self._pinned_digests.pop(clean_name, None)
            raise

    def unpin_skill_digest(self, name: str) -> None:
        """Remove a persisted SHA-256 content pin for a skill."""
        clean_name = str(name or "").strip()
        if clean_name not in self._pinned_digests:
            return
        prior_value = self._pinned_digests.pop(clean_name)
        try:
            self._save_config_strict()
        except Exception:
            self._pinned_digests[clean_name] = prior_value
            raise

    def _apply_disabled(self) -> None:
        """Apply disabled state from config to loaded skills."""
        for skill in self._skills:
            if skill.name in self._disabled:
                skill.enabled = False

    def get_active_skills(self, available_tools: list[str]) -> list[Skill]:
        """Return enabled skills whose tool requirements are met."""
        if self._config_load_error is not None:
            return []
        tool_set = {canonical_tool_name(name) for name in available_tools}
        snapshot = self._snapshot()
        extensions_by_id = {extension.id: extension for extension in snapshot.extensions}
        result = []
        for skill in self._skills:
            if not skill.enabled:
                continue
            pinned = self._pinned_digests.get(skill.name)
            if pinned is not None:
                actual = str(skill.content_sha256 or "").lower()
                if not actual or not hmac.compare_digest(actual, pinned.lower()):
                    continue
            permission_profile = evaluate_tool_permissions(
                extensions_by_id.get(skill.extension_id) if skill.extension_id else None,
                tool_names=skill.requires_tools,
            )
            if not permission_profile["ok"]:
                continue
            if skill.requires_tools and not all(
                canonical_tool_name(t) in tool_set for t in skill.requires_tools
            ):
                continue
            result.append(skill)
        return result

    def get_skill(self, name: str) -> Skill | None:
        """Look up a skill by name."""
        for skill in self._skills:
            if skill.name == name:
                return skill
        return None

    def list_skills(self) -> list[dict]:
        """Return all skills as dicts (for API responses)."""
        snapshot = self._snapshot()
        extensions_by_id = {extension.id: extension for extension in snapshot.extensions}
        items: list[dict] = []
        for skill in self._skills:
            permission_profile = evaluate_tool_permissions(
                extensions_by_id.get(skill.extension_id) if skill.extension_id else None,
                tool_names=skill.requires_tools,
            )
            items.append(
                {
                    "name": skill.name,
                    "description": skill.description,
                    "requires_tools": skill.requires_tools,
                    "user_invocable": skill.user_invocable,
                    "enabled": skill.enabled,
                    "file_path": skill.file_path,
                    "source": skill.source,
                    "extension_id": skill.extension_id,
                    "permission_status": permission_profile["status"],
                    "missing_manifest_tools": list(permission_profile["missing_tools"]),
                    "required_execution_boundaries": list(permission_profile["required_execution_boundaries"]),
                    "missing_manifest_execution_boundaries": list(permission_profile["missing_execution_boundaries"]),
                    "requires_network": bool(permission_profile["requires_network"]),
                    "missing_manifest_network": bool(permission_profile["missing_network"]),
                    "risk_level": permission_profile["risk_level"],
                    "approval_behavior": permission_profile["approval_behavior"],
                    "requires_approval": bool(permission_profile["requires_approval"]),
                    "accepts_secret_refs": bool(permission_profile["accepts_secret_refs"]),
                    "pinned_digest": self._pinned_digests.get(skill.name),
                }
            )
        return items

    def enable(self, name: str) -> bool:
        """Enable a skill by name. Returns False if not found."""
        skill = self.get_skill(name)
        if not skill:
            return False
        skill.enabled = True
        self._disabled.discard(name)
        self._save_config()
        return True

    def disable(self, name: str) -> bool:
        """Disable a skill by name. Returns False if not found."""
        skill = self.get_skill(name)
        if not skill:
            return False
        skill.enabled = False
        self._disabled.add(name)
        self._save_config()
        return True

    def reload(self) -> list[dict]:
        """Re-scan skills directory and return updated list."""
        if self._skills_dir:
            self._reload_from_registry()
            self._apply_disabled()
        return self.list_skills()

    def install_skill_atomically(
        self,
        *,
        file_name: str,
        content: str,
        pin_skill_name: str | None = None,
        pin_digest: str | None = None,
    ) -> Path:
        """Atomically write a validated SKILL.md under the canonical skills dir (0o600, O_NOFOLLOW) and reload."""
        raw_name = str(file_name or "").strip()
        windows_path = PureWindowsPath(raw_name)
        if (
            not raw_name
            or raw_name.startswith(".")
            or _CONTROL_CHAR_RE.search(raw_name)
            or "/" in raw_name
            or "\\" in raw_name
            or os.path.isabs(raw_name)
            or windows_path.is_absolute()
            or bool(windows_path.drive)
            or any(part in {".", ".."} for part in windows_path.parts)
            or Path(raw_name).name != raw_name
            or not raw_name.lower().endswith(".md")
            or Path(raw_name).stem.casefold().endswith("review-candidate")
        ):
            raise ValueError("skill_file_name_invalid")

        parse_errors: list[dict[str, str]] = []
        parsed_skill = parse_skill_content(content, path=raw_name, errors=parse_errors)
        if parsed_skill is None:
            raise ValueError(parse_errors[0]["message"] if parse_errors else "skill_schema_invalid")

        encoded = content.encode("utf-8")
        clean_pin_name: str | None = None
        clean_pin_digest: str | None = None
        if pin_skill_name is not None or pin_digest is not None:
            clean_pin_name = str(pin_skill_name or "").strip()
            clean_pin_digest = str(pin_digest or "").strip().lower()
            if not clean_pin_name:
                raise ValueError("skill_pin_name_invalid")
            if parsed_skill.name != clean_pin_name:
                raise ValueError("skill_pin_name_mismatch")
            if not _PIN_DIGEST_RE.fullmatch(clean_pin_digest):
                raise ValueError("skill_pin_digest_invalid")
            actual_digest = hashlib.sha256(encoded).hexdigest()
            if not hmac.compare_digest(actual_digest, clean_pin_digest):
                raise ValueError("skill_pin_digest_mismatch")

        if not self._skills_dir:
            from config.settings import settings
            from src.extensions.registry import default_manifest_roots_for_workspace

            default_skills_dir = os.path.join(settings.workspace_dir, "skills")
            self.init(
                default_skills_dir,
                manifest_roots=default_manifest_roots_for_workspace(settings.workspace_dir),
            )

        skills_dir_path = Path(self._skills_dir)
        if skills_dir_path.is_symlink():
            raise ValueError("skill_symlink_forbidden")
        skills_dir_path.mkdir(parents=True, exist_ok=True)
        resolved_root = skills_dir_path.resolve()
        target_path = skills_dir_path / raw_name
        if target_path.is_symlink():
            raise ValueError("skill_symlink_forbidden")
        try:
            target_path.resolve().relative_to(resolved_root)
        except ValueError as exc:
            raise ValueError("skill_file_name_invalid") from exc

        nofollow = getattr(os, "O_NOFOLLOW", 0)
        odir = getattr(os, "O_DIRECTORY", 0)
        try:
            dir_fd = os.open(skills_dir_path, os.O_RDONLY | odir | nofollow)
        except OSError as exc:
            raise ValueError("skill_symlink_forbidden") from exc

        try:
            if not stat.S_ISDIR(os.fstat(dir_fd).st_mode):
                raise ValueError("skill_symlink_forbidden")

            for sibling in skills_dir_path.iterdir():
                if sibling.name.casefold() == raw_name.casefold() and sibling.name != raw_name:
                    raise ValueError("skill_file_name_collision")

            prior_bytes: bytes | None = None
            prior_mode: int = 0o600
            try:
                existing_stat = os.lstat(raw_name, dir_fd=dir_fd)
            except FileNotFoundError:
                existing_stat = None
            if existing_stat is not None:
                if stat.S_ISLNK(existing_stat.st_mode) or not stat.S_ISREG(existing_stat.st_mode):
                    raise ValueError("skill_symlink_forbidden")
                prior_mode = stat.S_IMODE(existing_stat.st_mode) or 0o600
                prior_fd = os.open(raw_name, os.O_RDONLY | nofollow, dir_fd=dir_fd)
                try:
                    with os.fdopen(prior_fd, "rb") as prior_handle:
                        prior_bytes = prior_handle.read()
                except Exception:
                    raise

            tmp_name = f".{raw_name}.{uuid.uuid4().hex}.tmp"
            descriptor = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow,
                0o600,
                dir_fd=dir_fd,
            )
            tmp_created = True
            try:
                os.fchmod(descriptor, 0o600)
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                descriptor = -1
                try:
                    pre_replace = os.lstat(raw_name, dir_fd=dir_fd)
                    if stat.S_ISLNK(pre_replace.st_mode):
                        raise ValueError("skill_symlink_forbidden")
                except FileNotFoundError:
                    pass
                os.replace(tmp_name, raw_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                tmp_created = False
            except Exception:
                if descriptor >= 0:
                    os.close(descriptor)
                if tmp_created:
                    try:
                        os.unlink(tmp_name, dir_fd=dir_fd)
                    except OSError:
                        pass
                raise

            try:
                verify_fd = os.open(raw_name, os.O_RDONLY | nofollow, dir_fd=dir_fd)
                try:
                    st = os.fstat(verify_fd)
                    if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600:
                        raise ValueError("skill_file_permissions_invalid")
                finally:
                    os.close(verify_fd)
            except Exception:
                self._rollback_skill_in_dir_fd(
                    dir_fd=dir_fd,
                    raw_name=raw_name,
                    prior_bytes=prior_bytes,
                    prior_mode=prior_mode,
                )
                raise
            prior_pin_exists = False
            prior_pin_value: str | None = None
            if clean_pin_name is not None and clean_pin_digest is not None:
                prior_pin_exists = clean_pin_name in self._pinned_digests
                prior_pin_value = self._pinned_digests.get(clean_pin_name)
                try:
                    self.pin_skill_digest(clean_pin_name, clean_pin_digest)
                except Exception:
                    self._rollback_skill_in_dir_fd(
                        dir_fd=dir_fd,
                        raw_name=raw_name,
                        prior_bytes=prior_bytes,
                        prior_mode=prior_mode,
                    )
                    raise
            try:
                self.reload()
            except Exception as exc:
                self._rollback_skill_in_dir_fd(
                    dir_fd=dir_fd,
                    raw_name=raw_name,
                    prior_bytes=prior_bytes,
                    prior_mode=prior_mode,
                )
                if clean_pin_name is not None:
                    try:
                        if prior_pin_exists and prior_pin_value is not None:
                            self.pin_skill_digest(clean_pin_name, prior_pin_value)
                        else:
                            self.unpin_skill_digest(clean_pin_name)
                    except (OSError, ValueError) as pin_exc:
                        logger.error(
                            "Failed to roll back pinned digest for skill %s after reload error: %s",
                            clean_pin_name,
                            pin_exc,
                        )
                        exc.add_note(f"pin_rollback_failed:{clean_pin_name}:{pin_exc}")
                raise
        finally:
            os.close(dir_fd)

        return target_path

    @staticmethod
    def _rollback_skill_in_dir_fd(
        *,
        dir_fd: int,
        raw_name: str,
        prior_bytes: bytes | None,
        prior_mode: int,
    ) -> None:
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        if prior_bytes is None:
            try:
                os.unlink(raw_name, dir_fd=dir_fd)
            except OSError:
                pass
            return
        restore_tmp = f".{raw_name}.{uuid.uuid4().hex}.restore.tmp"
        restore_fd = -1
        try:
            restore_fd = os.open(
                restore_tmp,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow,
                0o600,
                dir_fd=dir_fd,
            )
            os.fchmod(restore_fd, prior_mode & 0o600 or 0o600)
            with os.fdopen(restore_fd, "wb") as handle:
                handle.write(prior_bytes)
                handle.flush()
                os.fsync(handle.fileno())
            restore_fd = -1
            os.replace(restore_tmp, raw_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except OSError:
            if restore_fd >= 0:
                os.close(restore_fd)
            try:
                os.unlink(restore_tmp, dir_fd=dir_fd)
            except OSError:
                pass

    def get_diagnostics(self) -> dict[str, object]:
        return {
            "skills": self.list_skills(),
            "load_errors": list(self._load_errors),
            "loaded_count": len(self._skills),
            "error_count": len(self._load_errors),
            "quarantined_skills": sorted(self._quarantined_skills),
            "config_load_error": self._config_load_error,
        }


skill_manager = SkillManager()

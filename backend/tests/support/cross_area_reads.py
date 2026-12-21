"""Which backend tests read files under ``frontend/`` or ``docs/`` (#1493).

A pull request that changes only ``frontend/`` and ``docs/`` does not run the
16 backend shards in CI. It runs only the backend test files listed in
``tests/cross_area_reads.txt`` (the manifest), because those are the backend
tests such a change can break. This plugin keeps that list exact.

A test file counts as reading ``frontend/`` or ``docs/`` when either holds:

static
    Its source, or a helper module under ``tests/`` that it imports, names such
    a path: a quoted string starting ``frontend/`` or ``docs/`` (optionally
    after ``./`` or ``../``); a quoted ``./`` or ``../`` path ending in one of
    them; a quoted bare ``frontend`` or ``docs`` joined to a path with ``/``,
    ``joinpath``, ``os.path.join`` or ``Path(...)``; or, in an f-string, a
    closing brace followed by ``/docs`` or ``/frontend``. This also covers checks that only test whether a
    file exists, which the runtime check below cannot see.
runtime
    While one of its tests runs (or while its module or class is collected),
    the process opens, lists, walks or globs a path under the checkout's
    ``frontend/`` or ``docs/`` directory, whichever module does it, or starts
    a child process that may read them: one whose working directory is the
    checkout root or under ``frontend/``/``docs/``, or whose arguments (shell
    commands are split into words, ``--opt=value`` at the ``=``) name the
    checkout root, a path under ``frontend/``/``docs/``, or a file in the root
    directory or under the root ``scripts/`` directory (``manage.sh``,
    ``scripts/check_docs_contract.py``). A Python ``sys.addaudithook`` hook
    watches the ``open``, ``os.listdir``, ``os.scandir``, ``os.walk``,
    ``glob.glob``, ``subprocess.Popen``, ``os.system``, ``os.posix_spawn``,
    ``os.spawn`` and ``os.exec`` events.

Untracked build output never appears in a diff and is not counted:
``node_modules``, ``dist``, ``build``, ``.docusaurus`` and ``coverage`` under
either directory (their inputs, such as ``package.json`` and
``package-lock.json``, make CI run everything).

Enforcement, in every backend test run, whatever part of the suite it runs:

* A test whose file reads ``frontend/`` or ``docs/`` at runtime but is not
  listed fails at teardown, naming the first path read. Static readers are
  checked by ``tests/test_cross_area_reads.py``.
* A read that no test can be blamed for (between two tests, for example)
  fails the run at the end, since it may affect every test. pytest's own
  directory listing while it looks for tests is not counted, and neither is
  anything before this plugin is configured (the root conftest's imports).

The other direction, a listed file that no longer reads either directory,
can only be judged over the whole suite, so no test run fails on it. With
``SERAPH_CROSS_AREA_REPORT_DIR`` set, each run writes what it saw there as
JSON; CI's ``cross-area-manifest`` job reads the reports of all 16 shards
after a complete passing run (``scripts/check_cross_area_manifest.py``).

What this cannot see, so a miss shows up as a red ``main`` run (every push
and pull request targeting ``main``, plus any backend pull request to ``develop``,
runs every shard):
a child process started from ``backend/`` that reads ``docs/`` by itself
(``python -m src.x``, ``multiprocessing`` workers), and an existence check
(``Path.exists``, ``os.stat``) made by code outside ``tests/`` on a path the
test's source does not name, and anything done while ``backend/conftest.py``
and the module-level imports of ``tests/conftest.py`` load, before this
plugin installs its hook (a ``src`` module that read ``docs/`` on import).

When the checkout root has neither ``frontend/`` nor ``docs/``, nothing can
read them and the plugin records nothing, saying so on stderr. That is a copy
of the backend on its own, such as the container image, where the backend is
``/app`` and its parent is ``/``. An explicit ``SERAPH_CROSS_AREA_REPO_ROOT``
with neither tree is a usage error instead, so a wrong path cannot switch the
check off.
"""
from __future__ import annotations

import ast
import json
import os
import re
import shlex
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import pytest

AREAS = ("frontend", "docs")
# Untracked build output and installed dependencies (see the module docstring).
IGNORED_SUBDIRS = frozenset({"node_modules", "dist", "build", ".docusaurus", "coverage"})
BACKEND_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REPO_ROOT = BACKEND_ROOT.parent
DEFAULT_MANIFEST = BACKEND_ROOT / "tests" / "cross_area_reads.txt"
# Overrides for this plugin's own meta-tests, which run it in a pytester
# subprocess against a synthetic checkout.
REPO_ROOT_ENV = "SERAPH_CROSS_AREA_REPO_ROOT"
MANIFEST_ENV = "SERAPH_CROSS_AREA_MANIFEST"
# Where to write this run's report (see the module docstring); CI sets it.
REPORT_DIR_ENV = "SERAPH_CROSS_AREA_REPORT_DIR"
UPDATE_HINT = (
    "add it to backend/tests/cross_area_reads.txt (one path per line, sorted), so pull requests that "
    "change only frontend/ or docs/ still run it; see backend/tests/support/cross_area_reads.py"
)

# A string literal that starts with frontend/ or docs/ (optionally ./ or ../),
# capturing the next path component.
_LITERAL_PATH = re.compile(r"""["'](?:\./|(?:\.\./)+)?(frontend|docs)/([^"'/\s]*)""")
# Bare components: a relative path ending in one of them, a join with "/", joinpath,
# os.path.join or Path(...), or an f-string brace followed by a slash and one of them.
_JOINED_PATH = re.compile(
    r"""["'](?:\./|(?:\.\./)+)(?:frontend|docs)["']"""
    r"""|(?:/\s*|(?:joinpath|os\.path\.join|Path)\((?:[^()"'\n]{0,200},\s*)?)["'](?:frontend|docs)["']"""
    r"""|\}/(?:frontend|docs)\b"""
)


def static_reason(source: str) -> str | None:
    """The first frontend/docs path the source names, or None."""
    for match in _LITERAL_PATH.finditer(source):
        if match.group(2) not in IGNORED_SUBDIRS:
            return match.group(0).lstrip("\"'")
    match = _JOINED_PATH.search(source)
    if match:
        return " ".join(match.group(0).split())
    return None


def _local_imports(path: Path, backend_root: Path) -> list[Path]:
    """Helper modules under ``tests/`` that ``path`` imports."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return []
    names: list[str] = []
    package = path.relative_to(backend_root).with_suffix("").parts[:-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parent = package[:len(package) - (node.level - 1)]
                base = ".".join((*parent, base) if base else parent)
            names.append(base)
            names.extend(f"{base}.{alias.name}" for alias in node.names)
    found: list[Path] = []
    for name in names:
        if name != "tests" and not name.startswith("tests."):
            continue
        candidate = backend_root.joinpath(*name.split("."))
        for module in (candidate.with_suffix(".py"), candidate / "__init__.py"):
            if module.is_file():
                found.append(module)
    return found


def _module_facts(module: Path, backend_root: Path,
                  cache: dict[Path, tuple[str | None, list[Path]]]) -> tuple[str | None, list[Path]]:
    if module not in cache:
        try:
            reason = static_reason(module.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            reason = None
        cache[module] = (reason, _local_imports(module, backend_root) if reason is None else [])
    return cache[module]


def static_reader_reason(path: Path, backend_root: Path = BACKEND_ROOT,
                         cache: dict[Path, tuple[str | None, list[Path]]] | None = None) -> str | None:
    """Why ``path`` (or a tests/ helper it imports) statically reads frontend/docs."""
    cache = {} if cache is None else cache
    seen: set[Path] = set()
    pending = [path]
    while pending:
        module = pending.pop()
        if module in seen:
            continue
        seen.add(module)
        reason, imports = _module_facts(module, backend_root, cache)
        if reason is not None:
            where = "" if module == path else f" (in {module.relative_to(backend_root).as_posix()})"
            return f"names {reason}{where}"
        pending.extend(imports)
    return None


def static_readers(backend_root: Path = BACKEND_ROOT) -> dict[str, str]:
    """Every backend test file that statically reads frontend/docs, with the reason."""
    found: dict[str, str] = {}
    cache: dict[Path, tuple[str | None, list[Path]]] = {}
    for path in sorted((backend_root / "tests").rglob("test_*.py")):
        reason = static_reader_reason(path, backend_root, cache)
        if reason is not None:
            found[path.relative_to(backend_root).as_posix()] = reason
    return found


def load_manifest(path: Path = DEFAULT_MANIFEST) -> list[str]:
    """The manifest's entries: one path per line; blank lines and # comments ignored."""
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            entries.append(line)
    return entries


class AreaPaths:
    """Decides whether a path, or a child process, touches frontend/ or docs/."""

    def __init__(self, repo_root: Path) -> None:
        roots = {os.path.normpath(os.path.abspath(repo_root)), os.path.normpath(os.path.realpath(repo_root))}
        self.roots = tuple(sorted(roots))
        self.prefixes = self.roots

    def _relative(self, path: object, cwd: str | None = None) -> tuple[str, str] | None:
        """(root, path relative to it) for a path inside the checkout, else None."""
        if isinstance(path, int) or path is None:
            return None
        try:
            text = os.fsdecode(os.fspath(path))  # type: ignore[arg-type]
        except TypeError:
            return None
        if not text or "\x00" in text:
            return None
        # Most events are absolute paths elsewhere (imports, temporary files):
        # one prefix test settles them.
        if text[0] == os.sep and not text.startswith(self.prefixes):
            return None
        absolute = os.path.normpath(os.path.join(cwd if cwd is not None else os.getcwd(), text))
        for root in self.roots:
            if absolute == root:
                return root, ""
            if absolute.startswith(root + os.sep):
                return root, absolute[len(root) + 1:]
        return None

    def area_path(self, path: object, cwd: str | None = None) -> str | None:
        """The checkout-relative path if ``path`` is under frontend/ or docs/."""
        found = self._relative(path, cwd)
        if found is None:
            return None
        parts = found[1].split(os.sep)
        if parts[0] not in AREAS:
            return None
        if len(parts) > 1 and parts[1] in IGNORED_SUBDIRS:
            return None
        return "/".join(parts)

    @staticmethod
    def _words(args: object) -> list[str]:
        """The child's arguments as strings; a shell string is split into words."""
        if isinstance(args, (str, bytes, os.PathLike)):
            items: list[object] = [args]
        elif isinstance(args, (list, tuple)):
            items = list(args)
        else:
            return []
        words: list[str] = []
        for item in items:
            try:
                text = os.fsdecode(os.fspath(item))  # type: ignore[arg-type]
            except TypeError:
                continue
            split = [text]
            if " " in text:  # a shell command, e.g. the string after "sh -c"
                try:
                    split += shlex.split(text)
                except ValueError:
                    split += text.split()
            for word in split:
                words.append(word)
                # --docs-dir=../docs, and DOCS=../docs in a shell command.
                if "=" in word:
                    words.append(word.split("=", 1)[1])
        return words

    def child_process_reason(self, args: object, cwd: object) -> str | None:
        """Why a child process with these arguments may read frontend/ or docs/."""
        try:
            directory = os.fsdecode(os.fspath(cwd)) if cwd is not None else os.getcwd()  # type: ignore[arg-type]
        except TypeError:
            return None
        directory = os.path.normpath(os.path.join(os.getcwd(), directory))
        where = self._relative(directory)
        if where is not None and (where[1] == "" or where[1].split(os.sep)[0] in AREAS):
            return f"starts a child process in {where[1] or 'the checkout root'}"
        for text in self._words(args):
            if os.sep not in text and text not in (".", ".."):
                continue
            found = self._relative(text, directory)
            if found is None:
                continue
            parts = found[1].split(os.sep) if found[1] else []
            if not parts:
                return "starts a child process on the checkout root"
            if parts[0] in AREAS and not (len(parts) > 1 and parts[1] in IGNORED_SUBDIRS):
                return f"starts a child process on {'/'.join(parts)}"
            if parts[0] == "scripts" or (len(parts) == 1 and os.path.isfile(os.path.join(found[0], parts[0]))):
                return f"starts a child process running {'/'.join(parts)}"
        return None


_LISTING_EVENTS = frozenset({"os.listdir", "os.scandir", "os.walk"})
_FILE_EVENTS = _LISTING_EVENTS | {"open"}
_GLOB_EVENTS = frozenset({"glob.glob", "glob.glob/2"})
# Event name -> (index of the argument list, index of the working directory or None).
_CHILD_EVENTS = {
    "subprocess.Popen": (1, 2),   # executable, args, cwd, env
    "os.system": (0, None),       # command
    "os.posix_spawn": (1, None),  # path, argv, env
    "os.spawn": (2, None),        # mode, path, args, env
    "os.exec": (1, None),         # path, args, env
}
_EVENTS = _FILE_EVENTS | _GLOB_EVENTS | frozenset(_CHILD_EVENTS)
_GLOB_MAGIC = re.compile(r"[*?[]")


@dataclass
class Recorder:
    paths: AreaPaths
    current: str | None = None
    reads: dict[str, str] = field(default_factory=dict)
    unattributed: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    active: bool = True
    # True while pytest walks directories to find tests: its own listing of a
    # docs/ directory is not a test reading it.
    collecting_directory: bool = False

    def note(self, evidence: str) -> None:
        if self.current is None:
            if len(self.unattributed) < 5:
                self.unattributed.append(evidence)
        else:
            self.reads.setdefault(self.current, evidence)

    def on_event(self, event: str, args: tuple) -> None:
        if event in _FILE_EVENTS:
            if self.collecting_directory and event in _LISTING_EVENTS:
                return
            target = args[0] if args else None
            if event in ("os.listdir", "os.scandir") and target is None:
                target = "."
            found = self.paths.area_path(target)
            if found is not None:
                self.note(f"{event} {found}")
        elif event in _GLOB_EVENTS:
            pattern = args[0]
            root_dir = args[2] if event == "glob.glob/2" and len(args) > 2 else None
            prefix = _GLOB_MAGIC.split(os.fsdecode(pattern), maxsplit=1)[0]
            base = os.path.join(os.fsdecode(root_dir), prefix) if root_dir is not None else prefix
            found = self.paths.area_path(base or ".")
            if found is not None:
                self.note(f"{event} {found}")
        else:
            args_index, cwd_index = _CHILD_EVENTS[event]
            reason = self.paths.child_process_reason(
                args[args_index] if len(args) > args_index else None,
                args[cwd_index] if cwd_index is not None and len(args) > cwd_index else None,
            )
            if reason is not None:
                self.note(reason)


_recorder: Recorder | None = None
_hook_installed = False


def _audit(event: str, args: tuple) -> None:
    # Called for every audit event in the process (about 3,000 a second in a
    # typical test file, mostly builtins.id and object.__getattr__): the
    # set lookup comes first so those cost one comparison.
    if event not in _EVENTS:
        return
    recorder = _recorder
    if recorder is None or not recorder.active:
        return
    # An exception raised here would abort the audited operation itself, so it
    # is kept and reported at the end of the run instead.
    try:
        recorder.on_event(event, args)
    except Exception as error:  # noqa: BLE001
        if len(recorder.errors) < 5:
            recorder.errors.append(f"{event}: {type(error).__name__}: {error}")


@dataclass
class _FileState:
    tests: int = 0
    deselected: int = 0
    # A test of the file was skipped or failed, so it may have stopped before its read.
    stopped: bool = False
    failed_unlisted: bool = False


class CrossAreaReads:
    """The pytest plugin object (see the module docstring)."""

    def __init__(self, config: pytest.Config) -> None:
        self.rootpath = Path(config.rootpath)
        repo_root, _ = _repo_root()
        manifest_path = Path(os.environ.get(MANIFEST_ENV) or DEFAULT_MANIFEST)
        self.manifest = frozenset(load_manifest(manifest_path)) if manifest_path.is_file() else frozenset()
        report_dir = os.environ.get(REPORT_DIR_ENV)
        # Resolved now: a test may change the working directory before the run ends.
        self.report_dir = Path(report_dir).resolve() if report_dir else None
        self.collect_only = bool(config.option.collectonly)
        self.recorder = Recorder(AreaPaths(repo_root))
        self.files: dict[str, _FileState] = {}

    def relative(self, path: Path | str) -> str:
        path = Path(path)
        try:
            return path.resolve().relative_to(self.rootpath.resolve()).as_posix()
        except ValueError:
            return path.as_posix()

    @pytest.hookimpl(tryfirst=True)
    def pytest_collectstart(self, collector: pytest.Collector) -> None:
        directory = isinstance(collector, (pytest.Dir, pytest.Package, pytest.Session))
        path = getattr(collector, "path", None)
        self.recorder.collecting_directory = directory
        self.recorder.current = None if directory or path is None else self.relative(path)

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        self.recorder.current = None
        self.recorder.collecting_directory = False

    def pytest_deselected(self, items: list[pytest.Item]) -> None:
        for item in items:
            self.files.setdefault(self.relative(item.path), _FileState()).deselected += 1

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.recorder.current = None
        self.recorder.collecting_directory = False
        for item in session.items:
            self.files.setdefault(self.relative(item.path), _FileState()).tests += 1

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_setup(self, item: pytest.Item) -> None:
        self.recorder.current = self.relative(item.path)

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(self, item: pytest.Item, call: pytest.CallInfo):
        report = yield
        # A test that failed or was skipped may have stopped before its read.
        if report.skipped or report.failed:
            self.files.setdefault(self.relative(item.path), _FileState()).stopped = True
        return report

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_teardown(self, item: pytest.Item, nextitem: pytest.Item | None):
        # A failure of the teardown itself is reported as it is (the test is
        # red, and the summary still marks an unlisted read NOT LISTED); this
        # check raises its own only when the teardown succeeded.
        try:
            result = yield
        except BaseException:
            self._check(item)
            raise
        problem = self._check(item)
        if problem is not None:
            pytest.fail(problem, pytrace=False)
        return result

    def _check(self, item: pytest.Item) -> str | None:
        name = self.relative(item.path)
        self.recorder.current = None
        state = self.files.setdefault(name, _FileState())
        evidence = self.recorder.reads.get(name)
        if evidence is not None and name not in self.manifest and not state.failed_unlisted:
            state.failed_unlisted = True
            return f"{name} reads frontend/ or docs/ ({evidence}) but is not listed; {UPDATE_HINT}"
        return None

    def pytest_terminal_summary(self, terminalreporter) -> None:
        reads = self.recorder.reads
        if reads or self.recorder.unattributed:
            terminalreporter.write_sep("-", "backend tests that read frontend/ or docs/")
            for name in sorted(reads):
                listed = "listed" if name in self.manifest else "NOT LISTED"
                terminalreporter.write_line(f"[cross-area-reads] {name}: {reads[name]} ({listed})")
            for evidence in self.recorder.unattributed:
                terminalreporter.write_line(f"[cross-area-reads] <no test>: {evidence}")

    def write_report(self) -> None:
        """This run's files: tests run and deselected, whether any stopped early, the first read."""
        assert self.report_dir is not None
        self.report_dir.mkdir(parents=True, exist_ok=True)
        files = {name: {"tests": state.tests, "deselected": state.deselected, "stopped": state.stopped,
                        "read": self.recorder.reads.get(name)}
                 for name, state in sorted(self.files.items())}
        for name, evidence in self.recorder.reads.items():
            files.setdefault(name, {"tests": 0, "deselected": 0, "stopped": True, "read": evidence})
        path = self.report_dir / f"cross-area-{os.getpid()}-{uuid.uuid4().hex}.json"
        path.write_text(json.dumps({"files": files}, indent=1, sort_keys=True) + "\n", encoding="utf-8")

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        self.recorder.active = False
        # A --collect-only run ran no test, so it proves nothing about reads.
        if self.report_dir is not None and not self.collect_only:
            self.write_report()
        problems = []
        if self.recorder.unattributed:
            problems.append("a frontend/ or docs/ read outside any test, which may affect every test: "
                            + "; ".join(self.recorder.unattributed))
        if self.recorder.errors:
            problems.append("the cross-area audit hook failed, so reads may have been missed: "
                            + "; ".join(self.recorder.errors))
        for message in problems:
            reporter = session.config.pluginmanager.get_plugin("terminalreporter")
            if reporter is not None:
                reporter.write_line(message, red=True)
            else:
                sys.stderr.write(message + "\n")
        if problems and session.exitstatus in (pytest.ExitCode.OK, pytest.ExitCode.NO_TESTS_COLLECTED):
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


_previous: list[Recorder | None] = []


def _repo_root() -> tuple[Path, bool]:
    """The checkout root, and whether it was set explicitly."""
    explicit = os.environ.get(REPO_ROOT_ENV)
    return Path(explicit or DEFAULT_REPO_ROOT), bool(explicit)


def _has_area_trees(repo_root: Path) -> bool:
    return any((repo_root / area).is_dir() for area in ("frontend", "docs"))


def pytest_configure(config: pytest.Config) -> None:
    global _recorder, _hook_installed
    repo_root, explicit = _repo_root()
    has_trees = _has_area_trees(repo_root)
    if explicit and not has_trees:
        raise pytest.UsageError(f"{REPO_ROOT_ENV}={repo_root} has neither frontend/ nor docs/")
    _previous.append(_recorder)
    if not has_trees:
        # Nothing here can read those trees, and the parent directory is not a
        # checkout (in the image it is ``/``); see the module docstring.
        sys.stderr.write(f"[cross-area-reads] off: {repo_root} has neither frontend/ nor docs/\n")
        _recorder = None
        return
    plugin = CrossAreaReads(config)
    config.pluginmanager.register(plugin, "seraph-cross-area-reads-session")
    _recorder = plugin.recorder
    if not _hook_installed:
        # Audit hooks cannot be removed; one per process reads the current recorder.
        sys.addaudithook(_audit)
        _hook_installed = True


def pytest_unconfigure(config: pytest.Config) -> None:
    # An in-process nested pytest run hands recording back to the outer one.
    global _recorder
    if _previous:
        _recorder = _previous.pop()

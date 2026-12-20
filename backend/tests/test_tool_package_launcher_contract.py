"""Source contract of the json-python-bwrap-v1 trusted launcher and bootstrap (#1211).

Portable: reads the committed sources only. The native behaviour itself is
proved by test_tool_package_native.py with a prepared runtime.
"""
import ast
import hashlib
import re
from pathlib import Path

from src.execution import tool_package_profile

EXECUTION = Path(tool_package_profile.__file__).parent
LAUNCHER = EXECUTION / "tool_package_launcher.c"
BOOTSTRAP = EXECUTION / "tool_package_bootstrap.py"


def _reviewed_filter():
    """The reviewed #916 program, in its reviewed order (arch check first)."""
    kill, denied, allowed = 0x80000000, 0x00050001, 0x7fff0000
    program = [(0x20, 0, 0, 4), (0x15, 1, 0, 0xc000003e), (0x06, 0, 0, kill),
               (0x20, 0, 0, 0), (0x45, 0, 1, 0x40000000), (0x06, 0, 0, kill)]
    for number, forbidden_bit in ((9, 4), (10, 4)):
        program.extend([(0x15, 0, 5, number), (0x20, 0, 0, 32), (0x45, 0, 1, forbidden_bit),
                        (0x06, 0, 0, denied), (0x06, 0, 0, allowed), (0x20, 0, 0, 0)])
    program.extend([(0x15, 0, 7, 302), (0x20, 0, 0, 32), (0x15, 0, 3, 0), (0x20, 0, 0, 36),
                    (0x15, 0, 1, 0), (0x06, 0, 0, allowed), (0x06, 0, 0, denied), (0x20, 0, 0, 0)])
    for number in (0, 1, 3, 4, 5, 6, 8, 11, 12, 13, 14, 15, 17, 19, 20, 24, 25, 28, 39, 60,
                   63, 72, 79, 89, 96, 97, 98, 100, 102, 104, 107, 108, 186, 202, 217, 228,
                   231, 257, 262, 267, 269, 318, 332):
        program.extend([(0x15, 0, 1, number), (0x06, 0, 0, allowed)])
    program.append((0x06, 0, 0, denied))
    return program


def _launcher_filter(source: str):
    table = re.search(r"static const struct sock_filter FILTER\[\] = \{(.*?)\n\};", source, re.S)
    assert table, "launcher has no fixed filter table"
    constants = {"KILL": 0x80000000, "DENIED": 0x00050001, "ALLOWED": 0x7fff0000}
    for name, value in constants.items():
        assert re.search(rf"#define {name} 0x{value:08x}U\b", source), name
    body = re.sub(r"/\*.*?\*/", "", table.group(1), flags=re.S)
    entries = re.findall(r"\{([^{}]*)\}", body)
    return [tuple(constants[part] if part in constants else int(part, 0)
                  for part in (item.strip() for item in entry.split(","))) for entry in entries]


def test_launcher_installs_the_exact_reviewed_filter():
    source = LAUNCHER.read_text(encoding="utf-8")
    assert _launcher_filter(source) == _reviewed_filter()
    assert "== 113" in source and len(_reviewed_filter()) == 113


def test_launcher_enforces_everything_before_python_starts():
    source = LAUNCHER.read_text(encoding="utf-8")
    enforce = source[source.index("static int enforce(void)"):source.index("static int checked(")]
    steps = ["uname(&host)", 'strcmp(host.machine, "x86_64")', "sizeof(void *) != 8",
             "close_range(3, ~0U, 0)", "errno != ENOSYS",
             'refuse("tool_package_descriptor_close_unavailable")', "getrlimit(RLIMIT_NOFILE",
             "set_limit(RLIMIT_CPU, 2)", "set_limit(RLIMIT_AS, 128 * 1024 * 1024)",
             "set_limit(RLIMIT_FSIZE, 65536)", "set_limit(RLIMIT_NOFILE, 64)", "set_limit(RLIMIT_CORE, 0)",
             "descriptor < 64", "PR_SET_NO_NEW_PRIVS, 1", "PR_SET_SECCOMP, SECCOMP_MODE_FILTER"]
    positions = [enforce.index(step) for step in steps]
    assert positions == sorted(positions)
    for reason in ("tool_package_unsupported_platform", "tool_package_inherited_descriptor",
                   "tool_package_seccomp_unavailable"):
        assert f'refuse("{reason}")' in enforce
    main = source[source.index("int main("):]
    order = ["enforce()", "read_bootstrap()", "getrandom(", "Py_PreInitialize(",
             "Py_InitializeFromConfig(", "Py_RunMain()"]
    positions = [main.index(step) for step in order]
    assert positions == sorted(positions)
    # The bootstrap runs as a command, never through Python's fopen file runner.
    assert "config.run_command, bootstrap_source" in main and "run_filename" not in main
    assert "O_RDONLY | O_CLOEXEC | O_NOFOLLOW" in source


def test_pinned_launcher_source_digest_matches_the_committed_source():
    assert hashlib.sha256(LAUNCHER.read_bytes()).hexdigest() == tool_package_profile.EMBEDDING_SOURCE_SHA256


def test_bootstrap_needs_no_extension_module_and_keeps_its_proof():
    tree = ast.parse(BOOTSTRAP.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module)
    # sys and os are built in; json is pure Python in the fixed closure.
    assert imported == {"json", "os", "sys"}
    source = BOOTSTRAP.read_text(encoding="utf-8")
    for removed in ("ctypes", "resource.", "struct.", "prctl", "setrlimit", "closerange"):
        assert removed not in source
    for reason in ("tool_package_unsupported_platform", "tool_package_inherited_descriptor",
                   "tool_package_enforcement_unavailable", "tool_package_arguments_invalid",
                   "tool_package_code_limit"):
        assert f'RuntimeError("{reason}")' in source
    for proof in ("/proc/self/status", "/proc/self/limits", '"Seccomp"', '"NoNewPrivs"', '"CapEff"'):
        assert proof in source


def test_fixed_closure_ships_no_unused_extension_wrappers():
    files = set(tool_package_profile.STDLIB_FILES)
    assert not {name for name in files if name.startswith("ctypes/")}
    assert "struct.py" not in files
    assert not {name for name in files if "lib-dynload" in name or name.endswith(".so")}
    assert {"json/__init__.py", "json/decoder.py", "json/encoder.py", "json/scanner.py",
            "re/__init__.py"} <= files

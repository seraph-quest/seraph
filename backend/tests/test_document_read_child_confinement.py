"""Actual fixed child denial before any private input; no network destination."""
import errno
import json
from pathlib import Path
import subprocess
import sys

import pytest

from src.work_board import document_read_child as child


def run_child_probe(script, *, timeout=10):
    result = subprocess.run([sys.executable, "-I", "-B", "-c", script],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={}, timeout=timeout, check=False)
    assert result.returncode == 0, result.stderr.decode()
    assert len(result.stdout) <= 4096
    return result.stdout.decode()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux seccomp syscall proof")
def test_actual_child_all_io_uring_syscalls_and_socket_families_are_eperm():
    script = f"""
import ctypes, errno, json, runpy, socket
module = runpy.run_path({str(Path(child.__file__).resolve())!r})
library = ctypes.CDLL('libseccomp.so.2')
library.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
numbers = {{name: library.seccomp_syscall_resolve_name(name.encode()) for name in module['_IO_URING_SYSCALLS']}}
assert all(number >= 0 for number in numbers.values())
module['confine']()
module['_probe_io_uring_denial'](numbers)
for family in (socket.AF_INET, socket.AF_INET6, socket.AF_UNIX):
    try:
        handle = socket.socket(family)
    except OSError as exc:
        assert exc.errno == errno.EPERM
    else:
        handle.close()
        raise AssertionError('socket was admitted')
print(json.dumps({{'io_uring_syscalls': sorted(numbers), 'errno': errno.EPERM, 'private_input_read': False}}))
"""
    proof = json.loads(run_child_probe(script))
    assert proof == {"io_uring_syscalls": sorted(child._IO_URING_SYSCALLS),
        "errno": errno.EPERM, "private_input_read": False}


@pytest.mark.skipif(sys.platform != "linux", reason="Linux mandatory syscall resolution")
@pytest.mark.parametrize("missing", child._IO_URING_SYSCALLS)
def test_unresolved_mandatory_name_blocks_before_ready_or_private_input(missing):
    script = f"""
import ctypes, runpy, sys
module = runpy.run_path({str(Path(child.__file__).resolve())!r})
original_cdll = ctypes.CDLL
def cdll(name, *args, **kwargs):
    library = original_cdll(name, *args, **kwargs)
    if name == 'libseccomp.so.2':
        resolve = library.seccomp_syscall_resolve_name
        resolve.argtypes = [ctypes.c_char_p]
        def resolve_name(value):
            return -1 if value == {missing.encode()!r} else resolve(value)
        library.seccomp_syscall_resolve_name = resolve_name
    return library
ctypes.CDLL = cdll
class NoPrivateInput:
    @property
    def buffer(self):
        raise AssertionError('private input read before confinement')
sys.stdin = NoPrivateInput()
assert module['main']() == 0
"""
    output = run_child_probe(script)
    assert '"state": "ready"' not in output
    assert json.loads(output)["reason"] == "document_confinement_unavailable"


@pytest.mark.parametrize("result,error", [(-1, errno.ENOSYS), (-1, errno.EINVAL),
    (-1, errno.EACCES), (0, 0)])
def test_readiness_probe_requires_actual_eperm(monkeypatch, result, error):
    class Syscall:
        def __call__(self, *_args):
            child.ctypes.set_errno(error)
            return result
    class Libc:
        syscall = Syscall()
    monkeypatch.setattr(child.ctypes, "CDLL", lambda *_args, **_kwargs: Libc())
    with pytest.raises(RuntimeError, match="io_uring confinement ineffective"):
        child._probe_io_uring_denial(dict.fromkeys(child._IO_URING_SYSCALLS, 1))


# #1350: macOS cannot set the parser memory limit, so it gets a typed, plain
# refusal before readiness or private input. Any other platform that fails to
# set it (e.g. a lower inherited hard limit) keeps the generic fail-closed
# reason. These run on every host by making RLIMIT_AS unsettable and patching
# sys.platform; the darwin test below uses the real macOS limit.
_NO_MEMORY_LIMIT = """
import resource, sys
original = resource.setrlimit
def setrlimit(limit, value):
    if limit == resource.RLIMIT_AS:
        # Patch the platform only at the failing call, after every import, so
        # the standard library never takes another platform's import branches.
        sys.platform = {platform!r}
        raise ValueError('current limit exceeds maximum limit')
    return original(limit, value)
resource.setrlimit = setrlimit
class NoPrivateInput:
    @property
    def buffer(self):
        raise AssertionError('private input read before confinement')
"""
_TYPED = "document_memory_limit_unsupported"


def _child_path(name):
    return str((Path(child.__file__).parent / name).resolve())


@pytest.mark.parametrize("platform,reason", [("darwin", _TYPED), ("linux", "document_confinement_unavailable")])
def test_unsettable_memory_limit_read_refusal_before_ready(platform, reason):
    script = _NO_MEMORY_LIMIT.format(platform=platform) + f"""
import runpy
module = runpy.run_path({_child_path('document_read_child.py')!r})
sys.stdin = NoPrivateInput()
assert module['main']() == 0
"""
    output = run_child_probe(script)
    assert '"state": "ready"' not in output
    assert json.loads(output) == {"status": "blocked", "reason": reason,
        "no_learning": True, "provider_contacts": 0}


@pytest.mark.parametrize("platform,reason", [("darwin", _TYPED), ("linux", "document_resource_self_check_failed")])
def test_unsettable_memory_limit_compare_refusal_before_ready(platform, reason):
    script = _NO_MEMORY_LIMIT.format(platform=platform) + f"""
import runpy
module = runpy.run_path({_child_path('document_compare_child.py')!r})
sys.stdin = NoPrivateInput()
sys.argv = ['child', 'a' * 32]
assert module['main']() == 2
"""
    output = run_child_probe(script)
    assert json.loads(output) == {"state": "blocked", "reason": reason}


@pytest.mark.parametrize("platform,expected", [("darwin", {"state": "blocked", "reason": _TYPED}), ("linux", None)])
def test_unsettable_memory_limit_build_refusal_before_ready(platform, expected):
    script = _NO_MEMORY_LIMIT.format(platform=platform) + f"""
import runpy
module = runpy.run_path({_child_path('document_build_child.py')!r})
sys.stdin = NoPrivateInput()
sys.argv = ['child', 'a' * 32]
assert module['main']() == 2
"""
    # The build child imports the backend package before confinement; give that
    # import room on a loaded host. This bounds a hang, it is not a wait.
    output = run_child_probe(script, timeout=120)
    # Off macOS the build child exits 2 with no packet: the generic refusal.
    assert (json.loads(output) if output else None) == expected


def test_memory_limit_refusal_text_is_plain():
    assert child.memory_limit_unsupported_message("read") == (
        "Seraph can't read documents on this computer. It needs a memory limit "
        "that this operating system can't set. This works on Linux.")
    assert child.memory_limit_unsupported_message("compare").startswith("Seraph can't compare documents")


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS cannot set RLIMIT_AS (#1350)")
def test_darwin_actual_children_refuse_with_the_typed_memory_reason():
    for name, arguments, code in (("document_read_child.py", [], 0),
            ("document_compare_child.py", ["a" * 32], 2), ("document_build_child.py", ["a" * 32], 2)):
        result = subprocess.run([sys.executable, "-I", "-B", _child_path(name), *arguments],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={}, timeout=120, check=False)
        assert result.returncode == code, (name, result.stderr.decode())
        assert json.loads(result.stdout)["reason"] == "document_memory_limit_unsupported", name
        assert b'"ready"' not in result.stdout

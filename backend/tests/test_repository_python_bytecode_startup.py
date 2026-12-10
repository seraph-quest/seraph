"""A disposable, site-enabled CPython startup behavior oracle.

The negative control copies only base-interpreter inputs into private storage;
it never launches the dependency venv or changes an adopted cache frontier.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _private_file(path, data, *, executable=False):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o700 if executable else 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(data)


def _captured_runtime():
    """The base interpreter the product selects and attests (``capture()``), never a host path."""
    if sys.platform != 'linux':
        pytest.skip('publication runtime capture proves the loaded libpython on Linux only')
    from src.execution.repo_publication_runtime import BOUNDS, capture
    return capture(), BOUNDS


def _base_inputs():
    captured, bounds = _captured_runtime()
    proof = captured['proof']
    base = Path(sys.base_prefix).resolve()
    sources = {record['file']['path']: Path(record['source']) for record in captured['records']}
    digests = {record['file']['path']: record['file']['sha256'] for record in captured['records']}
    version = f'python{sys.version_info.major}.{sys.version_info.minor}'
    # The clone below lays out bin/, lib/<libpython> and lib/python3.12/ beneath a private base.
    assert sys.version_info[:2] == (3, 12), 'requires the CPython 3.12 runtime layout this oracle clones'
    executable = sources['bin/python']
    library = sources['lib/' + proof['libpython_name']]
    assert Path(sys.executable).resolve() == executable
    assert executable.is_relative_to(base) and library.is_relative_to(base)
    assert _sha(executable) == proof['interpreter_sha256']
    assert _sha(library) == proof['libpython_sha256']
    paths = [executable, library]
    paths.extend(sorted(sources[target] for target in sources if target.startswith('lib/' + version + '/')))
    assert len(paths) <= bounds['max_files']
    assert sum(path.stat().st_size for path in paths) <= bounds['max_bytes']
    for path in paths:
        assert not path.is_symlink() and path.resolve().is_relative_to(base)
    inputs = {path.relative_to(base).as_posix(): _sha(path) for path in paths}
    targets = ['bin/python', 'lib/' + proof['libpython_name']]
    targets.extend(sorted(target for target in sources if target.startswith('lib/' + version + '/')))
    attested = {sources[target].relative_to(base).as_posix(): digests[target] for target in targets}
    assert hashlib.sha256(json.dumps(inputs, sort_keys=True, separators=(',', ':')).encode()).hexdigest() \
        == hashlib.sha256(json.dumps(attested, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return base, executable.relative_to(base).as_posix(), library.relative_to(base).as_posix(), inputs


def _clone_runtime(directory, source_base, executable, inputs):
    base = directory / 'base'
    base.mkdir(mode=0o700)
    for relative, digest in inputs.items():
        source = source_base / relative
        target = base / relative
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        raw = source.read_bytes()
        assert hashlib.sha256(raw).hexdigest() == digest
        _private_file(target, raw, executable=relative == executable)
    venv = directory / 'venv'
    (venv / 'bin').mkdir(parents=True, mode=0o700)
    (venv / 'bin/python').symlink_to(base / executable)
    _private_file(venv / 'pyvenv.cfg',
                  ('home = ' + str(base / 'bin') + '\ninclude-system-site-packages = false\n').encode())
    site = venv / 'lib/python3.12/site-packages'
    site.mkdir(parents=True, mode=0o700)
    # Runs during addpackage, before script code and execsitecustomize. Only
    # builtin open and builtin sys are needed to observe the interpreter flag.
    _private_file(site / 'startup_probe.py', b'import sys\n'
                  b'with open(__file__ + ".observation", "x") as stream:\n'
                  b' stream.write(str(int(sys.dont_write_bytecode)))\n')
    _private_file(site / 'startup_probe.pth', b'import startup_probe\n')
    _private_file(site / 'later_source.py', b'value = "actual source import"\n')
    script = directory / 'script.py'
    _private_file(script, b'import json, sys, later_source\n'
                  b'with open("/proc/self/maps") as stream:\n'
                  b' libraries=sorted(set(line.split()[-1] for line in stream if "libpython3.12" in line))\n'
                  b'print(json.dumps({"prefix":sys.prefix,"base_prefix":sys.base_prefix,\n'
                  b' "isolated":sys.flags.isolated,"no_site":sys.flags.no_site,\n'
                  b' "dont_write_bytecode":sys.dont_write_bytecode,"value":later_source.value,\n'
                  b' "paths":sys.path,"libraries":libraries}))\n')
    return base, venv, site, script


def test_bytecode_flag_precedes_pth_and_negative_control_is_private(tmp_path):
    source_base, executable, library, inputs = _base_inputs()
    before = dict(inputs)
    for flag, expected in ((True, True), (False, False)):
        directory = tmp_path / ('with-B' if flag else 'without-B')
        directory.mkdir(mode=0o700)
        base, venv, site, script = _clone_runtime(directory, source_base, executable, inputs)
        assert not list(directory.rglob('*.pyc'))
        argv = [str(venv / 'bin/python'), '-I']
        if flag:
            argv.append('-B')
        argv.append(str(script))
        result = subprocess.run(argv, cwd=directory,
                                env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'TZ': 'UTC'},
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
                                check=True)
        actual = json.loads(result.stdout)
        assert not result.stderr
        paths = actual.pop('paths')
        assert paths and all(Path(path).is_relative_to(base) or Path(path).is_relative_to(venv)
                             for path in paths)
        assert actual.pop('libraries') == [str(base / library)]
        assert actual == {'prefix': str(venv), 'base_prefix': str(base),
                          'isolated': 1, 'no_site': 0,
                          'dont_write_bytecode': expected, 'value': 'actual source import'}
        assert (site / 'startup_probe.py.observation').read_text() == str(int(expected))
        pycs = list(directory.rglob('*.pyc'))
        if flag:
            assert not pycs
        else:
            assert list((site / '__pycache__').glob('startup_probe.*.pyc'))
            assert list((site / '__pycache__').glob('later_source.*.pyc'))
            assert all(path.resolve().is_relative_to(directory) for path in pycs)
        assert {relative: _sha(source_base / relative) for relative in inputs} == before
        assert {relative: _sha(base / relative) for relative in inputs} == before

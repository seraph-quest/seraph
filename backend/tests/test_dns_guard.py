"""Meta-tests for the DNS guard and the DNS helpers (#1496).

The fail-at-teardown cases run a small test file in a fresh pytest subprocess
(pytester) with only the guard plugin loaded, so a refusal they provoke never
reaches this process. Each failing case has a clean twin that must pass.
"""
from __future__ import annotations

import os
import socket
from pathlib import Path

import pytest

from tests.support.dns_guard import DNSDenied, is_local_address, is_local_host
from tests.support.network import FIXTURE_PUBLIC_ADDRESS, answer_dns

pytest_plugins = ["pytester"]

BACKEND_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("host", [None, "", "localhost", "LOCALHOST.", "app.localhost", b"localhost",
                                  "127.0.0.1", "93.184.216.34", "::1", "fe80::1%eth0"])
def test_local_hosts_need_no_dns(host):
    assert is_local_host(host)


@pytest.mark.parametrize("host", ["example.com", "example.com.", b"example.com", ".", "gh", "1.2.3.4%eth0",
                                  "[::1]", "example.com:443", "localhost.example.com"])
def test_other_hosts_need_dns(host):
    assert not is_local_host(host)


@pytest.mark.parametrize("host, local", [("127.0.0.1", True), ("::1", True), ("localhost", True),
                                         ("93.184.216.34", False), ("10.0.0.1", False), ("example.com", False)])
def test_only_loopback_reverse_lookups_are_local(host, local):
    assert is_local_address(host) is local


def test_a_refused_lookup_is_a_gaierror_and_is_recorded(_deny_real_dns):
    with pytest.raises(socket.gaierror) as raised:
        socket.getaddrinfo("example.com", 443)
    assert isinstance(raised.value, DNSDenied)
    with pytest.raises(DNSDenied):
        socket.gethostbyaddr("93.184.216.34")
    with pytest.raises(DNSDenied):
        socket.getnameinfo(("93.184.216.34", 443), 0)
    assert _deny_real_dns == [("getaddrinfo", "example.com"), ("gethostbyaddr", "93.184.216.34"),
                              ("getnameinfo", "93.184.216.34")]
    _deny_real_dns.clear()  # taken: this test provoked them on purpose


def test_local_lookups_pass_through(_deny_real_dns):
    assert socket.getaddrinfo("127.0.0.1", 80, type=socket.SOCK_STREAM)[0][4][0] == "127.0.0.1"
    assert socket.getnameinfo(("93.184.216.34", 443), socket.NI_NUMERICHOST | socket.NI_NUMERICSERV) == (
        "93.184.216.34", "443")
    assert _deny_real_dns == []


def test_answer_dns_answers_named_hosts_and_leaves_the_rest_to_the_guard(monkeypatch, _deny_real_dns):
    answer_dns(monkeypatch, {"Source.Example": FIXTURE_PUBLIC_ADDRESS})
    for host in ("source.example", "SOURCE.EXAMPLE.", b"source.example"):
        assert socket.getaddrinfo(host, 443)[0][4] == (FIXTURE_PUBLIC_ADDRESS, 443)
    with pytest.raises(DNSDenied):
        socket.getaddrinfo("other.example", 443)
    assert _deny_real_dns == [("getaddrinfo", "other.example")]
    _deny_real_dns.clear()


GUARDED = '''
import socket

def test_swallows_a_refused_lookup():
    try:
        socket.getaddrinfo("example.com", 443)
    except OSError:
        pass

def test_resolves_only_local_names():
    socket.getaddrinfo("localhost", 80)
    socket.getaddrinfo("127.0.0.1", 80)

def test_runs_under_the_guard():
    import _socket
    assert hasattr(socket.getaddrinfo, "__wrapped__")
    assert hasattr(_socket.gethostbyname, "__wrapped__")
'''

AFTER = '''
import socket, _socket

ORIGINAL = (socket.getaddrinfo, _socket.getaddrinfo, socket.gethostbyaddr, socket.getnameinfo)

def pytest_sessionfinish(session):
    restored = (socket.getaddrinfo, _socket.getaddrinfo, socket.gethostbyaddr, socket.getnameinfo)
    assert restored == ORIGINAL, "the DNS guard left a resolver patched"
'''


def test_the_guard_fails_a_test_that_swallows_a_refusal_and_restores_the_resolver(pytester, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(BACKEND_ROOT), os.environ.get("PYTHONPATH", "")]))
    pytester.makepyfile(test_subject=GUARDED)
    pytester.makeconftest(AFTER)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-p", "no:randomly", "-q", "-rA",
                                           "-p", "tests.support.dns_guard")
    result.assert_outcomes(passed=3, errors=1)
    # In output order: the teardown error's message, then the summary line.
    # ``[[]`` is a literal ``[`` in fnmatch.
    result.stdout.fnmatch_lines([
        "E   *real resolver: [[]('getaddrinfo', 'example.com')]*",
        "ERROR*test_swallows_a_refused_lookup*",
    ])
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    assert "left a resolver patched" not in result.stdout.str() + result.stderr.str()

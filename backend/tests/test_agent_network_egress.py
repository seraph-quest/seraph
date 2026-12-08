"""Internet for agent commands through pasta (#1130 slice 2, ADR-039).

Decision and text tests run on every host. The Linux tests use real bwrap and
real pasta (package ``passt``) and ``iproute2``; hosts without them skip,
except where ``SERAPH_REQUIRE_REPO_ISOLATION_TESTS=1`` (CI) makes that a
failure. No packet leaves the test's own namespaces: the internet is a
TEST-NET-3 stand-in in a test-owned namespace (``tests/support/agent_egress_world.py``),
and every blocked target is refused before anything is sent.
"""
from __future__ import annotations

import dataclasses
import errno
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import threading

import pytest

from config.settings import settings
from src.execution import process_isolation
from src.tools import process_limit_bootstrap
from src.tools import process_tools as process_tools_module
from src.tools.process_tools import process_runtime_manager, run_command, start_process
from tests.repo_isolation_support import isolation_unavailable
from tests.support.processes import spawned  # noqa: F401 - fixture

_LINUX_ONLY = pytest.mark.skipif(sys.platform != "linux", reason="real bwrap and pasta are Linux-only")
_BACKEND = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------ every host

_FULL_HELP = " ".join(process_isolation.REQUIRED_PASTA_FLAGS)


def _fake_tools(directory: Path, *, pasta_help: str | None = _FULL_HELP, ip: bool = True,
                pasta_run: str = "") -> Path:
    """A system-tools directory with a fake pasta (``--help`` prints ``pasta_help``) and maybe ip."""
    directory.mkdir(parents=True, exist_ok=True)
    if pasta_help is not None:
        (directory / "help.txt").write_text(pasta_help + "\n")
        (directory / "pasta").write_text(
            "#!/bin/sh\nif [ \"$1\" = --help ]; then cat \"$(dirname \"$0\")/help.txt\"; exit 0; fi\n" + pasta_run)
        (directory / "pasta").chmod(0o755)
    if ip:
        real_ip = shutil.which("ip", path=process_isolation.EGRESS_TOOL_PATH)
        if real_ip is not None:
            (directory / "ip").symlink_to(real_ip)
        else:
            (directory / "ip").write_text("#!/bin/sh\nexit 0\n")
            (directory / "ip").chmod(0o755)
    return directory


@pytest.fixture
def any_host_workspace(tmp_path, monkeypatch, real_process_sandbox_gate):
    """A workspace for the manager decisions that run on every host (macOS included)."""
    root = tmp_path.resolve()
    monkeypatch.setattr(settings, "workspace_dir", str(root))
    process_runtime_manager.reset_for_tests()
    yield root
    process_runtime_manager.reset_for_tests()


@pytest.fixture
def egress_tools(tmp_path, monkeypatch):
    def install(**kwargs) -> Path:
        directory = _fake_tools(tmp_path / f"tools{len(list(tmp_path.iterdir()))}", **kwargs)
        monkeypatch.setattr(process_isolation, "EGRESS_TOOL_PATH", str(directory))
        process_isolation.clear_probe_cache()
        return directory

    yield install
    process_isolation.clear_probe_cache()


def test_missing_or_incomplete_dependencies_have_typed_egress_reasons(egress_tools, tmp_path, monkeypatch):
    """#1130 test 18: missing pasta, a missing flag, missing ip and an unusable tun device each map
    to their typed reason (fake binaries, no root needed)."""
    egress_tools(pasta_help=None, ip=False)
    assert process_isolation.egress_dependencies() == "pasta_missing"
    egress_tools(pasta_help=_FULL_HELP.replace("--no-map-gw", ""))
    assert process_isolation.egress_dependencies() == "pasta_unsupported"
    egress_tools(ip=False)
    assert process_isolation.egress_dependencies() == "iproute_missing"
    tools = egress_tools()
    monkeypatch.setattr(process_isolation, "TUN_DEVICE", str(tmp_path / "no-such-tun"))
    assert process_isolation.egress_dependencies() == "tun_unavailable"
    tun = tmp_path / "tun"
    tun.write_text("")
    monkeypatch.setattr(process_isolation, "TUN_DEVICE", str(tun))
    pasta_path, digest, ip_path, ip_digest = process_isolation.egress_dependencies()
    assert pasta_path == str(tools / "pasta") and len(digest) == 64
    assert ip_path == str((tools / "ip").resolve()) and len(ip_digest) == 64


def test_pasta_runs_with_fixed_flags_and_no_port_mapping():
    """No agent input, no forwarding into the agent network or out to host loopback, IPv4 only."""
    argv = process_isolation.pasta_argv("/usr/bin/pasta", 7, 8)
    assert argv == ["/usr/bin/pasta", "--foreground", "--quiet", "-4", "--config-net", "--no-dhcp", "--no-map-gw",
                    "-t", "none", "-u", "none", "-T", "none", "-U", "none", "-I", "seraph0",
                    "-a", "192.0.2.2", "-n", "24", "-g", "192.0.2.1", "--dns-forward", "192.0.2.53",
                    "--userns", "/proc/self/fd/7", "--netns", "/proc/self/fd/8"]


_FIB_TRIE = """Main:
  +-- 0.0.0.0/0 3 0 5
     |-- 0.0.0.0
        /0 universe UNICAST
     +-- 127.0.0.0/8 2 0 2
        |-- 127.0.0.1
           /32 host LOCAL
     |-- 172.17.0.2
        /32 host LOCAL
     |-- 172.17.255.255
        /32 link BROADCAST
     |-- 203.0.113.9
        /32 host LOCAL
     |-- 198.51.100.4
        /24 link UNICAST
Local:
  +-- 0.0.0.0/0 3 0 5
     |-- 203.0.113.9
        /32 host LOCAL
     |-- 8.8.4.4
        /32 host LOCAL
     |-- 198.51.100.0
        /24 host LOCAL
     |-- 10.9.0.0
        /16 host LOCAL
"""


def test_host_addresses_outside_the_blocked_ranges_get_their_own_routes():
    """A public address of the host is blocked by /32, an AnyIP local route (``/<n> host LOCAL``)
    by its whole prefix; loopback and prefixes inside the blocked ranges need none."""
    assert process_isolation.host_addresses(_FIB_TRIE) == ("8.8.4.4/32", "198.51.100.0/24", "203.0.113.9/32")
    batch = process_isolation.blocked_routes_batch(("203.0.113.9/32", "198.51.100.0/24"), ipv6=True)
    lines = batch.splitlines()
    assert lines[-3:] == ["route add prohibit 203.0.113.9/32", "route add prohibit 198.51.100.0/24",
                          "route add prohibit ::/0"]
    assert "::/0" not in process_isolation.blocked_routes_batch((), ipv6=False)
    for target in ("169.254.0.0/16", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
                   "0.0.0.0/8", "192.0.0.0/24", "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4"):
        assert f"route add prohibit {target}" in lines
    # pasta's own subnet (the DNS forward) is never blocked.
    assert not any("192.0.2." in line for line in lines)


class _RecordingNetwork(process_isolation.AgentNetwork):
    def __init__(self, *, fail: bool = False):  # noqa: D107 - no anchor: only the route decisions run
        self.egress, self.host_blocks, self.broken, self.batches, self.fail = "pasta", ("203.0.113.9/32",), False, [], fail

    def _setup(self, batch, *, wait_interface, interrupted):
        self.batches.append((batch, wait_interface))
        if self.fail:
            raise process_isolation.AgentNetworkFailed("RTNETLINK answers: Operation not permitted",
                                                       egress="probe_failed")


def test_host_routes_change_only_when_the_host_addresses_really_changed():
    """#1130 Q6: re-read at each launch, updated only on a real change; a failed update is never
    trusted (the network is marked broken, so it is rebuilt or refused)."""
    network = _RecordingNetwork()
    assert network.refresh_host_blocks(("203.0.113.9/32",)) is False and network.batches == []
    assert network.refresh_host_blocks(("203.0.113.9/32", "8.8.4.4/32")) is True
    assert network.batches == [("route replace prohibit 8.8.4.4/32\n", None)]
    assert network.refresh_host_blocks(("8.8.4.4/32",)) is True
    assert network.batches[-1] == ("route del prohibit 203.0.113.9/32\n", None)
    assert network.host_blocks == ("8.8.4.4/32",)
    failing = _RecordingNetwork(fail=True)
    with pytest.raises(process_isolation.AgentNetworkFailed):
        failing.refresh_host_blocks(("1.2.3.4/32",))
    assert failing.broken is True and failing.host_blocks == ("203.0.113.9/32",)


_INTERNET_ON = ("Internet: allowed. Blocked: your local network, cloud metadata addresses and this computer's "
                "own addresses. Name lookups use this computer's DNS resolver.")
_INTERNET_OFF = {
    "pasta_missing": "Internet: off. Reason: pasta is not installed (install the passt package to allow it).",
    "pasta_unsupported": ("Internet: off. Reason: the installed pasta lacks a required option (install a newer "
                          "passt to allow it)."),
    "tun_unavailable": ("Internet: off. Reason: pasta needs /dev/net/tun, which is missing or not usable by this "
                        "user."),
    "pasta_denied": ("Internet: off. Reason: pasta was refused by the host, for example by an AppArmor profile "
                     "(check its system log)."),
    "iproute_missing": ("Internet: off. Reason: the ip command is missing (install iproute2 so Seraph can block "
                        "local addresses)."),
    "probe_failed": "Internet: off. Reason: the internet self-test for agent commands did not pass.",
}


def _posture(**changes) -> process_isolation.ProcessIsolationPosture:
    base = process_isolation.ProcessIsolationPosture("isolated", bwrap_path="/usr/bin/bwrap", bwrap_sha256="b" * 64,
                                                     probe_sha256="p" * 64, egress="pasta",
                                                     pasta_path="/usr/bin/pasta", pasta_sha256="a" * 64,
                                                     ip_path="/usr/sbin/ip")
    return dataclasses.replace(base, **changes)


@pytest.mark.parametrize("tool", ["run_command", "start_process"])
def test_approval_text_states_internet_on_or_off_with_the_reason(tool):
    """#1130 test 19: the design's lines word for word; the internet line follows the posture."""
    lines = process_isolation.approval_lines(tool, {}, internet_note=_posture().internet_note)
    assert _INTERNET_ON in lines and not any(line.startswith("Internet: off") for line in lines)
    for reason, text in _INTERNET_OFF.items():
        posture = _posture(egress="none", egress_reason=reason, pasta_path=None, pasta_sha256=None, ip_path=None)
        lines = process_isolation.approval_lines(tool, {}, internet_note=posture.internet_note)
        assert text in lines and _INTERNET_ON not in lines
        assert ("Servers it starts cannot be opened from your browser." in lines) is (tool == "start_process")


def test_status_reports_egress_with_its_typed_reason_and_remedy():
    on = process_isolation.host_report(_posture())["agent_network"]
    assert on == {"status": "ready", "scope": "per_session", "egress": "pasta", "egress_note": _INTERNET_ON}
    off = process_isolation.host_report(_posture(egress="none", egress_reason="pasta_missing"))["agent_network"]
    assert off == {"status": "ready", "scope": "per_session", "egress": "none", "egress_note": _INTERNET_OFF[
        "pasta_missing"], "egress_reason": "pasta_missing", "egress_code": "agent_egress_unavailable:pasta_missing",
        "egress_remedy": "install the passt package (apt install passt) to give agent commands internet access."}


def test_every_egress_field_is_part_of_the_posture_digest(monkeypatch):
    """#1130 test 20: egress, its reason, the pasta binary and the blocked ranges each change the
    digest, so an earlier approval stops matching (process_isolation_posture_changed)."""
    base = _posture()
    fields = base.approval_fields()
    assert fields["network_egress"] == "pasta" and fields["network_pasta_sha256"] == "a" * 64
    assert fields["network_blocked_ranges_sha256"] == process_isolation.BLOCKED_RANGES_SHA256
    assert "network_egress_reason" not in fields and fields["host_loopback_reachable"] is False
    digests = {base.digest}
    off = _posture(egress="none", egress_reason="pasta_missing")
    assert off.approval_fields()["network_egress_reason"] == "pasta_missing"
    for posture in (off, _posture(egress="none", egress_reason="tun_unavailable"), _posture(pasta_sha256="c" * 64),
                    _posture(ip_sha256="e" * 64)):
        digests.add(posture.digest)
    monkeypatch.setattr(process_isolation, "BLOCKED_RANGES_SHA256", "d" * 64)
    digests.add(base.digest)
    assert len(digests) == 6


def test_the_setup_mode_is_refused_unless_the_network_was_joined(capsys):
    """The setup helper's capability step only ever runs inside a joined agent network."""
    assert process_limit_bootstrap.main(["--network-setup", "seraph0", "1", "1", "1", "1", "--", "ip"]) == 125
    assert "process_limit_bootstrap_invalid" in capsys.readouterr().err


def test_pasta_is_never_killed_by_its_bounded_stderr_file(tmp_path):
    """pasta's stderr file stays bounded by RLIMIT_FSIZE; with ``--ignore-sigxfsz`` a write past
    it fails (EFBIG) instead of killing the process with SIGXFSZ."""
    bootstrap = Path(process_limit_bootstrap.__file__)
    command = ["/bin/sh", "-c", "head -c 4096 /dev/zero > out.bin"]

    def run(*flags: str) -> int:
        return subprocess.run([sys.executable, "-I", "-S", "-B", str(bootstrap), *flags, "300",
                               str(8 * 1024 ** 3), "64", "1024", "--", *command], cwd=tmp_path).returncode

    assert run() == 128 + signal.SIGXFSZ  # the default: the writer dies of SIGXFSZ
    assert run("--ignore-sigxfsz") not in (0, 128 + signal.SIGXFSZ)  # the write fails; nothing is killed
    assert (tmp_path / "out.bin").stat().st_size == 1024


def test_a_failed_internet_attach_reports_an_unproven_stop(monkeypatch):
    """create() never hides the stop result of the partial network it tears down."""
    class Partial:
        def attach_pasta(self, posture, host_blocks, *, interrupted=None):
            raise process_isolation.AgentNetworkFailed("pasta exited", egress="pasta_denied")

        def stop(self):
            return "unknown"

    monkeypatch.setattr(process_isolation.AgentNetwork, "_create_anchor", classmethod(lambda cls, *a, **k: Partial()))
    with pytest.raises(process_isolation.AgentNetworkFailed) as failed:
        process_isolation.AgentNetwork.create(_posture(), None, scope="session", host_blocks=())
    assert failed.value.egress == "pasta_denied"
    assert failed.value.diagnostic == "pasta exited; the partial network could not be proven stopped"


def test_a_pasta_that_exits_names_its_reason():
    assert process_isolation.classify_pasta_failure("Failed to open() /dev/net/tun: No such device") == \
        "tun_unavailable"
    assert process_isolation.classify_pasta_failure("Couldn't open user namespace: Permission denied") == \
        "pasta_denied"


def test_each_launch_rereads_the_host_addresses_for_its_network(any_host_workspace, monkeypatch):
    """#1130 Q6 at the manager: an existing internet network gets the addresses read at this launch."""
    from tests.test_process_isolation import _FakeNetwork

    network = _FakeNetwork("session")
    network.egress = "pasta"
    addresses = iter([("203.0.113.9",), ("203.0.113.9", "8.8.4.4")])
    monkeypatch.setattr(process_isolation, "host_addresses", lambda: next(addresses))
    process_runtime_manager._networks["session-a"] = network
    try:
        for _ in range(2):
            assert process_tools_module._launcher.run(
                lambda: process_runtime_manager._agent_network("session-a", _posture())) is network
        assert network.refreshed == [("203.0.113.9",), ("203.0.113.9", "8.8.4.4")]
    finally:
        process_runtime_manager._networks.clear()


def test_a_network_built_for_another_internet_setting_is_never_reused(any_host_workspace, monkeypatch):
    """A posture change (pasta removed) replaces an idle network, and refuses while one of its
    commands still runs, instead of launching into a network the approval did not describe."""
    from tests.test_process_isolation import _FakeNetwork

    created = []

    def create(posture, runtime, *, scope, host_blocks=None, interrupted=None):
        created.append(_FakeNetwork(scope))
        return created[-1]

    monkeypatch.setattr(process_isolation.AgentNetwork, "create", create)
    monkeypatch.setattr(process_tools_module, "_sandbox_runtime", lambda: (None, {}))
    old = _FakeNetwork("session")
    old.egress = "pasta"
    old.running_members = True
    process_runtime_manager._networks["session-a"] = old
    no_internet = _posture(egress="none", egress_reason="pasta_missing")
    try:
        with pytest.raises(ValueError, match="^process_isolation_unavailable:agent_network_changed"):
            process_tools_module._launcher.run(lambda: process_runtime_manager._agent_network("session-a", no_internet))
        assert old.stop_threads == [] and created == []
        old.running_members = False
        network = process_tools_module._launcher.run(
            lambda: process_runtime_manager._agent_network("session-a", no_internet))
        assert network is created[0] and old.stop_threads == ["seraph-process-launcher"]
    finally:
        process_runtime_manager._networks.clear()


# --------------------------------------------------------------- Linux

@pytest.fixture
def internet_workspace(tmp_path_factory, monkeypatch):
    """A workspace on a host whose probe gives agent commands internet through pasta."""
    root = tmp_path_factory.mktemp("egress-workspace").resolve()
    monkeypatch.setattr(settings, "workspace_dir", str(root))
    process_runtime_manager.reset_for_tests()
    posture = process_tools_module._sandbox_posture()
    if not posture.isolated:
        isolation_unavailable(posture.reason)
    if posture.egress != "pasta":
        isolation_unavailable(f"agent internet: {process_isolation.EGRESS_PREFIX}:{posture.egress_reason}")
    (root / "work").mkdir()
    (root / "notes").mkdir()
    yield root
    process_runtime_manager.reset_for_tests()


def _run_python(root: Path, name: str, body: str) -> dict:
    (root / "work" / name).write_text(body)
    result = process_runtime_manager.run_command(command="python3", args_json=json.dumps([f"work/{name}"]),
                                                 timeout_seconds=60)
    assert result["exit_code"] == 0, result
    return json.loads(result["stdout"])


_INSIDE = r"""
import errno, fcntl, json, socket, struct, subprocess
def up(name):
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        return struct.unpack("16sH", fcntl.ioctl(probe, 0x8913, struct.pack("16sH", name.encode(), 0)))[1] & 1
    finally:
        probe.close()
def connect(address):
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        client.connect((address, 80))
        return "connected"
    except OSError as exc:
        return errno.errorcode.get(exc.errno, str(exc.errno))
    finally:
        client.close()
route_del = subprocess.run(["/usr/sbin/ip", "route", "del", "prohibit", "169.254.0.0/16"], capture_output=True, text=True)
print(json.dumps({"up": sorted(name for _, name in socket.if_nameindex() if up(name)),
                  "resolv": open("/etc/resolv.conf").read(),
                  "blocked": {address: connect(address) for address in ADDRESSES},
                  "route_del": [route_del.returncode != 0, "not permitted" in route_del.stderr]}))
"""


@_LINUX_ONLY
def test_internet_mode_has_exactly_the_pasta_interface_and_blocks_local_ranges(internet_workspace):
    """#1130 tests 4 and 7: lo plus pasta's interface, the forward as the only name server, and
    metadata, private ranges and this host's own addresses refused at once (EACCES: no packet
    sent); a command cannot remove a blocked route."""
    hosts = list(process_isolation.host_addresses())
    addresses = ["169.254.169.254", "10.1.2.3", "172.16.5.5", "192.168.1.1", "100.64.1.1", "0.1.2.3",
                 "198.18.0.1", "224.0.0.1", *(block.split("/")[0] for block in hosts)]
    observed = _run_python(internet_workspace, "inside.py", f"ADDRESSES = {addresses!r}\n" + _INSIDE)
    assert observed["up"] == ["lo", "seraph0"]
    assert [line for line in observed["resolv"].splitlines() if not line.startswith("#")] == [
        "nameserver 192.0.2.53"]
    assert observed["blocked"] == {address: "EACCES" for address in addresses}
    assert observed["route_del"] == [True, True]
    network = process_runtime_manager._networks.get(None)
    assert network is None or network.host_blocks == tuple(hosts)


@_LINUX_ONLY
def test_session_teardown_stops_pasta_with_the_anchor(internet_workspace):
    """#1130 test 14: pasta is stopped and reaped with its anchor; the receipt says stopped."""
    from tests.test_process_isolation import _session

    (internet_workspace / "work" / "idle.py").write_text("import signal\nsignal.pause()\n")
    with _session("session-pasta"):
        payload = process_runtime_manager.start_process(command="python3", args_json=json.dumps(["work/idle.py"]))
    assert payload["network_egress"] == "pasta"
    network = process_runtime_manager._networks["session-pasta"]
    pasta = os.pidfd_open(network.pasta.pid)
    try:
        assert not select.select([pasta], [], [], 0)[0]
        process_runtime_manager.stop_processes_for_session("session-pasta")
        assert process_runtime_manager.last_session_cleanup_receipt["agent_network"] == "stopped"
        assert select.select([pasta], [], [], 0)[0], "pasta outlived its session's teardown"
        assert network.pasta.returncode is not None
    finally:
        os.close(pasta)


_PASTA_STAND_IN = """
import json, os, signal, sys
from config.settings import settings
settings.workspace_dir = sys.argv[1]
from src.tools import process_tools
manager = process_tools.process_runtime_manager
posture = process_tools._require_sandbox_posture()
network = process_tools._launcher.run(lambda: manager._agent_network(None, posture))
with open(os.path.join(sys.argv[1], "pasta.json"), "w") as handle:
    json.dump({"pasta": network.pasta.pid, "anchor": network.anchor.pid}, handle)
os.write(int(sys.argv[2]), b"r")
signal.pause()
"""


@_LINUX_ONLY
def test_pasta_dies_with_a_killed_backend(internet_workspace, spawned):
    """#1130 test 17: the bootstrap arms PR_SET_PDEATHSIG before exec of pasta, so a backend
    killed without a shutdown takes pasta (and the anchor) with it."""
    ready = spawned.ready_pipe()
    backend = spawned.popen([sys.executable, "-c", _PASTA_STAND_IN, str(internet_workspace), str(ready.child_fd)],
                            ready=ready, cwd=str(_BACKEND))
    ready.wait(watchdog_seconds=120)
    pids = json.loads((internet_workspace / "pasta.json").read_text())
    pasta, anchor = os.pidfd_open(pids["pasta"]), os.pidfd_open(pids["anchor"])
    try:
        assert not select.select([pasta], [], [], 0)[0]
        backend.kill()
        backend.wait()
        readable, _, _ = select.select([pasta], [], [], 30)  # liveness watchdog only
        assert readable, "pasta outlived its killed backend"
        readable, _, _ = select.select([anchor], [], [], 30)
        assert readable, "the anchor outlived its killed backend"
    finally:
        os.close(pasta)
        os.close(anchor)


@_LINUX_ONLY
def test_without_pasta_commands_have_no_internet_and_never_the_host_network(internet_workspace, egress_tools):
    """#1130 Q1: pasta missing gives "Internet: off" with its reason, a private network with only lo,
    no name server, and never the host network (host loopback stays unreachable)."""
    import socket

    egress_tools(pasta_help=None)
    posture = process_tools_module._sandbox_posture()
    assert posture.isolated and posture.egress == "none" and posture.egress_reason == "pasta_missing"
    report = process_tools_module.process_sandbox_report()["agent_network"]
    assert report["egress_code"] == "agent_egress_unavailable:pasta_missing"
    for tool in (run_command, start_process):
        context = tool.get_approval_context({"command": "python3"})
        assert _INTERNET_OFF["pasta_missing"] in context["approval_notes"]
        assert context["network_egress"] == "none" and context["network_egress_reason"] == "pasta_missing"
    listener = socket.create_server(("127.0.0.1", 0))
    try:
        observed = _run_python(internet_workspace, "offline.py", f"""
import errno, json, socket
def connect(address, port):
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        client.connect((address, port))
        return "connected"
    except OSError as exc:
        return errno.errorcode.get(exc.errno, str(exc.errno))
    finally:
        client.close()
def lookup():
    try:
        return socket.gethostbyname("public.seraph.test")
    except OSError as exc:
        return "failed"
import fcntl, struct
def up(name):
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        return struct.unpack("16sH", fcntl.ioctl(probe, 0x8913, struct.pack("16sH", name.encode(), 0)))[1] & 1
    finally:
        probe.close()
print(json.dumps({{"up": sorted(name for _, name in socket.if_nameindex() if up(name)),
                  "public": connect("203.0.113.1", 80), "host_loopback": connect("127.0.0.1", {listener.getsockname()[1]}),
                  "lookup": lookup(), "resolv": open("/etc/resolv.conf").read()}}))
""")
    finally:
        listener.close()
    assert observed["up"] == ["lo"]
    assert observed["public"] == "ENETUNREACH" and observed["host_loopback"] == "ECONNREFUSED"
    assert observed["lookup"] == "failed" and "nameserver" not in observed["resolv"]


@_LINUX_ONLY
@pytest.mark.parametrize(("message", "reason"), [
    ("Couldn't open user namespace /proc/self/fd/7: Permission denied", "pasta_denied"),
    ("Failed to open() /dev/net/tun: No such device", "tun_unavailable"),
])
def test_a_pasta_refused_at_attach_falls_back_to_no_internet(internet_workspace, egress_tools, message, reason):
    """#1130 test 18: a pasta that passes the static checks but exits at attach gives its typed
    reason and a private network with no internet; the probe never offers the host network."""
    egress_tools(pasta_run=f"echo '{message}' >&2\nexit 1\n")
    posture = process_tools_module._sandbox_posture()
    assert posture.isolated and posture.egress == "none" and posture.egress_reason == reason


@_LINUX_ONLY
def test_a_fence_stops_a_network_setup_still_waiting_for_pasta(internet_workspace, egress_tools, monkeypatch):
    """A pasta that runs but never brings its interface up leaves the setup waiting on netlink
    (no clock); a workspace fence that begins then ends that wait, the launch fails typed, and
    the fence completes. Gated on the exact step: the setup consulted its interrupt while waiting."""
    real = process_tools_module._sandbox_posture()
    tools = egress_tools(pasta_run='exec "' + sys.executable + '" -c "import signal; signal.pause()"\n')
    # The real probe would wait on this pasta too, with no interrupt: the launch uses the real
    # posture with only the pasta binary replaced.
    stalled = dataclasses.replace(real, pasta_path=str(tools / "pasta"))
    monkeypatch.setattr(process_tools_module, "_sandbox_posture", lambda: stalled)
    waiting = threading.Event()
    real_interrupted = process_runtime_manager._network_setup_interrupted

    def observed_interrupted(key):
        check = real_interrupted(key)

        def interrupted():
            stop = check()
            waiting.set()
            return stop

        return interrupted

    monkeypatch.setattr(process_runtime_manager, "_network_setup_interrupted", observed_interrupted)
    outcome: dict = {}

    def launch():
        try:
            process_runtime_manager.run_command(command="git", args_json=json.dumps(["--version"]), timeout_seconds=60)
        except Exception as exc:  # the expected typed refusal
            outcome["error"] = str(exc)

    thread = threading.Thread(target=launch)
    thread.start()
    assert waiting.wait(60), "liveness watchdog: the setup never waited"
    with process_runtime_manager.launches_blocked():
        outcome["fenced"] = True
    thread.join(60)
    assert not thread.is_alive()
    assert outcome["fenced"] is True
    assert outcome["error"].startswith("process_isolation_unavailable:agent_network_failed")
    assert None not in process_runtime_manager._networks


_IPV6_STATE_CHECK = process_isolation.IPV6_STATE_SOURCE + r"""
import json, runpy, sys
disable_ipv6 = runpy.run_path(sys.argv[1])["disable_ipv6"]
before = ipv6_state("seraph0")
disable_ipv6("seraph0")
print(json.dumps({"before": before, "after": ipv6_state("seraph0"), "missing": ipv6_state("seraph9"),
                  "kernel_ipv6": os.path.exists("/proc/sys/net/ipv6")}))
"""


@_LINUX_ONLY
def test_the_ipv6_check_sees_an_interface_whose_ipv6_was_left_on():
    """#1418: the state the probe and the world require is "off" only because ``disable_ipv6`` ran.
    A real interface in a test-owned network namespace; pasta is not needed."""
    unshare, ip = shutil.which("unshare"), shutil.which("ip", path=process_isolation.EGRESS_TOOL_PATH)
    if unshare is None or ip is None:
        isolation_unavailable("unshare (util-linux) or ip (iproute2) is missing")
    namespace = [unshare, "--user", "--map-root-user", "--net"]
    create = [ip, "link", "add", "seraph0", "type", "veth", "peer", "name", "peer0"]
    allowed = subprocess.run([*namespace, *create], capture_output=True, text=True)
    if allowed.returncode != 0:
        isolation_unavailable(f"no test-owned network namespace: {allowed.stderr.strip()}")
    completed = subprocess.run(
        [*namespace, "/bin/sh", "-c", '"$@" && exec "$PYTHON" -c "$CHECK" "$BOOTSTRAP"', "sh", *create],
        capture_output=True, text=True,
        env={**os.environ, "PYTHON": sys.executable, "CHECK": _IPV6_STATE_CHECK, "BOOTSTRAP": process_limit_bootstrap.__file__})
    assert completed.returncode == 0, completed.stderr[-4000:]
    seen = json.loads(completed.stdout)
    if not seen["kernel_ipv6"]:
        isolation_unavailable("this kernel has no IPv6")
    assert (seen["before"], seen["after"], seen["missing"]) == ("on", "off", "unknown")


def test_the_probe_requires_ipv6_off_not_just_a_refused_connect():
    """#1418: a link-local connect that fails for another reason does not pass the probe."""
    candidate = process_isolation.ProcessIsolationPosture("isolated", egress="pasta")
    result = {"visible": [], "nested_userns": "denied", "pid1": "bwrap", "rw": "ok", "ro": errno.EROFS,
              "denied": errno.EACCES, "level": errno.EROFS, "host_abstract_socket": "ECONNREFUSED",
              "interfaces_up": process_isolation.interfaces_up("pasta"), "blocked": ["EACCES"],
              "ipv6": "refused", "ipv6_state": "off"}
    assert process_isolation._probe_matches(result, candidate) is True
    for state in ("on", "unknown"):
        assert process_isolation._probe_matches({**result, "ipv6_state": state}, candidate) is False


@_LINUX_ONLY
def test_internet_reaches_a_public_stand_in_and_nothing_local(internet_workspace, tmp_path):
    """#1130 tests 4, 5, 11 and 12 in a test-owned namespace world (no real internet):

    - a command reaches 203.0.113.1 (TEST-NET-3 stand-in internet) through pasta;
    - names resolve only through pasta's forward (192.0.2.53) to the host's loopback resolver,
      which the command cannot query directly;
    - the host's own address, its loopback, metadata and private ranges are refused;
    - an address the host gains while the session's network lives is blocked from the next launch;
    - teardown stops pasta.
    """
    unshare = shutil.which("unshare")
    if unshare is None:
        isolation_unavailable("unshare (util-linux) is missing")
    workspace = tmp_path / "world-workspace"
    workspace.mkdir()
    for name in ("work", "notes"):
        (workspace / name).mkdir()
    completed = subprocess.run(
        [unshare, "--user", "--map-root-user", "--net", "--mount", sys.executable, "-m",
         "tests.support.agent_egress_world", json.dumps({"workspace": str(workspace)})],
        cwd=str(_BACKEND), capture_output=True, text=True, env={**os.environ, "WORKSPACE_DIR": str(workspace)})
    assert completed.returncode == 0, completed.stderr[-4000:]
    world = json.loads(completed.stdout.strip().splitlines()[-1])
    assert world["report"]["agent_network"]["egress"] == "pasta", world["report"]
    first, second = world["first"], world["second"]
    for run in (first, second):
        assert run["public"] == "connected:public-hello", run
        assert run["lookup"] == "203.0.113.1" and run["dns_forward"] == "answered:203.0.113.1"
        assert run["dns_host_resolver"] == "ECONNREFUSED"  # 127.0.0.53 is the agent's own lo
        assert run["dns_host_address"] == "EACCES" and run["host_address"] == "EACCES"
        assert run["host_loopback"] == "ECONNREFUSED"
        for label in ("metadata", "private_10", "private_172", "private_192", "cgnat"):
            assert run[label] == "EACCES", (label, run)
    assert second["added_host_address"] == "EACCES"
    assert world["first_host_blocks"] == ["198.51.100.1/32", "203.0.112.0/24"]
    assert world["second_host_blocks"] == ["198.51.100.1/32", "198.51.100.77/32", "203.0.112.0/24"]
    assert world["same_network"] is True
    for run in (first, second):
        # S1: pasta never maps the gateway to host loopback (--no-map-gw).
        assert run["gateway_to_host_loopback"] == "connected:gateway-remote", run
        # S5: an AnyIP local route of the host (203.0.112.0/24 on lo) is blocked as a whole prefix.
        assert run["anyip_host"] == "EACCES", run
        # S2: no IPv6 at all (the kernel's own state, #1418: an errno alone also fits IPv6 left on), and v4-mapped IPv6 still meets the IPv4 blocks.
        assert run["ipv6_state"] == "off", run
        assert run["ipv6_link_local"] not in ("connected:host-service", "connected:host-loopback"), run
        assert run["ipv6_link_local"].startswith(("EADDRNOTAVAIL", "ENETUNREACH", "EINVAL", "EACCES", "no_interface")), run
        assert run["ipv6_mapped_private"] == "EACCES", run
        assert run["ipv6_mapped_host"] == "EACCES", run
    # The only DNS client the host resolver ever saw is pasta, on the host side.
    assert world["resolver_queries_from"] == ["127.0.0.1"]
    assert world["teardown"]["agent_network"] == "stopped" and world["pasta_after_teardown"] == "gone"


@_LINUX_ONLY
def test_a_fence_ends_a_probe_waiting_for_a_pasta_that_never_comes_up(internet_workspace, egress_tools):
    """A pasta that stays alive but never brings seraph0 up cannot hang the probe: the fence or
    shutdown interrupt ends the probe network's wait, and the probe reports probe_failed without
    caching anything. Gated on the exact step: the setup consulted its interrupt while waiting."""
    runtime, _executables = process_tools_module._sandbox_runtime()
    egress_tools(pasta_run='exec "' + sys.executable + '" -c "import signal; signal.pause()"\n')
    waiting, stop = threading.Event(), threading.Event()

    def interrupted() -> bool:
        waiting.set()
        return stop.is_set()

    outcome: dict = {}
    thread = threading.Thread(target=lambda: outcome.update(posture=process_isolation.probe(
        runtime, use_cache=False, interrupted=interrupted)))
    thread.start()
    assert waiting.wait(60), "liveness watchdog: the probe never waited for pasta"
    assert thread.is_alive()  # still waiting: no clock ends it
    stop.set()
    thread.join(60)
    assert not thread.is_alive()
    assert outcome["posture"].isolated is False and outcome["posture"].reason == "probe_failed"


@_LINUX_ONLY
def test_the_host_probe_is_given_the_fence_interrupt(internet_workspace, monkeypatch):
    """_sandbox_posture() passes the manager's launch fence (also held at shutdown) to the probe."""
    seen = {}

    def probe(runtime, **kwargs):
        seen.update(kwargs)
        return process_isolation.ProcessIsolationPosture("unavailable", reason="probe_failed")

    monkeypatch.setattr(process_isolation, "probe", probe)
    process_tools_module._sandbox_posture()
    assert seen["interrupted"] == process_runtime_manager.launches_refused
    assert seen["interrupted"]() is False
    with process_runtime_manager.launches_blocked():
        assert seen["interrupted"]() is True

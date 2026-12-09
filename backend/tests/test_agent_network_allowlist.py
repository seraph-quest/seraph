"""The operator allow-list for agent commands' private network (#1130 slice 3, ADR-039).

Validator, consent text, posture digest and restart decisions run on every
host. The Linux tests use real bwrap and real pasta (package ``passt``) through
the ``internet_workspace`` fixture: a host without them skips, except where
``SERAPH_REQUIRE_REPO_ISOLATION_TESTS=1`` (CI) makes that a failure. No packet
leaves the box: the allowed and refused services are host loopback listeners of
a test-owned child process, and the local-network entry is checked by its route
only.
"""
from __future__ import annotations

import dataclasses
import json
import socket
import stat
import sys

import pytest

from config.settings import settings
from src.execution import agent_network_allowlist as allowlist_store
from src.execution import process_isolation
from src.tools import process_tools as process_tools_module
from src.tools.process_tools import process_runtime_manager, run_command, start_process
from tests.support.processes import spawned  # noqa: F401 - fixture
from tests.test_agent_network_egress import internet_workspace  # noqa: F401 - fixture

_LINUX_ONLY = pytest.mark.skipif(sys.platform != "linux", reason="real bwrap and pasta are Linux-only")
AllowList = process_isolation.AgentNetworkAllowList


def _tcp(port: int) -> dict:
    return {"kind": "this_computer", "protocol": "tcp", "port": port}


def _udp(port: int) -> dict:
    return {"kind": "this_computer", "protocol": "udp", "port": port}


def _lan(address: str) -> dict:
    return {"kind": "local_network", "address": address}


def _posture(**changes) -> process_isolation.ProcessIsolationPosture:
    base = process_isolation.ProcessIsolationPosture("isolated", bwrap_path="/usr/bin/bwrap", bwrap_sha256="b" * 64,
                                                     probe_sha256="p" * 64, egress="pasta",
                                                     pasta_path="/usr/bin/pasta", pasta_sha256="a" * 64,
                                                     ip_path="/usr/sbin/ip")
    return dataclasses.replace(base, **changes)


@pytest.fixture
def allowlist_workspace(tmp_path, monkeypatch, real_process_sandbox_gate):
    root = tmp_path.resolve()
    monkeypatch.setattr(settings, "workspace_dir", str(root))
    process_runtime_manager.reset_for_tests()
    yield root
    process_runtime_manager.reset_for_tests()


# ------------------------------------------------------------ the validator

def test_an_entry_naming_seraphs_port_is_refused_by_the_settings_validator(allowlist_workspace, monkeypatch):
    """#1130 test 9: Seraph's own listener port (and the reserved backend and ingress ports) can
    never be an entry, for TCP or UDP: in no-login mode it would hand over operator authority."""
    for port in sorted(allowlist_store.RESERVED_PORTS):
        for entry in (_tcp(port), _udp(port)):
            with pytest.raises(allowlist_store.AllowListInvalid) as refused:
                allowlist_store.parse_entries([entry])
            assert refused.value.reason == "seraph_port" and refused.value.index == 0
    # The configured native production port, whatever it is.
    monkeypatch.setenv("PROD_HOST_BACKEND_PORT", "18003")
    with pytest.raises(allowlist_store.AllowListInvalid, match="Seraph's own"):
        allowlist_store.parse_entries([_tcp(11434), _tcp(18003)])
    assert allowlist_store.parse_entries([_tcp(11434)]).tcp_ports == (11434,)
    assert not allowlist_store.settings_path().exists()


def test_frontend_dev_server_ports_that_proxy_to_seraph_are_refused(allowlist_workspace, monkeypatch):
    """#1426 review: the Vite dev server proxies /api and /ws to the backend (X-Forwarded-For from
    127.0.0.1), so its ports would let an agent act as the operator and rewrite this very list:
    3001 (./manage.sh local), 5173 (Vite's default), 3000 (the dev compose port) and the frontend
    port manage.sh passes to the backend are refused like the backend's own."""
    for port in (3000, 3001, 5173):
        assert port in allowlist_store.RESERVED_PORTS
        with pytest.raises(allowlist_store.AllowListInvalid) as refused:
            allowlist_store.parse_entries([_tcp(port)])
        assert refused.value.reason == "seraph_port"
    monkeypatch.setenv("LOCAL_FRONTEND_PORT", "13001")
    with pytest.raises(allowlist_store.AllowListInvalid, match="Seraph's own"):
        allowlist_store.parse_entries([_udp(13001)])


def test_manage_sh_passes_the_local_ports_to_the_backend():
    """manage.sh sets LOCAL_FRONTEND_PORT's default after ``set +a`` (not exported), so the local
    backend launch passes both ports explicitly for the refusal above."""
    from pathlib import Path

    script = (Path(__file__).resolve().parents[2] / "manage.sh").read_text()
    environment = script[script.index("function local_backend_env()"):script.index("function local_backend_argv()")]
    assert '"LOCAL_BACKEND_PORT=$LOCAL_BACKEND_PORT"' in environment
    assert '"LOCAL_FRONTEND_PORT=$LOCAL_FRONTEND_PORT"' in environment


def test_unreadable_host_addresses_make_every_lan_entry_inactive(allowlist_workspace, monkeypatch):
    """#1426 review: without this computer's own addresses no LAN host can be shown not to be this
    computer (it would reach 0.0.0.0 listeners, Seraph's included): every LAN entry is out of
    effect with a visible reason, and a new one cannot be saved; port entries are unaffected."""
    allowlist_store.write([_tcp(11434), _lan("192.168.77.7")])

    def unreadable():
        raise OSError("fib_trie unreadable")

    with monkeypatch.context() as on_linux:
        on_linux.setattr(allowlist_store, "sys", type("Linux", (), {"platform": "linux"}))
        on_linux.setattr(allowlist_store, "local_networks", unreadable)
        assert allowlist_store._host_networks() is None  # unreadable, not "no addresses"
    monkeypatch.setattr(allowlist_store, "_host_networks", lambda: None)
    state = allowlist_store.state()
    assert state.effective == AllowList((11434,))
    assert state.inactive == ({"entry": _lan("192.168.77.7"), "reason": "host_addresses_unreadable"},)
    with pytest.raises(allowlist_store.AllowListInvalid) as refused:
        allowlist_store.write([_lan("192.168.77.8")])
    assert refused.value.reason == "host_addresses_unreadable"
    assert allowlist_store.write([_tcp(11434)])[0] == AllowList((11434,))


@pytest.mark.skipif(sys.platform != "linux", reason="this process's listeners are read from /proc")
def test_the_port_this_backend_listens_on_is_refused_whatever_it_is():
    """#1130 test 9, live: a port this process listens on (the backend's own listener) is refused."""
    listener = socket.create_server(("127.0.0.1", 0))
    try:
        port = listener.getsockname()[1]
        assert port in allowlist_store.listening_ports()
        with pytest.raises(allowlist_store.AllowListInvalid) as refused:
            allowlist_store.parse_entries([_tcp(port)])
        assert refused.value.reason == "seraph_port"
    finally:
        listener.close()
    assert port not in allowlist_store.listening_ports()


@pytest.mark.parametrize(("entry", "reason"), [
    (_lan("169.254.169.254"), "address_link_local"),
    (_lan("127.0.0.1"), "address_loopback"),
    (_lan("8.8.8.8"), "address_not_local"),
    (_lan("192.0.2.1"), "address_reserved"),
    (_lan("100.100.100.100"), "address_reserved"),  # Tailscale's local service on this computer
    (_lan("192.168.1.0/24"), "address_invalid"),
    (_lan("printer.lan"), "address_invalid"),
    (_lan("fd00::1"), "address_invalid"),
    (_tcp(0), "port_invalid"),
    (_tcp(65536), "port_invalid"),
    ({"kind": "this_computer", "protocol": "tcp", "port": "11434"}, "port_invalid"),
    ({"kind": "this_computer", "protocol": "sctp", "port": 11434}, "protocol_invalid"),
    ({"kind": "this_computer", "protocol": "tcp", "port": 11434, "address": "0.0.0.0"}, "entry_invalid"),
    ({"kind": "anything"}, "entry_invalid"),
])
def test_the_validator_refuses_every_entry_outside_the_two_shapes(entry, reason):
    with pytest.raises(allowlist_store.AllowListInvalid) as refused:
        allowlist_store.parse_entries([_tcp(11434), entry], refused_ports=(), host_networks=())
    assert refused.value.reason == reason and refused.value.index == 1


def test_the_validator_refuses_this_computers_own_address_and_too_many_entries():
    """A local-network entry that is this computer would reach every service on it, Seraph included."""
    with pytest.raises(allowlist_store.AllowListInvalid) as refused:
        allowlist_store.parse_entries([_lan("192.168.1.10")], refused_ports=(), host_networks=("192.168.1.10/32",))
    assert refused.value.reason == "address_this_computer"
    too_many = [_tcp(10000 + index) for index in range(process_isolation.ALLOWLIST_MAX_ENTRIES + 1)]
    with pytest.raises(allowlist_store.AllowListInvalid, match="at most"):
        allowlist_store.parse_entries(too_many, refused_ports=())
    allowed = allowlist_store.parse_entries([_lan("192.168.1.50"), _tcp(5432), _udp(5353), _lan("10.0.0.7"),
                                             _tcp(5432), _lan("100.64.3.4")], refused_ports=(), host_networks=())
    assert allowed == AllowList((5432,), (5353,), ("10.0.0.7", "100.64.3.4", "192.168.1.50"))


# ------------------------------------------------------ consent and posture

def test_the_consent_line_names_every_entry_in_effect():
    allowlist = AllowList((11434, 5432), (5353,), ("192.168.1.50",))
    note = ("You also allowed: 127.0.0.1:5432 (TCP), 127.0.0.1:11434 (TCP), 127.0.0.1:5353 (UDP) on this "
            "computer; 192.168.1.50 on your local network (all ports).")
    assert allowlist.note() == note
    assert AllowList((11434,)).note() == "You also allowed: 127.0.0.1:11434 (TCP) on this computer."
    assert AllowList(lan_hosts=("192.168.1.50",)).note() == (
        "You also allowed: 192.168.1.50 on your local network (all ports).")
    assert process_isolation.EMPTY_ALLOWLIST.note() is None
    for tool in ("run_command", "start_process"):
        posture = _posture(allowlist=allowlist)
        lines = process_isolation.approval_lines(tool, {}, internet_note=posture.internet_note,
                                                 allowlist_note=posture.allowlist_note)
        assert lines[lines.index(posture.internet_note) + 1] == note
        plain = process_isolation.approval_lines(tool, {}, internet_note=posture.internet_note)
        assert not any(line.startswith("You also allowed") for line in plain)


def test_the_allowlist_is_part_of_the_posture_digest():
    """#1130 slice 3 digest test: each entry kind changes the digest, so an approval given before
    a change no longer matches at launch (process_isolation_posture_changed); the same entries in
    another order give the same digest."""
    base = _posture()
    fields = base.approval_fields()
    assert fields["network_allowlist_sha256"] == process_isolation.EMPTY_ALLOWLIST.digest
    assert fields["host_loopback_reachable"] is False and fields["local_network_reachable"] is False
    variants = [AllowList((11434,)), AllowList((11434, 5432)), AllowList(udp_ports=(11434,)),
                AllowList(lan_hosts=("192.168.1.50",)), AllowList(lan_hosts=("192.168.1.51",))]
    digests = {base.digest, *(_posture(allowlist=variant).digest for variant in variants)}
    assert len(digests) == len(variants) + 1
    assert _posture(allowlist=AllowList((5432, 11434))).digest == _posture(allowlist=AllowList((11434, 5432))).digest
    ports = _posture(allowlist=AllowList((11434,))).approval_fields()
    assert ports["host_loopback_reachable"] == "allow_listed_ports_only"
    assert ports["local_network_reachable"] is False
    hosts = _posture(allowlist=AllowList(lan_hosts=("192.168.1.50",))).approval_fields()
    assert hosts["host_loopback_reachable"] is False and hosts["local_network_reachable"] == "allow_listed_hosts_only"


def test_an_approval_given_before_an_allowlist_change_is_refused_at_launch(monkeypatch):
    before = _posture()
    after = _posture(allowlist=AllowList((11434,)))
    monkeypatch.setattr(process_tools_module, "_sandbox_posture", lambda: after)
    monkeypatch.setattr(process_tools_module, "_approved_posture_digest", lambda: before.digest)
    with pytest.raises(process_isolation.ProcessIsolationBlocked) as refused:
        process_tools_module._require_sandbox_posture()
    assert refused.value.code == process_isolation.POSTURE_CHANGED
    monkeypatch.setattr(process_tools_module, "_approved_posture_digest", lambda: after.digest)
    assert process_tools_module._require_sandbox_posture() is after


def test_the_allowlist_is_in_effect_only_with_internet_through_pasta(allowlist_workspace):
    """Without pasta there is no path to host loopback or the local network: the posture carries none."""
    allowlist_store.write([_tcp(11434), _lan("192.168.77.7")])
    online = process_tools_module._with_operator_allowlist(_posture())
    assert online.allowlist == AllowList((11434,), (), ("192.168.77.7",))
    offline = _posture(egress="none", egress_reason="pasta_missing", pasta_path=None, pasta_sha256=None)
    assert process_tools_module._with_operator_allowlist(offline).allowlist == process_isolation.EMPTY_ALLOWLIST
    unavailable = process_isolation.ProcessIsolationPosture("unavailable", reason="bwrap_missing")
    assert process_tools_module._with_operator_allowlist(unavailable) is unavailable
    report = process_isolation.host_report(online)["agent_network"]
    assert report["allowlist"] == {"tcp": [11434], "udp": [], "lan": ["192.168.77.7"]}
    assert report["allowlist_note"] == online.allowlist_note


def test_saved_entries_that_became_unsafe_are_kept_but_not_in_effect(allowlist_workspace, monkeypatch):
    """A restored or older file is validated again at each read: an entry that now names a Seraph
    port, or a host that is now this computer, is shown with its reason and never applied."""
    allowlist_store.settings_path().write_text(json.dumps({
        "schema_version": allowlist_store.SCHEMA_VERSION,
        "entries": [_tcp(8004), _tcp(11434), _lan("192.168.1.10"), _lan("192.168.1.50")]}))
    monkeypatch.setattr(allowlist_store, "_host_networks", lambda: ("192.168.1.0/28",))
    state = allowlist_store.state()
    assert state.error_code is None
    assert state.configured == AllowList((8004, 11434), (), ("192.168.1.10", "192.168.1.50"))
    assert state.effective == AllowList((11434,), (), ("192.168.1.50",))
    assert {item["reason"] for item in state.inactive} == {"seraph_port", "address_this_computer"}


def test_an_unreadable_or_widened_file_means_no_allowlist(allowlist_workspace):
    path = allowlist_store.settings_path()
    for content in ("{broken", json.dumps({"schema_version": "other", "entries": []}),
                    json.dumps({"schema_version": allowlist_store.SCHEMA_VERSION,
                                "entries": [_lan("169.254.169.254")]})):
        path.write_text(content)
        state = allowlist_store.state()
        assert state.error_code == allowlist_store.SETTINGS_UNREADABLE
        assert state.effective == process_isolation.EMPTY_ALLOWLIST


def test_a_save_is_private_atomic_and_reports_a_real_change(allowlist_workspace):
    saved, changed = allowlist_store.write([_tcp(11434)])
    assert saved == AllowList((11434,)) and changed is True
    path = allowlist_store.settings_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text())["entries"] == [_tcp(11434)]
    assert allowlist_store.write([_tcp(11434)]) == (saved, False)
    assert allowlist_store.write([]) == (process_isolation.EMPTY_ALLOWLIST, True)
    assert [item.name for item in allowlist_workspace.iterdir()] == ["agent-network-settings.json"]


# ---------------------------------------------------------- pasta and routes

def test_pasta_forwards_exactly_the_allowed_loopback_ports():
    argv = process_isolation.pasta_argv("/usr/bin/pasta", 7, 8, AllowList((11434, 5432), (5353,)))
    assert argv[argv.index("-T") + 1] == "5432,11434" and argv[argv.index("-U") + 1] == "5353"
    assert argv[argv.index("-t") + 1] == "none" and argv[argv.index("-u") + 1] == "none"
    assert "--no-map-gw" in argv
    assert process_isolation.pasta_argv("/usr/bin/pasta", 7, 8) == process_isolation.pasta_argv(
        "/usr/bin/pasta", 7, 8, process_isolation.EMPTY_ALLOWLIST)


def test_local_network_hosts_get_a_route_more_specific_than_the_blocked_range():
    allowlist = AllowList(lan_hosts=("192.168.1.50", "10.0.0.7"))
    assert allowlist.lan_routes_batch() == ("route replace 10.0.0.7/32 via 192.0.2.1 dev seraph0\n"
                                            "route replace 192.168.1.50/32 via 192.0.2.1 dev seraph0\n")
    assert process_isolation.EMPTY_ALLOWLIST.lan_routes_batch() == ""


class _Pasta:
    def __init__(self):
        self.killed = False
        self.returncode = None

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self):
        return self.returncode


class _RestartingNetwork(process_isolation.AgentNetwork):
    def __init__(self, *, fail: bool = False):  # noqa: D107 - no anchor: only the restart decisions run
        self.egress, self.host_blocks, self.broken, self.fail = "pasta", ("203.0.113.9/32",), False, fail
        self.allowlist = process_isolation.EMPTY_ALLOWLIST
        self.pasta, self.pasta_pidfd, self.pasta_stderr_fd = _Pasta(), None, None
        self.old = self.pasta
        self.attached: list = []

    def attach_pasta(self, posture, host_blocks, *, interrupted=None, restart=False):
        self.attached.append((posture.allowlist, tuple(host_blocks), restart))
        self.pasta = _Pasta()
        if self.fail:
            raise process_isolation.AgentNetworkFailed("pasta exited", egress="pasta_denied")
        self.allowlist = posture.allowlist


def test_a_restart_stops_the_old_pasta_before_the_new_one_and_never_trusts_a_failure():
    """The old pasta is killed and reaped first (its forwards and routes go with it); the new one
    gets only the allow-list routes; a failed restart leaves no pasta and a broken network."""
    network = _RestartingNetwork()
    posture = _posture(allowlist=AllowList((11434,), (), ("192.168.1.50",)))
    network.restart_pasta(posture)
    assert network.old.killed is True
    assert network.attached == [(posture.allowlist, ("203.0.113.9/32",), True)]
    assert network.allowlist == posture.allowlist and network.broken is False
    failing = _RestartingNetwork(fail=True)
    with pytest.raises(process_isolation.AgentNetworkFailed):
        failing.restart_pasta(posture)
    assert failing.broken is True and failing.pasta.killed is True
    assert failing.allowlist == process_isolation.EMPTY_ALLOWLIST


def test_a_launch_restarts_pasta_of_a_network_built_with_another_allowlist(allowlist_workspace, monkeypatch):
    """The launch-time check (covers a change the Settings write could not apply, or a restore)."""
    from tests.test_process_isolation import _FakeNetwork

    network = _FakeNetwork("session")
    network.egress = "pasta"
    monkeypatch.setattr(process_isolation, "host_addresses", lambda: ())
    process_runtime_manager._networks["session-a"] = network
    posture = _posture(allowlist=AllowList((11434,)))
    try:
        for _ in range(2):
            assert process_tools_module._launcher.run(
                lambda: process_runtime_manager._agent_network("session-a", posture)) is network
        assert network.restarts == [posture.allowlist]  # once: the second launch found it current
    finally:
        process_runtime_manager._networks.clear()


def test_a_settings_change_restarts_only_live_internet_networks_built_with_another_list(
        allowlist_workspace, monkeypatch):
    """Event-keyed: the Settings write calls this once per real change; no watcher, no clock.
    Nothing is touched while a workspace fence holds launches (the fence stops every network)."""
    from tests.test_process_isolation import _FakeNetwork

    posture = _posture(allowlist=AllowList((11434,)))
    monkeypatch.setattr(process_tools_module, "_sandbox_posture", lambda: posture)
    stale, current, offline, dead = (_FakeNetwork(name) for name in ("stale", "current", "offline", "dead"))
    for network in (stale, current, dead):
        network.egress = "pasta"
    current.allowlist = posture.allowlist
    dead.dead = True
    process_runtime_manager._networks.update({"a": stale, "b": current, "c": offline, "d": dead})
    try:
        with process_runtime_manager.launches_blocked():
            assert process_runtime_manager.apply_agent_network_allowlist() == {"restarted": 0, "failed": 0}
        assert stale.restarts == []
        assert process_runtime_manager.apply_agent_network_allowlist() == {"restarted": 1, "failed": 0}
        assert stale.restarts == [posture.allowlist]
        assert current.restarts == offline.restarts == dead.restarts == []
        assert process_runtime_manager.apply_agent_network_allowlist() == {"restarted": 0, "failed": 0}
    finally:
        process_runtime_manager._networks.clear()


def test_applies_run_in_order_and_each_applies_the_list_saved_when_it_runs(allowlist_workspace, monkeypatch):
    """#1426 review: two quick saves never leave the older list applied. The posture is read on the
    launcher thread inside the apply, so an apply queued before a newer save applies the newer list.
    Gated on events: the launcher is held, the first apply is queued, then the second save lands."""
    import threading

    from tests.test_process_isolation import _FakeNetwork

    monkeypatch.setattr(process_tools_module, "_sandbox_posture",
                        lambda: process_tools_module._with_operator_allowlist(_posture()))
    network = _FakeNetwork("session")
    network.egress = "pasta"
    process_runtime_manager._networks["a"] = network
    launcher = process_tools_module._launcher
    held, release, queued = threading.Event(), threading.Event(), threading.Event()
    real_queue = launcher._queue

    class _Watched:  # the same queue; a put also signals that the apply is queued
        def put(self, item):
            real_queue.put(item)
            queued.set()

        def get(self):
            return real_queue.get()

    holder = threading.Thread(target=lambda: launcher.run(lambda: (held.set(), release.wait())))
    holder.start()
    try:
        assert held.wait(60), "liveness watchdog: the launcher never ran the holder"
        allowlist_store.write([_tcp(11434)])  # save A
        monkeypatch.setattr(launcher, "_queue", _Watched())
        outcome: dict = {}
        first = threading.Thread(target=lambda: outcome.update(
            first=process_runtime_manager.apply_agent_network_allowlist()))
        first.start()
        assert queued.wait(60), "liveness watchdog: the first apply was never queued"
        allowlist_store.write([_tcp(5432)])  # save B, while A's apply waits
        release.set()
        first.join(60)
        assert outcome["first"] == {"restarted": 1, "failed": 0}
        assert network.restarts == [AllowList((5432,))]  # B, never A
        assert process_runtime_manager.apply_agent_network_allowlist() == {"restarted": 0, "failed": 0}
    finally:
        release.set()
        holder.join(60)
        process_runtime_manager._networks.clear()


def test_a_change_that_cannot_be_applied_leaves_no_network_on_the_wider_list(allowlist_workspace, monkeypatch):
    """#1426 review: any failure (not only AgentNetworkFailed/OSError), and a posture that cannot be
    read, drops the network's pasta and marks it broken; nothing keeps the older, wider list."""
    from tests.test_process_isolation import _FakeNetwork

    class _Failing(_FakeNetwork):
        def __init__(self, name, error):
            super().__init__(name)
            self.egress, self.error, self.dropped = "pasta", error, 0

        def restart_pasta(self, posture, *, interrupted=None):
            raise self.error

        def drop_egress(self):
            self.dropped += 1

    wide = AllowList((11434, 5432))
    posture = _posture(allowlist=AllowList((11434,)))
    monkeypatch.setattr(process_tools_module, "_sandbox_posture", lambda: posture)
    odd, failed = _Failing("odd", RuntimeError("unexpected")), _Failing("failed", OSError("pasta"))
    for network in (odd, failed):
        network.allowlist = wide
    process_runtime_manager._networks.update({"a": odd, "b": failed})
    try:
        assert process_runtime_manager.apply_agent_network_allowlist() == {"restarted": 0, "failed": 2}
        assert odd.dropped == failed.dropped == 1

        def broken_posture():
            raise RuntimeError("probe raised")

        monkeypatch.setattr(process_tools_module, "_sandbox_posture", broken_posture)
        healthy = _FakeNetwork("healthy")
        healthy.egress, healthy.allowlist = "pasta", wide
        healthy.dropped = 0
        healthy.drop_egress = lambda: setattr(healthy, "dropped", healthy.dropped + 1)
        process_runtime_manager._networks.clear()
        process_runtime_manager._networks["c"] = healthy
        assert process_runtime_manager.apply_agent_network_allowlist() == {"restarted": 0, "failed": 1}
        assert healthy.dropped == 1 and healthy.restarts == []
    finally:
        process_runtime_manager._networks.clear()


def test_dropping_egress_kills_pasta_and_retires_the_network():
    network = _RestartingNetwork()
    network.drop_egress()
    assert network.old.killed is True and network.broken is True


# --------------------------------------------------------------- Settings API

@pytest.mark.asyncio
async def test_the_allowlist_round_trips_through_settings_and_refuses_seraphs_port(client, allowlist_workspace,
                                                                                    monkeypatch):
    applied = []
    monkeypatch.setattr(process_runtime_manager, "apply_agent_network_allowlist",
                        lambda: applied.append(True) or {"restarted": 0, "failed": 0})
    initial = (await client.get("/api/settings/agent-network-allowlist")).json()
    assert initial["entries"] == [] and initial["error_code"] is None
    assert 8004 in initial["refused_ports"]

    refused = await client.put("/api/settings/agent-network-allowlist", json={"entries": [_tcp(8004)]})
    assert refused.status_code == 422
    assert refused.json()["detail"]["reason"] == "seraph_port" and refused.json()["detail"]["entry"] == 0
    for port in (3001, 5173):  # the dev servers proxy /api to Seraph
        proxied = await client.put("/api/settings/agent-network-allowlist", json={"entries": [_tcp(port)]})
        assert proxied.status_code == 422 and proxied.json()["detail"]["reason"] == "seraph_port"
    assert not allowlist_store.settings_path().exists() and applied == []

    saved = await client.put("/api/settings/agent-network-allowlist",
                             json={"entries": [_tcp(11434), _lan("192.168.77.7")]})
    assert saved.status_code == 200
    body = saved.json()
    assert body["entries"] == [_tcp(11434), _lan("192.168.77.7")]
    assert body["changed"] is True and applied == [True]
    if body["status"] == "inactive":  # no internet through pasta on this host
        assert body["effective_entries"] == [] and body["consent_note"] is None
        assert body["inactive_reason"] in {"sandbox_unavailable", "internet_off"}
    else:
        assert body["effective_entries"] == body["entries"]
        assert body["consent_note"].startswith("You also allowed: 127.0.0.1:11434 (TCP)")

    again = (await client.put("/api/settings/agent-network-allowlist",
                              json={"entries": [_lan("192.168.77.7"), _tcp(11434)]})).json()
    assert again["changed"] is False and applied == [True]
    assert (await client.put("/api/settings/agent-network-allowlist", json={"bogus": []})).status_code == 422


# --------------------------------------------------------------- Linux

_HOST_SERVICES = """
import json, os, select, socket, sys
servers = [socket.create_server(("127.0.0.1", 0)) for _ in range(2)]
with open(sys.argv[1], "w") as handle:
    json.dump([server.getsockname()[1] for server in servers], handle)
os.write(int(sys.argv[2]), b"r")
while True:
    ready, _, _ = select.select(servers, [], [])
    for server in ready:
        connection, _ = server.accept()
        connection.sendall(b"service-%d" % server.getsockname()[1])
        connection.close()
"""

_PROBE = r"""
import errno, json, socket, subprocess
def connect(address, port):
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        client.connect((address, port))
        return "connected:" + client.recv(64).decode()
    except OSError as exc:
        return errno.errorcode.get(exc.errno, str(exc.errno))
    finally:
        client.close()
def bind(port):
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        server.bind(("127.0.0.1", port))
        return "bound"
    except OSError as exc:
        return errno.errorcode.get(exc.errno, str(exc.errno))
    finally:
        server.close()
routes = subprocess.run(["/usr/sbin/ip", "-4", "route", "show"], capture_output=True, text=True).stdout
print(json.dumps({"ports": {str(port): connect("127.0.0.1", port) for port in PORTS},
                  "bind": {str(port): bind(port) for port in PORTS},
                  "lan_neighbour": connect("192.168.77.8", 80),
                  "routes": [line.strip() for line in routes.splitlines()]}))
"""


@_LINUX_ONLY
def test_an_allowed_loopback_port_reaches_the_host_and_only_that_port(internet_workspace, spawned):
    """#1130 test 13 plus the live restart: ``127.0.0.1:<port>`` reaches the host listener on that
    port and nothing else does; a Settings change restarts the session network's pasta in place
    (same namespace, its background process still running), and the old port is refused at once."""
    from tests.test_process_isolation import _session

    ready = spawned.ready_pipe()
    ports_file = internet_workspace / "host-ports.json"
    spawned.popen([sys.executable, "-I", "-c", _HOST_SERVICES, str(ports_file), str(ready.child_fd)], ready=ready)
    ready.wait(watchdog_seconds=60)
    first, second = json.loads(ports_file.read_text())
    ports_file.unlink()

    allowlist_store.write([_tcp(first), _lan("192.168.77.7")])
    for tool in (run_command, start_process):
        context = tool.get_approval_context({"command": "python3"})
        assert (f"You also allowed: 127.0.0.1:{first} (TCP) on this computer; 192.168.77.7 on your local "
                "network (all ports).") in context["approval_notes"]
        assert context["host_loopback_reachable"] == "allow_listed_ports_only"

    (internet_workspace / "work" / "idle.py").write_text("import signal\nsignal.pause()\n")
    (internet_workspace / "work" / "probe.py").write_text(f"PORTS = {[first, second]!r}\n" + _PROBE)

    def probe() -> dict:
        result = process_runtime_manager.run_command(command="python3", args_json=json.dumps(["work/probe.py"]),
                                                     timeout_seconds=60)
        assert result["exit_code"] == 0, result
        return json.loads(result["stdout"])

    with _session("allow-session"):
        process_runtime_manager.start_process(command="python3", args_json=json.dumps(["work/idle.py"]))
        network = process_runtime_manager._networks["allow-session"]
        netns = network.netns_inode
        observed = probe()
        assert observed["ports"] == {str(first): f"connected:service-{first}", str(second): "ECONNREFUSED"}
        assert observed["bind"][str(first)] == "EADDRINUSE"  # pasta holds it: no agent server can take it
        assert "192.168.77.7 via 192.0.2.1 dev seraph0" in observed["routes"]
        assert observed["lan_neighbour"] == "EACCES"  # the rest of the range stays blocked

        saved, changed = allowlist_store.write([_tcp(second)])
        assert changed is True
        old_pasta = network.pasta
        assert process_runtime_manager.apply_agent_network_allowlist() == {"restarted": 1, "failed": 0}
        assert old_pasta.returncode is not None and network.pasta is not old_pasta
        assert network.allowlist == saved
        observed = probe()
        assert process_runtime_manager._networks["allow-session"] is network and network.netns_inode == netns
        assert observed["ports"] == {str(first): "ECONNREFUSED", str(second): f"connected:service-{second}"}
        assert not any(line.startswith("192.168.77.7") for line in observed["routes"])
        assert observed["lan_neighbour"] == "EACCES"
    process_runtime_manager.stop_processes_for_session("allow-session")
    assert process_runtime_manager.last_session_cleanup_receipt["agent_network"] == "stopped"
    assert network.pasta.returncode is not None, "the restarted pasta outlived its session's teardown"

---
id: agent-session-network
title: "ADR-039: Agent session network"
---

# ADR-039: Agent session network

**Status:** Accepted under [#1130](https://github.com/seraph-quest/seraph/issues/1130)
(operator decisions of 2026-10-16 and the approval of all fourteen
recommended answers of design v2 on that issue), effective on the
independently reviewed merge to `develop`. [Development Status](../STATUS.md)
owns what is shipped. This ADR landed in three slices, all described as
built: 1 (the private session network), 2 (internet through `pasta`) and 3
(the operator allow-list).

**Decision class:** Target architecture

**Tracked work:** [#1130](https://github.com/seraph-quest/seraph/issues/1130).
The design v2 note and the operator's answers on that issue are the reviewed
inputs.

**Extends:** [ADR-038](./038-agent-process-sandbox.md) (the OS-enforced
workspace view for agent commands). ADR-038's network bullet and its
`start_process` residual point here.

## Context

After ADR-038, `run_command` had a fresh loopback-only network namespace and
`start_process` shared the host network namespace. Abstract Unix sockets
belong to the network namespace, so a background command could connect to
host abstract listeners, including X11 (`@/tmp/.X11-unix/X0`); with
`SI:localuser` that lets it type into the operator's desktop. It could also
reach every host loopback service, including Seraph's own API, which treats a
loopback client as the operator in the local no-login mode, plus the LAN and
cloud metadata. A seccomp filter cannot tell an abstract `connect()` from a
filesystem one, so the containment has to be a network namespace that the
host's sockets are not in. And because `run_command` had its own empty
namespace, the agent could not reach a server it had started with
`start_process`.

## Decision

### One agent network per session

Each operator session gets one **agent network**: a user namespace plus a
network namespace, created and owned by Seraph. Every `run_command` and
`start_process` of that session runs inside it. Launches with no session
(capability-execution adapters, for example) share one **unscoped** agent
network, matching the existing `None` process partition.

- The agent's commands reach the agent's own servers on `127.0.0.1`.
- Host loopback (Seraph's API and every other local service), host abstract
  sockets (X11, D-Bus) and other sessions' networks are not in the namespace,
  so they are unreachable.
- `run_command` keeps its own pid namespace per invocation, so it still
  cannot leave a daemon running; it only shares the network.

### The anchor

The namespaces are created by a tiny **anchor** sandbox
(`process_isolation.AgentNetwork`):

- `bwrap --unshare-user --unshare-net --unshare-pid --unshare-ipc
  --unshare-uts --die-with-parent --cap-drop ALL` with read-only `/usr`,
  `/etc` and the command runtime, running a fixed pause program that reads
  from a pipe Seraph holds. It gets no workspace, no agent argv and no agent
  input.
- It is forked from the sandbox launcher thread through
  `process_limit_bootstrap --parent-death-signal`, which arms
  `PR_SET_PDEATHSIG(SIGKILL)` before exec of bwrap and refuses to start if
  its parent is already gone. bwrap's own `--die-with-parent` is armed only
  once bwrap is running, so a backend that died during the anchor's creation
  could otherwise leave an anchor behind. The anchor dies with the backend
  process like every command sandbox (ADR-038).
- bwrap's `--info-fd` reports the namespace init's PID and its network
  namespace inode. Seraph takes a pidfd for that init, opens its `ns/net`,
  checks the inode against bwrap's report and against the backend's own
  network namespace, gets the **owning** user namespace with
  `ioctl(NS_GET_USERNS)`, and checks the pidfd is still alive (so the PID was
  never reused in between). Seraph holds the user and network namespace fds
  for the network's lifetime. Joins use these fds, never a `/proc/<pid>` path.
- A creation failure is an execution failure of the admitted call:
  `process_isolation_unavailable:agent_network_failed`, never a command
  result. It clears the cached probe, as a bwrap failure does.

### How a command joins

`process_limit_bootstrap.py` gains `--join-netns USERNS_FD NETNS_FD`. It is a
fresh single-threaded process with no backend imports, so `os.setns()` is
safe there:

1. `setns(userns_fd, CLONE_NEWUSER)`, then `setns(netns_fd, CLONE_NEWNET)`;
2. close both fds;
3. exec bwrap as before, but without `--unshare-net`.

A failed join prints `process_network_join_failed` and exits before bwrap:
the launch fails with `agent_network_failed` and never continues in the
backend's network. bwrap then makes its usual nested user, pid, ipc and uts
namespaces with `--cap-drop ALL` and `--disable-userns`. The command's
capabilities live in a child user namespace, so it cannot change the agent
network's links, addresses or routes.

The network is resolved on the launcher thread, in the same job as the fork
and under the launch ticket. Network stops also run on that thread. So a
network's fds cannot be released between its lookup and the fork, a
workspace fence waits for any creation in progress, and a session teardown's
network stop always comes after a launch of that session that was already
forking.

The in-sandbox guard (ADR-038) also checks the network itself. At the fork,
the guard's spec is bound to the inode of the agent network's namespace
(a joined launch's spec starts unbound, and an unbound spec is refused).
The guard requires `/proc/self/ns/net` to be exactly that namespace, so a
launch that ended up in another session's network, or in none (the host's),
stops as `agent_network_mismatch:netns` before the command runs. It then
checks which interfaces are up (`IFF_UP`) and requires exactly `lo`, or `lo`
plus pasta's interface `seraph0` when the posture has internet; anything else
stops the launch as `agent_network_mismatch:interfaces_up:<names>`.

Each network keeps the commands launched into it as members. The list is
pruned of exited commands at every fork with a check that never reaps
(`waitid(WNOWAIT)`): each leader belongs to its owner, whose verified stop
relies on an unreaped PID.

### Internet through pasta (slice 2)

When the host has `pasta` (package `passt`), `ip` (`iproute2`) and a usable
`/dev/net/tun`, every agent network gets internet. Seraph never runs `sudo`,
never creates host interfaces and never changes host firewall or sysctl
settings.

- **pasta** is started for each network right after its anchor, from the
  same thread, through `process_limit_bootstrap --parent-death-signal`
  (`PR_SET_PDEATHSIG` before exec), with fixed flags and no agent input:

  ```
  pasta --foreground --quiet -4 --config-net --no-dhcp --no-map-gw
        -t none -u none -T none -U none -I seraph0
        -a 192.0.2.2 -n 24 -g 192.0.2.1 --dns-forward 192.0.2.53
        --userns /proc/self/fd/<userns> --netns /proc/self/fd/<netns>
  ```

  `-t/-u none`: nothing on the host reaches into the agent network.
  `-T/-U none`: the agent network's `127.0.0.1` never reaches host loopback.
  `--no-map-gw`: the gateway is not host loopback. The TEST-NET-1 address
  means the namespace never holds a host address, so no host-LAN connected
  route can shadow the blocked ranges. `-I seraph0` names the interface so the
  guard can require exactly it (an addition to the design's flag list).
- **Blocked routes.** A fixed setup helper, the bootstrap joined to the
  anchor (`--join-netns`, then `--network-setup`), keeps only `CAP_NET_ADMIN`
  (inheritable, ambient, every other capability dropped from the bounding
  set) in the anchor's user namespace and execs `ip -batch -` on input Seraph
  generates. It adds `prohibit` routes for `0.0.0.0/8`, `10.0.0.0/8`,
  `100.64.0.0/10`, `169.254.0.0/16`, `172.16.0.0/12`, `192.168.0.0/16`,
  `192.0.0.0/24`, `198.18.0.0/15`, `224.0.0.0/4`, `240.0.0.0/4`, and one
  for each of the host's own local IPv4 routes those do not cover (read from
  the kernel's local table, `/proc/self/net/fib_trie`: every `/<n> host
  LOCAL` entry, so an interface address is a `/32` and an AnyIP local route
  its whole prefix). `127.0.0.0/8` needs none: it is the agent's own `lo`.
  **IPv4 only:** the helper also turns IPv6 off (`disable_ipv6`) for new
  interfaces and for `seraph0`, and prohibits `::/0` when the kernel has
  IPv6, so no link-local or other IPv6 path leaves the namespace;
  v4-mapped IPv6 addresses go through the IPv4 routes above. A blocked connect fails at once with `EACCES`;
  the routes also defeat DNS rebinding. Only the helper can change them: a
  command's capabilities are in a child user namespace.
- **Host addresses per launch.** At each launch (on the launcher thread) the
  host's addresses are re-read; the routes change (`route replace` / `route
  del`) only when the list really changed. A failed update marks the network
  broken, so it is rebuilt when nothing runs in it and refused with
  `agent_network_lost` otherwise; it is never used with unproven routes.
- **Readiness without a clock.** The helper subscribes to rtnetlink link,
  address and route events, then waits until `seraph0` is up with the
  default route, and reports `link_ready` before its `ip -batch`. Seraph
  waits on the helper's stdout (EOF when the helper and `ip` are gone) and on
  pasta's pidfd, whichever comes first. A workspace fence or the session's
  teardown that begins during the wait ends it (the setup re-reads that
  state as a startup does): the launch then fails with `agent_network_failed`
  and the fence proceeds.
- **pasta's stderr** is an anonymous file bounded by its `RLIMIT_FSIZE`;
  the bootstrap keeps `SIGXFSZ` ignored for pasta (`--ignore-sigxfsz`), so
  a write past the bound fails instead of killing pasta.
- **The probe's wait** for a probe network's interface also ends on the
  launch fence (held by workspace fences and shutdown); the probe then
  reports `probe_failed` and caches nothing.
- **DNS.** Each sandbox gets its own `resolv.conf` (bwrap `--ro-bind-data` at
  the resolved target of the host's `/etc/resolv.conf`, whose directory is
  created in the sandbox root when it lies outside `/etc` and `/usr`, as for
  systemd-resolved's stub file) naming `192.0.2.53`. pasta forwards only DNS
  sent there to the host's configured resolver, including one on host
  loopback. Without internet the file names no server, so lookups fail at
  once.
- **No pasta.** The probe checks, in order: pasta present in system
  directories, every flag above in `pasta --help`, `ip` present, and
  `/dev/net/tun` opening; then a real attach to a probe anchor whose joined
  run must see `lo` and `seraph0` up and cloud metadata and the host's own
  addresses refused with `EACCES`. A failure gives the typed reason
  `agent_egress_unavailable:pasta_missing`, `pasta_unsupported`,
  `iproute_missing`, `tun_unavailable`, `pasta_denied` (pasta exited at
  attach; `tun_unavailable` when its message names the tun device) or
  `probe_failed` (pasta ran but the interface or routes did not hold; an
  addition to the design's table), and the network is probed again without
  internet. Commands then run in the private network with no internet;
  never the host network. A network created later that fails on its internet
  side fails the launch with `agent_network_failed` and clears the cached
  probe, which decides again.
- **Posture change.** A network built for another egress than the current
  posture is never reused: it is replaced when nothing runs in it, and the
  launch is refused with `agent_network_changed` while something still does.

### Lifecycle

There is no on-disk network state and no timer (the operator allow-list's
Settings file is configuration, not network state).

| Event | What happens |
| --- | --- |
| First launch of a session (or of the unscoped partition) | The anchor is created (and, with internet, pasta and the blocked routes), then the command is forked joined to it. |
| A command ends: `run_command` returned, a `start_process` launch finished, or a background process was stopped and unregistered | If none of the network's commands still runs and the session has no registered background process, the network is released (stopped as at teardown, with the same `stopped` or `unknown` result, logged when unproven). This runs on the launcher thread, so a launch either forked first (its command keeps the network) or comes after and gets a fresh network; it never forks into a released one. So a session holds an anchor (three host processes and five backend descriptors) only while it uses it, never for the backend's whole life. A background process that exited on its own stays registered until it is stopped, and keeps its network until then. |
| Session teardown (`stop_processes_for_session`) | The session's processes are stopped and reaped (as before), then pasta is killed and reaped (with internet) and the anchor is stopped by identity: the anchor is killed and reaped, its namespace init gets `SIGKILL` through the pidfd, and the wait ends when the kernel reports the init gone on that pidfd. The receipt gains `agent_network: stopped`, `unknown` or `none`; `unknown` fails a fail-closed session delete, as an unknown process stop does. No network is created for a session whose teardown has begun. |
| Workspace fence (restore, recovery, rollback) and backend shutdown | After `stop_all_processes()` stops every process, every agent network is stopped. An unproven stop counts as `unknown` in the receipt, so a strict restore refuses. No network is created while launches are blocked, because creation runs under the launch ticket. |
| Backend crash or kill | The anchors and pasta die with the launcher thread (`PR_SET_PDEATHSIG` armed by the bootstrap, and `--die-with-parent`), and so do the commands (ADR-038). A namespace vanishes with its last member. A restart has no networks; they are created on demand. |
| Anchor or pasta died while the backend runs | Seen at the network's next launch (the held `Popen`s and pidfds; no watcher, no clock). If nothing launched into it still runs, it is released and rebuilt silently. If something still runs, the launch is refused with `process_isolation_unavailable:agent_network_lost` and the remedy "stop this session's background processes, then run the command again". Seraph never stops those processes on its own. |

### Probe and posture

- The host probe runs its fixed check twice: in a fresh unshared network,
  and joined to a probe agent network through the real bootstrap. The first
  must show only `lo` up, the second `lo` (plus `seraph0` with internet, see
  above), and both a host abstract Unix socket (a listener the probe binds)
  refusing the connection. An anchor or join that fails makes the
  host reason `agent_network_unavailable`, which blocks both tools before any
  approval is created, with the remedy "bubblewrap could not create a
  private network for agent commands; check that user namespaces are allowed
  for this user." A bwrap failure with `ENOSPC` (the user-namespace limit,
  `user.max_user_namespaces`, used up) has its own reason,
  `namespace_limit_reached`, instead of reading as a denial.
- The posture digest (`process_isolation_posture_sha256`) binds
  `network_namespace: session_agent_network`, `network_egress` (`pasta` or
  `none`), `network_pasta_sha256` (with internet) or `network_egress_reason`
  (without), `network_blocked_ranges_sha256`, `network_allowlist_sha256`
  (slice 3), `host_loopback_reachable` (`false`, or
  `allow_listed_ports_only`), `local_network_reachable` (`false`, or
  `allow_listed_hosts_only`) and `host_abstract_unix_sockets_reachable:
  false`. A change
  invalidates earlier approvals and refuses at launch with
  `process_isolation_posture_changed`.
- `process_sandbox_report()` has an `agent_network` block (`status`,
  `scope`, `egress`, `egress_note`, and without internet `egress_reason`,
  `egress_code` and `egress_remedy`). `list_processes` shows
  `network: session_internet` or `session_private` (`unscoped_*` without a
  session).

### Approval text

ADR-038's shared-network notes are removed: the localhost note, the
abstract-socket note and the no-login authority note. Both tools say:

> Network: this session's private network. Commands from this session can
> reach each other's servers on 127.0.0.1. They cannot reach Seraph, other
> services on this computer, your desktop session or other sessions' network
> servers.

(Unscoped launches: "Network: a private network shared by background tasks
that have no session. Commands on it can reach each other's servers on
127.0.0.1. …")

With internet:

> Internet: allowed. Blocked: your local network, cloud metadata addresses
> and this computer's own addresses. Name lookups use this computer's DNS
> resolver.

Without (the reason sentence follows the typed reason), for example:

> Internet: off. Reason: pasta is not installed (install the passt package to
> allow it).

`start_process` adds:

> Servers it starts cannot be opened from your browser.

With an operator allow-list in effect (below), both tools add one consent
line naming every entry, for example:

> You also allowed: 127.0.0.1:11434 (TCP) on this computer; 192.168.1.50 on
> your local network (all ports).

### Operator allow-list (slice 3)

Off by default. The operator sets it in Settings ("Local services agent
commands may reach", `GET`/`PUT /api/settings/agent-network-allowlist`); it
is stored in `agent-network-settings.json` in the workspace (canonical,
optional, read-only to agent tools and the sandbox view). Agents cannot widen
it: there is no tool for it, their network cannot reach Seraph's API, and the
file is not agent-writable.

- **Entries.** A port on this computer's loopback, TCP or UDP
  (`127.0.0.1:<port>`), built with pasta's own `-T <ports>` / `-U <ports>`:
  inside the agent network `127.0.0.1:<port>` reaches the host's
  `127.0.0.1:<port>` and no other port does, and pasta holds that port, so no
  agent server can bind it. Or one host on the local network (a single IPv4
  address in `10/8`, `172.16/12`, `192.168/16` or `100.64/10`), built as a
  `/32` route through pasta's gateway that is more specific than the
  `prohibit` range covering it; it opens every port of that host. At most 32
  entries.
- **Always refused.** Seraph's own listener ports (every TCP port the backend
  process listens on, read from `/proc`, plus `PROD_HOST_BACKEND_PORT`,
  `LOCAL_BACKEND_PORT` and `LOCAL_FRONTEND_PORT` when set; `./manage.sh`
  passes the local ones to the backend explicitly) and the reserved ports 80,
  443, 2019 (Caddy's admin API), 3000, 3001 and 5173 (the frontend dev
  servers, whose Vite proxy forwards `/api` and `/ws` to the backend with
  `X-Forwarded-For` from `127.0.0.1`), 8003 and 8004, for TCP and UDP: a
  loopback ingress or proxy forwards to Seraph from `127.0.0.1`, which in
  no-login mode is operator authority, so an allowed one would let an agent
  rewrite this list. Seraph cannot see every proxy an operator runs; the
  Settings text says not to add any other port that forwards to Seraph.
  Loopback and link-local addresses (cloud metadata), Tailscale's local
  service address `100.100.100.100`, pasta's own
  `192.0.2.0/24`, public addresses (they need no entry), names, ranges, IPv6
  and any address of this computer (it would reach Seraph itself) are
  refused as local-network entries.
- **Validated again at every read.** An unreadable or invalid file means no
  allow-list and a visible `agent_network_allowlist_unreadable`, never a
  guess. A saved entry that later names a Seraph port, or a host that later
  is this computer's address, stays in the file but is not in effect, and
  Settings shows why. When this computer's own addresses cannot be read, no
  host can be shown not to be this computer: every local-network entry is out
  of effect (`host_addresses_unreadable`) and a new one cannot be saved.
- **Only with internet.** The allow-list is in effect only when the posture
  has internet through pasta; without pasta Settings shows it inactive with
  the internet reason.
- **Posture.** The entries in effect are set on the posture at each read
  (not probed or cached) and bound into its digest as
  `network_allowlist_sha256`, with `host_loopback_reachable:
  allow_listed_ports_only` and `local_network_reachable:
  allow_listed_hosts_only` when they apply. A change therefore invalidates
  every earlier approval (`process_isolation_posture_changed` at launch).
- **Live change.** A Settings write that really changes the file (keyed on
  the saved content, not a clock) restarts the pasta of every live agent
  network with internet on the launcher thread. The list is read there, inside
  the queued apply, so of two quick saves the later list is what is applied.
  The old pasta is killed and
  reaped first (its forwards, interface and local-network routes go with
  it; the `prohibit` routes have no device and stay), then a new pasta starts
  with the new ports and the setup helper adds the new `/32` routes. A
  removed entry stops working at once, for open connections too; every
  connection through pasta of those networks is reset. A launch also
  restarts pasta of a network built with another allow-list (a restore, or a
  write whose restart failed). Any failure for a network (including a
  posture that cannot be read) leaves that network without pasta and marked
  broken, never on the older, wider list; the other networks are still
  applied. It is rebuilt when nothing runs in it, and refused
  with `agent_network_lost` while something does. During a workspace fence
  nothing is restarted; the fence stops every network.

## Consequences

- **Closed holes:** X11 and D-Bus through abstract sockets, operator
  authority through Seraph's API in no-login mode, and every other host
  loopback service are unreachable from both tools.
- **Agent servers work:** `run_command` reaches a `start_process` server of
  the same session on `127.0.0.1`.
- **Internet, but nothing local.** With pasta, both tools reach the
  internet; the LAN, CGNAT, cloud metadata and this computer's own addresses
  stay refused. Without pasta, commands have no internet and say why. The
  argument blocks for `npm install`, `uv sync` and `git fetch` stay in force
  (operator decision 10): the boundary blocks local targets, not internet
  exfiltration.
- **Servers are not reachable from the operator's browser.** Dev-server
  publishing is out of scope for #1130.
- **Residual risks:**
  - a session deleted while one of its `run_command` launches is still in
    flight stops that session's network; a `run_command` of that session
    started after the teardown finished gets a fresh network that lives until
    shutdown or the next fence;
  - an anchor that dies while processes still run leaves those processes in
    their namespace; the next launch is refused until they are stopped;
  - Unix sockets at a path in the workspace are files, not network: a server
    of one session listening on a path socket in a shared workspace folder
    is reachable by another session's commands (the approval therefore says
    "other sessions' network servers");
  - a network with an exited but still registered background process is kept
    until that process is stopped;
  - an address the host gains mid-session is blocked from the next launch on,
    not at once; IPv6 is not offered at all (IPv4 only, operator decision 4);
  - DNS through pasta's forward is the one deliberate pinhole to the host:
    port 53 queries to the resolver the host already uses;
  - a pasta that stays alive but never brings its interface up leaves the
    network setup waiting on the single launcher thread (no clock ends it):
    agent launches queue behind it until a workspace fence or that
    session's teardown ends the wait, and a probe waiting the same way ends
    only on a fence or shutdown;
  - turning IPv6 off needs a writable `/proc/sys` (the namespace's own
    sysctls); where it is not, the setup fails and commands run without
    internet;
  - on an operator's host, a different passt version is checked only for the
    `--no-map-gw` flag, not for what the flag does; CI covers the behaviour
    with its own passt version;
  - pasta under Ubuntu 24.04's AppArmor profile and on the #1138 native host
    need operator receipts.
  - an allow-list entry opens what the operator chose: a local-network host
    entry opens every port of that host, and a loopback port entry opens that
    host service to every agent command of every session; Seraph cannot know
    which other loopback ports belong to a service that trusts `127.0.0.1`
    (only its own listeners and the reserved ports are refused);
  - a live allow-list change resets every connection through pasta of each
    live network, internet connections included.
- **Follow-ups:** IPv6; macOS (#1129) must meet this policy
  or stay blocked; containers (#1135) will need `/dev/net/tun` for slice 2
  (#1135 shipped without agent internet: the image has no pasta).

## Verification

Slice 3, `backend/tests/test_agent_network_allowlist.py`:

- with real bwrap and pasta on Linux (test 13): an allowed
  `127.0.0.1:<port>` reaches a host listener on that port and a second host
  listener stays refused; a command cannot bind the allowed port; a
  local-network entry's `/32` route is in place and the rest of its range is
  still refused; a Settings change restarts the session network's pasta in
  place (same namespace, its background process still running), after which
  the old port is refused and the new one reaches its listener; teardown
  stops the restarted pasta;
- on every host: the validator refuses every reserved port, the frontend
  dev-server ports (3000, 3001, 5173, also with 422 from the API) and the
  configured backend and frontend ports (test 9), and on Linux the port this
  process listens on; `./manage.sh` passing the local ports to the backend;
  refused address and entry shapes, `100.100.100.100` included; unreadable
  host addresses putting every local-network entry out of effect; the consent line word for
  word; the digest per entry kind, and an approval given before a change
  refused at launch; the allow-list inactive without pasta; a stale saved
  entry kept but not in effect; an unreadable or widened file giving no
  allow-list; a private atomic save that reports a real change; pasta's
  `-T`/`-U` ports and the `/32` route batch; a restart that stops the old
  pasta first and never trusts a failure; the launch-time restart and the
  Settings-time restart of only stale live internet networks (none during a
  fence); two saves applied in order, the later list winning (gated on
  events, no clock); a failed apply or unreadable posture dropping that
  network's pasta; the Settings API round trip, refusing Seraph's port with 422.

Slice 2, `backend/tests/test_agent_network_egress.py`, with real bwrap and
pasta on Linux (CI installs `passt` and `iproute2`; a missing one fails there):

- in a test-owned namespace world (`tests/support/agent_egress_world.py`: a
  veth-linked stand-in internet on TEST-NET-3 and a fake resolver on host
  loopback), a command reaches `203.0.113.1` through pasta, resolves a name
  only through `192.0.2.53` (the host resolver itself is unreachable), and is
  refused at the host's own address, host loopback, metadata and private
  ranges; an AnyIP local prefix of the host is blocked whole; the gateway
  never leads to host loopback; IPv6 (link-local and v4-mapped) reaches
  nothing; an address the host gains is blocked from the next launch;
  teardown stops pasta;
- internet mode shows exactly `lo` and `seraph0`, the forward as the only
  name server, and every blocked range and host address refused with
  `EACCES`; a command cannot delete a blocked route;
- pasta dies with a killed backend; teardown stops and reaps it;
- without pasta: "Internet: off" with `pasta_missing`, only `lo`, no name
  server, host loopback refused; a pasta refused at attach gives
  `pasta_denied` or `tun_unavailable`;
- a fence ends a setup still waiting for pasta's interface, and a probe
  waiting the same way, gated on the setup's own interrupt check; pasta
  survives writing past its stderr bound.
- On every host: typed reasons from fake binaries, the fixed pasta argv, host
  address parsing and route batches, routes updated only on a real change,
  the approval and status text word for word, and the digest per egress field.

Slice 1:

- `backend/tests/test_process_isolation.py`, with real bwrap on Linux:
  - `start_process` and `run_command` cannot connect to a host abstract socket
    (this flips the #1399 test that pinned the reach) or to host loopback
    listeners standing in for Seraph's API and another service;
  - `run_command` reaches its session's `start_process` server; another
    session's command, an unscoped command and the host cannot (the host can
    even bind that port);
  - a command cannot take a link down, set an address or make a namespace;
  - teardown stops the anchor and its namespace init is gone; a fence stops
    every network; a killed backend takes the anchor with it, even while
    another process holds the anchor's pipe open;
  - a dead anchor is rebuilt when nothing runs in it and refused with
    `agent_network_lost` while a background process runs, which is left
    running;
  - the guard refuses a network with unexpected interfaces up, and the probe
    reports `agent_network_unavailable` for a failing anchor or join.
- On every host: the anchor bootstrap refusing a parent that is already
  gone, the approval text word for word, the posture digest per
  network field, the bootstrap's fail-closed join, creation on the launcher
  thread, refusal during teardown, an `unknown` stop failing a fail-closed
  delete, and the teardown-versus-forking race gated on exact steps.
- `test_source_inventory_1205.py` and `test_process_launch_sites.py`: the
  anchor and the joined fork are inventory rows of `seraph.sandbox.v1`, and
  every agent fork passes its agent network.

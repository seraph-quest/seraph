---
id: agent-session-network
title: "ADR-039: Agent session network"
---

# ADR-039: Agent session network

**Status:** Accepted under [#1130](https://github.com/seraph-quest/seraph/issues/1130)
(operator decisions of 2026-10-16 and the approval of all fourteen
recommended answers of design v2 on that issue), effective on the
independently reviewed merge to `develop`. [Development Status](../STATUS.md)
owns what is shipped. This ADR lands in slices: slice 1 (the private session
network, no internet) is described as built; slices 2 (internet through
`pasta`) and 3 (the operator allow-list) are the accepted target.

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
checks which interfaces are up (`IFF_UP`) and requires exactly `lo` in this
slice (`lo` plus the `pasta` interface in slice 2); anything else stops the
launch as `agent_network_mismatch:interfaces_up:<names>`.

Each network keeps the commands launched into it as members. The list is
pruned of exited commands at every fork with a check that never reaps
(`waitid(WNOWAIT)`): each leader belongs to its owner, whose verified stop
relies on an unreaped PID.

### Lifecycle

There is no on-disk state and no timer.

| Event | What happens |
| --- | --- |
| First launch of a session (or of the unscoped partition) | The anchor is created, then the command is forked joined to it. |
| A command ends: `run_command` returned, a `start_process` launch finished, or a background process was stopped and unregistered | If none of the network's commands still runs and the session has no registered background process, the network is released (stopped as at teardown, with the same `stopped` or `unknown` result, logged when unproven). This runs on the launcher thread, so a launch either forked first (its command keeps the network) or comes after and gets a fresh network; it never forks into a released one. So a session holds an anchor (three host processes and five backend descriptors) only while it uses it, never for the backend's whole life. A background process that exited on its own stays registered until it is stopped, and keeps its network until then. |
| Session teardown (`stop_processes_for_session`) | The session's processes are stopped and reaped (as before), then the anchor is stopped by identity: the anchor is killed and reaped, its namespace init gets `SIGKILL` through the pidfd, and the wait ends when the kernel reports the init gone on that pidfd. The receipt gains `agent_network: stopped`, `unknown` or `none`; `unknown` fails a fail-closed session delete, as an unknown process stop does. No network is created for a session whose teardown has begun. |
| Workspace fence (restore, recovery, rollback) and backend shutdown | After `stop_all_processes()` stops every process, every agent network is stopped. An unproven stop counts as `unknown` in the receipt, so a strict restore refuses. No network is created while launches are blocked, because creation runs under the launch ticket. |
| Backend crash or kill | The anchors die with the launcher thread (`--die-with-parent`), and so do the commands (ADR-038). A namespace vanishes with its last member. A restart has no networks; they are created on demand. |
| Anchor died while the backend runs | Seen at the network's next launch (the held `Popen` and pidfd; no watcher, no clock). If nothing launched into it still runs, it is released and rebuilt silently. If something still runs, the launch is refused with `process_isolation_unavailable:agent_network_lost` and the remedy "stop this session's background processes, then run the command again". Seraph never stops those processes on its own. |

### Probe and posture

- The host probe runs its fixed check twice: in a fresh unshared network,
  and joined to a probe agent network through the real bootstrap. Both must
  show only `lo` up and a host abstract Unix socket (a listener the probe
  binds) refusing the connection. An anchor or join that fails makes the
  host reason `agent_network_unavailable`, which blocks both tools before any
  approval is created, with the remedy "bubblewrap could not create a
  private network for agent commands; check that user namespaces are allowed
  for this user." A bwrap failure with `ENOSPC` (the user-namespace limit,
  `user.max_user_namespaces`, used up) has its own reason,
  `namespace_limit_reached`, instead of reading as a denial.
- The posture digest (`process_isolation_posture_sha256`) binds
  `network_namespace: session_agent_network`, `network_egress: none`,
  `network_egress_reason: not_built_yet`, `host_loopback_reachable: false`
  and `host_abstract_unix_sockets_reachable: false`. A change invalidates
  earlier approvals and refuses at launch with
  `process_isolation_posture_changed`.
- `process_sandbox_report()` gains an `agent_network` block (`status`,
  `scope`, `egress`, `egress_reason`, `egress_note`). `list_processes` shows
  `network: session_private` (or `unscoped_private`).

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

> Internet: off. Reason: internet access for agent commands is not built yet
> (it is the next step of #1130); until then commands reach only this private
> network.

`start_process` adds:

> Servers it starts cannot be opened from your browser.

### Target slices (accepted, not built here)

- **Slice 2, internet:** `pasta` (package `passt`), rootless, attached to the
  anchor with no port forwarding in either direction, IPv4 only, a synthetic
  TEST-NET-1 address, `prohibit` routes for local, private, CGNAT, link-local
  (cloud metadata) and multicast ranges plus the host's own addresses, set by
  a fixed setup helper, and DNS only to the host's resolver through
  `--dns-forward`. When `pasta` is unavailable, commands keep the private
  network with no internet and a typed `agent_egress_unavailable:*` reason;
  never the host network.
- **Slice 3, allow-list:** operator-set local services in Settings
  (`127.0.0.1:<port>` through `pasta -T/-U`, LAN hosts by address), Seraph's
  own API port always refused, bound into the posture digest.

## Consequences

- **Closed holes:** X11 and D-Bus through abstract sockets, operator
  authority through Seraph's API in no-login mode, and every other host
  loopback service are unreachable from both tools.
- **Agent servers work:** `run_command` reaches a `start_process` server of
  the same session on `127.0.0.1`.
- **No internet for `start_process` in this slice** (operator decision 2:
  ship the containment first). Package installs and fetches that need the
  internet fail until slice 2; the argument blocks for `npm install`,
  `uv sync` and `git fetch` stay in force either way.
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
    until that process is stopped.
- **Follow-ups:** slices 2 and 3 of #1130; macOS (#1129) must meet this policy
  or stay blocked; containers (#1135) will need `/dev/net/tun` for slice 2.

## Verification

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

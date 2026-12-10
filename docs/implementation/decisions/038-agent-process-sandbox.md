---
id: agent-process-sandbox
title: "ADR-038: OS-enforced workspace view for agent commands"
---

# ADR-038: OS-enforced workspace view for agent commands

**Status:** Accepted under [#1103](https://github.com/seraph-quest/seraph/issues/1103)
(operator decisions of 2026-10-16 on that issue and of 2026-12-03 on
[#1138](https://github.com/seraph-quest/seraph/issues/1138)), effective on the
independently reviewed merge to `develop`. [Development
Status](../STATUS.md) owns what is shipped. First proposed as ADR-036 in
PR #1136 (2026-10-16); renumbered to 038 because `develop` had meanwhile
used 036 and 037, and ported onto the current runtime (Cordis capability
seams, the source inventory) in its successor pull request.

**Decision class:** Target architecture

**Tracked work:** [#1103](https://github.com/seraph-quest/seraph/issues/1103).
The design note, operator decisions and v2 addendum on that issue are the
reviewed inputs. The operator approved on 2026-12-03 (on
[#1138](https://github.com/seraph-quest/seraph/issues/1138)) that this
decision lands before the native host production mode, numbered 038.

**Extends:** the #1102 agent workspace classification
(`WorkspaceStateRegistry.agent_protected_paths`, `AgentAccessIndex`), the
#1065 repository command sandbox (`backend/src/execution/repo_isolation.py`)
and the `seraph.sandbox.v1` capability seam
([ADR-036](./036-dsh-style-plugin-structure.md) §5, #1329), whose retained
Python provider this sandbox hardens.

## Context

#1102 makes the agent file tools, and the path arguments of the process tools,
refuse registry-classified secret and runtime-owned workspace state. But
`run_command` and `start_process` run interpreters (`python`, `node`), `sed`
scripts and shells whose file opens come from script content, not from
arguments. Before this decision, an agent that could run commands could still
read `.vault-key` or `seraph.db`, or rewrite `extensions-state.json`, through
those channels. Argument parsing cannot close that gap. The kernel can.

## Decision

### The workspace view

Every `ProcessRuntimeManager` launch, from chat tools, capability-execution
adapters or native software-engineering runs, executes as
`process_limit_bootstrap` → `bwrap` → guard → target
(`backend/src/execution/process_isolation.py`). There is no per-caller
opt-out. `run_owned_argv` stays the shared bounded-capture body: `run_command`
hands it the prepared sandbox, and its only unsandboxed caller is the GitHub
CLI reader (#1335), which is not an agent command. The bootstrap still applies the fixed rlimits. Inside the sandbox the
workspace, at its resolved path, is a view:

- **Synthetic levels.** The workspace root and every ancestor of a protected
  path are synthetic levels. A CI test pins the set to exactly `.`,
  `artifacts` and `artifacts/mail`. Each level is a private tmpfs, remounted
  read-only after its children are placed, so commands cannot create, rename
  or delete entries there.
- **Children of a level.** Each entry existing at launch is opened with
  `openat2(RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS | RESOLVE_NO_SYMLINKS)`
  from one root directory fd. It is classified by name (NFC and casefold)
  and by the `fstat` identity of that fd. The fd itself is then bound:
  - READ_WRITE: `--bind-fd`;
  - READ_ONLY: `--ro-bind-fd`;
  - DENIED: a mode-0000 placeholder.
  Absent DENIED names also get placeholders.
  `.seraph-workspace-maintenance.lock` is DENIED here, although file tools
  may read it.
- **Fd swap check.** bwrap re-checks each fd bind's inode after mounting and
  aborts on a swap.
- **Symlinks.** A symlink at a synthetic level is recreated only when its
  target resolves beneath the view. Otherwise the launch blocks with
  `workspace_view_unsafe:symlink_escapes_view:<path>`. A protected name that is
  a symlink becomes a DENIED placeholder.
- **Below a READ_WRITE child,** the host tree is bound unchanged.
- **Outside the workspace,** the sandbox sees only:
  - read-only `/usr` and `/etc`;
  - a fresh `/proc` and `/dev`;
  - a bounded private `/tmp`;
  - the per-invocation worker root (writable; HOME, TMPDIR and caches).
    It is bound by path, so every component from `<tmp>/seraph_runtime`
    down is created 0700 or verified with `lstat` to be a real directory
    owned by Seraph's user (a loose one of ours is tightened); a symlink or
    another user's directory refuses with `worker_root_unsafe`. Runtime
    folder cleanup never follows a symlink;
  - read-only runtime files: the interpreter's library trees and the
    allowlisted executables. Version-manager shims are resolved to their
    real binary. Nothing is ever bound from agent-writable state: #1136
    bound the base interpreter a workspace `.venv/pyvenv.cfg` named, and
    the #1399 review showed that a planted `bin/python3` symlink (for
    example in a background command's worker root) could bind any host
    file, directory or socket (`~/.netrc`, `/run/docker.sock`, the D-Bus
    session bus) into the next command. That binding is removed: a
    workspace venv runs only when its base interpreter is the bound
    runtime, and any other venv's interpreter is simply absent.
- **Launch-time blocks.** These block the launch with
  `process_isolation_unavailable:workspace_view_unsafe:<reason>`:
  - a DENIED regular file with `st_nlink > 1`, anywhere in a DENIED tree
    (`hard_link_alias:<path>`);
  - more than 512 entries at a level, or too little `RLIMIT_NOFILE`
    headroom (`too_many_entries`);
  - a DENIED tree with more than 50,000 entries, which the hard-link proof
    cannot cover (`denied_tree_too_large:<path>`); the launch is refused,
    never assumed safe;
  - a level that is not a directory.

  READ_ONLY files may have extra hard links, because uv and npm installs
  link from caches outside the workspace. No new alias can be made from
  inside the sandbox.

### Process semantics

- `--unshare-user --unshare-pid --unshare-ipc --unshare-uts`, `--die-with-parent`,
  `--cap-drop ALL`, `--disable-userns --assert-userns-disabled`.
- **Network.** Superseded by
  [ADR-039](./039-agent-session-network.md) (#1130): both tools now join
  their session's private agent network, a user and network namespace held
  by Seraph, so host loopback services (including Seraph's API), host
  abstract Unix sockets (X11, D-Bus) and other sessions are unreachable.
  As first shipped here, `run_command` had `--unshare-net` (loopback only)
  and `start_process` shared the host network, with approval notes for
  localhost, abstract sockets and no-login authority; a seccomp filter
  cannot tell an abstract `connect()` from a filesystem one, which is why
  the containment is a network namespace. `--share-net` is not used,
  because it requires `--unshare-all`, which also creates a cgroup
  namespace; omitting `--unshare-net` shares the network the bootstrap
  joined.
- **Sessions and signals.** There is no `--new-session`, so the leader (the
  bwrap monitor) keeps the bootstrap's PID, session and process group, and
  the manager's verified group tree-kill reaches every sandbox process. The
  bootstrap's `--sandbox-monitor` mode makes the monitor ignore SIGTERM. The
  guard restores the default before `exec`, so a group SIGTERM still stops
  the target gracefully.
- **Namespace teardown.** When the leader dies or the command exits, the pid
  namespace is torn down. Double-forked and `setsid` children die with it.
  A signal death is reported as exit code 128 + signal (bwrap's monitor).
- **Launcher thread.** `--die-with-parent` is `PR_SET_PDEATHSIG`, which
  fires when the *thread* that forked the sandbox exits. Every sandbox is
  therefore forked from one long-lived launcher thread, so a background
  process outlives the short-lived tool-call thread that requested it and
  ends only when stopped or when the backend process exits.
- **Resource limits.** The bootstrap keeps the fixed process profile
  (CPU 300 s, NPROC 64, FSIZE 1 MiB). `RLIMIT_AS` rises from 512 MiB to a
  fixed 8 GiB ceiling, matching #1065's repository sandbox: it bounds
  virtual reservations, not resident memory, and V8 reserves more than
  512 MiB before running any script, so `node` and `npm` could not start
  at all under the old value.
- **The guard.** A fixed Python check runs inside the sandbox before `exec`.
  It requires CapEff and CapBnd to be 0. It verifies that every DENIED path
  fails to open, every READ_ONLY path refuses writes, and every level and
  absent protected name refuses `O_CREAT|O_EXCL`. It reports `ok` on a
  status pipe, then closes every inherited fd above stderr (all of them,
  listed from `/proc/self/fd`) and restores the default SIGTERM, SIGPIPE
  and SIGXFSZ dispositions before `exec`. A launch without that
  sentinel maps to `process_isolation_unavailable:*` and is never reported
  as a command result.
- **No startup deadline.** The wait for the guard has no wall-clock bound
  (the operator rejects time-based gates; #1136 had a 15 s one). The status
  pipe's write end is held only by bwrap and the guard, so the wait ends on
  the guard's line or on EOF, which means the launch is over. `run_command`
  interrupts it only with its own deadline and cancellation, then stops the
  group as for any timeout or cancel (reported as that timeout or
  cancellation; the target never ran). A `start_process` launch ends only
  when it starts, fails, or is stopped by the launch fence or its session's
  teardown, which stop in-flight launches too. Teardown also marks the
  session's launches that have not registered yet (tickets are tracked from
  issue). One not yet forking refuses before its fork. One already forking
  stops its own child; its ticket stays open until that stop ends, so a
  workspace fence waits for it, and the teardown waits for the stop and
  counts its real outcome (an `unknown` fails a fail-closed session
  delete). A stop by the manager is
  reported as that stop and keeps the cached host probe (only a failure of
  bwrap itself clears it). The probe and `bwrap --help` have no deadline
  either: they are fixed programs.
  Any exception after the fork, in `start_process` and in `run_command`'s
  `run_owned_argv`, stops and reaps the child before the call returns, so
  no unregistered sandbox outlives it.
- **Workspace swaps and shutdown.** Restore, interrupted-restore recovery
  and rollback hold a launch fence for the whole operation: new launches are
  refused (`workspace maintenance is in progress`), launches already past
  the fence are awaited until their leader is registered, and every
  process-tool child is stopped and reaped once, before the first root
  rename. The awaited window builds the view and forks; it never waits on
  the child, so the fence has no deadline. A restore refuses to start if the
  stop cannot be proven. Recovery and rollback are the repair primitives, so
  they log the failure and continue rather than strand a half-moved
  workspace. Backend shutdown runs the same fence and stop as the first
  provider-worker teardown step, long before the workspace owner lease is
  released.
- **No inherited descriptors.** A sandbox receives only the fds its argv
  names (the bwrap argument file, the guard's status pipe and the view's
  binds); `Popen` closes every other descriptor, and the guard closes every
  fd above stderr before `exec`. No command can hold the workspace owner
  lease's lock descriptor, so the lease is free once the backend is gone.

### Fit with the sandbox capability seam

The `seraph.sandbox.v1` seam keeps its contract: one check (at the
approval's admission, or as the last step before the child exists);
admitted work runs to the end; a refusal consumes nothing. The OS sandbox sits in front of it, so it never adds a check after
admission.

**Approved calls.** `run_command` and `start_process` declare
`get_capability_admission` (as `execute_code` does since #1389). The
approval wrapper runs it inside the approval's consuming transaction, and
the authority wrapper as the last step before the call. It checks, in
order: the arguments, the host posture, the launch fence, the workspace
view (built and released) and, last, the seam. A refusal there leaves the
approval approved and unconsumed. An admitted call is marked in its
invocation's admission scope, so the manager does not ask the seam again.

**At launch**, the manager repeats what can change between admission and
launch:

1. arguments are validated;
2. the host posture is required (`process_isolation_unavailable:<reason>`,
   or `process_isolation_posture_changed` against the consumed approval);
3. the launch fence is entered (refused during maintenance or shutdown);
4. the workspace view and argv are built (`workspace_view_unsafe:<reason>`);
5. the seam is asked, as the last step, unless this invocation was admitted;
6. the child is forked.

A refusal at any step leaves nothing behind: the view's descriptors are
closed, and the worker root and log file are reclaimed. For an approved
call, a refusal at steps 2 to 4 after admission consumes the approval. That
happens only when the state changed in between: a posture change,
maintenance starting, or a workspace entry changed so that the rebuilt view
is unsafe. The operator then approves again. After step 6 the
only failures are execution failures of the admitted command itself (bwrap
or the guard stopping before the target, reported as a typed block and
never as a command result). The seam's state is read through its own module
object, as before.

### Posture, probe and approvals

- **Host probe.** It runs once per bwrap binary and runtime, and is cached.
  It requires every flag the sandbox uses (`bwrap_unsupported` otherwise) and
  `openat2`. It builds a synthetic view in a private temporary directory and
  checks it in a fresh unshared network and joined to a probe agent network
  (ADR-039), with typed reasons:
  - `platform_unsupported`, `bwrap_missing`, `bwrap_unsupported`,
    `openat2_unavailable`, `userns_denied`, `probe_failed`, `probe_mismatch`,
    `runtime_root_unsafe`, `agent_network_unavailable` (ADR-039);
  - `python_build_unsupported:<functions>` when Seraph's own Python was built
    without `os.pidfd_open`, `signal.pidfd_send_signal` or `os.setns`;
  - in a container (see Deployment posture), `container_apparmor_profile_missing`
    when an AppArmor profile other than `seraph-backend` confines it (decided
    without probing), and `container_sandbox_denied:<host reason>` when the probe's
    namespace or mount is refused there (the shipped Compose options are
    missing).
- **Blocked hosts.** Hosts that cannot provide the sandbox, including
  Windows (`platform_unsupported`, decided without probing; macOS was in
  this list until the Seatbelt adapter of #1129, which runs `run_command`
  only: `start_process` on macOS answers `macos_listeners_not_supported`), block
  `run_command` and `start_process` with
  `process_isolation_unavailable:<reason>` before any approval is created:
  the approval wrapper asks the tool's `get_approval_preflight_error` first.
  There is no unprotected mode.
- **Host report.** `process_tools.process_sandbox_report()` returns the
  posture as data (`status` is `ready` or the typed code, with the remedy)
  and never refuses or raises. Readers that must not block, such as the
  native host production preflight (#1138), use it.
- **Approval binding.** The approval context binds the posture digest
  (`process_isolation_posture_sha256`), so a posture change invalidates
  earlier approvals. At launch, the manager compares the consumed approval's
  digest with the current posture and refuses a mismatch with
  `process_isolation_posture_changed`. The approval text lists the view,
  including the stale-inode behaviour below and the network line.

### Deployment posture

**The native host is the primary and recommended runtime for agent
commands.** Run Seraph on the host to use `run_command` and `start_process`:
`./manage.sh -e dev local up` for development, and for production the native
host install `./manage.sh -e prod host up`
([#1138](https://github.com/seraph-quest/seraph/issues/1138)), which is the
recommended production path. It runs the backend on loopback behind the
operator's HTTPS ingress, and its preflight reports this sandbox's posture
(`degraded` with the typed reason when it is unavailable) without refusing
to start. See the [Current App Guide](../12-current-app-guide.md#native-host-production-1138).

**Docker runs the same sandbox (#1135).** Inside a container (detected from
`/.dockerenv`, `/run/.containerenv`, the `container` or Kubernetes
environment, cgroup v1 paths, or a root filesystem mounted from a container
runtime's storage), the probe runs exactly as on a host, with the same flags
and the same escape checks. The backend service in `docker-compose.dev.yaml`
and `docker-compose.prod.yaml` makes that possible:

- **seccomp:** `deploy/seccomp/seraph-backend.json` is Docker's default
  profile (vendored, compared with moby v28.0.0 in CI) plus only `clone` and
  `unshare` with the user, mount, pid, net, ipc and uts namespace flags,
  `mount`, `umount2`, `pivot_root`, and `setns` with an explicit user or
  network namespace type (the agent network join). Cgroup and time
  namespaces stay denied;
- **`systempaths=unconfined`**, so the sandbox can mount its own procfs.
  It also unmasks the container's view of read-only kernel files Docker
  normally hides (such as `/proc/timer_list`); the backend runs as uid
  10001 with no capabilities, so it can
  read only what any unprivileged host user can. It applies on every host,
  including one where the AppArmor profile is missing;
- **`no-new-privileges`, `cap_drop: [ALL]`** and the image's non-root user,
  uid/gid 10001. With no capabilities, the extra calls work only inside
  namespaces the backend itself created;
- **AppArmor:** `deploy/apparmor/seraph-backend` is docker-default without
  its blanket mount denial, plus `userns`, `mount`, `pivot_root` and the one
  `/proc/sys` write `--disable-userns` needs. `deploy/apparmor/load.sh`
  loads it, dropping the `userns` rule for AppArmor 3 parsers, which do not
  know it. Referencing a profile the host
  has not loaded stops a container from starting, so the base Compose files
  never name it. `manage.sh` adds `docker-compose.<env>.apparmor.yaml` only
  when `seraph-backend` is loaded. Without it, Docker applies docker-default,
  the backend still starts, and commands answer
  `process_isolation_unavailable:container_apparmor_profile_missing`, also
  logged once at startup;
- **ownership:** a one-shot `backend-<env>-ownership` service (root with only
  `CAP_CHOWN` and `CAP_DAC_READ_SEARCH`, no network) runs
  `backend/container_ownership.py` before every backend start. It gives
  every entry of the writable mounts (`/app/data`, `/app/logs` and, in
  production, `/app/workspace-lifecycle`) to 10001:10001 with `lchown`,
  never following a symlink or entering another filesystem, so an install
  written by the earlier root image keeps working. The production container
  preflight refuses to start (`container_ownership_mismatch`) if an entry is
  still foreign-owned, for example when the backend was started without
  Compose (`docker restart` right after the upgrade). Running
  `./manage.sh -e <env> up` again runs the ownership step first.
- **typed denial:** a namespace or mount denial inside a container answers
  `container_sandbox_denied:<host reason>`: the remedy names the shipped
  Compose options and the host reason stays visible.

The agent network has no internet in the image: it ships without pasta, so
the posture reports `agent_egress_unavailable:pasta_missing` as on any host
without it. The CI `container-process-sandbox` job builds the image, starts
it through Compose, runs the upgrade, the probe, a real command and
`tests/test_process_isolation.py` inside it, and checks the typed blocks
without the AppArmor profile and under Docker's defaults.

**The native host stays the recommended runtime.** The container adds a
custom seccomp profile, an AppArmor profile that must be loaded on the
Docker host, an unmasked `/proc` and an ownership step; the native host needs
none of them. The operator decided on 2026-10-16 (on #1103) that Seraph runs
native-host first, like IronClaw and Hermes; this ADR records that decision
and does not independently re-verify those products.

## Consequences

- **Read-only levels (parity cost).** Commands cannot create, rename or
  delete entries at the workspace top level, `artifacts/` or
  `artifacts/mail/`. This affects `sed -i soul.md`, rename-replace editors
  and `./out.txt` written with `cwd` at the root. In-place writes to existing
  top-level files still work. The agent file tools are unaffected.
- **Stale inodes.** A top-level file is bound by inode at launch. If Seraph
  replaces it by rename while a command runs, the command keeps the old file,
  and its writes to it are lost.
- **Host files and processes.** Outside the workspace a command sees only
  read-only `/usr` and `/etc`, the read-only command runtime, a fresh `/proc`
  and `/dev`, a private `/tmp` and its own worker folder. The home directory
  and other host files are not visible. `PYTHONPATH` entries outside the
  bound runtimes stop resolving. Other host processes are not visible.
- **No lingering daemons.** `run_command` can no longer leave a daemon
  running after it returns: the command's pid namespace ends with it.
- **Residual risks:**
  - a pre-existing hard-link alias of a READ_ONLY file, made outside Seraph,
    stays writable through that alias;
  - a protected path created on the host during a run is invisible inside
    that run;
  - correctness depends on `agent_protected_paths()` declaring every
    protected name;
  - `/etc` is visible read-only, including anything world-readable there;
  - as first shipped, `start_process` shared the host network (localhost
    services including Seraph's API, and abstract Unix sockets such as
    X11's); closed by [ADR-039](./039-agent-session-network.md) (#1130),
    whose own residuals apply now;
  - a refusal that only appears between an approval's admission and the
    launch (see above) consumes that approval.
- **Shipped since:** agent commands inside containers
  ([#1135](https://github.com/seraph-quest/seraph/issues/1135)); see
  "Docker runs the same sandbox" above.
- **Follow-ups:** `start_process` on macOS (the rest of the Seatbelt adapter,
  [#1129](https://github.com/seraph-quest/seraph/issues/1129)), and the network policy of
  [ADR-039](./039-agent-session-network.md) ([#1130](https://github.com/seraph-quest/seraph/issues/1130)),
  whose operator allow-list slice is still to come (internet through `pasta`
  is built).

## Verification

- `backend/tests/test_process_isolation.py` uses real bwrap. It covers:
  - every script channel: python and node reads and writes, `sed w`,
    `sed -i`, shell redirection, rename and unlink;
  - aliases (symlink, case variant, hard link), absent names, and an
    unchanged host;
  - ordinary work, git, pytest, uv, npm, and real uv/npm extension installs;
  - daemon teardown on stop and timeout, stale inodes, and swap and shutdown
    reaping;
  - typed host reasons, blocking before approval, posture changes, guard
    mismatch and startup failure.
- `backend/tests/test_source_inventory_1205.py` fails on any new subprocess
  or thread shape in `backend/src` without a row in
  `runtime_plugins/inventory.py`; the sandbox launcher, its probe and the
  shutdown step are rows of the `seraph.sandbox.v1` owner.
- `test_process_launch_sites.py` checks that every agent launch in
  `process_tools` goes through the sandbox, and that the other bwrap
  launchers bind no runtime-owned workspace state writable.
- `test_sandbox_seam_1329.py` pins the order: posture and view first, the
  seam last, nothing spawned on a refusal.
- Tests that need real bwrap run on Linux only. CI installs bubblewrap and,
  once it works, sets `SERAPH_REQUIRE_REPO_ISOLATION_TESTS=1`, under which a
  host that cannot provide the sandbox fails these tests instead of skipping
  them. Elsewhere (macOS, or a container without the shipped options) they
  skip with the typed reason; the CI `container-process-sandbox` job runs
  them inside the backend image. The blocked-path tests run on every host.
- Container detection covers each signal. A container confined by another
  AppArmor profile blocks agent commands with
  `container_apparmor_profile_missing`; one whose namespaces or mounts are
  denied answers `container_sandbox_denied:<host reason>` (#1135). Argument
  validation and the other process tools keep working.

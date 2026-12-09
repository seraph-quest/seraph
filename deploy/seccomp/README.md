# Backend container seccomp profile (#1135)

- `docker-default.json` is the base: Docker's default seccomp profile
  (moby `profiles/seccomp/default.json`) as transcribed for this change.
  The transcription was made offline, and syscalls newer than moby v28.0.0
  were left out, so the base can only deny more than Docker, never less.
  The `container-process-sandbox` CI job fetches moby's `v28.0.0` profile and
  fails if any base rule is missing from it
  (`scripts/check_container_process_sandbox.py --compare-seccomp`). Rules are
  compared key for key, so the base keeps Docker's exact form (for example
  `clone`'s argument filter has no `valueTwo`, as in moby's file).
- `seraph-backend.json` is the profile Compose loads. It is exactly
  `docker-default.json` plus the rules whose `comment` starts with
  `seraph #` (#1103, #1135): `clone` and `unshare` with user, mount, pid,
  net, ipc and uts namespace flags (cgroup and time namespaces stay denied),
  `mount`, `umount2` and `pivot_root`, and `setns` with an explicit user or
  network namespace type only, which a command uses to join its session's
  agent network. The container holds no capabilities, so these work only
  in namespaces the backend itself created. `backend/tests/test_container_process_sandbox.py`
  enforces that composition offline.

To refresh the base, replace `docker-default.json` with the upstream file,
rebuild `seraph-backend.json` as the base plus the `seraph #` rules, and
run the container tests.

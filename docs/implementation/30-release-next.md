---
slug: /release-next
title: Seraph Next Release Notes (Draft)
---

# Seraph Next Release Notes (Draft)

These notes collect changes merged to `develop` after v2026.12.2. The release
that ships them renames this page to its dated release-notes page and adds the
rest of its changes.

## Upgrade notes

### What you must do

- **Docker installs ([#1135](https://github.com/seraph-quest/seraph/issues/1135)):**
  rebuild the images. On a Docker host with AppArmor (Ubuntu, Debian), install
  the backend profile once with `sudo deploy/apparmor/load.sh`; it is kept
  across reboots. Run it again after updating Seraph or AppArmor. If you run
  the image without our Compose files, give it the same security options and
  run the ownership step yourself.

### What you will notice

- **Docker installs ([#1135](https://github.com/seraph-quest/seraph/issues/1135)):**
  `run_command` and `start_process` now work in the backend container (no
  internet there). Without the AppArmor profile on an AppArmor host they
  answer `container_apparmor_profile_missing` instead of `container_unsupported`.
  The backend runs as uid/gid 10001, and on the host the data, log and
  lifecycle folders are now owned by 10001 instead of root.

### Details

- **The Docker backend runs agent commands in the sandbox, as a non-root user**
  ([#1135](https://github.com/seraph-quest/seraph/issues/1135)). `run_command`
  and `start_process` now work in both Compose deployments, in the same
  bubblewrap sandbox as on the native host. They have no internet there.
  - Before each start, a short `backend-<env>-ownership` step gives the data,
    log and lifecycle folders to uid 10001, so files the old image wrote as
    root keep working.
  - Until the AppArmor profile is installed on an AppArmor host, the backend
    still starts, and the two tools answer
    `process_isolation_unavailable:container_apparmor_profile_missing`.
  - If you run the image without our Compose files, give it the same security
    options and run the ownership step yourself; otherwise the tools answer
    `container_sandbox_denied:<host reason>`, and the production preflight
    refuses folders the runtime user does not own (`container_ownership_mismatch`).

  See the [guide section](./12-current-app-guide.md#agent-command-os-sandbox-1103).

## Highlights

None yet.

### Fixes

None yet.

### Internal

None yet.

### Decisions

None yet.

## Boundaries and validation

Each linked PR carries its own focused validation and review.

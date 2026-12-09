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

None yet.

### What you will notice

- **Seraph starts only through `manage.sh` or Compose**
  ([#1211](https://github.com/seraph-quest/seraph/issues/1211)). Loading the
  application no longer starts anything. A backend run by hand, such as
  `uvicorn src.app:create_app --factory`, starts no service, takes no workspace
  lock and answers every request with 503 `application_not_composed`; its log
  says to start Seraph with `./manage.sh -e dev local up`,
  `./manage.sh -e prod host up` or Compose. The old `backend/main.py` entry is
  removed. The management-only start now runs
  `python -m src.runtime_plugins.management_serving` instead of `uvicorn`; a
  process list or script that looked for the `uvicorn` command line of a
  management-only backend needs that name. With the `headless` profile the Home
  read model no longer starts. Saved observer, tool and approval modes still load
  in every profile.

### Details

None yet.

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

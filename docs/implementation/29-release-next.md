---
slug: /release-next
title: Seraph Next Release Notes (Draft)
---

# Seraph Next Release Notes (Draft)

Draft notes for the release after v2026.12.2. Entries are added as changes
land on `develop`.

## Features

- **The text slot can run on your own server (backend only)** ([ADR-040](./decisions/040-operator-own-model-server.md), [#1452](https://github.com/seraph-quest/seraph/issues/1452)).
  The settings API can check your OpenAI-compatible server (on your network or
  Tailscale only), list its models, and send chat, reports, agent tool turns
  and the Work verticals to the chosen model, at no charge in the ledger. If
  the server is down or its address changes, the request fails; Seraph never
  falls back to NEAR. NEAR stays the default and nothing is turned on. The
  Settings → Model controls follow in the next change.

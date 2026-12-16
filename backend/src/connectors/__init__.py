"""The connector SDK (#1309): one contract every app connector fills in.

* ``connectors.manifest``: the closed ``seraph-connector-manifest.v1`` schema,
  its validator and the reviewed provider registry (four reviewed providers since
  #1553 M1: gmail, google_calendar, github and forgejo, each digest-pinned by the
  composition config).
* ``connectors.sdk``: bindings, OAuth endpoints and the transport boundary.
* ``connectors.connections``: ``ConnectorConnection`` rows (vault references
  only), PKCE connect, audited Disconnect, result adoption and the directory.
* ``connectors.credentials``: the provider-scoped credential handle.
* ``connectors.grants``: read grants (scoped, no expiry).
* ``connectors.runner``: the read runner, admitted through ``admit_job``.
* ``connectors.evidence``: evidence rows with provenance, dedupe and purge.
* ``connectors.sender``: local drafts, exact approval, the send-once intent,
  the send and its readback (slice 4); the operator's verdict on an unknown send
  and a fresh readback (slice 5).
* ``connectors.runtime``: the closed table of reviewed provider runtimes (slice 5).

Routes: ``src/api/connectors.py`` (slice 5).
"""

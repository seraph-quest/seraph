"""The connector SDK (#1309): one contract every app connector fills in.

* ``connectors.manifest``: the closed ``seraph-connector-manifest.v1`` schema,
  its validator and the reviewed provider registry (empty: no provider yet).
* ``connectors.sdk``: bindings, OAuth endpoints and the transport boundary.
* ``connectors.connections``: ``ConnectorConnection`` rows (vault references
  only), PKCE connect, audited Disconnect, result adoption and the directory.
* ``connectors.credentials``: the provider-scoped credential handle.
* ``connectors.grants``: read grants (scoped, no expiry).
* ``connectors.runner``: the read runner, admitted through ``admit_job``.
* ``connectors.evidence``: evidence rows with provenance, dedupe and purge.
* ``connectors.sender``: local drafts, exact approval, the send-once intent,
  the send and its readback (slice 4).

Routes and UI are later slices.
"""

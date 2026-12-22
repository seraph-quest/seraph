---
name: work-and-paper-radar
description: Correlate multi-repo Git work-context with pinned HTTPS academic feeds (arXiv, OpenAlex, Semantic Scholar) into a daily research dossier
requires:
  tools: [web_search, browse_webpage, write_file]
user_invocable: true
---

Use this skill when running a scheduled or operator-triggered proactive research radar pass.

## Signal Sources (Read-Only)

1. Local Git work-context metadata from configured repository slots (`repos`).
2. Pinned HTTPS academic and Atom/RSS/JSON feeds (`feed_urls`), such as:
   - `https://export.arxiv.org/api/query`
   - `https://api.openalex.org/works`
   - `https://api.semanticscholar.org/graph/v1/paper/search`

## Deterministic Workflow

1. Collect normalized read-only snapshots from each configured source without invoking model inference.
2. Evaluate the configured change predicate (`keyword_filter` or `dedupe`) against persisted cursor/hash state.
3. Skip synthesis completely when no new or changed items are detected.
4. When deltas exist, compile a bounded daily Work + Research dossier artifact with explicit citations and delivery-policy action cards.
5. Respect delivery policy boundaries:
   - `artifact_only`: persist local dossier artifacts only.
   - `session_low_risk_draft`: permit local unsent drafts or bounded note appends.
   - `exact_digest_approval`: require explicit operator approval before any external write.

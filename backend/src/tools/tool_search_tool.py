"""In-memory SQLite FTS5/BM25 `tool_search` and dynamic deferred tool activation."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from dataclasses import dataclass
from typing import Any, Callable

from smolagents import Tool  # type: ignore[import-untyped]

CORE_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "tool_search",
        "skill_read",
        "read_file",
        "write_file",
        "web_search",
        "session_search",
        "unfold_context_span",
        "get_goals",
        "coach_search_records",
        "view_soul",
        "clarify",
        # Keep store_secret active on turn 1 so user-supplied secrets are sealed
        # before any extra tool_search round-trip (#1096).
        "store_secret",
        # Keep device_mesh_list active on turn 1 so the agent can always inspect
        # live multi-node status without an extra tool_search hop (#1762).
        "device_mesh_list",
    }
)

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")


def estimate_tool_schema_tokens(tools: list[Any]) -> int:
    """Deterministic ~4-chars/token estimate of serialized tool definitions."""
    payload = []
    for tool in tools:
        payload.append(
            {
                "name": str(getattr(tool, "name", "")),
                "description": str(getattr(tool, "description", "")),
                "inputs": getattr(tool, "inputs", {}),
            }
        )
    serialized = json.dumps(payload, separators=(",", ":"), default=str)
    return max(1, (len(serialized) + 3) // 4)


def _tool_source(tool: Any) -> str:
    if hasattr(tool, "seraph_mcp_server"):
        return f"mcp:{getattr(tool, 'seraph_mcp_server')}"
    name = str(getattr(tool, "name", ""))
    if name.startswith("workflow_"):
        return "workflow"
    return "native"


def _flatten_schema_text(tool: Any) -> str:
    inputs = getattr(tool, "inputs", None)
    if not isinstance(inputs, dict):
        return ""
    parts: list[str] = []
    for key, spec in inputs.items():
        if isinstance(spec, dict):
            parts.append(f"{key} {spec.get('type', '')} {spec.get('description', '')}")
        else:
            parts.append(str(key))
    return " ".join(parts)


def _sanitize_fts_query(raw_query: str) -> str:
    tokens = _TOKEN_RE.findall((raw_query or "").lower())
    if not tokens:
        return ""
    return " OR ".join(f'"{tok}"*' for tok in tokens[:12])


@dataclass(frozen=True)
class ToolSearchHit:
    name: str
    description: str
    source: str
    score: float


class ToolCatalogIndex:
    """In-memory SQLite FTS5/BM25 search index over deferred governed tools."""

    def __init__(self, tools: list[Any]) -> None:
        self._tools_by_name: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._conn.execute(
            "CREATE VIRTUAL TABLE tools_fts USING fts5("
            "name, description, schema_text, source, tokenize='porter unicode61'"
            ")"
        )
        rows = []
        for tool in tools:
            name = str(getattr(tool, "name", "") or "").strip()
            if not name or name in self._tools_by_name:
                continue
            self._tools_by_name[name] = tool
            rows.append(
                (
                    name,
                    str(getattr(tool, "description", "") or ""),
                    _flatten_schema_text(tool),
                    _tool_source(tool),
                )
            )
        if rows:
            self._conn.executemany(
                "INSERT INTO tools_fts(name, description, schema_text, source) VALUES (?, ?, ?, ?)",
                rows,
            )

    def get(self, name: str) -> Any | None:
        return self._tools_by_name.get(name)

    def list_names(self) -> list[str]:
        return list(self._tools_by_name.keys())

    def search(self, query: str, *, limit: int = 8) -> list[ToolSearchHit]:
        raw_limit = 8 if limit is None else int(limit)
        capped_limit = max(1, min(raw_limit, 20))
        fts_query = _sanitize_fts_query(query)
        hits: list[ToolSearchHit] = []
        if fts_query:
            try:
                with self._lock:
                    cursor = self._conn.execute(
                        "SELECT name, description, source, bm25(tools_fts, 5.0, 2.0, 1.0, 0.5) AS rank "
                        "FROM tools_fts WHERE tools_fts MATCH ? ORDER BY rank LIMIT ?",
                        (fts_query, capped_limit),
                    )
                    rows = cursor.fetchall()
                for row in rows:
                    hits.append(
                        ToolSearchHit(
                            name=str(row[0]),
                            description=str(row[1]),
                            source=str(row[2]),
                            score=float(row[3]),
                        )
                    )
            except sqlite3.Error:
                hits = []

        if hits:
            return hits

        tokens = _TOKEN_RE.findall((query or "").lower())
        if not tokens:
            return [
                ToolSearchHit(
                    name=name,
                    description=str(getattr(tool, "description", "") or ""),
                    source=_tool_source(tool),
                    score=0.0,
                )
                for name, tool in list(self._tools_by_name.items())[:capped_limit]
            ]

        scored: list[tuple[int, ToolSearchHit]] = []
        for name, tool in self._tools_by_name.items():
            desc = str(getattr(tool, "description", "") or "")
            haystack = f"{name} {desc} {_flatten_schema_text(tool)}".lower()
            matches = sum(1 for tok in tokens if tok in haystack)
            if matches > 0:
                scored.append(
                    (
                        matches,
                        ToolSearchHit(
                            name=name,
                            description=desc,
                            source=_tool_source(tool),
                            score=float(-matches),
                        ),
                    )
                )
        scored.sort(key=lambda pair: (-pair[0], pair[1].name))
        return [item for _, item in scored[:capped_limit]]


class ToolSearchTool(Tool):
    name = "tool_search"
    description = (
        "Search deferred Seraph tools (goals, GitHub, email, files, scheduler, workflows, "
        "MCP servers, vault) using natural language keywords and activate matching tools for immediate use."
    )
    inputs = {
        "query": {
            "type": "string",
            "description": "Keywords describing the needed capability or tool name.",
        },
        "limit": {
            "type": "integer",
            "description": "Maximum tools to activate and return (1-20, default 8).",
            "nullable": True,
        },
    }
    output_type = "string"

    def __init__(
        self,
        deferred_tools: list[Any] | None = None,
        on_activate: Callable[[list[Any]], None] | None = None,
    ) -> None:
        super().__init__()
        self._index = ToolCatalogIndex(list(deferred_tools or []))
        self._on_activate = on_activate

    def forward(self, query: str, limit: int | None = 8) -> str:
        raw_limit = 8 if limit is None else int(limit)
        capped = max(1, min(raw_limit, 20))
        hits = self._index.search(query, limit=capped)
        if not hits:
            return f"No deferred tools matched '{query}'."

        activated_tools: list[Any] = []
        lines = [f"Activated {len(hits)} tool(s) matching '{query}':"]
        for hit in hits:
            tool_obj = self._index.get(hit.name)
            if tool_obj is None:
                continue
            activated_tools.append(tool_obj)
            arg_names = list((getattr(tool_obj, "inputs", {}) or {}).keys())
            sig = ", ".join(arg_names) if arg_names else "no args"
            lines.append(f"- {hit.name}({sig}) [{hit.source}]: {hit.description}")

        if self._on_activate is not None and activated_tools:
            self._on_activate(activated_tools)
        return "\n".join(lines)


tool_search = ToolSearchTool()

"""Machine checked inventory of direct inference and provider transports.

The model fabric is the runtime choke point for canonical inference. The
remaining direct transports are governed leaf adapters, bounded
health/capability probes and non-model transports; this test keeps those call
sites explicit and reviewable. ADR-040 PR 5 deleted the last ungoverned
LiteLLM and model-wrapper ``generate`` sites, so none may come back. It is a
source guardrail, not proof that a live runtime request selected the broker.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Iterable

import pytest


BACKEND_SRC = Path(__file__).resolve().parents[1] / "src"

_HTTP_METHODS = frozenset(
    {
        "delete",
        "get",
        "head",
        "options",
        "patch",
        "post",
        "put",
        "request",
        "stream",
        "send",
    }
)
_LITELLM_DISPATCH_METHODS = frozenset(
    {
        "acompletion",
        "completion",
        "embedding",
        "image_generation",
        "text_completion",
        "transcription",
    }
)


@dataclass(frozen=True, slots=True)
class DispatchSite:
    """One source-level direct provider or HTTP transport call."""

    path: str
    line: int
    symbol: str
    operation: str


@dataclass(frozen=True, slots=True)
class DispatchReview:
    """The review record required for every known direct dispatch site."""

    path: str
    line: int
    symbol: str
    operation: str
    classification: str
    reason: str
    expected_future_migration: str


def _attribute_chain(node: ast.AST) -> tuple[str, ...] | None:
    parts: list[str] = []
    current: ast.AST | None = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return None
    parts.append(current.id)
    return tuple(reversed(parts))


def _target_names(node: ast.AST | None) -> set[str]:
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, (ast.Tuple, ast.List)):
        names: set[str] = set()
        for item in node.elts:
            names.update(_target_names(item))
        return names
    return set()


def _function_symbol(scope: tuple[str, ...]) -> str:
    return ".".join(scope) if scope else "<module>"


class _DispatchVisitor(ast.NodeVisitor):
    """Find provider calls and methods on clients constructed by httpx.

    This is deliberately a bounded syntactic check.  It follows direct
    imports, context-manager bindings, and simple assignments.  It does not
    claim to infer arbitrary dynamic aliases or calls hidden behind ``eval``.
    A new direct call in one of the recognized forms must be registered before
    this test can pass.
    """

    def __init__(self, *, path: str, tree: ast.AST) -> None:
        self.path = path
        self.scope: list[str] = []
        self.sites: list[DispatchSite] = []
        self.litellm_modules: set[str] = {"litellm"}
        self.litellm_functions: dict[str, str] = {}
        self.httpx_modules: set[str] = {"httpx"}
        self.httpx_client_types: set[str] = {"Client", "AsyncClient"}
        self.httpx_client_factories: set[tuple[str, ...]] = set()
        self.httpx_client_bindings: set[str] = set()
        self.model_bindings: set[str] = set()
        self._collect_bindings(tree)

    def _collect_bindings(self, tree: ast.AST) -> None:
        nodes = tuple(ast.walk(tree))
        for node in nodes:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "litellm":
                        self.litellm_modules.add(alias.asname or "litellm")
                    if alias.name == "httpx":
                        self.httpx_modules.add(alias.asname or "httpx")
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if module == "litellm":
                    for alias in node.names:
                        if alias.name in _LITELLM_DISPATCH_METHODS:
                            self.litellm_functions[alias.asname or alias.name] = alias.name
                elif module == "httpx":
                    for alias in node.names:
                        if alias.name in self.httpx_client_types:
                            self.httpx_client_types.add(alias.asname or alias.name)

        # Resolve only simple, syntactic names. A fixed point handles an alias
        # chain without pretending to understand dynamic attribute or container flow.
        changed = True
        while changed:
            changed = False
            for node in nodes:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if any(
                        isinstance(stmt, ast.Return) and self._is_httpx_client_constructor(stmt.value)
                        for stmt in node.body
                    ):
                        factory = ("self", node.name)
                        if factory not in self.httpx_client_factories:
                            self.httpx_client_factories.add(factory)
                            changed = True
                if isinstance(node, (ast.With, ast.AsyncWith)):
                    for item in node.items:
                        if self._is_httpx_client_constructor(item.context_expr):
                            changed |= self._add_names(
                                self.httpx_client_bindings,
                                _target_names(item.optional_vars),
                            )
                elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                    value = node.value
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    target_names: set[str] = set()
                    for target in targets:
                        target_names.update(_target_names(target))
                    if self._is_httpx_client_constructor(value):
                        changed |= self._add_names(self.httpx_client_bindings, target_names)
                    elif self._is_simple_httpx_client_alias(value):
                        changed |= self._add_names(self.httpx_client_bindings, target_names)
                    if self._is_model_constructor(value) or self._is_simple_model_alias(value):
                        changed |= self._add_names(self.model_bindings, target_names)

    @staticmethod
    def _add_names(bindings: set[str], names: set[str]) -> bool:
        before = len(bindings)
        bindings.update(names)
        return len(bindings) != before

    def _is_httpx_client_constructor(self, node: ast.AST | None) -> bool:
        if not isinstance(node, ast.Call):
            return False
        chain = _attribute_chain(node.func)
        if not chain:
            return False
        if len(chain) == 2 and chain[0] in self.httpx_modules:
            return chain[1] in {"Client", "AsyncClient"}
        if chain in self.httpx_client_factories:
            return True
        return len(chain) == 1 and chain[0] in self.httpx_client_types

    def _is_httpx_client_receiver(self, node: ast.AST) -> bool:
        if self._is_httpx_client_constructor(node):
            return True
        return isinstance(node, ast.Name) and node.id in self.httpx_client_bindings

    def _is_simple_httpx_client_alias(self, node: ast.AST | None) -> bool:
        return isinstance(node, ast.Name) and node.id in self.httpx_client_bindings

    @staticmethod
    def _is_model_constructor(node: ast.AST | None) -> bool:
        if not isinstance(node, ast.Call):
            return False
        chain = _attribute_chain(node.func)
        return bool(chain and chain[-1].endswith("LiteLLMModel"))

    def _is_simple_model_alias(self, node: ast.AST | None) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.model_bindings or "model" in node.id.lower()
        chain = _attribute_chain(node) if node is not None else None
        return bool(chain and chain[-1].lower() == "model")

    def _add(self, node: ast.Call, *, operation: str) -> None:
        self.sites.append(
            DispatchSite(
                path=self.path,
                line=node.lineno,
                symbol=_function_symbol(tuple(self.scope)),
                operation=operation,
            )
        )

    @staticmethod
    def _receiver_label(node: ast.AST) -> str:
        """Return a structural receiver name without exposing call arguments."""
        chain = _attribute_chain(node)
        if chain:
            return ".".join(chain)
        if isinstance(node, ast.Call):
            constructor = _attribute_chain(node.func)
            if constructor:
                return ".".join(constructor)
        return "<receiver>"

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_Call(self, node: ast.Call) -> None:
        chain = _attribute_chain(node.func)
        if chain and len(chain) == 2 and chain[0] in self.litellm_modules:
            if chain[1] in _LITELLM_DISPATCH_METHODS:
                self._add(node, operation=".".join(chain))
        elif isinstance(node.func, ast.Name) and node.func.id in self.litellm_functions:
            self._add(node, operation=f"litellm.{self.litellm_functions[node.func.id]}")

        if isinstance(node.func, ast.Attribute):
            method = node.func.attr
            if method == "generate" and self._looks_like_model_receiver(node.func.value):
                self._add(node, operation=f"{self._receiver_label(node.func.value)}.generate")
            elif method in _HTTP_METHODS and self._is_httpx_client_receiver(node.func.value):
                self._add(node, operation=f"{self._receiver_label(node.func.value)}.{method}")
        self.generic_visit(node)

    def _looks_like_model_receiver(self, node: ast.AST) -> bool:
        chain = _attribute_chain(node)
        if chain and chain[-1].endswith("LiteLLMModel"):
            return True
        if chain and chain[-1].lower() == "model":
            return True
        if isinstance(node, ast.Name):
            return node.id in self.model_bindings or "model" in node.id.lower()
        return False


def scan_source(path: str, source: str) -> tuple[DispatchSite, ...]:
    """Scan one source string so tests can prove unauthorized synthetic calls fail."""
    tree = ast.parse(source, filename=path)
    visitor = _DispatchVisitor(path=path, tree=tree)
    visitor.visit(tree)
    return tuple(sorted(visitor.sites, key=lambda item: (item.path, item.line, item.symbol, item.operation)))


def scan_backend_source(root: Path = BACKEND_SRC) -> tuple[DispatchSite, ...]:
    sites: list[DispatchSite] = []
    for path in sorted(root.rglob("*.py")):
        relative_path = path.relative_to(root).as_posix()
        sites.extend(scan_source(relative_path, path.read_text(encoding="utf-8")))
    return tuple(sorted(sites, key=lambda item: (item.path, item.line, item.symbol, item.operation)))


def _review(
    path: str,
    line: int,
    symbol: str,
    operation: str,
    classification: str,
    reason: str,
    expected_future_migration: str,
) -> DispatchReview:
    return DispatchReview(
        path=path,
        line=line,
        symbol=symbol,
        operation=operation,
        classification=classification,
        reason=reason,
        expected_future_migration=expected_future_migration,
    )


_CANONICAL_ADAPTERS = (
    _review(
        "model_fabric/own_server_endpoint.py",
        370,
        "read_pinned_response",
        "client.stream",
        "canonical_adapter",
        "ADR-040 own-server HTTP leaf: one bounded request to the operator's checked server over the pinned address (Host header and TLS name are the entered host). Reached from the own-server text slot (prepare_own_server_call precontact gates, then the shared serial broker lease with accounting and the sealed precontact guard), its Test (capability probe through the broker) and the authenticated \"Check server\" GET /models (no inference, no operator content). Address set re-confirmed before contact, identity encoding, byte cap, deadline, TLS verification, trust_env=False, redirects never followed (a 30x fails).",
        "Retain as the one own-server transfer leaf; vision and embedding slots (ADR-040 PR 4) must keep shared serial admission, the pinned address check, policy rechecks and accounting ownership before reusing it.",
    ),
    _review(
        "model_fabric/own_server_endpoint.py",
        415,
        "stream_pinned_events",
        "client.send",
        "canonical_adapter",
        "ADR-040 own-server streaming leaf, reached only from the own-server text slot's stream transport inside the shared serial broker lease with durable accounting and the sealed precontact guard. Same pinned client shape as read_pinned_response, text/event-stream, raw-byte and line caps, strict JSON events and per-read deadlines.",
        "Retain beside read_pinned_response as the own-server streaming leaf; new callers must keep shared serial admission, the pinned address check and accounting ownership.",
    ),
    _review(
        "model_fabric/near_client.py",
        100,
        "read_near_response",
        "client.stream",
        "canonical_adapter",
        "Shared ADR-025/ADR-035 NEAR HTTPS leaf for the pinned cloud-api.near.ai/v1 base: near_text (run_preflighted_adapter after native authority, plaintext policy, final-payload preflight and durable accounting) and the NEAR TEE text slot (completion_with_fallback precontact gates, then the shared serial broker lease with accounting; also the authenticated catalog-check GET, which carries no operator content or credential). Deadline/byte bounds, identity encoding, x-no-aliasing, TLS verification, trust_env=False and redirects disabled.",
        "Retain as the one NEAR transfer leaf; new NEAR slots (streaming, vision, embedding) must keep shared serial admission, policy rechecks and accounting ownership before reusing it.",
    ),
    _review(
        "model_fabric/near_client.py",
        164,
        "stream_near_events",
        "client.send",
        "canonical_adapter",
        "Shared ADR-035 NEAR TEE streaming leaf (PR3c) for the pinned cloud-api.near.ai/v1 base, reached only from the NEAR TEE text slot's stream transport and streaming capability check, after the same precontact gates, inside the shared serial broker lease with durable accounting and the sealed precontact guard. Same client shape as read_near_response (TLS verification, trust_env=False, redirects disabled), x-no-aliasing, identity encoding, text/event-stream, raw-byte and line caps, strict JSON events, and per-read deadlines that end the stream before the reserved billing window.",
        "Retain beside read_near_response as the NEAR streaming leaf; billing readback stays in the same lease and new callers must keep shared serial admission, policy rechecks and accounting ownership.",
    ),
    _review(
        "model_fabric/near_tee.py",
        684,
        "near_tee_attested_completion",
        "client.send",
        "canonical_adapter",
        "Proposed ADR-042 nonstreaming NEAR E2EE transfer. The approved canonical body, pinned SDK wire bytes and selected model key bind the one-shot TLS transport. The durable first-write authorization runs on that pinned connection, and signed receipt verification precedes result mapping. No active caller selects it.",
        "Activate only with the verified gateway/model resolver and deployment contract, through the existing serial broker and route ownership.",
    ),
    _review(
        "llm_runtime.py",
        1560,
        "_governed_bounded_chat_transfer",
        "client.stream",
        "canonical_adapter",
        "Shared research leaf transfers one nonstreaming response under the existing governed route, original deadline and closed research byte envelope (the audio envelope was retired with voice input, #1179). HTTP streaming bounds transfer; no extra client, queue, retry or fallback exists.",
        "Retain as a governed leaf adapter with the existing caller context, current policy fence and accounting ownership.",
    ),
    _review(
        "llm_runtime.py",
        1498,
        "_governed_openai_chat_completion",
        "client.post",
        "canonical_adapter",
        "Leaf OpenAI-compatible transport invoked only after model-fabric preflight and bounded remote-inference admission.",
        "Retain as a leaf adapter; new inference adapters must be called through model_fabric.execution or the shared remote-inference broker.",
    ),
    _review(
        "llm_runtime.py",
        5760,
        "stream_completion_with_fallback.default_transport",
        "client.stream",
        "canonical_adapter",
        "Leaf streaming transport owned by the governed model-fabric execution path; redirects remain disabled and OpenRouter-only mode blocks unregistered callers.",
        "Retain as a leaf adapter; any replacement must preserve admission, deadline, and route-receipt ownership.",
    ),
    _review(
        "runtime_plugins/step_executor.py",
        619,
        "StepExecutor._step_stream",
        "agent.model.generate",
        "canonical_adapter",
        "Cordis step executor (#1108) replaces smolagents MultiStepAgent._step_stream and delegates each step completion to the agent's model (FallbackLiteLLMModel in production, which enforces NEAR TEE / own-server precontact gates and broker admission).",
        "Retain as the single agent-loop step delegation site; replace with plugin-scoped inference service only when the Cordis migration replaces FallbackLiteLLMModel.",
    ),
    _review(
        "runtime_plugins/step_executor.py",
        1052,
        "StepExecutor._final_answer_message",
        "agent.model.generate",
        "canonical_adapter",
        "Cordis step executor (#1108) replaces smolagents MultiStepAgent.provide_final_answer on max-steps exhaustion and delegates to the agent's governed model (FallbackLiteLLMModel in production).",
        "Retain beside StepExecutor._step_stream; replace with plugin-scoped inference service only when the Cordis migration replaces FallbackLiteLLMModel.",
    ),
    _review(
        "memory/embedder.py",
        511,
        "_request_embeddings",
        "client.post",
        "canonical_adapter",
        "Leaf OpenRouter embeddings transport called only after explicit memory cloud-egress policy validation and bounded remote-inference admission; response vectors are schema-checked before use.",
        "Retain as a leaf adapter; add canonical model-fabric capability proofs and durable cost/route receipts through the shared memory-embedding contract before broadening workloads.",
    ),
    _review(
        "observer/screenshot_semantic_analysis.py",
        631,
        "_analyze_with_openrouter._transport",
        "client.post",
        "canonical_adapter",
        "Leaf OpenRouter vision transport called only after explicit screenshot cloud-egress policy, provider controls, bounded image size, and governed route checks.",
        "Retain as a leaf adapter; add durable usage/cost receipts and capability-proof readback before treating a live vision route as generally available.",
    ),
)


_REVIEWED_EXCEPTIONS = (
    _review(
        "browser/pinned_transport.py",
        639,
        "PinnedBrowserTransport.resolve_and_fetch",
        "client.stream",
        "non_model_transport",
        "Existing bounded public browser retrieval pins the destination and streams bytes under the browser envelope; it does not request model inference.",
        "Keep behind the guarded browser source-read contract; reclassify if the endpoint becomes an inference route.",
    ),
    _review(
        "extensions/telegram_bot_http.py",
        86,
        "LiveTelegramHTTPTransport._post_json",
        "client.stream",
        "non_model_transport",
        "Fixed https://api.telegram.org Bot API JSON call for paired/consented Telegram delivery and long-polling; redirects and env proxies disabled, TLS verified, bounded reads, token-bearing URLs never logged. It does not request model inference.",
        "Keep behind the Telegram live transport owner; reclassify if this leaf ever contacts a model endpoint.",
    ),
    _review(
        "extensions/telegram_document_transport.py",
        49,
        "TelegramDocumentHTTP.acquire",
        "client.stream",
        "non_model_transport",
        "Fixed Telegram getFile metadata read for an already paired, consented channel document; bounded to 8 KiB, redirects and env proxies disabled, token-bearing URLs never logged. It does not request model inference.",
        "Keep behind the channel document ingest owner; reclassify if this leaf ever contacts a model endpoint.",
    ),
    _review(
        "extensions/telegram_document_transport.py",
        65,
        "TelegramDocumentHTTP.acquire",
        "client.stream",
        "non_model_transport",
        "Fixed Telegram file byte read that streams the selected document into C6 quarantine under the caller's size bound; it does not request model inference.",
        "Keep behind the channel document ingest owner; reclassify if this leaf ever contacts a model endpoint.",
    ),
    _review(
        "browser/downloads.py",
        638,
        "OwnedDownloadTransport._fetch",
        "client.stream",
        "non_model_transport",
        "Granted public HTTPS file download for the quarantined browser download lane; pins the resolved address, checks every redirect against the grant and streams bounded bytes. It does not request model inference.",
        "Keep behind the browser download grant and quarantine contract; reclassify if the endpoint becomes an inference route.",
    ),
    _review(
        "security/http_transport.py",
        445,
        "_request_pinned_https",
        "client.stream",
        "non_model_transport",
        "Existing generic pinned HTTPS transport serves external integrations with authority checks and transfer bounds; it does not submit model inference.",
        "Keep in the guarded external transport; route through model-fabric admission if this leaf becomes a model request.",
    ),
    _review(
        "connectors/slack_provider.py",
        421,
        "httpx_connector_transport._send",
        "client.stream",
        "non_model_transport",
        "Single-shot Slack connector SDK HTTP transport with redirects disabled, trust_env=False, TLS verification enabled, timeout, and _MAX_RESPONSE_BYTES bound; it does not request model inference.",
        "Keep behind the connector SDK policy and grant owner; reclassify if its endpoint becomes an inference route.",
    ),
    _review(
        "model_fabric/local_model_pack.py",
        1446,
        "LocalLlamaServerManager._download_to_temp_at",
        "client.stream",
        "non_model_transport",
        "Allowlisted HTTPS download of opt-in ADR-040 D2 local model pack artifacts with trust_env=False, redirects rejected, identity encoding enforced, and SHA-256 verification; it does not request model inference.",
        "Keep inside the opt-in local asset bootstrapper; reclassify if this leaf ever submits inference requests.",
    ),
    _review(
        "api/model_fabric_settings.py",
        3067,
        "_execute_canary_transport",
        "client.stream",
        "capability_probe",
        "Manual streaming capability canary observes one bounded fixed response through run_capability_probe, which owns remote-inference admission.",
        "Retain as a leaf transport; all generating probe callers must use run_capability_probe or another shared admission adapter.",
    ),
    _review(
        "api/model_fabric_settings.py",
        3083,
        "_execute_canary_transport",
        "client.post",
        "capability_probe",
        "Manual non-streaming chat capability canary sends a bounded fixed fixture through run_capability_probe, which owns remote-inference admission.",
        "Retain as a leaf transport; all generating probe callers must use run_capability_probe or another shared admission adapter.",
    ),
    _review(
        "scheduler/jobs/end_of_day_goal_report.py",
        1086,
        "_deliver_report_resend_template",
        "client.post",
        "non_model_transport",
        "Outbound email delivery to the configured Resend integration; this is not model inference.",
        "No model-fabric migration; keep separately governed as an external delivery capability and reclassify if its endpoint changes.",
    ),
    _review(
        "tools/plugins_config.py",
        750,
        "McpHostClient.health",
        "client.get",
        "non_model_transport",
        "Loopback health GET to the native Rust seraph-mcp-host sidecar with trust_env=False and follow_redirects=False; this is MCP host IPC, not model inference.",
        "No model-fabric migration; keep scoped to the loopback seraph-mcp-host contract.",
    ),
    _review(
        "tools/plugins_config.py",
        756,
        "McpHostClient.list_servers",
        "client.get",
        "non_model_transport",
        "Loopback GET /servers to the native Rust seraph-mcp-host sidecar with trust_env=False, follow_redirects=False, and bearer token auth; not model inference.",
        "No model-fabric migration; keep scoped to the loopback seraph-mcp-host contract.",
    ),
    _review(
        "tools/plugins_config.py",
        762,
        "McpHostClient.list_tools",
        "client.get",
        "non_model_transport",
        "Loopback GET /tools to the native Rust seraph-mcp-host sidecar with trust_env=False, follow_redirects=False, and bearer token auth; not model inference.",
        "No model-fabric migration; keep scoped to the loopback seraph-mcp-host contract.",
    ),
    _review(
        "tools/plugins_config.py",
        775,
        "McpHostClient.call_tool",
        "client.post",
        "non_model_transport",
        "Loopback POST /tools/call to the native Rust seraph-mcp-host sidecar with trust_env=False, follow_redirects=False, and bearer token auth; not model inference.",
        "No model-fabric migration; keep scoped to the loopback seraph-mcp-host contract.",
    ),
    _review(
        "tools/plugins_config.py",
        785,
        "McpHostClient.reload",
        "client.post",
        "non_model_transport",
        "Loopback POST /reload to the native Rust seraph-mcp-host sidecar with trust_env=False, follow_redirects=False, and bearer token auth; not model inference.",
        "No model-fabric migration; keep scoped to the loopback seraph-mcp-host contract.",
    ),
    _review(
        "tools/shell_tool.py",
        160,
        "run_sandboxed_code",
        "client.post",
        "non_model_transport",
        "Outbound request to the sandbox evaluator; this is code execution transport, not model inference.",
        "No model-fabric migration; keep behind the sandbox capability policy and reclassify if the endpoint becomes an inference route.",
    ),
)

_ALL_REVIEWS = tuple(sorted((*_CANONICAL_ADAPTERS, *_REVIEWED_EXCEPTIONS), key=lambda item: (item.path, item.line, item.symbol, item.operation)))


def _site_key(site: DispatchSite | DispatchReview) -> tuple[str, int, str, str]:
    return site.path, site.line, site.symbol, site.operation


def _assert_unique_site_keys(sites: Iterable[DispatchSite]) -> None:
    """Fail closed when two dispatches would collapse into one review key."""
    materialized = tuple(sites)
    keys = tuple(_site_key(item) for item in materialized)
    assert len(keys) == len(set(keys)), (
        "duplicate direct-dispatch review key; add an occurrence identity or split the calls:\n"
        + render_inventory(materialized, ())
    )


def _unreviewed_sites(sites: Iterable[DispatchSite], reviews: Iterable[DispatchReview]) -> tuple[DispatchSite, ...]:
    reviewed = {_site_key(item) for item in reviews}
    return tuple(item for item in sites if _site_key(item) not in reviewed)


def render_inventory(sites: Iterable[DispatchSite], reviews: Iterable[DispatchReview]) -> str:
    """Render a stable, redacted inventory suitable for CI receipts."""
    review_by_key = {_site_key(item): item for item in reviews}
    rows = []
    for site in sorted(sites, key=lambda item: _site_key(item)):
        review = review_by_key.get(_site_key(site))
        rows.append(
            {
                "classification": review.classification if review else "UNREVIEWED",
                "expected_future_migration": review.expected_future_migration if review else "REGISTER_REQUIRED",
                "line": site.line,
                "operation": site.operation,
                "path": site.path,
                "reason": review.reason if review else "Direct dispatch has no review record.",
                "symbol": site.symbol,
            }
        )
    return json.dumps(rows, indent=2, sort_keys=True) + "\n"


def test_direct_dispatch_inventory_is_exact_and_reviewable():
    sites = scan_backend_source()
    _assert_unique_site_keys(sites)
    assert _unreviewed_sites(sites, _ALL_REVIEWS) == (), render_inventory(sites, _ALL_REVIEWS)
    assert {_site_key(item) for item in sites} == {_site_key(item) for item in _ALL_REVIEWS}
    assert all(item.reason and item.expected_future_migration for item in _ALL_REVIEWS)
    assert render_inventory(sites, _ALL_REVIEWS) == render_inventory(tuple(reversed(sites)), tuple(reversed(_ALL_REVIEWS)))


def test_no_ungoverned_litellm_or_model_generate_site_remains():
    """ADR-040: inference runs only through governed adapters (NEAR TEE, own server)."""
    canonical = {_site_key(review) for review in _CANONICAL_ADAPTERS}
    sites = scan_backend_source()
    ungoverned = [
        site for site in sites
        if site.operation.startswith("litellm.")
        or (site.operation.endswith(".generate") and _site_key(site) not in canonical)
    ]
    assert ungoverned == []
    assert not any(review.classification == "transitional_provider_call" for review in _ALL_REVIEWS)


def test_duplicate_dispatch_keys_fail_closed():
    source = (
        "import httpx\n\n"
        "def new_route(request):\n"
        "    with httpx.Client() as client:\n"
        "        client.post(request); client.post(request)\n"
    )

    sites = scan_source("synthetic/duplicate.py", source)
    assert len(sites) == 2
    with pytest.raises(AssertionError, match="duplicate direct-dispatch review key"):
        _assert_unique_site_keys(sites)


@pytest.mark.parametrize(
    "source",
    [
        "import litellm\n\ndef new_route(messages):\n    return litellm.completion(messages=messages)\n",
        "from litellm import completion as ask\n\ndef new_route(messages):\n    return ask(messages=messages)\n",
        "import httpx\n\ndef new_route(candidate):\n    with httpx.Client() as client:\n        return client.post(candidate.endpoint)\n",
        "import httpx\n\ndef new_route(request):\n    with httpx.Client() as client:\n        return client.send(request)\n",
        "import httpx\n\nasync def new_route(request):\n    async with httpx.AsyncClient() as client:\n        return await client.send(request)\n",
        "import httpx\n\ndef new_route(candidate):\n    with httpx.Client() as client:\n        alias = client\n        return alias.send(candidate)\n",
        "def new_route(model):\n    return model.generate([])\n",
        "def new_route(model):\n    alias = model\n    return alias.generate([])\n",
        "def new_route(agent):\n    return agent.model.generate([])\n",
    ],
)
def test_synthetic_unregistered_direct_dispatch_is_rejected(source: str):
    sites = scan_source("synthetic/new_route.py", source)
    assert sites
    assert _unreviewed_sites(sites, _ALL_REVIEWS) == sites


def test_inventory_is_redacted_and_contains_no_source_payloads():
    rendered = render_inventory(scan_backend_source(), _ALL_REVIEWS)
    assert "api_key" not in rendered
    assert "Authorization" not in rendered
    assert "messages=" not in rendered
    assert "candidate.endpoint" not in rendered


def test_inventory_receiver_labels_do_not_unparse_constructor_arguments():
    source = """
import httpx


def new_route(request):
    return httpx.Client(headers={"Authorization": "secret-token"}).send(request)
"""

    rendered = render_inventory(scan_source("synthetic/secret.py", source), ())
    assert "secret-token" not in rendered
    assert "Authorization" not in rendered
    assert "httpx.Client.send" in rendered

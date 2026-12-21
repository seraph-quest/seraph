"""The closed connector manifest schema ``seraph-connector-manifest.v1`` and its validator (#1309, slice 1).

A manifest is a ceiling, not a grant: it lists what one connector can do, the
OAuth scopes it needs, the exact hosts it may contact and the kinds of owner
data it touches. The composition validator refuses to boot a connector whose
manifest is missing, invalid or changed (``runtime_plugins.composition``).

Rules (design #1309 §1.3), each refusal naming its rule code:

* closed fields everywhere; unknown or missing fields are refused;
* ``provider_kind`` is ``native`` or ``mcp``; ``mcp_server`` auth exactly for ``mcp``;
* auth kinds are a closed set; ``local_cli`` only for ``LOCAL_CLI_CONNECTORS``;
* every scope a capability names is declared under its auth method, and every
  declared scope and auth method is used (no unused scopes or auth methods);
* ``egress`` holds exact HTTPS host names: no wildcard, scheme, port, path,
  IP literal in any notation (the top-level label starts with a letter),
  ``localhost`` or the multicast-DNS ``local`` label;
* data classes come from a closed vocabulary; every class a capability names is
  declared and every declared class is used;
* a read has no effect or approval and picks grant selectors from a closed set;
* a draft writes nothing and names the send or write it drafts for;
* a send or write declares ``effect: external_write``, ``approval: exact``,
  ``at_most_once: true`` and a ``readback`` naming a read marked
  ``effect_readback``; a send without all four is refused;
* a send or write names where its effect goes in ``target_fields``: payload
  fields named exactly like the item grant selectors of its readback (for
  example ``channel``), so the grant check binds the target. A payload field
  named like an item selector, or like an address (``TARGET_LIKE_FIELDS``,
  any ``*_id``), must be a target field (S5, reviews of #1406 and #1411);
* free text is only ``display_name`` and each scope's ``why``, length-bounded,
  with no control, format (bidi override) or separator characters.

A ``provider_kind: mcp`` manifest (slice 6, design §5) is generated from an
installed MCP server and has its own closed shape, because Seraph does not
run its calls: they stay on the external-adapters seam
(``seraph.external-adapters.v1``) with its endpoint policy, approvals and
audit. It declares no egress (the endpoint policy owns the server's host), one
``mcp_server`` auth method with no scopes, the data class
``external_tool_data`` only, and one capability per tool the server lists:
``read``, or ``send`` with ``effect: external_write`` and ``approval:
ask_every_time``. A tool the installed pack does not classify is a ``send``
(design question 13); the generator decides that, the validator only checks
the shape. A server whose tools are not known yet (it is off) has no
capabilities and no data classes.

This module is pure: no I/O beyond reading the bytes it is handed, no clock,
no network and no process-wide mutable state.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from types import MappingProxyType
import unicodedata
from typing import Any, Mapping, cast

SCHEMA = "seraph-connector-manifest.v1"
MAX_MANIFEST_BYTES = 64 * 1024

PROVIDER_KINDS = frozenset({"native", "mcp"})
AUTH_KINDS = frozenset({"oauth2_pkce", "oauth2_imported", "api_token", "password_session", "local_cli",
                        "mcp_server"})
# ``local_cli`` uses the operator's own tool login (never stored in the vault); reviewed connectors only.
LOCAL_CLI_CONNECTORS = frozenset({"github"})
# Owned by the SDK; every class is owner_private.
DATA_CLASSES = frozenset({"message_metadata", "message_body", "attachment", "calendar_event", "contact_identity",
                          "channel_list", "channel_message", "direct_message", "repository_activity", "issue_text",
                          "file_content", "account_identity", "external_tool_data"})
# What an MCP server's tools read and send: only ``provider_kind: mcp`` manifests name it, and they name nothing else.
MCP_DATA_CLASS = "external_tool_data"
# An MCP send is never exact-approved or at-most-once through the SDK: every call asks on the external-adapters path.
MCP_SEND_APPROVAL = "ask_every_time"
MCP_CAPABILITY_KINDS = frozenset({"read", "send"})
MAX_MCP_TOOLS = 256
MAX_MCP_TOOL_NAME = 128
_MCP_AUTH_FIELDS = frozenset({"id", "kind", "scopes", "revoke"})
_MCP_READ_FIELDS = frozenset({"id", "kind", "auth_method", "scopes", "data_classes", "tool"})
_MCP_SEND_FIELDS = _MCP_READ_FIELDS | {"effect", "approval"}
GRANT_SELECTORS = frozenset({"label", "channel", "conversation", "calendar", "repository", "how_far_back"})
# Selectors that pick items (as opposed to ``how_far_back``, which bounds them in time).
ITEM_GRANT_SELECTORS = GRANT_SELECTORS - {"how_far_back"}
# Data classes that carry content: a read of one needs an item selector, so no grant can mean "everything".
BODY_DATA_CLASSES = frozenset({"message_body", "channel_message", "direct_message", "file_content", "issue_text",
                               "attachment"})
CAPABILITY_KINDS = frozenset({"read", "draft", "send", "write"})
EFFECT_KINDS = frozenset({"send", "write"})

_TOP_FIELDS = frozenset({"schema", "connector_id", "version", "display_name", "provider_kind", "auth_methods",
                         "egress", "data_classes", "capabilities"})
_AUTH_FIELDS = frozenset({"id", "kind", "scopes", "revoke"})
_OAUTH_HOST_FIELDS = frozenset({"authorize_host", "token_host"})
_COMMON_CAPABILITY_FIELDS = frozenset({"id", "kind", "auth_method", "scopes", "data_classes"})
_READ_FIELDS = _COMMON_CAPABILITY_FIELDS | {"grant_selectors"}
_READ_OPTIONAL = frozenset({"evidence", "effect_readback"})
_DRAFT_FIELDS = _COMMON_CAPABILITY_FIELDS | {"drafts_for"}
_EFFECT_FIELDS = _COMMON_CAPABILITY_FIELDS | {"effect", "approval", "at_most_once", "readback", "payload_fields",
                                              "target_fields"}
# Fields only a send or write may carry; a read or draft naming one is refused by name.
_EFFECT_ONLY = frozenset({"effect", "approval", "at_most_once", "readback", "payload_fields", "target_fields"})

_CONNECTOR_ID = re.compile(r"[a-z][a-z0-9_]{0,47}\Z")
_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_CAPABILITY_ID = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+\Z")
_SCOPE = re.compile(r"[\x21-\x7e]{1,256}\Z")
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
# The top-level label starts with a letter, so no numeric or hex IP form
# (``127.0.0.0x1``, ``169.254.169.0xfe``) that getaddrinfo would resolve passes.
_TOP_LABEL = re.compile(r"[a-z][a-z0-9-]*\Z")
# Top-level labels that never name a provider on the internet: ``localhost``
# always resolves to this machine and ``local`` is resolved by multicast DNS on
# the local network (RFC 6762), so neither may be a connector's egress host.
_LOOPBACK_NAMES = frozenset({"localhost", "local"})
# Unicode categories refused in free text: C0/C1 controls (Cc), format characters
# such as bidi overrides (Cf), line/paragraph separators, surrogates, private use
# and unassigned code points.
_REFUSED_TEXT_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp", "Cs", "Co", "Cn"})
MAX_DISPLAY_NAME = 64
MAX_WHY = 200
MAX_ITEMS = 64


class ConnectorManifestInvalid(ValueError):
    """A manifest broke one schema rule; ``rule`` is a fixed code, never manifest text."""

    def __init__(self, rule: str):
        super().__init__(rule)
        self.rule = rule


@dataclass(frozen=True)
class ConnectorCapability:
    capability_id: str
    kind: str
    auth_method: str
    scopes: tuple[str, ...]
    data_classes: tuple[str, ...]
    # ``kind: read`` only (slice 3): the selectors a grant must name, and, for a
    # read whose result becomes evidence, its provenance fields and dedupe key.
    grant_selectors: tuple[str, ...] = ()
    evidence_provenance: tuple[str, ...] = ()
    evidence_dedupe_key: tuple[str, ...] = ()
    effect_readback: bool = False
    # ``kind: draft`` only (slice 4): the send or write capability it drafts for.
    drafts_for: str | None = None
    # ``kind: send`` / ``write`` only (slice 4): the ``effect_readback`` read that
    # observes the effect, and the closed set of payload fields a draft may carry.
    readback: str | None = None
    payload_fields: tuple[str, ...] = ()
    # ``kind: send`` / ``write`` only (slice 5): the payload fields that say where the
    # effect goes, each named like an item grant selector of the readback.
    target_fields: tuple[str, ...] = ()
    # ``provider_kind: mcp`` only (slice 6): the server's own tool name and, for a send, its approval.
    tool: str | None = None
    approval: str | None = None

    @property
    def stores_evidence(self) -> bool:
        return bool(self.evidence_provenance)


@dataclass(frozen=True)
class ConnectorAuthMethod:
    """One declared auth method: what the connect flow and Disconnect may contact for it."""
    method_id: str
    kind: str
    scopes: tuple[str, ...]
    # ``oauth2_pkce`` only: the exact hosts of the authorize and token endpoints (both in ``egress``).
    authorize_host: str | None
    token_host: str | None
    # Whether Disconnect may ask the provider to revoke the credential (design question 10).
    revoke_supported: bool
    # Each scope's plain ``why`` line, in ``scopes`` order: what the Accounts card shows (slice 5).
    scope_whys: tuple[str, ...] = ()


@dataclass(frozen=True)
class ConnectorManifest:
    connector_id: str
    version: int
    display_name: str
    provider_kind: str
    auth_kinds: tuple[str, ...]
    egress: tuple[str, ...]
    data_classes: tuple[str, ...]
    capabilities: tuple[ConnectorCapability, ...]
    auth_methods: tuple[ConnectorAuthMethod, ...] = ()

    def auth_method(self, method_id: str) -> ConnectorAuthMethod | None:
        return next((item for item in self.auth_methods if item.method_id == method_id), None)

    def capability(self, capability_id: str) -> ConnectorCapability | None:
        return next((item for item in self.capabilities if item.capability_id == capability_id), None)

    @property
    def scopes(self) -> tuple[str, ...]:
        return tuple(sorted({scope for item in self.capabilities for scope in item.scopes}))

    def summary(self) -> dict[str, Any]:
        """Secret-free fixed names only: what the composition dump shows."""
        return {"connector_id": self.connector_id, "version": self.version, "provider_kind": self.provider_kind,
                "capabilities": [item.capability_id for item in self.capabilities],
                "scopes": list(self.scopes), "data_classes": list(self.data_classes), "egress": list(self.egress)}


@dataclass(frozen=True)
class ConnectorProviderEntry:
    """One reviewed connector provider: where its manifest lives and whether it starts enabled."""
    # Path relative to the reviewed Cordis package root (``connectors/<id>.json``),
    # so the build receipt and the plugin digest cover it.
    manifest_path: str
    # Design question 12: migrated connectors default on, new ones off.
    default_enabled: bool


# The closed, reviewed provider registry. #1553 M1 reviews the four migrated
# connectors; each defaults on (design question 12) and its manifest is pinned in
# the reviewed profile. The Cordis mirror is ``CONNECTOR_PROVIDERS`` in
# runtime/cordis/src/contracts/connectors.ts.
_CORDIS_CONNECTOR_PROVIDERS: Mapping[str, ConnectorProviderEntry] = MappingProxyType({
    "gmail": ConnectorProviderEntry("connectors/gmail.json", True),
    "google_calendar": ConnectorProviderEntry("connectors/google_calendar.json", True),
    "github": ConnectorProviderEntry("connectors/github.json", True),
    "forgejo": ConnectorProviderEntry("connectors/forgejo.json", True),
})
CONNECTOR_PROVIDERS: Mapping[str, ConnectorProviderEntry] = _CORDIS_CONNECTOR_PROVIDERS

# Python-native two-tier connector providers (#1675, ADR-026 D3): reviewed
# manifests shipped under ``backend/src/connectors/``, default off (design
# question 12), kept separate from the frozen Cordis M1 pin table above until
# Node.js ``runtime/cordis`` retires.
NATIVE_CONNECTOR_PROVIDERS: Mapping[str, ConnectorProviderEntry] = MappingProxyType({
    "slack": ConnectorProviderEntry("slack_manifest.json", False),
    "m365": ConnectorProviderEntry("m365_manifest.json", False),
})

# Reviewed SHA-256 digests of the immutable Python-native connector manifests
# under ``backend/src/connectors/``. Both composition boot and runtime binding
# verify against these pinned values (never trusting disk bytes alone).
NATIVE_CONNECTOR_MANIFEST_DIGESTS: Mapping[str, str] = MappingProxyType({
    "slack": "35c9d0e209c5636200f7acc90708baeb71b0f87f6bf0d55055a96c092960d301",
    "m365": "a37b47757b668eaf0344170bdc3d459cd9381a6323572d69c3a486660fa36e61",
})


def registered_connector_providers() -> Mapping[str, ConnectorProviderEntry]:
    """Return all reviewed connector providers across Cordis M1 and Python-native tables.

    Preserves test isolation when ``CONNECTOR_PROVIDERS`` is replaced by a fixture.
    """
    if CONNECTOR_PROVIDERS is not _CORDIS_CONNECTOR_PROVIDERS:
        return CONNECTOR_PROVIDERS
    return MappingProxyType({**CONNECTOR_PROVIDERS, **NATIVE_CONNECTOR_PROVIDERS})


def manifest_digest(data: bytes) -> str:
    """The sha256 the profile config pins for one manifest file."""
    return hashlib.sha256(data).hexdigest()


# Payload field names that usually say where a send goes (review of #1411): such a field is
# refused unless it is a declared target, so a target can never hide under another name.
TARGET_LIKE_FIELDS = frozenset({"recipient", "recipients", "to", "cc", "bcc", "email", "user", "thread"})


def _target_like(name: str) -> bool:
    return name in TARGET_LIKE_FIELDS or name.endswith("_id")


def _fail(rule: str) -> None:
    raise ConnectorManifestInvalid(rule)


def _fields(value: Any, required: frozenset[str], optional: frozenset[str] = frozenset(), *, where: str) -> dict:
    if type(value) is not dict:
        _fail(f"{where}_invalid")
    keys = set(value)
    if keys - required - optional:
        _fail(f"{where}_unknown_field")
    if required - keys:
        _fail(f"{where}_missing_field")
    return value


def _list(value: Any, *, where: str, empty: bool = True) -> list:
    if type(value) is not list or len(value) > MAX_ITEMS or (not empty and not value):
        _fail(f"{where}_invalid")
    return value


def _names(value: Any, pattern: re.Pattern[str], *, where: str, empty: bool = True) -> tuple[str, ...]:
    items = _list(value, where=where, empty=empty)
    if any(type(item) is not str or not pattern.fullmatch(item) for item in items):
        _fail(f"{where}_invalid")
    if len(set(items)) != len(items):
        _fail(f"{where}_duplicate")
    return tuple(items)


def _text(value: Any, limit: int, *, where: str) -> str:
    if (type(value) is not str or not value.strip() or len(value) > limit
            or any(unicodedata.category(char) in _REFUSED_TEXT_CATEGORIES for char in value)):
        _fail(f"{where}_invalid")
    return value


def _host(value: Any) -> str:
    if type(value) is not str:
        _fail("egress_invalid")
    if "*" in value:
        _fail("egress_wildcard")
    labels = value.split(".")
    if (len(value) > 253 or len(labels) < 2 or not all(_HOST_LABEL.fullmatch(label) for label in labels)
            or not _TOP_LABEL.fullmatch(labels[-1]) or labels[-1] in _LOOPBACK_NAMES):
        # Lowercase DNS names only: no scheme, port, path, user info, IP literal
        # in any notation, or loopback name.
        _fail("egress_invalid")
    return value


def validate_manifest(value: Any) -> ConnectorManifest:
    """Check one decoded manifest against the closed schema; raise ``ConnectorManifestInvalid``."""
    top = _fields(value, _TOP_FIELDS, where="manifest")
    if top["schema"] != SCHEMA:
        _fail("schema_unknown")
    connector_id = top["connector_id"]
    if type(connector_id) is not str or not _CONNECTOR_ID.fullmatch(connector_id):
        _fail("connector_id_invalid")
    if type(top["version"]) is not int or not 1 <= top["version"] <= 1_000_000:
        _fail("version_invalid")
    display_name = _text(top["display_name"], MAX_DISPLAY_NAME, where="display_name")
    provider_kind = top["provider_kind"]
    if type(provider_kind) is not str or provider_kind not in PROVIDER_KINDS:
        _fail("provider_kind_unknown")
    if provider_kind == "mcp":
        return _validate_mcp(top, connector_id, display_name)

    egress_items = _list(top["egress"], where="egress")
    egress = tuple(_host(item) for item in egress_items)
    if len(set(egress)) != len(egress):
        _fail("egress_duplicate")

    declared_classes = _list(top["data_classes"], where="data_classes", empty=False)
    if any(type(item) is not str or item not in DATA_CLASSES for item in declared_classes):
        _fail("data_class_unknown")
    if MCP_DATA_CLASS in declared_classes:
        _fail("mcp_data_class_native")
    if len(set(declared_classes)) != len(declared_classes):
        _fail("data_classes_duplicate")

    # Auth methods: id -> declared scopes.
    auth_scopes: dict[str, tuple[str, ...]] = {}
    auth_kinds: list[str] = []
    auth_methods: list[ConnectorAuthMethod] = []
    for method in _list(top["auth_methods"], where="auth_methods", empty=False):
        kind = method.get("kind") if type(method) is dict else None
        oauth = kind == "oauth2_pkce"
        method = _fields(method, _AUTH_FIELDS | (_OAUTH_HOST_FIELDS if oauth else frozenset()), where="auth_method")
        if type(method["id"]) is not str or not _NAME.fullmatch(method["id"]):
            _fail("auth_method_invalid")
        if method["id"] in auth_scopes:
            _fail("auth_method_duplicate")
        if type(kind) is not str or kind not in AUTH_KINDS:
            _fail("auth_kind_unknown")
        if kind == "local_cli" and connector_id not in LOCAL_CLI_CONNECTORS:
            _fail("local_cli_not_reviewed")
        if (kind == "mcp_server") != (provider_kind == "mcp"):
            _fail("mcp_auth_mismatch")
        if oauth and any(_host(method[field]) not in egress for field in sorted(_OAUTH_HOST_FIELDS)):
            _fail("auth_host_not_in_egress")
        revoke = _fields(method["revoke"], frozenset({"supported"}), where="revoke")
        if type(revoke["supported"]) is not bool:
            _fail("revoke_invalid")
        scopes: list[str] = []
        whys: list[str] = []
        for entry in _list(method["scopes"], where="scopes"):
            entry = _fields(entry, frozenset({"scope", "why"}), where="scope")
            if type(entry["scope"]) is not str or not _SCOPE.fullmatch(entry["scope"]) or "*" in entry["scope"]:
                _fail("scope_invalid")
            whys.append(_text(entry["why"], MAX_WHY, where="scope_why"))
            if entry["scope"] in scopes:
                _fail("scope_duplicate")
            scopes.append(entry["scope"])
        auth_scopes[method["id"]] = tuple(scopes)
        auth_kinds.append(kind)
        auth_methods.append(ConnectorAuthMethod(method["id"], kind, tuple(scopes),
                                                method["authorize_host"] if oauth else None,
                                                method["token_host"] if oauth else None, revoke["supported"],
                                                tuple(whys)))

    raw_capabilities = _list(top["capabilities"], where="capabilities", empty=False)
    by_id: dict[str, dict] = {}
    for raw in raw_capabilities:
        if type(raw) is not dict:
            _fail("capability_invalid")
        capability_id = raw.get("id")
        if type(capability_id) is not str or len(capability_id) > 96 or not _CAPABILITY_ID.fullmatch(capability_id):
            _fail("capability_id_invalid")
        if capability_id in by_id:
            _fail("capability_duplicate")
        by_id[capability_id] = raw

    capabilities: list[ConnectorCapability] = []
    used_scopes: set[tuple[str, str]] = set()
    used_classes: set[str] = set()
    used_methods: set[str] = set()
    for capability_id, raw in by_id.items():
        kind = raw.get("kind")
        if type(kind) is not str or kind not in CAPABILITY_KINDS:
            _fail("capability_kind_unknown")
        read_fields: dict[str, Any] = {}
        if kind in EFFECT_KINDS:
            # The authority fields are checked before closure so a send that drops one is named for it.
            if raw.get("effect") != "external_write":
                _fail("send_effect_required")
            if raw.get("approval") != "exact":
                _fail("send_exact_approval_required")
            if raw.get("at_most_once") is not True:
                _fail("send_at_most_once_required")
            readback = raw.get("readback")
            if type(readback) is not str or not readback:
                _fail("send_readback_required")
            target = by_id.get(readback)
            if target is None or target.get("kind") != "read" or target.get("effect_readback") is not True:
                _fail("send_readback_not_effect_readback")
            _fields(raw, _EFFECT_FIELDS, where="capability")
            payload_fields = _names(raw["payload_fields"], _NAME, where="payload_fields", empty=False)
            target_fields = _names(raw["target_fields"], _NAME, where="target_fields", empty=False)
            readback_selectors = target.get("grant_selectors")
            if any(item not in payload_fields or item not in ITEM_GRANT_SELECTORS
                   or type(readback_selectors) is not list or item not in readback_selectors
                   for item in target_fields):
                # A target is a payload field named like an item selector the readback's grant covers.
                _fail("send_target_field_invalid")
            if any((item in ITEM_GRANT_SELECTORS or _target_like(item)) and item not in target_fields
                   for item in payload_fields):
                # A payload field named like a selector or an address says where the effect goes:
                # it must be a declared target (and so a selector the grant covers).
                _fail("send_target_field_undeclared")
            read_fields = {"readback": readback, "payload_fields": payload_fields, "target_fields": target_fields}
        elif kind == "read":
            if _EFFECT_ONLY & set(raw):
                _fail("read_has_effect")
            _fields(raw, _READ_FIELDS, _READ_OPTIONAL, where="capability")
            selectors = _names(raw["grant_selectors"], _NAME, where="grant_selectors")
            if any(item not in GRANT_SELECTORS for item in selectors):
                _fail("grant_selector_unknown")
            if "effect_readback" in raw and raw["effect_readback"] is not True:
                _fail("effect_readback_invalid")
            read_fields = {"grant_selectors": tuple(selectors), "effect_readback": raw.get("effect_readback") is True}
            if "evidence" in raw:
                evidence = _fields(raw["evidence"], frozenset({"provenance", "dedupe_key"}), where="evidence")
                provenance = _names(evidence["provenance"], _NAME, where="evidence_provenance", empty=False)
                dedupe = _names(evidence["dedupe_key"], _NAME, where="evidence_dedupe_key", empty=False)
                if not set(dedupe) <= set(provenance):
                    _fail("evidence_dedupe_key_invalid")
                read_fields.update(evidence_provenance=tuple(provenance), evidence_dedupe_key=tuple(dedupe))
        else:  # draft
            if _EFFECT_ONLY & set(raw):
                _fail("draft_has_effect")
            _fields(raw, _DRAFT_FIELDS, where="capability")
            target = by_id.get(raw["drafts_for"]) if type(raw["drafts_for"]) is str else None
            if target is None or target.get("kind") not in EFFECT_KINDS:
                _fail("draft_target_invalid")
            read_fields = {"drafts_for": raw["drafts_for"]}
        auth_method = raw["auth_method"]
        if type(auth_method) is not str or auth_method not in auth_scopes:
            _fail("capability_auth_method_unknown")
        scopes = _names(raw["scopes"], _SCOPE, where="capability_scopes")
        if any(scope not in auth_scopes[auth_method] for scope in scopes):
            _fail("scope_undeclared")
        classes = _list(raw["data_classes"], where="capability_data_classes", empty=False)
        if any(type(item) is not str or item not in DATA_CLASSES for item in classes):
            _fail("data_class_unknown")
        if any(item not in declared_classes for item in classes):
            _fail("data_class_undeclared")
        if len(set(classes)) != len(classes):
            _fail("capability_data_classes_duplicate")
        if kind == "read" and (read_fields.get("evidence_provenance") or BODY_DATA_CLASSES & set(classes)):
            if not ITEM_GRANT_SELECTORS & set(read_fields.get("grant_selectors", ())):
                _fail("read_item_selector_required")
        used_methods.add(auth_method)
        used_scopes.update((auth_method, scope) for scope in scopes)
        used_classes.update(classes)
        capabilities.append(ConnectorCapability(capability_id, kind, auth_method, scopes, tuple(classes), **read_fields))

    if set(auth_scopes) - used_methods:
        _fail("auth_method_unused")
    if any((method_id, scope) not in used_scopes for method_id, scopes in auth_scopes.items() for scope in scopes):
        _fail("scope_unused")
    if set(declared_classes) - used_classes:
        _fail("data_class_unused")
    return ConnectorManifest(connector_id, top["version"], display_name, provider_kind, tuple(auth_kinds), egress,
                             tuple(declared_classes), tuple(capabilities), tuple(auth_methods))


def _validate_mcp(top: dict, connector_id: str, display_name: str) -> ConnectorManifest:
    """The closed ``provider_kind: mcp`` shape (slice 6): a view of an installed server, never a path."""
    if _list(top["egress"], where="egress"):
        # The external-adapters endpoint policy owns the server's host; the manifest grants no egress.
        _fail("mcp_egress_not_empty")
    methods = _list(top["auth_methods"], where="auth_methods", empty=False)
    if len(methods) != 1:
        _fail("mcp_auth_method_count")
    method = _fields(methods[0], _MCP_AUTH_FIELDS, where="auth_method")
    if type(method["id"]) is not str or not _NAME.fullmatch(method["id"]):
        _fail("auth_method_invalid")
    if type(method["kind"]) is not str or method["kind"] not in AUTH_KINDS:
        _fail("auth_kind_unknown")
    if method["kind"] != "mcp_server":
        _fail("mcp_auth_mismatch")
    if _list(method["scopes"], where="scopes"):
        _fail("mcp_scopes_not_empty")
    revoke = _fields(method["revoke"], frozenset({"supported"}), where="revoke")
    if revoke["supported"] is not False:
        _fail("mcp_revoke_invalid")
    raw_capabilities = top["capabilities"]
    if type(raw_capabilities) is not list or len(raw_capabilities) > MAX_MCP_TOOLS:
        _fail("capabilities_invalid")
    declared = top["data_classes"]
    if declared != ([MCP_DATA_CLASS] if raw_capabilities else []):
        _fail("mcp_data_classes_invalid")
    capabilities: list[ConnectorCapability] = []
    seen_ids: set[str] = set()
    seen_tools: set[str] = set()
    for raw in raw_capabilities:
        kind = raw.get("kind") if type(raw) is dict else None
        if type(kind) is not str or kind not in MCP_CAPABILITY_KINDS:
            _fail("mcp_capability_kind_unknown")
        if kind == "send":
            if raw.get("effect") != "external_write":
                _fail("send_effect_required")
            if raw.get("approval") != MCP_SEND_APPROVAL:
                _fail("mcp_send_approval_required")
        elif _EFFECT_ONLY & set(raw):
            _fail("read_has_effect")
        raw = _fields(raw, _MCP_SEND_FIELDS if kind == "send" else _MCP_READ_FIELDS, where="capability")
        capability_id = raw["id"]
        if (type(capability_id) is not str or len(capability_id) > 96 or not _CAPABILITY_ID.fullmatch(capability_id)
                or not capability_id.startswith(connector_id + ".")):
            _fail("capability_id_invalid")
        tool = _text(raw["tool"], MAX_MCP_TOOL_NAME, where="mcp_tool")
        if capability_id in seen_ids or tool in seen_tools:
            _fail("capability_duplicate")
        if raw["auth_method"] != method["id"]:
            _fail("capability_auth_method_unknown")
        if raw["scopes"] != []:
            _fail("scope_undeclared")
        if raw["data_classes"] != [MCP_DATA_CLASS]:
            _fail("mcp_data_classes_invalid")
        seen_ids.add(capability_id)
        seen_tools.add(tool)
        # ``kind`` passed the gate above, so it is one of ``MCP_CAPABILITY_KINDS``; the checker cannot narrow it.
        capabilities.append(ConnectorCapability(capability_id, cast(str, kind), method["id"], (), (MCP_DATA_CLASS,),
                                                tool=tool, approval=MCP_SEND_APPROVAL if kind == "send" else None))
    auth = ConnectorAuthMethod(method["id"], "mcp_server", (), None, None, False, ())
    return ConnectorManifest(connector_id, top["version"], display_name, "mcp", ("mcp_server",), (),
                             tuple(declared), tuple(capabilities), (auth,))


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            _fail("manifest_duplicate_key")
        result[key] = value
    return result


def _no_constant(_name: str) -> Any:
    _fail("manifest_not_json")


def load_manifest(data: bytes, *, connector_id: str | None = None) -> ConnectorManifest:
    """Decode strict UTF-8 JSON (no duplicate keys or NaN) and validate it.

    ``connector_id`` is the id the manifest is composed under; the file must name the same connector.
    """
    if type(data) is not bytes or not 1 <= len(data) <= MAX_MANIFEST_BYTES:
        _fail("manifest_size")
    try:
        value = json.loads(data.decode("utf-8", errors="strict"), object_pairs_hook=_pairs,
                           parse_constant=_no_constant)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        _fail("manifest_not_json")
    manifest = validate_manifest(value)
    if connector_id is not None and manifest.connector_id != connector_id:
        _fail("connector_id_mismatch")
    return manifest


__all__ = ["AUTH_KINDS", "BODY_DATA_CLASSES", "CAPABILITY_KINDS", "ITEM_GRANT_SELECTORS", "CONNECTOR_PROVIDERS", "NATIVE_CONNECTOR_MANIFEST_DIGESTS", "NATIVE_CONNECTOR_PROVIDERS", "DATA_CLASSES", "GRANT_SELECTORS",
           "LOCAL_CLI_CONNECTORS", "MAX_MANIFEST_BYTES", "MCP_DATA_CLASS", "MCP_SEND_APPROVAL", "PROVIDER_KINDS", "SCHEMA", "ConnectorAuthMethod",
           "ConnectorCapability",
           "ConnectorManifest", "ConnectorManifestInvalid", "ConnectorProviderEntry", "load_manifest",
           "manifest_digest", "registered_connector_providers", "validate_manifest"]

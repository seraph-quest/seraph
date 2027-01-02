"""Per-argument sensitivity for agent tool calls (#1096).

A tool declares which of its arguments carry secret material:

* a native tool in ``src.native_tools.registry`` with ``sensitive_arguments``;
* any tool object (MCP adapter, plugin, test double) with ``seraph_sensitive_arguments``;
* an MCP tool's string input property marked ``writeOnly`` or ``format: password``.

A leaf under a key whose name looks secret-bearing (``password``, ``api_key``, ...) is
sensitive too; on a native or workflow tool such a leaf must be declared, or the call is
refused (fail closed).

``argument_sensitivity`` is the only classifier. ``SensitiveBinding.seal_calls`` is the one
choke point: the Cordis agent loop calls it on the model's parsed tool calls of a step before
smolagents logs them, frames them, records them in memory or runs any tool wrapper. Each
sensitive string leaf is replaced by a placeholder ``[sensitive:<mac>]``; the value is kept
only in the turn's in-memory binding, bound to the tool, the leaf's key path and a digest of
the whole sealed call. ``unseal_invocation`` (the first step of
``SecretRefResolvingTool.__call__``, the layer directly around the real tool) restores it for
that same call only. Everything above that layer (approval, authority, audit, fingerprints,
WS frames, error text) only sees the placeholder.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import hmac
import json
import re
import threading
from typing import Any, Iterator

PLACEHOLDER_PATTERN = re.compile(r"\[sensitive:[0-9a-f]{24}\]")
# Bound secrets of at least this length are scrubbed by exact substring match.
# Shorter non-empty bound secrets (< MIN_ECHO_LENGTH) are scrubbed by exact leaf
# match and token-bounded match so ordinary English words are not corrupted.
MIN_ECHO_LENGTH = 4
_REF_PREFIX = "secret://"
_SECRET_NAME_PARTS = ("password", "passwd", "passphrase", "secret", "credential", "apikey", "privatekey",
                      "accesstoken", "refreshtoken", "authtoken", "bearertoken", "sessiontoken", "idtoken",
                      "apitoken", "clientsecret", "authorization")
_SECRET_NAMES = frozenset({"token", "pwd", "pin"})
_SECRET_NAME_EXCEPTIONS = frozenset({"secretref", "secretname", "secretrefs"})

REFUSAL_MESSAGES = {
    "sensitive_argument_undeclared": ("its argument {path} looks like it carries a secret, but the tool does not "
                                      "declare it sensitive"),
    "sensitive_argument_no_resolver": "it cannot receive a secret argument ({path}) without exposing it",
    "sensitive_argument_undeclared_input": "it declares a sensitive argument it does not have",
    "sensitive_argument_workflow": "a workflow cannot pass a secret to the tools it runs",
    "sensitive_argument_not_an_object": "a call with a secret argument must name its arguments",
    "sensitive_argument_key_unavailable": "the Vault key is unavailable",
    "sensitive_argument_unsealed": "{path} reached the tool without being sealed",
    "sensitive_argument_placeholder_unbound": ("{path} holds a secret that was withheld in an earlier step or "
                                               "turn and cannot be reused in this call. Ask the operator to "
                                               "provide the secret again"),
}

# The binding live for the one tool call that is executing (set by the turn's execute wrapper).
_ACTIVE: ContextVar["SensitiveBinding | None"] = ContextVar("seraph_sensitive_binding", default=None)

Path = tuple


class SensitiveArgumentRefused(Exception):
    """The call cannot run without exposing a sensitive argument; nothing ran."""

    def __init__(self, reason: str, message: str | None = None, *, tool: str = "", path: Path = ()):
        self.reason = reason
        super().__init__(message or refusal_message(reason, tool, path))


def refusal_message(reason: str, tool: str, path: Path = ()) -> str:
    detail = REFUSAL_MESSAGES.get(reason, reason).format(path=render_path(path) or "(arguments)")
    return f"Error: {tool or 'this tool'} was not run: {detail}. Nothing was stored or sent."


def render_path(path: Path) -> str:
    return ".".join(str(part) for part in path)


def looks_secret_bearing(name: object) -> bool:
    """Whether an argument or key name looks like it carries a secret."""
    if not isinstance(name, str):
        return False
    compact = re.sub(r"[^a-z0-9]", "", name.lower())
    if not compact or compact in _SECRET_NAME_EXCEPTIONS:
        return False
    return compact in _SECRET_NAMES or any(part in compact for part in _SECRET_NAME_PARTS)


def _chain(tool) -> list:
    layers: list[Any] = []
    seen: set[int] = set()
    while tool is not None and id(tool) not in seen and len(layers) < 12:
        seen.add(id(tool))
        layers.append(tool)
        tool = vars(tool).get("wrapped_tool") if hasattr(tool, "__dict__") else None
    return layers


def _inputs(tool) -> dict:
    inputs = getattr(tool, "inputs", None)
    return inputs if isinstance(inputs, dict) else {}


def _is_mcp(tool) -> bool:
    return str(getattr(tool, "name", "")).startswith("mcp_")


def has_resolver(tool) -> bool:
    """Whether the wrapper chain ends in the layer that restores sealed values."""
    from src.tools.approval import _ADOPTED_CAPABILITIES
    from src.tools.secret_ref_tools import SecretRefResolvingTool
    name = str(getattr(tool, "name", ""))
    return name not in _ADOPTED_CAPABILITIES and any(isinstance(layer, SecretRefResolvingTool)
                                                     for layer in _chain(tool))


def argument_sensitivity(tool) -> tuple[frozenset[str], str | None]:
    """``(sensitive top-level argument names, refusal reason or None)`` for one tool.

    The native manifest, an explicit tool declaration and the MCP schema's own markers on
    string properties. A declared name missing from the tool's inputs is a refusal."""
    from src.native_tools.registry import get_tool_metadata
    name = str(getattr(tool, "name", ""))
    inputs = _inputs(tool)
    declared: set[str] = set()
    metadata = get_tool_metadata(name) or {}
    declared.update(str(item) for item in metadata.get("sensitive_arguments") or ())
    for layer in _chain(tool):
        explicit = vars(layer).get("seraph_sensitive_arguments") if hasattr(layer, "__dict__") else None
        if explicit is None:
            explicit = getattr(type(layer), "seraph_sensitive_arguments", None)
        if isinstance(explicit, (list, tuple, set, frozenset)):
            declared.update(str(item) for item in explicit)
    for argument, spec in inputs.items():
        if (isinstance(spec, dict) and spec.get("type") == "string"
                and (spec.get("writeOnly") is True or spec.get("format") == "password")):
            declared.add(str(argument))
    if any(argument not in inputs for argument in declared):
        return frozenset(declared), "sensitive_argument_undeclared_input"
    if name.startswith("workflow_"):
        # A workflow passes its rendered inputs to its steps and checkpoints them: it may not
        # front a tool with a sensitive argument.
        from src.workflows.manager import workflow_manager
        for required in (workflow_manager.get_tool_metadata(name) or {}).get("requires_tools") or ():
            if (get_tool_metadata(str(required)) or {}).get("sensitive_arguments"):
                return frozenset(declared), "sensitive_argument_workflow"
    return frozenset(declared), None


def _path_sensitive(declared: frozenset[str], path: Path) -> bool:
    return bool(path) and (str(path[0]) in declared or any(looks_secret_bearing(part) for part in path))


def static_refusal(tool) -> str | None:
    """The refusal (model-facing text) that depends on the tool alone; re-checked before a call runs."""
    sensitive, refusal = argument_sensitivity(tool)
    name = str(getattr(tool, "name", ""))
    if refusal is not None:
        return refusal_message(refusal, name)
    resolver = has_resolver(tool)
    if sensitive and not resolver:
        return refusal_message("sensitive_argument_no_resolver", name, (sorted(sensitive)[0],))
    if not _is_mcp(tool) or not resolver:
        for argument in _inputs(tool):
            if looks_secret_bearing(argument) and argument not in sensitive:
                return refusal_message("sensitive_argument_undeclared", name, (argument,))
    return None


def _derive_key() -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from src.vault.crypto import vault_key_material
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                info=b"seraph.sensitive-argument.v1").derive(vault_key_material())


def _compile_scrub_pattern(
    pairs: list[tuple[str, str]],
) -> tuple[re.Pattern[str] | None, dict[str, str], dict[str, str]]:
    """Compile a single-pass scrubber for exact (>= MIN_ECHO_LENGTH) and short (< MIN_ECHO_LENGTH) secrets."""
    from src.security.secure_host import short_secret_token_pattern

    ordered = sorted(
        ((value, placeholder) for value, placeholder in pairs if value),
        key=lambda item: (-len(item[0]), item[0]),
    )
    lookup: dict[str, str] = {}
    short_exact: dict[str, str] = {}
    long_branches: list[str] = []
    short_branches: list[str] = []
    for value, placeholder in ordered:
        if value in lookup:
            continue
        lookup[value] = placeholder
        if len(value) >= MIN_ECHO_LENGTH:
            long_branches.append(re.escape(value))
        else:
            short_exact[value] = placeholder
            short_branches.append(short_secret_token_pattern(value))
    branches = long_branches + short_branches
    if not branches:
        return None, {}, {}
    return re.compile("|".join(branches)), lookup, short_exact


def _scrub_container(value: Any, scrub_leaf) -> Any:
    """Recursively scrub string leaves across containers, including dict keys, sets, and frozensets."""
    if isinstance(value, str):
        return scrub_leaf(value)
    if isinstance(value, dict):
        return {
            _scrub_container(key, scrub_leaf): _scrub_container(item, scrub_leaf)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_scrub_container(item, scrub_leaf) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub_container(item, scrub_leaf) for item in value)
    if isinstance(value, set):
        return {_scrub_container(item, scrub_leaf) for item in value}
    if isinstance(value, frozenset):
        return frozenset(_scrub_container(item, scrub_leaf) for item in value)
    return value


def _scrub_with_compiled(
    text: str,
    pattern: re.Pattern[str] | None,
    lookup: dict[str, str],
    short_exact: dict[str, str],
) -> str:
    if pattern is None:
        return text
    if text in short_exact:
        return short_exact[text]
    return pattern.sub(lambda match: lookup[match.group(0)], text)


def _call_digest(arguments: Any) -> str:
    return hashlib.sha256(json.dumps(arguments, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _map_leaves(value: Any, function, path: Path = ()) -> Any:
    """Apply ``function(leaf, path)`` to every string leaf, keeping container types."""
    if isinstance(value, str):
        return function(value, path)
    if isinstance(value, dict):
        return {key: _map_leaves(item, function, path + (key,)) for key, item in value.items()}
    if isinstance(value, list):
        return [_map_leaves(item, function, path + (index,)) for index, item in enumerate(value)]
    if isinstance(value, tuple):
        return tuple(_map_leaves(item, function, path + (index,)) for index, item in enumerate(value))
    return value


def _leaves(value: Any, path: Path = ()) -> Iterator[tuple[Path, str]]:
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _leaves(item, path + (key,))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield from _leaves(item, path + (index,))


def withheld_paths(arguments: Any) -> list[str]:
    """The key paths of a call's arguments that hold a withheld (sealed) secret."""
    return [render_path(path) or "(arguments)" for path, leaf in _leaves(arguments)
            if PLACEHOLDER_PATTERN.search(leaf)]


class _Pending:
    """One call during sealing: its sealed arguments, new values and reused placeholders."""

    def __init__(self, tool_obj, tool_name: str):
        self.tool_obj, self.tool_name = tool_obj, tool_name
        self.arguments: Any = None
        self.new: list[tuple[str, Path, str]] = []
        self.reused: list[tuple[str, Path]] = []
        self.refusal: tuple[str, Path] | None = None

    def refuse(self, reason: str, path: Path = ()) -> None:
        if self.refusal is None:
            self.refusal = (reason, path)


class SensitiveBinding:
    """One root turn's sealed values, in memory only.

    ``placeholder -> value`` for values from admitted calls, and the calls each placeholder
    may be restored into: ``(tool, key path, digest of the sealed call)``. A delegated child
    shares its root's binding, so a value the child seals is scrubbed from the parent too."""

    def __init__(self, principal_id: str):
        self._principal = str(principal_id)
        self._key: bytes | None = None
        self._bound: dict[str, str] = {}
        self._origins: dict[str, set[tuple[str, str, str]]] = {}
        self._lock = threading.Lock()

    def __bool__(self) -> bool:
        return bool(self._bound)

    def bound_count(self) -> int:
        return len(self._bound)

    def clear(self) -> None:
        """Forget every live value (the turn is over)."""
        with self._lock:
            self._bound.clear()
            self._origins.clear()

    # ----------------------------------------------------------- sealing

    def _placeholder(self, tool: str, path: Path, value: str) -> str:
        with self._lock:
            if self._key is None:
                try:
                    self._key = _derive_key()
                except Exception as exc:  # no Vault key: nothing sensitive may run
                    raise SensitiveArgumentRefused("sensitive_argument_key_unavailable", tool=tool) from exc
            key = self._key
        message = "\0".join((self._principal, tool, json.dumps(list(path), default=str), value)).encode("utf-8")
        return "[sensitive:" + hmac.new(key, message, hashlib.sha256).hexdigest()[:24] + "]"

    def _seal_one(self, pending: _Pending, arguments: Any) -> None:
        tool_obj, name = pending.tool_obj, pending.tool_name
        if tool_obj is None:
            declared: frozenset[str] = frozenset()
            resolver, native = False, True
        else:
            declared, refusal = argument_sensitivity(tool_obj)
            if refusal is not None:
                pending.refuse(refusal)
            resolver, native = has_resolver(tool_obj), not _is_mcp(tool_obj)
        if not isinstance(arguments, dict):
            if tool_obj is not None and (declared or any(looks_secret_bearing(arg) for arg in _inputs(tool_obj))):
                text = arguments if isinstance(arguments, str) else json.dumps(arguments, default=str)
                pending.refuse("sensitive_argument_not_an_object")
                pending.arguments = self._placeholder(name, (), text) if text else text
                return
            pending.arguments = arguments
            return

        def leaf(value: str, path: Path) -> str:
            if not value or not _path_sensitive(declared, path):
                return value
            top = str(path[0])
            if top not in declared and (native or not resolver):
                # An undeclared secret-looking leaf: an external MCP schema is sealed and
                # restored; a native or workflow tool must declare it (fail closed).
                pending.refuse("sensitive_argument_undeclared", path)
            elif not resolver:
                pending.refuse("sensitive_argument_no_resolver", path)
            if PLACEHOLDER_PATTERN.fullmatch(value):
                pending.reused.append((value, path))
                return value
            if PLACEHOLDER_PATTERN.search(value):
                pending.refuse("sensitive_argument_placeholder_unbound", path)
            if value.startswith(_REF_PREFIX) and not any(char.isspace() for char in value):
                return value  # an opaque Vault reference is not the secret itself
            placeholder = self._placeholder(name, path, value)
            pending.new.append((placeholder, path, value))
            return placeholder
        pending.arguments = _map_leaves(arguments, leaf)

    def seal_calls(self, calls: list[tuple[Any, str, Any]]) -> list[tuple[Any, str | None]]:
        """Seal one step's calls; returns ``(sealed arguments, refusal text or None)`` per call.

        1. every call's sensitive leaves become placeholders;
        2. every bound value and every new value of a call that may run is replaced in every
           call's arguments (an earlier call can echo a value a later call seals);
        3. each call is digested, reused placeholders are checked against the call they were
           sealed in, and only calls that may run bind their values.
        A refused call is still sealed, so its values never leak either."""
        pendings = []
        for tool_obj, name, arguments in calls:
            pending = _Pending(tool_obj, name)
            try:
                self._seal_one(pending, arguments)
            except SensitiveArgumentRefused as exc:
                pending.refuse(exc.reason)
                pending.arguments = ({key: "[sensitive:withheld]" for key in arguments}
                                     if isinstance(arguments, dict) else "[sensitive:withheld]")
                pending.new = []
            if tool_obj is None:
                pending.refuse("unknown_tool")
            pendings.append(pending)
        echoes = dict(self.values(include_short=True))
        for pending in pendings:
            if pending.refusal is None:
                echoes.update((value, placeholder) for placeholder, _path, value in pending.new if value)
        pattern, lookup, short_exact = _compile_scrub_pattern(list(echoes.items()))

        def scrub(text: str, _path: Path) -> str:
            return _scrub_with_compiled(text, pattern, lookup, short_exact)
        results = []
        for pending in pendings:
            pending.arguments = _map_leaves(pending.arguments, scrub)
            digest = _call_digest(pending.arguments)
            for placeholder, path in pending.reused:
                if (pending.tool_name, json.dumps(list(path), default=str), digest) not in self._origins.get(
                        placeholder, set()):
                    pending.refuse("sensitive_argument_placeholder_unbound", path)
            if pending.refusal is None:
                with self._lock:
                    for placeholder, path, value in pending.new:
                        self._bound[placeholder] = value
                        self._origins.setdefault(placeholder, set()).add(
                            (pending.tool_name, json.dumps(list(path), default=str), digest))
            text = None
            if pending.refusal is not None and pending.refusal[0] != "unknown_tool":
                text = refusal_message(pending.refusal[0], pending.tool_name, pending.refusal[1])
            results.append((pending.arguments, text))
        return results

    # ----------------------------------------------------------- unsealing

    def unseal(self, tool_obj, tool_name: str, invocation: dict) -> tuple[dict, list[str]]:
        """Restore sealed values into the same call they were sealed in; returns ``(invocation,
        live values)``. A placeholder in a sensitive leaf that is not this call's is refused;
        one in an ordinary leaf (an echo) stays literal text."""
        declared = argument_sensitivity(tool_obj)[0] if tool_obj is not None else frozenset()
        digest = _call_digest(invocation)
        values: list[str] = []

        def leaf(text: str, path: Path) -> str:
            if not _path_sensitive(declared, path):
                return text
            if not PLACEHOLDER_PATTERN.search(text):
                if text and not (text.startswith(_REF_PREFIX) and not any(char.isspace() for char in text)):
                    # A live value in a sensitive leaf during a turn never went through the seal
                    # (a workflow step, a nested call): refused rather than exposed above us.
                    raise SensitiveArgumentRefused("sensitive_argument_unsealed", tool=tool_name, path=path)
                return text
            with self._lock:
                origins = self._origins.get(text)
                bound_value = self._bound.get(text)
                if (
                    not PLACEHOLDER_PATTERN.fullmatch(text)
                    or bound_value is None
                    or origins is None
                    or (tool_name, json.dumps(list(path), default=str), digest) not in origins
                ):
                    raise SensitiveArgumentRefused("sensitive_argument_placeholder_unbound", tool=tool_name, path=path)
            values.append(bound_value)
            return bound_value
        restored = _map_leaves(invocation, leaf)
        return restored, values

    # ----------------------------------------------------------- scrubbing

    def values(self, *, include_short: bool = False) -> list[tuple[str, str]]:
        min_len = 1 if include_short else MIN_ECHO_LENGTH
        with self._lock:
            return sorted(((value, placeholder) for placeholder, value in self._bound.items()
                           if len(value) >= min_len), key=lambda item: (-len(item[0]), item[0]))

    def scrub_text(self, text: str) -> str:
        pattern, lookup, short_exact = _compile_scrub_pattern(self.values(include_short=True))
        return _scrub_with_compiled(text, pattern, lookup, short_exact)

    def scrub(self, value: Any) -> Any:
        if not self._bound:
            return value
        pattern, lookup, short_exact = _compile_scrub_pattern(self.values(include_short=True))
        if pattern is None:
            return value
        return _scrub_container(value, lambda leaf: _scrub_with_compiled(leaf, pattern, lookup, short_exact))

    def contains(self, text: object) -> bool:
        rendered = text if isinstance(text, str) else str(text)
        pattern, _lookup, short_exact = _compile_scrub_pattern(self.values(include_short=True))
        if pattern is None:
            return False
        return rendered in short_exact or pattern.search(rendered) is not None

    def scrub_agent(self, agent, task: str | None = None) -> str | None:
        """Replace bound values everywhere the agent's next model call is built from."""
        if not self._bound:
            return task
        memory = getattr(agent, "memory", None)
        system = getattr(memory, "system_prompt", None)
        if system is not None and isinstance(getattr(system, "system_prompt", None), str):
            system.system_prompt = self.scrub_text(system.system_prompt)
        for step in list(getattr(memory, "steps", None) or []):
            self.scrub_step(step)
        if isinstance(getattr(agent, "task", None), str):
            agent.task = self.scrub_text(agent.task)
        return self.scrub_text(task) if isinstance(task, str) else task

    def scrub_message(self, message, *, tool_calls: bool = True) -> None:
        if message is None:
            return
        content = getattr(message, "content", None)
        if content is not None:
            message.content = self.scrub(content)
        for call in (getattr(message, "tool_calls", None) or ()) if tool_calls else ():
            function = getattr(call, "function", None)
            if function is not None:
                function.arguments = self.scrub(function.arguments)
        raw = getattr(message, "raw", None)
        if raw is not None and self.contains(raw):
            message.raw = None

    def scrub_step(self, step) -> None:
        for field in ("task", "model_output", "observations", "plan", "action_output", "output"):
            if isinstance(getattr(step, field, None), str):
                setattr(step, field, self.scrub_text(getattr(step, field)))
        for message in getattr(step, "model_input_messages", None) or ():
            self.scrub_message(message)
        self.scrub_message(getattr(step, "model_output_message", None))
        for call in getattr(step, "tool_calls", None) or ():
            call.arguments = self.scrub(call.arguments)
        self.scrub_exception(getattr(step, "error", None))

    def scrub_exception(self, error) -> None:
        seen = 0
        while error is not None and seen < 8 and self._bound:
            if isinstance(getattr(error, "message", None), str):
                error.message = self.scrub_text(error.message)
            error.args = tuple(self.scrub_text(item) if isinstance(item, str) else item for item in error.args)
            error = error.__cause__ or error.__context__
            seen += 1


@contextmanager
def active_binding(binding: "SensitiveBinding | None"):
    """Make ``binding`` the one ``unseal_invocation`` reads, for the call running in this context."""
    token = _ACTIVE.set(binding)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def unseal_invocation(tool_obj, invocation: dict) -> tuple[dict, list[str]]:
    """The resolver step: restore this call's sealed values (or refuse a placeholder that is not)."""
    tool_name = str(getattr(tool_obj, "name", ""))
    binding = _ACTIVE.get()
    if binding is None:
        declared = argument_sensitivity(tool_obj)[0]
        for path, leaf in _leaves(invocation):
            if PLACEHOLDER_PATTERN.search(leaf) and _path_sensitive(declared, path):
                raise SensitiveArgumentRefused("sensitive_argument_placeholder_unbound", tool=tool_name, path=path)
        return invocation, []
    return binding.unseal(tool_obj, tool_name, invocation)


def guard_result(tool_name: str, live_values: list[str], result: Any) -> Any:
    """A tool's result never carries a live sensitive value back up the chain."""
    del tool_name
    if not live_values:
        return result
    from src.security.secure_host import redact_secret_values_from_payload
    redacted, _leaked = redact_secret_values_from_payload(
        result,
        live_values,
        min_length=MIN_ECHO_LENGTH,
        redact_short_tokens=True,
    )
    return redacted


def guard_exception(tool_name: str, live_values: list[str], error: BaseException) -> BaseException | None:
    """A replacement for an error whose text carries a live value (control-flow errors are kept)."""
    if not live_values:
        return None
    from src.agent.exceptions import AgentControlFlowInterrupt
    from src.auth.cancellation import RuntimeRevokedError
    if isinstance(error, (AgentControlFlowInterrupt, RuntimeRevokedError)):
        return None
    current: BaseException | None = error
    seen, leaked = 0, False
    while current is not None and seen < 8:
        if any(value and value in str(current) for value in live_values):
            leaked = True
            break
        current = current.__cause__ or current.__context__
        seen += 1
    if not leaked:
        return None
    return RuntimeError(f"Tool '{tool_name}' failed; its error text was withheld because it contained a "
                        "sensitive argument.")

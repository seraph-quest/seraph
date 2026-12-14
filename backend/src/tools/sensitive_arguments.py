"""Per-argument sensitivity for agent tool calls (#1096).

A tool declares which of its arguments carry secret material:

* a native tool in ``src.native_tools.registry`` with ``sensitive_arguments``;
* any tool object (MCP adapter, plugin, test double) with ``seraph_sensitive_arguments``;
* an MCP tool's input-schema property marked ``writeOnly`` or ``format: password``.

``argument_sensitivity`` is the only classifier. ``SensitiveBinding.seal`` is the one choke
point: the Cordis agent loop calls it on the model's parsed tool calls before smolagents logs
them, frames them, records them in memory or runs any tool wrapper. Each sensitive leaf value
is replaced by a placeholder ``[sensitive:<mac>]`` and the value is kept only in the turn's
in-memory binding. ``unseal`` (called first in ``SecretRefResolvingTool.__call__``, the layer
directly around the real tool) restores it for that one call, and only into the same tool and
argument it was sealed from. Everything above that layer (approval, authority, audit,
fingerprints, WS frames, error text) only sees the placeholder.

Fail closed: a call is refused before any effect when an argument looks secret-bearing but is
not declared (native and workflow tools), when a sensitive value would reach a tool with no
resolver layer, when a placeholder is unbound or was sealed for another tool or argument, or
when the binding key cannot be derived.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import hmac
import re
import threading
from typing import Any

PLACEHOLDER_PATTERN = re.compile(r"\[sensitive:[0-9a-f]{24}\]")
# Echoes shorter than this are not scrubbed from free text (too many false matches);
# the sealed argument itself is always replaced, whatever its length.
MIN_ECHO_LENGTH = 4
_REF_PREFIX = "secret://"
_SECRET_NAME_PARTS = ("password", "passwd", "passphrase", "secret", "credential", "apikey", "privatekey",
                      "accesstoken", "refreshtoken", "authtoken", "bearertoken", "sessiontoken", "idtoken",
                      "apitoken", "clientsecret", "authorization")
_SECRET_NAMES = frozenset({"token", "pwd", "pin"})
_SECRET_NAME_EXCEPTIONS = frozenset({"secretref", "secretkey", "secretname", "secretrefs"})

# The binding live for the one tool call that is executing (set by the turn's execute wrapper).
_ACTIVE: ContextVar["SensitiveBinding | None"] = ContextVar("seraph_sensitive_binding", default=None)


class SensitiveArgumentRefused(Exception):
    """The call cannot run without exposing a sensitive argument; nothing ran."""

    def __init__(self, reason: str, message: str):
        self.reason = reason
        super().__init__(message)


def looks_secret_bearing(name: object) -> bool:
    """Whether an argument name looks like it carries a secret (the undeclared fail-closed check)."""
    if not isinstance(name, str):
        return False
    compact = re.sub(r"[^a-z0-9]", "", name.lower())
    if not compact or compact in _SECRET_NAME_EXCEPTIONS:
        return False
    return compact in _SECRET_NAMES or any(part in compact for part in _SECRET_NAME_PARTS)


def _chain(tool) -> list:
    layers, seen = [], set()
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
    """``(sensitive argument names, refusal reason or None)`` for one tool.

    The only classifier: the native manifest, an explicit tool declaration, and the MCP
    schema's own markers. A declared name missing from the tool's inputs is a refusal."""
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
        if isinstance(spec, dict) and (spec.get("writeOnly") is True or spec.get("format") == "password"):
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


def static_refusal(tool) -> str | None:
    """The refusals that depend on the tool alone (re-checked just before a call runs)."""
    sensitive, refusal = argument_sensitivity(tool)
    if refusal is not None:
        return refusal
    resolver = has_resolver(tool)
    if sensitive and not resolver:
        return "sensitive_argument_no_resolver"
    if (not _is_mcp(tool) or not resolver) and any(looks_secret_bearing(name) and name not in sensitive
                                                   for name in _inputs(tool)):
        return "sensitive_argument_undeclared"
    return None


def _derive_key() -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from src.vault.crypto import vault_key_material
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                info=b"seraph.sensitive-argument.v1").derive(vault_key_material())


def _replace_in(value: Any, replace) -> Any:
    """Apply ``replace`` to every string leaf, keeping the container types."""
    if isinstance(value, str):
        return replace(value)
    if isinstance(value, dict):
        return {key: _replace_in(item, replace) for key, item in value.items()}
    if isinstance(value, list):
        return [_replace_in(item, replace) for item in value]
    if isinstance(value, tuple):
        return tuple(_replace_in(item, replace) for item in value)
    return value


class SensitiveBinding:
    """One root turn's sealed values: ``placeholder -> (tool, argument, value)``, memory only.

    A delegated child shares its root's binding, so a value the child seals is scrubbed from
    the parent's memory and transcript too."""

    def __init__(self, principal_id: str):
        self._principal = str(principal_id)
        self._key: bytes | None = None
        self._bound: dict[str, tuple[str, str, str]] = {}
        self._lock = threading.Lock()

    def __bool__(self) -> bool:
        return bool(self._bound)

    def bound_count(self) -> int:
        return len(self._bound)

    # ----------------------------------------------------------- sealing

    def _placeholder(self, tool: str, argument: str, value: str) -> str:
        if self._key is None:
            try:
                self._key = _derive_key()
            except Exception as exc:  # no Vault key: nothing sensitive may run
                raise SensitiveArgumentRefused(
                    "sensitive_argument_key_unavailable",
                    "The Vault key is unavailable, so this call with a secret argument was not run.") from exc
        message = "\0".join((self._principal, tool, argument, value)).encode("utf-8")
        return "[sensitive:" + hmac.new(self._key, message, hashlib.sha256).hexdigest()[:24] + "]"

    def _seal_leaf(self, tool: str, argument: str, value: str) -> str:
        if PLACEHOLDER_PATTERN.fullmatch(value):
            # Never seal a placeholder again (it would store the placeholder as the secret):
            # it must be one this turn sealed for this same tool and argument.
            origin = self._bound.get(value)
            if origin is None or origin[:2] != (tool, argument):
                raise SensitiveArgumentRefused(
                    "sensitive_argument_placeholder_unbound",
                    f"{value} is a withheld secret that cannot be used as {tool}.{argument}. "
                    "Ask the operator to provide the value again.")
            return value
        if value.startswith(_REF_PREFIX) and not any(char.isspace() for char in value):
            return value  # an opaque Vault reference is not the secret itself
        placeholder = self._placeholder(tool, argument, value)
        with self._lock:
            self._bound[placeholder] = (tool, argument, value)
        return placeholder

    def seal_value(self, tool: str, argument: str, value: Any) -> Any:
        return _replace_in(value, lambda leaf: self._seal_leaf(tool, argument, leaf) if leaf else leaf)

    def seal_call(self, tool_obj, tool_name: str, arguments: Any) -> tuple[Any, str | None]:
        """Seal one call's arguments in place of the raw ones; returns ``(arguments, refusal)``.

        A refused call is still sealed, so its values never leak either."""
        if tool_obj is None:
            # Unknown tool: smolagents refuses it; its secret-looking values are still sealed.
            sensitive, refusal = frozenset(), None
        else:
            sensitive, refusal = argument_sensitivity(tool_obj)
        if not isinstance(arguments, dict):
            if tool_obj is not None and (sensitive or any(looks_secret_bearing(name) for name in _inputs(tool_obj))):
                text = arguments if isinstance(arguments, str) else str(arguments)
                return self.seal_value(tool_name, "", text), "sensitive_argument_not_an_object"
            return self.scrub(arguments), None
        resolver = tool_obj is not None and has_resolver(tool_obj)
        native = tool_obj is None or not _is_mcp(tool_obj)
        sealed: dict = {}
        for argument, value in arguments.items():
            name = str(argument)
            heuristic = looks_secret_bearing(name) or _nested_secret(value)
            if name in sensitive:
                if not resolver:
                    refusal = refusal or "sensitive_argument_no_resolver"
                sealed[argument] = self.seal_value(tool_name, name, value)
            elif heuristic:
                # Undeclared secret-looking argument: an MCP schema is external, so its value is
                # sealed and restored; a native or workflow tool must declare it (fail closed).
                if native or not resolver:
                    refusal = refusal or "sensitive_argument_undeclared"
                sealed[argument] = self.seal_value(tool_name, name, value) if looks_secret_bearing(name) else \
                    _seal_nested(self, tool_name, name, value)
            else:
                sealed[argument] = value
        return self.scrub(sealed), refusal

    # ----------------------------------------------------------- unsealing

    def unseal(self, tool_name: str, invocation: dict) -> tuple[dict, list[str]]:
        """Restore this tool's own sealed values; returns ``(invocation, live values)``."""
        values: list[str] = []

        def restore(argument: str):
            def leaf(text: str) -> str:
                if not PLACEHOLDER_PATTERN.search(text):
                    return text

                def one(match):
                    origin = self._bound.get(match.group(0))
                    if origin is None or origin[:2] != (tool_name, argument):
                        raise SensitiveArgumentRefused(
                            "sensitive_argument_placeholder_unbound",
                            f"A withheld secret cannot be used as {tool_name}.{argument}.")
                    values.append(origin[2])
                    return origin[2]
                return PLACEHOLDER_PATTERN.sub(one, text)
            return leaf
        restored = {key: _replace_in(value, restore(str(key))) for key, value in invocation.items()}
        return restored, values

    # ----------------------------------------------------------- scrubbing

    def values(self) -> list[tuple[str, str]]:
        with self._lock:
            return sorted(((value, placeholder) for placeholder, (_tool, _arg, value) in self._bound.items()
                           if len(value) >= MIN_ECHO_LENGTH), key=lambda item: -len(item[0]))

    def scrub_text(self, text: str) -> str:
        for value, placeholder in self.values():
            if value in text:
                text = text.replace(value, placeholder)
        return text

    def scrub(self, value: Any) -> Any:
        if not self._bound:
            return value
        return _replace_in(value, self.scrub_text)

    def contains(self, text: object) -> bool:
        rendered = text if isinstance(text, str) else str(text)
        return any(value in rendered for value, _placeholder in self.values())

    def scrub_agent(self, agent, task: str | None = None) -> str | None:
        """Replace bound values everywhere the agent's next model call is built from."""
        if not self._bound:
            return task
        memory = getattr(agent, "memory", None)
        system = getattr(memory, "system_prompt", None)
        if system is not None and isinstance(getattr(system, "system_prompt", None), str):
            system.system_prompt = self.scrub_text(system.system_prompt)
        for step in list(getattr(memory, "steps", None) or []):
            self._scrub_step(step)
        if isinstance(getattr(agent, "task", None), str):
            agent.task = self.scrub_text(agent.task)
        return self.scrub_text(task) if isinstance(task, str) else task

    def _scrub_message(self, message, *, tool_calls: bool = True) -> None:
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

    def _scrub_step(self, step) -> None:
        for field in ("task", "model_output", "observations", "plan", "action_output", "output"):
            if isinstance(getattr(step, field, None), str):
                setattr(step, field, self.scrub_text(getattr(step, field)))
        for message in getattr(step, "model_input_messages", None) or ():
            self._scrub_message(message)
        self._scrub_message(getattr(step, "model_output_message", None))
        for call in getattr(step, "tool_calls", None) or ():
            call.arguments = self.scrub(call.arguments)
        self.scrub_exception(getattr(step, "error", None))

    def scrub_exception(self, error) -> None:
        seen = 0
        while error is not None and seen < 8:
            if isinstance(getattr(error, "message", None), str):
                error.message = self.scrub_text(error.message)
            error.args = tuple(self.scrub_text(item) if isinstance(item, str) else item for item in error.args)
            error = error.__cause__ or error.__context__
            seen += 1


def _nested_secret(value: Any) -> bool:
    if isinstance(value, dict):
        return any(looks_secret_bearing(key) or _nested_secret(item) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(_nested_secret(item) for item in value)
    return False


def _seal_nested(binding: SensitiveBinding, tool: str, argument: str, value: Any, secret: bool = False) -> Any:
    """Seal only the leaves under secret-looking keys of a nested argument."""
    if isinstance(value, dict):
        return {key: _seal_nested(binding, tool, argument, item, secret or looks_secret_bearing(key))
                for key, item in value.items()}
    if isinstance(value, list):
        return [_seal_nested(binding, tool, argument, item, secret) for item in value]
    if secret and isinstance(value, str) and value:
        return binding._seal_leaf(tool, argument, value)
    return value


@contextmanager
def active_binding(binding: "SensitiveBinding | None"):
    """Make ``binding`` the one ``unseal`` reads, for the call running in this context."""
    token = _ACTIVE.set(binding)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def unseal_invocation(tool_name: str, invocation: dict) -> tuple[dict, list[str]]:
    """The resolver step: restore sealed values for ``tool_name`` (or refuse an unbound one)."""
    binding = _ACTIVE.get()
    if binding is None:
        if any(PLACEHOLDER_PATTERN.search(leaf) for leaf in _leaves(invocation)):
            raise SensitiveArgumentRefused("sensitive_argument_placeholder_unbound",
                                           "A withheld secret cannot be used outside the turn that received it.")
        return invocation, []
    return binding.unseal(tool_name, invocation)


def _leaves(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _leaves(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _leaves(item)


def guard_result(tool_name: str, live_values: list[str], result: Any) -> Any:
    """A tool's result never carries a live sensitive value back up the chain."""
    if not live_values:
        return result
    from src.security.secure_host import redact_secret_values_from_payload
    redacted, leaked = redact_secret_values_from_payload(result, live_values)
    return redacted if leaked else result


def guard_exception(tool_name: str, live_values: list[str], error: BaseException) -> BaseException | None:
    """A replacement for an error whose text carries a live value (control-flow errors are kept)."""
    if not live_values:
        return None
    from src.agent.exceptions import AgentControlFlowInterrupt
    from src.auth.cancellation import RuntimeRevokedError
    if isinstance(error, (AgentControlFlowInterrupt, RuntimeRevokedError)):
        return None
    current, seen, leaked = error, 0, False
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

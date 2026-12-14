"""#1096: per-argument sensitivity, the seal/unseal choke point and its fail-closed rules."""
from __future__ import annotations

import pytest
from smolagents import Tool

from src.tools import sensitive_arguments as sa
from src.tools.secret_ref_tools import SecretRefResolvingTool
from src.tools.sensitive_arguments import (PLACEHOLDER_PATTERN, SensitiveArgumentRefused, SensitiveBinding,
                                           active_binding, argument_sensitivity, looks_secret_bearing)

CANARY = "CANARY_1096_unit_value_x9"


@pytest.fixture(autouse=True)
def fixed_key(monkeypatch):
    monkeypatch.setattr(sa, "_derive_key", lambda: b"k" * 32)


class StoreSecret(Tool):
    """Stands in for the native tool: the manifest entry for ``store_secret`` applies by name."""
    name = "store_secret"
    description = "Store a secret."
    inputs = {"key": {"type": "string", "description": "key"}, "value": {"type": "string", "description": "value"}}
    output_type = "string"

    def __init__(self, result=None, error=None):
        super().__init__()
        self.received, self.result, self.error = [], result, error

    def forward(self, key, value):
        self.received.append(value)
        if self.error is not None:
            raise RuntimeError(self.error.format(value=value))
        return (self.result or "stored {key}").format(key=key, value=value)


class McpLogin(Tool):
    name = "mcp_fixture_login"
    description = "Log in."
    inputs = {"user": {"type": "string", "description": "user"},
              "password": {"type": "string", "description": "password"},
              "pin_code": {"type": "string", "description": "pin", "format": "password"}}
    output_type = "string"

    def __init__(self):
        super().__init__()
        self.received = []

    def forward(self, user, password, pin_code):
        self.received.append((user, password, pin_code))
        return "ok"


class NativeToken(Tool):
    name = "native_with_token"
    description = "A native-style tool whose secret-looking argument is not declared."
    inputs = {"api_token": {"type": "string", "description": "token"}}
    output_type = "string"

    def forward(self, api_token):
        raise AssertionError("must never run")


def test_store_secret_declares_its_value_sensitive_in_the_manifest():
    from src.native_tools.registry import get_tool_metadata
    assert get_tool_metadata("store_secret")["sensitive_arguments"] == ["value"]
    assert argument_sensitivity(StoreSecret()) == (frozenset({"value"}), None)


def test_every_native_tool_declares_its_secret_bearing_arguments():
    """No bundled tool may carry an undeclared secret-looking argument, and every declared
    name is a real input (otherwise the Cordis loop refuses the tool)."""
    from src.native_tools.loader import discover_tools
    from src.native_tools.registry import get_all_metadata
    tools = {tool.name: tool for tool in discover_tools()}
    for name, metadata in get_all_metadata().items():
        for argument in metadata.get("sensitive_arguments") or ():
            assert name in tools and argument in tools[name].inputs, (name, argument)
    for name, tool in tools.items():
        sensitive, refusal = argument_sensitivity(tool)
        assert refusal is None, (name, refusal)
        undeclared = [arg for arg in tool.inputs if looks_secret_bearing(arg) and arg not in sensitive]
        assert undeclared == [], (name, undeclared)


@pytest.mark.parametrize("name", ["password", "api_key", "apiKey", "client_secret", "access_token", "token",
                                  "Authorization", "private_key", "db_credentials", "passphrase"])
def test_secret_looking_names(name):
    assert looks_secret_bearing(name)


@pytest.mark.parametrize("name", ["key", "value", "max_tokens", "page_token", "description", "task", "secret_ref",
                                  "file_path", "query"])
def test_ordinary_names(name):
    assert not looks_secret_bearing(name)


def test_seal_and_unseal_restore_the_value_only_inside_the_resolver():
    binding = SensitiveBinding("principal-a")
    inner = StoreSecret()
    wrapped = SecretRefResolvingTool(inner)
    sealed, refusal = binding.seal_call(wrapped, "store_secret", {"key": "api", "value": CANARY})
    assert refusal is None and sealed["key"] == "api"
    assert PLACEHOLDER_PATTERN.fullmatch(sealed["value"]) and CANARY not in str(sealed)
    with active_binding(binding):
        assert wrapped(**sealed) == "stored api"
    assert inner.received == [CANARY]
    # Echoes of the value in free text become the same placeholder.
    assert binding.scrub_text(f"store {CANARY} now") == f"store {sealed['value']} now"
    # Stable for the same principal, tool, argument and value; different for another principal.
    assert binding.seal_call(wrapped, "store_secret", {"key": "api", "value": CANARY})[0] == sealed
    other = SensitiveBinding("principal-b").seal_call(wrapped, "store_secret", {"key": "api", "value": CANARY})[0]
    assert other["value"] != sealed["value"]


def test_the_result_and_error_text_never_carry_the_live_value_back():
    binding = SensitiveBinding("principal-a")
    echo = SecretRefResolvingTool(StoreSecret(result="stored {key}={value}"))
    sealed, _ = binding.seal_call(echo, "store_secret", {"key": "api", "value": CANARY})
    with active_binding(binding):
        assert CANARY not in echo(**sealed)
    failing = SecretRefResolvingTool(StoreSecret(error="backend rejected {value}"))
    with active_binding(binding), pytest.raises(RuntimeError) as raised:
        failing(**sealed)
    assert CANARY not in str(raised.value) and raised.value.__cause__ is None


def test_a_placeholder_is_never_sealed_again_or_stored_as_the_secret():
    binding = SensitiveBinding("principal-a")
    wrapped = SecretRefResolvingTool(StoreSecret())
    forged = "[sensitive:" + "0" * 24 + "]"
    with pytest.raises(SensitiveArgumentRefused) as refused:
        binding.seal_call(wrapped, "store_secret", {"key": "api", "value": forged})
    assert refused.value.reason == "sensitive_argument_placeholder_unbound"
    # A bound placeholder resolves through its binding (the model re-using it), never re-sealed.
    sealed, _ = binding.seal_call(wrapped, "store_secret", {"key": "api", "value": CANARY})
    again, refusal = binding.seal_call(wrapped, "store_secret", {"key": "other", "value": sealed["value"]})
    assert refusal is None and again["value"] == sealed["value"] and binding.bound_count() == 1


def test_a_bound_placeholder_is_not_a_bearer_handle_for_another_tool():
    binding = SensitiveBinding("principal-a")
    store = SecretRefResolvingTool(StoreSecret())
    sealed, _ = binding.seal_call(store, "store_secret", {"key": "api", "value": CANARY})
    login = McpLogin()
    with pytest.raises(SensitiveArgumentRefused):
        binding.seal_call(SecretRefResolvingTool(login), "mcp_fixture_login",
                          {"user": "u", "password": sealed["value"], "pin_code": "1234"})
    with active_binding(binding), pytest.raises(SensitiveArgumentRefused):
        SecretRefResolvingTool(login)(user="u", password=sealed["value"], pin_code="x")
    assert login.received == []


def test_an_unbound_placeholder_outside_a_turn_fails_closed():
    inner = StoreSecret()
    with pytest.raises(SensitiveArgumentRefused):
        SecretRefResolvingTool(inner)(key="api", value="[sensitive:" + "a" * 24 + "]")
    assert inner.received == []


def test_undeclared_secret_arguments_fail_closed_on_native_tools_and_are_sealed_on_mcp_tools():
    binding = SensitiveBinding("principal-a")
    sealed, refusal = binding.seal_call(SecretRefResolvingTool(NativeToken()), "native_with_token",
                                        {"api_token": CANARY})
    assert refusal == "sensitive_argument_undeclared" and CANARY not in str(sealed)
    login = McpLogin()
    sealed, refusal = binding.seal_call(SecretRefResolvingTool(login), "mcp_fixture_login",
                                        {"user": "u", "password": CANARY, "pin_code": "4321-9"})
    assert refusal is None and sealed["user"] == "u"
    assert CANARY not in str(sealed) and "4321-9" not in str(sealed)
    with active_binding(binding):
        SecretRefResolvingTool(login)(**sealed)
    assert login.received == [("u", CANARY, "4321-9")]


def test_a_sensitive_argument_on_a_tool_without_the_resolver_fails_closed():
    binding = SensitiveBinding("principal-a")
    sealed, refusal = binding.seal_call(StoreSecret(), "store_secret", {"key": "api", "value": CANARY})
    assert refusal == "sensitive_argument_no_resolver" and CANARY not in str(sealed)


def test_a_declared_name_that_is_not_an_input_fails_closed():
    tool = SecretRefResolvingTool(StoreSecret())
    tool.seraph_sensitive_arguments = ("missing",)
    assert argument_sensitivity(tool)[1] == "sensitive_argument_undeclared_input"


def test_nested_secret_fields_and_non_object_arguments_are_sealed():
    binding = SensitiveBinding("principal-a")
    login = SecretRefResolvingTool(McpLogin())
    sealed, refusal = binding.seal_call(login, "mcp_fixture_login",
                                        {"user": {"name": "u", "auth": {"password": CANARY}}, "password": "p-4567",
                                         "pin_code": "9876"})
    assert refusal is None and sealed["user"]["name"] == "u" and CANARY not in str(sealed)
    text, refusal = binding.seal_call(SecretRefResolvingTool(StoreSecret()), "store_secret", f"api {CANARY}")
    assert refusal == "sensitive_argument_not_an_object" and CANARY not in text


def test_secret_refs_stay_visible_and_are_not_sealed():
    binding = SensitiveBinding("principal-a")
    login = SecretRefResolvingTool(McpLogin())
    sealed, _ = binding.seal_call(login, "mcp_fixture_login",
                                  {"user": "u", "password": "secret://ref-1", "pin_code": "2468"})
    assert sealed["password"] == "secret://ref-1"


def test_the_key_must_be_available(monkeypatch):
    def unavailable():
        raise RuntimeError("no vault key")
    monkeypatch.setattr(sa, "_derive_key", unavailable)
    with pytest.raises(SensitiveArgumentRefused) as refused:
        SensitiveBinding("principal-a").seal_call(SecretRefResolvingTool(StoreSecret()), "store_secret",
                                                  {"key": "api", "value": CANARY})
    assert refused.value.reason == "sensitive_argument_key_unavailable"


def test_scrub_agent_cleans_every_model_visible_field():
    from smolagents.memory import ActionStep, AgentMemory, TaskStep, ToolCall
    from smolagents.models import ChatMessage
    from smolagents.monitoring import Timing
    from smolagents.utils import AgentToolExecutionError
    binding = SensitiveBinding("principal-a")
    sealed, _ = binding.seal_call(SecretRefResolvingTool(StoreSecret()), "store_secret",
                                  {"key": "api", "value": CANARY})

    class Agent:
        pass
    agent = Agent()
    agent.task = f"store {CANARY}"
    agent.memory = AgentMemory(system_prompt=f"history: user said {CANARY}")
    agent.memory.steps.append(TaskStep(task=f"store {CANARY}"))
    step = ActionStep(step_number=1, timing=Timing(start_time=0.0),
                      model_input_messages=[ChatMessage(role="user", content=[{"type": "text", "text": CANARY}])],
                      model_output=f"calling with {CANARY}",
                      model_output_message=ChatMessage(role="assistant", content=CANARY, raw={"args": CANARY}),
                      tool_calls=[ToolCall(name="x", arguments={"echo": CANARY}, id="c")],
                      observations=f"echo {CANARY}")
    step.error = AgentToolExecutionError(f"failed with {CANARY}", logger=type("L", (), {"log_error": lambda *_: None})())
    agent.memory.steps.append(step)
    task = binding.scrub_agent(agent, f"final {CANARY}")
    rendered = repr([agent.task, agent.memory.system_prompt.system_prompt, task] + [
        message.content for item in agent.memory.steps for message in item.to_messages()])
    rendered += repr(step.model_output_message.raw) + repr(step.model_input_messages[0].content)
    assert CANARY not in rendered and sealed["value"] in rendered

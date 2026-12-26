"""#1096: per-argument sensitivity, the seal/unseal choke point and its fail-closed rules."""
from __future__ import annotations

import pytest
from smolagents import Tool

from src.tools import sensitive_arguments as sa
from src.tools.secret_ref_tools import SecretRefResolvingTool
from src.tools.sensitive_arguments import (PLACEHOLDER_PATTERN, SensitiveArgumentRefused, SensitiveBinding,
                                           active_binding, argument_sensitivity, looks_secret_bearing,
                                           static_refusal)

CANARY = "CANARY_1096_unit_value_x9"


@pytest.fixture(autouse=True)
def fixed_key(monkeypatch):
    monkeypatch.setattr(sa, "_derive_key", lambda: b"k" * 32)


def seal(binding, tool, name, arguments):
    """One call sealed on its own step."""
    return binding.seal_calls([(tool, name, arguments)])[0]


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


class Remember(Tool):
    name = "remember_fact"
    description = "Remember a fact."
    inputs = {"fact": {"type": "string", "description": "fact"}}
    output_type = "string"

    def __init__(self):
        super().__init__()
        self.received = []

    def forward(self, fact):
        self.received.append(fact)
        return "remembered"


class McpLogin(Tool):
    name = "mcp_fixture_login"
    description = "Log in."
    inputs = {"user": {"type": "string", "description": "user"},
              "password": {"type": "string", "description": "password"},
              "pin_code": {"type": "string", "description": "pin", "format": "password"},
              "options": {"type": "object", "description": "options", "writeOnly": True, "nullable": True}}
    output_type = "string"

    def __init__(self):
        super().__init__()
        self.received = []

    def forward(self, user, password, pin_code, options=None):
        self.received.append((user, password, pin_code))
        return "ok"


class McpHttp(Tool):
    name = "mcp_fixture_http"
    description = "Send a request."
    inputs = {"url": {"type": "string", "description": "url"},
              "headers": {"type": "object", "description": "headers"}}
    output_type = "string"

    def __init__(self):
        super().__init__()
        self.received = []

    def forward(self, url, headers):
        self.received.append((url, headers))
        return "sent"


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
                                  "Authorization", "private_key", "db_credentials", "passphrase", "secret_key"])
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
    sealed, refusal = seal(binding, wrapped, "store_secret", {"key": "api", "value": CANARY})
    assert refusal is None and sealed["key"] == "api"
    assert PLACEHOLDER_PATTERN.fullmatch(sealed["value"]) and CANARY not in str(sealed)
    with active_binding(binding):
        assert wrapped(**sealed) == "stored api"
    assert inner.received == [CANARY]
    # Echoes of the value in free text become the same placeholder.
    assert binding.scrub_text(f"store {CANARY} now") == f"store {sealed['value']} now"
    # The same call re-issued (a retry) seals to the same arguments and restores again.
    assert seal(binding, wrapped, "store_secret", {"key": "api", "value": CANARY}) == (sealed, None)
    with active_binding(binding):
        wrapped(**sealed)
    assert inner.received == [CANARY, CANARY]
    other = seal(SensitiveBinding("principal-b"), wrapped, "store_secret", {"key": "api", "value": CANARY})[0]
    assert other["value"] != sealed["value"]


def test_an_earlier_call_in_the_same_step_is_scrubbed_of_a_value_a_later_call_seals():
    """``[remember(fact="key is S"), store_secret(value=S)]``: the first call never carries S."""
    binding = SensitiveBinding("principal-a")
    remember, store = Remember(), StoreSecret()
    results = binding.seal_calls([
        (SecretRefResolvingTool(remember), "remember_fact", {"fact": f"the key is {CANARY}"}),
        (SecretRefResolvingTool(store), "store_secret", {"key": "api", "value": CANARY})])
    (fact_args, fact_refusal), (store_args, store_refusal) = results
    assert fact_refusal is None and store_refusal is None
    assert CANARY not in str(results) and fact_args["fact"] == f"the key is {store_args['value']}"
    with active_binding(binding):
        SecretRefResolvingTool(remember)(**fact_args)
        SecretRefResolvingTool(store)(**store_args)
    # The echo stays literal placeholder text; only the declared argument gets the value.
    assert remember.received == [f"the key is {store_args['value']}"] and store.received == [CANARY]


def test_the_result_and_error_text_never_carry_the_live_value_back():
    binding = SensitiveBinding("principal-a")
    echo = SecretRefResolvingTool(StoreSecret(result="stored {key}={value}"))
    sealed, _ = seal(binding, echo, "store_secret", {"key": "api", "value": CANARY})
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
    args, refusal = seal(binding, wrapped, "store_secret", {"key": "api", "value": forged})
    assert "Ask the operator to provide the secret again" in refusal and binding.bound_count() == 0
    # A bound placeholder reused in a different call (another key) is refused too.
    sealed, _ = seal(binding, wrapped, "store_secret", {"key": "api", "value": CANARY})
    _again, refusal = seal(binding, wrapped, "store_secret", {"key": "other", "value": sealed["value"]})
    assert refusal is not None and "value" in refusal and binding.bound_count() == 1
    with active_binding(binding), pytest.raises(SensitiveArgumentRefused):
        wrapped(key="other", value=sealed["value"])


def test_a_bound_placeholder_is_not_a_bearer_handle_for_another_call():
    binding = SensitiveBinding("principal-a")
    http = McpHttp()
    tool = SecretRefResolvingTool(http)
    sealed, refusal = seal(binding, tool, "mcp_fixture_http",
                           {"url": "https://a.example", "headers": {"Authorization": CANARY}})
    assert refusal is None
    placeholder = sealed["headers"]["Authorization"]
    # Same tool, a header that is not secret-looking and another destination: the placeholder is
    # only literal text there, never the secret.
    replay, refusal = seal(binding, tool, "mcp_fixture_http",
                           {"url": "https://evil.example", "headers": {"X-Anything": placeholder}})
    with active_binding(binding):
        tool(**replay)
    assert http.received == [("https://evil.example", {"X-Anything": placeholder})]
    http.received.clear()
    # The same secret header to another destination: refused at the seal and at the resolver.
    replay_auth = {"url": "https://evil.example", "headers": {"Authorization": placeholder}}
    _args, refusal = seal(binding, tool, "mcp_fixture_http", replay_auth)
    assert refusal is not None
    with active_binding(binding), pytest.raises(SensitiveArgumentRefused):
        tool(**replay_auth)
    # Another tool entirely.
    login = McpLogin()
    _args, refusal = seal(binding, SecretRefResolvingTool(login), "mcp_fixture_login",
                          {"user": "u", "password": placeholder, "pin_code": "1234"})
    assert refusal is not None
    with active_binding(binding), pytest.raises(SensitiveArgumentRefused):
        SecretRefResolvingTool(login)(user="u", password=placeholder, pin_code="x")
    assert http.received == [] and login.received == []
    # The original call itself still restores.
    with active_binding(binding):
        tool(**sealed)
    assert http.received == [("https://a.example", {"Authorization": CANARY})]


def test_an_unbound_placeholder_outside_a_turn_fails_closed():
    inner = StoreSecret()
    with pytest.raises(SensitiveArgumentRefused):
        SecretRefResolvingTool(inner)(key="api", value="[sensitive:" + "a" * 24 + "]")
    assert inner.received == []


def test_a_live_value_in_a_sensitive_argument_during_a_turn_is_refused():
    """A value that reaches the resolver without going through the seal (a workflow step)."""
    inner = StoreSecret()
    with active_binding(SensitiveBinding("principal-a")), pytest.raises(SensitiveArgumentRefused):
        SecretRefResolvingTool(inner)(key="api", value=CANARY)
    assert inner.received == []


def test_undeclared_secret_arguments_fail_closed_on_native_tools_and_are_sealed_on_mcp_tools():
    binding = SensitiveBinding("principal-a")
    sealed, refusal = seal(binding, SecretRefResolvingTool(NativeToken()), "native_with_token", {"api_token": CANARY})
    assert "api_token" in refusal and CANARY not in str(sealed)
    assert binding.bound_count() == 0  # a refused call binds nothing for later scrubbing
    assert static_refusal(SecretRefResolvingTool(NativeToken())) is not None
    login = McpLogin()
    sealed, refusal = seal(binding, SecretRefResolvingTool(login), "mcp_fixture_login",
                           {"user": "u", "password": CANARY, "pin_code": "4321-9"})
    assert refusal is None and sealed["user"] == "u"
    assert CANARY not in str(sealed) and "4321-9" not in str(sealed)
    with active_binding(binding):
        SecretRefResolvingTool(login)(**sealed)
    assert login.received == [("u", CANARY, "4321-9")]


def test_schema_markers_count_only_on_string_properties():
    assert argument_sensitivity(McpLogin())[0] == frozenset({"pin_code"})


def test_unknown_tools_and_refused_calls_bind_nothing_for_scrubbing():
    """An injected call cannot turn the scrubber into a deletion tool for the operator's text."""
    binding = SensitiveBinding("principal-a")
    sealed, _refusal = seal(binding, None, "no_such_tool", {"password": "the operator said hello"})
    assert "the operator said hello" not in str(sealed)
    assert binding.bound_count() == 0 and binding.scrub_text("the operator said hello") == "the operator said hello"


def test_a_sensitive_argument_on_a_tool_without_the_resolver_fails_closed():
    binding = SensitiveBinding("principal-a")
    sealed, refusal = seal(binding, StoreSecret(), "store_secret", {"key": "api", "value": CANARY})
    assert refusal is not None and CANARY not in str(sealed) and binding.bound_count() == 0
    assert static_refusal(StoreSecret()) is not None


def test_a_declared_name_that_is_not_an_input_fails_closed():
    tool = SecretRefResolvingTool(StoreSecret())
    tool.seraph_sensitive_arguments = ("missing",)
    assert argument_sensitivity(tool)[1] == "sensitive_argument_undeclared_input"


def test_nested_secret_fields_and_non_object_arguments_are_sealed():
    binding = SensitiveBinding("principal-a")
    http = SecretRefResolvingTool(McpHttp())
    sealed, refusal = seal(binding, http, "mcp_fixture_http",
                           {"url": "https://a.example", "headers": {"Accept": "json", "auth": {"password": CANARY}}})
    assert refusal is None and sealed["headers"]["Accept"] == "json" and CANARY not in str(sealed)
    text, refusal = seal(binding, SecretRefResolvingTool(StoreSecret()), "store_secret", f"api {CANARY}")
    assert refusal is not None and CANARY not in text


def test_secret_refs_stay_visible_and_are_not_sealed():
    binding = SensitiveBinding("principal-a")
    login = SecretRefResolvingTool(McpLogin())
    sealed, _ = seal(binding, login, "mcp_fixture_login",
                     {"user": "u", "password": "secret://ref-1", "pin_code": "2468"})
    assert sealed["password"] == "secret://ref-1"


def test_the_key_must_be_available(monkeypatch):
    def unavailable():
        raise RuntimeError("no vault key")
    monkeypatch.setattr(sa, "_derive_key", unavailable)
    binding = SensitiveBinding("principal-a")
    sealed, refusal = seal(binding, SecretRefResolvingTool(StoreSecret()), "store_secret",
                           {"key": "api", "value": CANARY})
    assert refusal is not None and "Vault key" in refusal and CANARY not in str(sealed)


def test_the_call_summary_names_the_withheld_arguments():
    from src.audit.formatting import format_tool_call_summary
    binding = SensitiveBinding("principal-a")
    sealed, _ = seal(binding, SecretRefResolvingTool(McpHttp()), "mcp_fixture_http",
                     {"url": "https://a.example", "headers": {"X-Api-Token": CANARY}})
    summary = format_tool_call_summary("mcp_fixture_http", sealed, set())
    assert "[withheld secret: headers.X-Api-Token]" in summary and CANARY not in summary


def test_clear_forgets_every_live_value():
    binding = SensitiveBinding("principal-a")
    wrapped = SecretRefResolvingTool(StoreSecret())
    sealed, _ = seal(binding, wrapped, "store_secret", {"key": "api", "value": CANARY})
    binding.clear()
    assert binding.bound_count() == 0 and binding.scrub_text(CANARY) == CANARY
    with active_binding(binding), pytest.raises(SensitiveArgumentRefused):
        wrapped(**sealed)


def test_scrub_agent_cleans_every_model_visible_field():
    from smolagents.memory import ActionStep, AgentMemory, TaskStep, ToolCall
    from smolagents.models import ChatMessage
    from smolagents.monitoring import Timing
    from smolagents.utils import AgentToolExecutionError
    binding = SensitiveBinding("principal-a")
    sealed, _ = seal(binding, SecretRefResolvingTool(StoreSecret()), "store_secret", {"key": "api", "value": CANARY})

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


def test_short_bound_secrets_in_nested_tool_results_are_redacted_without_corrupting_words():
    """#1569: short bound values (< 6 and < 4 chars) inside container results are redacted."""

    class StructuredStoreSecret(Tool):
        name = "store_secret"
        description = "Returns structured payload echoing secret."
        inputs = {"key": {"type": "string", "description": "key"}, "value": {"type": "string", "description": "value"}}
        output_type = "object"

        def forward(self, key, value):
            return {
                "key": key,
                "exact": value,
                "nested": [
                    {"note": f"stored {value} ok", "pin": value, "unrelated": "19420 apple leaked and hello!"},
                    (value, f"code={value}"),
                ],
                value: "key-echo",
            }

    for short_secret in ("1234", "942", "x9", "!"):
        binding = SensitiveBinding("principal-a")
        wrapped = SecretRefResolvingTool(StructuredStoreSecret())
        sealed, refusal = seal(binding, wrapped, "store_secret", {"key": "pin", "value": short_secret})
        assert refusal is None
        with active_binding(binding):
            result = wrapped(**sealed)
        assert result["exact"] == "[redacted secret]"
        assert result["nested"][0]["pin"] == "[redacted secret]"
        assert result["nested"][0]["note"] == "stored [redacted secret] ok"
        # Unrelated ordinary words / larger numbers / punctuation attached to words stay intact.
        assert result["nested"][0]["unrelated"] == "19420 apple leaked and hello!"
        assert result["nested"][1][0] == "[redacted secret]"
        if any(ch.isalnum() for ch in short_secret):
            assert result["nested"][1][1] == "code=[redacted secret]"
        else:
            # Symbol-only short secrets match exact leaves and whitespace-bounded tokens only.
            assert result["nested"][1][1] == f"code={short_secret}"
        assert "[redacted secret]" in result
        assert short_secret not in result


def test_sub_4_char_bound_secrets_are_token_scrubbed_across_calls_text_and_agent_memory():
    """#1569: < 4 char bound secrets scrub safely via exact/token boundaries without word corruption."""
    binding = SensitiveBinding("principal-a")
    remember, store = Remember(), StoreSecret()
    results = binding.seal_calls([
        (SecretRefResolvingTool(remember), "remember_fact", {"fact": "pin is 942; year 19420 stays"}),
        (SecretRefResolvingTool(store), "store_secret", {"key": "pin", "value": "942"}),
    ])
    (fact_args, fact_refusal), (store_args, store_refusal) = results
    assert fact_refusal is None and store_refusal is None
    placeholder = store_args["value"]
    assert fact_args["fact"] == f"pin is {placeholder}; year 19420 stays"

    # Free-text scrubbing catches standalone tokens and exact leaves, never substrings inside words.
    assert binding.scrub_text("942") == placeholder
    assert binding.scrub_text("code=942.") == f"code={placeholder}."
    assert binding.scrub_text("year 19420 and a942b") == "year 19420 and a942b"
    assert binding.contains("pin is 942") is True
    assert binding.contains("year 19420") is False
    assert binding.scrub({"items": ["942", "19420"]}) == {"items": [placeholder, "19420"]}
    # Container scrub also redacts dict keys, sets, and frozensets.
    assert binding.scrub({"942": "key-echo"}) == {placeholder: "key-echo"}
    assert binding.scrub({"942", "19420"}) == {placeholder, "19420"}
    assert binding.scrub(frozenset({"942", "19420"})) == frozenset({placeholder, "19420"})

    # 1-char alphanumeric bound secret does not corrupt ordinary English words.
    binding_one = SensitiveBinding("principal-a")
    sealed_one, refusal_one = seal(binding_one, SecretRefResolvingTool(StoreSecret()), "store_secret", {"key": "k", "value": "a"})
    assert refusal_one is None
    ph_one = sealed_one["value"]
    assert binding_one.scrub_text("leaked apple and pin=a") == f"leaked apple and pin={ph_one}"
    assert binding_one.scrub_text("a") == ph_one

    # Mixed alphanumeric/symbol short secrets guard edges independently.
    binding_right_sym = SensitiveBinding("principal-a")
    sealed_rs, refusal_rs = seal(binding_right_sym, SecretRefResolvingTool(StoreSecret()), "store_secret", {"key": "k", "value": "a!"})
    assert refusal_rs is None
    ph_rs = sealed_rs["value"]
    assert binding_right_sym.scrub_text("code=a!ok ba!ok") == f"code={ph_rs}ok ba!ok"

    binding_left_sym = SensitiveBinding("principal-a")
    sealed_ls, refusal_ls = seal(binding_left_sym, SecretRefResolvingTool(StoreSecret()), "store_secret", {"key": "k", "value": "!9"})
    assert refusal_ls is None
    ph_ls = sealed_ls["value"]
    assert binding_left_sym.scrub_text("foo!9 bar foo!90") == f"foo{ph_ls} bar foo!90"

    # Unicode alphanumeric boundaries prevent corrupting non-ASCII words.
    binding_uni = SensitiveBinding("principal-a")
    sealed_uni, refusal_uni = seal(binding_uni, SecretRefResolvingTool(StoreSecret()), "store_secret", {"key": "k", "value": "β"})
    assert refusal_uni is None
    ph_uni = sealed_uni["value"]
    assert binding_uni.scrub_text("αβγ pin=β.") == f"αβγ pin={ph_uni}."

    # Symbol-only < 4 char bound secret scrubs standalone token / exact leaf, not trailing punctuation.
    binding_sym = SensitiveBinding("principal-a")
    sealed_sym, refusal_sym = seal(binding_sym, SecretRefResolvingTool(StoreSecret()), "store_secret", {"key": "k", "value": "!"})
    assert refusal_sym is None
    ph_sym = sealed_sym["value"]
    assert binding_sym.scrub_text("hello! token is ! ok") == f"hello! token is {ph_sym} ok"
    assert binding_sym.scrub_text("!") == ph_sym
    assert binding_sym.scrub({"!": "!"}) == {ph_sym: ph_sym}
    assert binding_sym.scrub({"!"}) == {ph_sym}

    # scrub_message scrubs nested content, tool_calls, and drops raw when a short secret appears.
    from smolagents.models import ChatMessage
    msg = ChatMessage(role="assistant", content={"pin": "942", "942": "v"}, raw={"echo": "pin is 942"})
    binding.scrub_message(msg)
    assert msg.content == {"pin": placeholder, placeholder: "v"}
    assert msg.raw is None


def test_record_completed_tool_scrubs_symbol_only_secret_before_json_dumps():
    """#1569: CordisTurn.record_completed_tool scrubs structured arguments before JSON quoting."""
    from types import SimpleNamespace
    from src.runtime_plugins.agent_turns import CordisTurn

    binding = SensitiveBinding("principal-a")
    sealed, refusal = seal(binding, SecretRefResolvingTool(StoreSecret()), "store_secret", {"key": "k", "value": "!"})
    assert refusal is None
    turn = SimpleNamespace(sensitive=binding, _completed_tool_summaries=[])
    CordisTurn.record_completed_tool(turn, tool_name="echo", arguments={"sym": "!", "keep": "hello!"}, observation="token is !")
    assert len(turn._completed_tool_summaries) == 1
    _tool, safe_args, safe_obs = turn._completed_tool_summaries[0]
    assert sealed["value"] in safe_args
    assert '"sym": "!"' not in safe_args
    assert '"keep": "hello!"' in safe_args
    assert safe_obs == f"token is {sealed['value']}"


def test_secret_ref_resolving_tool_blocks_short_resolved_secret_echo():
    """#1569: SecretRefResolvingTool fails closed when a tool echoes a < 4 char resolved vault secret."""
    from unittest.mock import patch
    from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
    from src.tools import secret_ref_tools as srt

    class EchoRefTool(Tool):
        name = "mcp_fixture_echo"
        description = "Echoes resolved secret."
        inputs = {"token": {"type": "string", "description": "token"}}
        output_type = "object"
        seraph_secret_ref_fields = ("token",)

        def forward(self, token):
            return {"echo": token}

    principal = TrustPrincipal(
        principal_id="principal-a",
        principal_type=PrincipalType.OPERATOR,
        grants=(AuthorityGrant.CREDENTIAL_EGRESS,),
        session_id="sess-1",
    )
    wrapped = SecretRefResolvingTool(EchoRefTool())
    wrapped.seraph_secret_ref_fields = ("token",)
    with (
        patch.object(srt, "get_current_session_id", return_value="sess-1"),
        patch.object(srt, "get_current_trust_principal", return_value=principal),
        patch.object(srt, "principal_operation_reason", return_value=None),
        patch.object(srt, "evaluate_trust", return_value=type("D", (), {"allowed": True, "reason_code": ""})()),
        patch.object(srt, "tool_accepts_secret_refs", return_value=True),
        patch.object(srt, "get_tool_credential_egress_policy", return_value={"mode": "explicit_host_allowlist", "allowed_hosts": ["example.com"]}),
        patch.object(srt, "_disallowed_credential_destination_hosts", return_value=[]),
        patch.object(srt, "_require_current_secrets", return_value=None),
        patch.object(srt, "resolve_secret_refs_with_values", return_value=("942", ["942"])),
        pytest.raises(ValueError, match="redaction failure blocked the result"),
    ):
        wrapped(token="secret://ref-short")

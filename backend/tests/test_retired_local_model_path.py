"""ADR-040 PR 5: the env-driven local model path is retired.

The old ``LOCAL_*`` / ``SERAPH_VLM_*`` variables are ignored: set in the
environment or in the settings dotenv file they create no route, and the
startup notice names them without ever showing a value. Inference reaches a
model only through a governed request context (NEAR TEE or the operator's own
server); anything else is refused before any contact.
"""

from __future__ import annotations

import json
import logging
from unittest.mock import patch

import pytest

from config.settings import RETIRED_LOCAL_MODEL_ENV_NAMES, Settings
from src.model_fabric.retirement import (
    NO_GOVERNED_ROUTE_REASON,
    log_retired_local_model_env,
    retired_local_model_env_names,
)

SENTINEL = "retired-sentinel-value-0042"


def _no_dotenv() -> dict[str, str]:
    return {"SERAPH_SETTINGS_ENV_FILE": ""}


@pytest.mark.parametrize("name", RETIRED_LOCAL_MODEL_ENV_NAMES)
def test_retired_env_name_in_environment_creates_no_setting(monkeypatch, name):
    monkeypatch.setenv(name, SENTINEL)
    loaded = Settings(_env_file=None)
    carriers = {field for field, value in loaded.model_dump().items() if SENTINEL in json.dumps(value, default=str)}
    assert carriers == set()


@pytest.mark.parametrize("name", RETIRED_LOCAL_MODEL_ENV_NAMES)
def test_retired_env_name_in_dotenv_creates_no_setting(tmp_path, name):
    env_file = tmp_path / "settings.env"
    env_file.write_text(f"{name}={SENTINEL}\n", encoding="utf-8")
    loaded = Settings(_env_file=env_file)
    carriers = {field for field, value in loaded.model_dump().items() if SENTINEL in json.dumps(value, default=str)}
    assert carriers == set()


def test_retired_env_creates_no_runtime_profile(monkeypatch):
    from src import llm_runtime

    for name in RETIRED_LOCAL_MODEL_ENV_NAMES:
        monkeypatch.setenv(name, "http://127.0.0.1:8000/v1")
    profile_ids = {item["id"] for item in llm_runtime.provider_profile_statuses()}
    assert not {"local", "local-ollama", "local-gemma-chat", "local-gemma-reasoning"} & profile_ids
    assert not any(profile_id.startswith("local") for profile_id in profile_ids)


def test_retired_names_are_found_in_environment_and_dotenv_case_insensitively(tmp_path):
    env_file = tmp_path / "settings.env"
    env_file.write_text(f"seraph_vlm_mode={SENTINEL}\nLOCAL_VLM_MODEL=\n", encoding="utf-8")
    environ = {**_no_dotenv(), "local_llm_api_base": SENTINEL, "LOCAL_RUNTIME_PATHS": "  "}

    assert retired_local_model_env_names(environ, env_file) == ("LOCAL_LLM_API_BASE", "SERAPH_VLM_MODE")
    assert retired_local_model_env_names(_no_dotenv()) == ()


def test_notice_names_each_retired_variable_without_its_value(caplog):
    environ = {**_no_dotenv(), **{name: f"{SENTINEL}-{name}" for name in RETIRED_LOCAL_MODEL_ENV_NAMES}}
    with caplog.at_level(logging.WARNING, logger="src.model_fabric.retirement"):
        names = log_retired_local_model_env(environ)

    assert names == RETIRED_LOCAL_MODEL_ENV_NAMES
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == len(RETIRED_LOCAL_MODEL_ENV_NAMES)
    for name, message in zip(RETIRED_LOCAL_MODEL_ENV_NAMES, messages):
        assert message.startswith(f"{name} is set but ignored")
        assert "Your own server" in message
    assert SENTINEL not in caplog.text


def test_notice_is_silent_when_nothing_retired_is_set(caplog):
    with caplog.at_level(logging.WARNING, logger="src.model_fabric.retirement"):
        assert log_retired_local_model_env(_no_dotenv()) == ()
    assert caplog.records == []


@pytest.fixture
def non_canonical_route(monkeypatch):
    from src.model_fabric import caller_context

    monkeypatch.setattr(caller_context, "is_canonical_inference_route", lambda _path: False)


def test_completion_without_governed_context_is_refused_before_contact(non_canonical_route):
    from src.llm_runtime import NoCompliantModelRouteError, completion_with_fallback_sync

    with (
        patch("src.llm_runtime._governed_preflight_target") as preflight,
        patch("src.llm_runtime._governed_openai_chat_completion") as transport,
        patch("httpx.Client") as client,
        patch("litellm.completion") as legacy_transport,
    ):
        with pytest.raises(NoCompliantModelRouteError) as refused:
            completion_with_fallback_sync(
                messages=[{"role": "user", "content": "hello"}],
                temperature=0.2,
                max_tokens=64,
                runtime_path="unregistered_route",
            )

    assert refused.value.reason_codes == (NO_GOVERNED_ROUTE_REASON,)
    preflight.assert_not_called()
    transport.assert_not_called()
    client.assert_not_called()
    legacy_transport.assert_not_called()


def test_agent_generate_without_governed_context_is_refused_before_contact(non_canonical_route):
    from src.llm_runtime import FallbackLiteLLMModel, NoCompliantModelRouteError

    model = FallbackLiteLLMModel(
        model_id="openai/model-v1",
        api_key="",
        api_base="http://127.0.0.1:8000/v1",
        runtime_profile="default",
        runtime_path="unregistered_route",
    )
    with (
        patch("src.llm_runtime._governed_preflight_target") as preflight,
        patch("src.llm_runtime._governed_openai_chat_completion") as transport,
        patch("httpx.Client") as client,
        patch("litellm.completion") as legacy_transport,
    ):
        with pytest.raises(NoCompliantModelRouteError) as refused:
            model.generate([{"role": "user", "content": "hello"}])

    assert refused.value.reason_codes == (NO_GOVERNED_ROUTE_REASON,)
    preflight.assert_not_called()
    transport.assert_not_called()
    client.assert_not_called()
    legacy_transport.assert_not_called()


@pytest.mark.parametrize("provider_only", [True, False])
def test_refusal_does_not_depend_on_the_retired_openrouter_only_flag(monkeypatch, non_canonical_route,
                                                                     provider_only):
    from config.settings import settings
    from src.llm_runtime import NoCompliantModelRouteError, completion_with_fallback_sync

    monkeypatch.setattr(settings, "openrouter_provider_only", provider_only)
    with patch("litellm.completion") as legacy_transport:
        with pytest.raises(NoCompliantModelRouteError) as refused:
            completion_with_fallback_sync(
                messages=[{"role": "user", "content": "hello"}],
                temperature=0.2,
                max_tokens=64,
                runtime_path="unregistered_route",
            )
    assert refused.value.reason_codes == (NO_GOVERNED_ROUTE_REASON,)
    legacy_transport.assert_not_called()


def test_agent_generate_stream_is_refused_before_contact():
    from src.llm_runtime import FallbackLiteLLMModel, NoCompliantModelRouteError

    model = FallbackLiteLLMModel(
        model_id="openai/model-v1",
        api_key="",
        api_base="http://127.0.0.1:8000/v1",
        runtime_profile="default",
        runtime_path="chat_agent",
    )
    with (
        patch("httpx.Client") as client,
        patch("litellm.completion") as legacy_transport,
    ):
        with pytest.raises(NoCompliantModelRouteError) as refused:
            model.generate_stream([{"role": "user", "content": "hello"}])

    assert refused.value.reason_codes == (NO_GOVERNED_ROUTE_REASON,)
    client.assert_not_called()
    legacy_transport.assert_not_called()


def test_unreadable_dotenv_never_breaks_the_notice(tmp_path):
    env_file = tmp_path / "settings.env"
    env_file.write_text("LOCAL_MODEL=x\n", encoding="utf-8")
    environ = {**_no_dotenv(), "SERAPH_VLM_MODE": SENTINEL}
    with patch("dotenv.dotenv_values", side_effect=OSError("unreadable")):
        assert retired_local_model_env_names(environ, env_file) == ("SERAPH_VLM_MODE",)
    with patch("dotenv.dotenv_values", side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")):
        assert log_retired_local_model_env(environ, env_file) == ("SERAPH_VLM_MODE",)


@pytest.mark.parametrize(
    ("provider_kind", "api_base", "reason"),
    [
        ("local", "http://127.0.0.1:8000/v1", "provider_family_excluded"),
        ("ollama", "http://127.0.0.1:11434/v1", "provider_family_excluded"),
        ("openai_compatible", "http://127.0.0.1:8000/v1", "provider_kind_not_allowed"),
        ("openai", "https://api.openai.com/v1", "provider_kind_not_allowed"),
        ("openrouter", "https://openrouter.ai/api/v1", "openrouter_retired"),
    ],
)
def test_only_near_tee_and_own_server_profiles_can_be_active(provider_kind, api_base, reason):
    from src.model_fabric.contracts import ProviderProfile
    from src.model_fabric.selector import active_provider_exclusion_reason

    profile = ProviderProfile(
        id=f"{provider_kind}-profile",
        provider_kind=provider_kind,
        model="model-v1",
        api_base=api_base,
        capabilities=("text",),
        task_class="chat",
        task_classes=("chat",),
        transport_adapter="openai_compatible_chat",
        keyless=True,
        context_window_tokens=8192,
        max_output_tokens=1024,
        max_latency_ms=5000,
    )
    assert active_provider_exclusion_reason(profile) == reason


def test_leftover_local_provider_profile_creates_no_route():
    from src.llm_runtime import _profile_from_payload

    for provider_kind in ("local", "ollama"):
        assert _profile_from_payload("leftover", {
            "provider_kind": provider_kind,
            "model": "gemma",
            "api_base": "http://127.0.0.1:8000/v1",
        }) is None


def test_vlm_runtime_reports_retired_without_reading_settings():
    from src import vlm_runtime

    assert not hasattr(vlm_runtime, "settings")
    status = vlm_runtime.effective_vlm_status()
    assert status["mode"] == "retired"
    assert status["active"] is False
    assert status["disabled_reason"] == vlm_runtime.LOCAL_VLM_RETIRED_REASON


def test_startup_notice_never_raises():
    with patch("src.model_fabric.retirement.retired_local_model_env_names", side_effect=RuntimeError("boom")):
        assert log_retired_local_model_env() == ()


def test_provider_worker_calls_the_notice_at_startup():
    """The startup path calls the notice once, right after the host log, with
    no arguments and nothing awaited, so it cannot hold up startup."""
    import ast
    import inspect

    from src.runtime_plugins import application

    tree = ast.parse(inspect.getsource(application._provider_worker).lstrip())
    calls = [node.func.id for node in ast.walk(tree)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)]
    assert calls.count("log_retired_local_model_env") == 1
    assert calls.index("log_retired_local_model_env") == calls.index("_log_agent_command_host") + 1
    awaited = {node.value.func.id for node in ast.walk(tree) if isinstance(node, ast.Await)
               and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name)}
    assert "log_retired_local_model_env" not in awaited

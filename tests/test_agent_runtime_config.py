from datetime import timedelta

import pytest

from app.agent_runtime_config import SUPPORTED_RUNTIME_ROUTES, load_runtime_config
from app.agent_runtime_contracts import CredentialMode, RuntimeKind
from tests.runtime_route_env import claude_api_env, codex_api_env


def test_default_runtime_uses_only_codex_oauth():
    config = load_runtime_config({})

    assert [route.name for route in config.routes] == ["codex_oauth"]
    assert config.routes[0].model == "gpt-6.1-terra"
    assert config.routes[0].codex_apps is True
    assert config.probe_interval == timedelta(minutes=5)
    assert config.retry_delay == timedelta(minutes=30)


@pytest.mark.parametrize(
    "model",
    ["gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra", "gpt-6.1-sol", "gpt-5.5"],
)
def test_codex_oauth_accepts_explicit_catalog_and_existing_models(model: str):
    assert load_runtime_config({"CEO_CODEX_MODEL": model}).routes[0].model == model


def test_only_three_routes_have_fixed_names():
    """Derek 2026-09-24: every other route is an added, renamable route."""

    assert SUPPORTED_RUNTIME_ROUTES == frozenset(
        {"codex_oauth", "claude_oauth", "friday_runtime"}
    )


def test_codex_api_is_an_ordinary_added_route_name():
    """The retired built-in name is now described by its own added settings."""

    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,codex_api",
            **codex_api_env("secret-value", base_url="https://gateway.example/v1/"),
        }
    )

    route = config.routes[1]
    assert route.name == "codex_api"
    assert route.runtime_kind is RuntimeKind.CODEX_CLI
    assert route.credential_mode is CredentialMode.SERVICE_API
    assert route.base_url == "https://gateway.example/v1"
    assert route.is_cli_api_route
    assert "secret-value" not in repr(config)
    assert config.secret_for("codex_api").get_secret_value() == "secret-value"


def test_desktop_apps_setting_is_an_optional_codex_boolean():
    values = {
        "CEO_AGENT_RUNTIME_ROUTES": "compact_api",
        **codex_api_env("test-key", name="compact_api"),
    }

    assert load_runtime_config(values).routes[0].codex_apps is None
    assert load_runtime_config({**values, "CEO_RUNTIME_COMPACT_API_APPS": "false"}).routes[0].codex_apps is False
    assert load_runtime_config({**values, "CEO_RUNTIME_COMPACT_API_APPS": "true"}).routes[0].codex_apps is True
    with pytest.raises(ValueError, match="CEO_RUNTIME_COMPACT_API_APPS"):
        load_runtime_config({**values, "CEO_RUNTIME_COMPACT_API_APPS": "sometimes"})


def test_retired_built_in_api_settings_no_longer_configure_a_route():
    with pytest.raises(ValueError, match="CEO_RUNTIME_CODEX_API_KIND"):
        load_runtime_config(
            {
                "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,codex_api",
                "CEO_CODEX_API_KEY": "secret-value",
            }
        )


@pytest.mark.parametrize(
    "base_url",
    [
        "gateway.example/v1",
        "https://user:pass@gateway.example/v1",
        "https://gateway.example/v1?tenant=ceo",
        "https://gateway.example/v1#fragment",
    ],
)
def test_api_route_base_url_rejects_unsafe_or_ambiguous_urls(base_url: str):
    with pytest.raises(ValueError, match="API Base URL"):
        load_runtime_config(
            {
                "CEO_AGENT_RUNTIME_ROUTES": "kksj",
                **codex_api_env("secret-value", name="kksj", base_url=base_url),
            }
        )


def test_api_route_model_is_free_text():
    """An added route names whatever model its provider serves."""

    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "kksj",
            **codex_api_env("secret-value", name="kksj", model="qwen3.8-27b"),
        }
    )

    assert config.routes[0].model == "qwen3.8-27b"


def test_runtime_routes_must_be_unique_and_described():
    with pytest.raises(ValueError, match="unique routes"):
        load_runtime_config({"CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,codex_oauth"})
    # A name outside the built-in set is an added route, so it must carry its
    # own settings instead of being rejected as a typo.
    with pytest.raises(ValueError, match="CEO_RUNTIME_UNKNOWN_API_KIND"):
        load_runtime_config({"CEO_AGENT_RUNTIME_ROUTES": "unknown_api"})
    with pytest.raises(ValueError, match="lowercase letters"):
        load_runtime_config({"CEO_AGENT_RUNTIME_ROUTES": "Qwen GPU4"})


def test_added_route_carries_its_own_provider_and_repeats_a_kind():
    """Several routes of one kind must reach different providers."""

    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,qwen_gpu4,qwen_spare",
            "CEO_RUNTIME_QWEN_GPU4_KIND": "codex_api",
            "CEO_RUNTIME_QWEN_GPU4_BASE_URL": "http://100.93.145.69:8900/v1",
            "CEO_RUNTIME_QWEN_GPU4_MODEL": "qwen3.8-27b",
            "CEO_RUNTIME_QWEN_GPU4_REASONING_EFFORT": "medium",
            "CEO_RUNTIME_QWEN_GPU4_API_KEY": "gateway-key",
            "CEO_RUNTIME_QWEN_SPARE_KIND": "codex_api",
            "CEO_RUNTIME_QWEN_SPARE_BASE_URL": "https://api.example.com/v1",
            "CEO_RUNTIME_QWEN_SPARE_MODEL": "qwen3.6-35b-a3b-heretic",
            "CEO_RUNTIME_QWEN_SPARE_API_KEY": "spare-key",
        }
    )

    assert [route.name for route in config.routes] == [
        "codex_oauth",
        "qwen_gpu4",
        "qwen_spare",
    ]
    added = {route.name: route for route in config.routes}
    assert added["qwen_gpu4"].base_url == "http://100.93.145.69:8900/v1"
    assert added["qwen_spare"].base_url == "https://api.example.com/v1"
    assert added["qwen_gpu4"].model == "qwen3.8-27b"
    assert added["qwen_gpu4"].reasoning_effort == "medium"
    assert added["qwen_spare"].reasoning_effort == ""
    assert config.secret_for("qwen_gpu4").get_secret_value() == "gateway-key"
    assert config.secret_for("qwen_spare").get_secret_value() == "spare-key"


def test_added_route_requires_a_model_and_key():
    base = {
        "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,qwen_gpu4",
        "CEO_RUNTIME_QWEN_GPU4_KIND": "codex_api",
        "CEO_RUNTIME_QWEN_GPU4_BASE_URL": "http://100.93.145.69:8900/v1",
    }
    with pytest.raises(ValueError, match="CEO_RUNTIME_QWEN_GPU4_MODEL"):
        load_runtime_config(base)
    with pytest.raises(ValueError, match="CEO_RUNTIME_QWEN_GPU4_API_KEY"):
        load_runtime_config({**base, "CEO_RUNTIME_QWEN_GPU4_MODEL": "qwen3.8-27b"})


def test_added_codex_route_rejects_an_unsupported_reasoning_effort():
    with pytest.raises(ValueError, match="CEO_RUNTIME_QWEN_GPU4_REASONING_EFFORT"):
        load_runtime_config({
            "CEO_AGENT_RUNTIME_ROUTES": "qwen_gpu4",
            "CEO_RUNTIME_QWEN_GPU4_KIND": "codex_api",
            "CEO_RUNTIME_QWEN_GPU4_BASE_URL": "https://qwen.example.com/v1",
            "CEO_RUNTIME_QWEN_GPU4_MODEL": "qwen3.8-27b",
            "CEO_RUNTIME_QWEN_GPU4_API_KEY": "gateway-key",
            "CEO_RUNTIME_QWEN_GPU4_REASONING_EFFORT": "ultra",
        })


def test_automatic_review_follows_the_credential_mode_unless_the_route_says_so():
    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,qwen_gpu4,hosted",
            "CEO_RUNTIME_QWEN_GPU4_KIND": "codex_api",
            "CEO_RUNTIME_QWEN_GPU4_BASE_URL": "https://qwen.example.com/v1",
            "CEO_RUNTIME_QWEN_GPU4_MODEL": "qwen3.8-27b",
            "CEO_RUNTIME_QWEN_GPU4_API_KEY": "gateway-key",
            "CEO_RUNTIME_HOSTED_KIND": "codex_api",
            "CEO_RUNTIME_HOSTED_BASE_URL": "https://reviewer.example.com/v1",
            "CEO_RUNTIME_HOSTED_MODEL": "gpt-x",
            "CEO_RUNTIME_HOSTED_API_KEY": "hosted-key",
            "CEO_RUNTIME_HOSTED_AUTOMATIC_REVIEW": "true",
        }
    )

    routes = {route.name: route for route in config.routes}
    assert routes["codex_oauth"].automatic_review is True
    assert routes["qwen_gpu4"].automatic_review is False
    assert routes["hosted"].automatic_review is True


def test_automatic_review_setting_is_codex_only_and_true_or_false():
    base = {
        "CEO_AGENT_RUNTIME_ROUTES": "extra",
        "CEO_RUNTIME_EXTRA_BASE_URL": "https://qwen.example.com/v1",
        "CEO_RUNTIME_EXTRA_MODEL": "m",
        "CEO_RUNTIME_EXTRA_API_KEY": "key",
    }
    with pytest.raises(ValueError, match="CEO_RUNTIME_EXTRA_AUTOMATIC_REVIEW"):
        load_runtime_config({
            **base,
            "CEO_RUNTIME_EXTRA_KIND": "codex_api",
            "CEO_RUNTIME_EXTRA_AUTOMATIC_REVIEW": "maybe",
        })
    with pytest.raises(ValueError, match="CEO_RUNTIME_EXTRA_AUTOMATIC_REVIEW"):
        load_runtime_config({
            **base,
            "CEO_RUNTIME_EXTRA_KIND": "claude_api",
            "CEO_RUNTIME_EXTRA_AUTOMATIC_REVIEW": "true",
        })


def test_route_order_is_the_failover_order():
    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "claude_oauth,codex_oauth",
        }
    )

    assert [route.name for route in config.routes] == ["claude_oauth", "codex_oauth"]


def test_claude_api_route_requires_its_own_key():
    with pytest.raises(ValueError, match="CEO_RUNTIME_CLAUDE_API_API_KEY"):
        load_runtime_config(
            {
                "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,claude_api",
                "CEO_RUNTIME_CLAUDE_API_KIND": "claude_api",
                "CEO_RUNTIME_CLAUDE_API_MODEL": "claude-sonnet-5",
            }
        )


def test_claude_api_route_uses_its_own_model_and_secret():
    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,claude_api",
            "CEO_CLAUDE_MODEL": "sonnet",
            **claude_api_env("anthropic-secret", model="claude-sonnet-test"),
        }
    )

    route = config.routes[1]
    assert route.name == "claude_api"
    assert route.runtime_kind is RuntimeKind.CLAUDE_CLI
    assert route.credential_mode is CredentialMode.SERVICE_API
    assert route.model == "claude-sonnet-test"
    assert route.is_cli_api_route
    assert config.secret_for("claude_api").get_secret_value() == "anthropic-secret"
    assert "anthropic-secret" not in repr(config)


def test_claude_oauth_route_uses_the_local_login_without_a_secret():
    config = load_runtime_config(
        {"CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,claude_oauth"}
    )

    route = config.routes[1]
    assert route.name == "claude_oauth"
    assert route.runtime_kind is RuntimeKind.CLAUDE_CLI
    assert route.credential_mode is CredentialMode.LOCAL_OAUTH
    assert route.model == "sonnet"
    assert config.secret_for("claude_oauth") is None
    assert config.claude_reasoning_effort == "medium"


def test_claude_reasoning_effort_must_be_supported():
    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "claude_oauth",
            "CEO_CLAUDE_MODEL_REASONING_EFFORT": "high",
        }
    )
    assert config.claude_reasoning_effort == "high"

    with pytest.raises(ValueError, match="CEO_CLAUDE_MODEL_REASONING_EFFORT"):
        load_runtime_config(
            {
                "CEO_AGENT_RUNTIME_ROUTES": "claude_oauth",
                "CEO_CLAUDE_MODEL_REASONING_EFFORT": "ludicrous",
            }
        )


def test_load_runtime_config_accepts_friday_runtime():
    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,friday_runtime",
            "CEO_FRIDAY_RUNTIME_BASE_URL": "http://127.0.0.1:8080/",
            "CEO_FRIDAY_RUNTIME_PROJECT_ID": "ceo-project",
            "CEO_FRIDAY_RUNTIME_MODEL": "MiniMax-M3",
            "CEO_FRIDAY_RUNTIME_TICKET": "runtime-ticket",
            "CEO_FRIDAY_RUNTIME_PROVIDER_BASE_URL": "https://api.minimaxi.com/v1",
            "CEO_FRIDAY_RUNTIME_PROVIDER_MODEL": "MiniMax-M3",
            "CEO_FRIDAY_RUNTIME_PROVIDER_API_KEY": "minimax-secret",
        }
    )

    route = next(item for item in config.routes if item.name == "friday_runtime")
    assert route.runtime_kind is RuntimeKind.FRIDAY_RUNTIME
    assert route.credential_mode is CredentialMode.SERVICE_API
    assert route.model == "MiniMax-M3"
    assert config.friday_runtime_base_url == "http://127.0.0.1:8080"
    assert config.friday_runtime_project_id == "ceo-project"
    assert config.secret_for("friday_runtime").get_secret_value() == "runtime-ticket"
    assert config.friday_runtime_provider_base_url == "https://api.minimaxi.com/v1"
    assert config.friday_runtime_provider_environment() == {
        "FRIDAY_LLM_PROVIDER": "openai-compatible",
        "FRIDAY_LLM_BASE_URL": "https://api.minimaxi.com/v1",
        "FRIDAY_LLM_API_KEY": "minimax-secret",
        "FRIDAY_LLM_MODEL": "MiniMax-M3",
    }
    assert "runtime-ticket" not in repr(config)
    assert "minimax-secret" not in repr(config)


def test_friday_runtime_uses_independent_provider_settings_without_duplication():
    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "friday_runtime",
            "CEO_FRIDAY_RUNTIME_PROVIDER_BASE_URL": "https://api.minimaxi.com/v1/",
            "CEO_FRIDAY_RUNTIME_PROVIDER_MODEL": "MiniMax-M3",
            "CEO_FRIDAY_RUNTIME_PROVIDER_API_KEY": "minimax-secret",
            "CEO_FRIDAY_RUNTIME_PROJECT_ID": "ceo-project",
            "CEO_FRIDAY_RUNTIME_TICKET": "runtime-ticket",
        }
    )

    assert config.friday_runtime_provider_base_url == "https://api.minimaxi.com/v1"
    assert config.friday_runtime_provider_environment()["FRIDAY_LLM_API_KEY"] == (
        "minimax-secret"
    )
    assert config.friday_runtime_provider_environment()["FRIDAY_LLM_MODEL"] == "MiniMax-M3"
    assert config.secret_for("friday_runtime").get_secret_value() == "runtime-ticket"


def test_friday_runtime_provider_environment_is_empty_without_shared_key():
    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "friday_runtime",
            "CEO_FRIDAY_RUNTIME_PROJECT_ID": "ceo-project",
            "CEO_FRIDAY_RUNTIME_TICKET": "runtime-ticket",
        }
    )

    assert config.friday_runtime_provider_environment() == {}


def test_friday_provider_does_not_inherit_codex_provider_settings():
    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "friday_runtime",
            **codex_api_env(
                "codex-secret",
                model="MiniMax-M3",
                base_url="https://api.minimaxi.com/v1",
            ),
            "CEO_FRIDAY_RUNTIME_PROJECT_ID": "ceo-project",
            "CEO_FRIDAY_RUNTIME_TICKET": "runtime-ticket",
        }
    )

    assert config.friday_runtime_provider_environment() == {}


def test_friday_runtime_accepts_explicit_auth_disabled_for_local_runtime():
    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "friday_runtime",
            "CEO_FRIDAY_RUNTIME_PROJECT_ID": "ceo-project",
            "CEO_FRIDAY_RUNTIME_AUTH_DISABLED": "1",
        }
    )

    assert config.friday_runtime_auth_disabled is True
    assert config.secret_for("friday_runtime") is None


def test_friday_runtime_does_not_require_a_service_model_override():
    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "friday_runtime",
            "CEO_FRIDAY_RUNTIME_PROJECT_ID": "ceo-project",
            "CEO_FRIDAY_RUNTIME_TICKET": "runtime-ticket",
        }
    )

    assert config.friday_runtime_model == "default"
    assert config.routes[0].model == "default"


def test_friday_runtime_accepts_session_token_credential():
    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "friday_runtime",
            "CEO_FRIDAY_RUNTIME_PROJECT_ID": "ceo-project",
            "CEO_FRIDAY_SESSION_TOKEN": "session-token",
        }
    )

    assert config.secret_for("friday_runtime").get_secret_value() == "session-token"


@pytest.mark.parametrize(
    "credential_name",
    ["CEO_FRIDAY_RUNTIME_TICKET", "CEO_FRIDAY_SESSION_TOKEN"],
)
def test_friday_runtime_auth_disabled_rejects_credentials(credential_name: str):
    with pytest.raises(ValueError, match="auth_disabled"):
        load_runtime_config(
            {
                "CEO_AGENT_RUNTIME_ROUTES": "friday_runtime",
                "CEO_FRIDAY_RUNTIME_PROJECT_ID": "ceo-project",
                "CEO_FRIDAY_RUNTIME_AUTH_DISABLED": "1",
                credential_name: "credential",
            }
        )


def test_friday_runtime_requires_project_and_one_auth_credential():
    with pytest.raises(ValueError, match="PROJECT_ID"):
        load_runtime_config({"CEO_AGENT_RUNTIME_ROUTES": "friday_runtime"})
    with pytest.raises(ValueError, match="exactly one"):
        load_runtime_config(
            {
                "CEO_AGENT_RUNTIME_ROUTES": "friday_runtime",
                "CEO_FRIDAY_RUNTIME_PROJECT_ID": "ceo-project",
            }
        )


@pytest.mark.parametrize(
    "base_url",
    ["friday.local", "http://user:pass@friday.local", "http://friday.local?v=1"],
)
def test_friday_runtime_base_url_rejects_unsafe_urls(base_url: str):
    with pytest.raises(ValueError, match="CEO_FRIDAY_RUNTIME_BASE_URL"):
        load_runtime_config(
            {
                "CEO_AGENT_RUNTIME_ROUTES": "friday_runtime",
                "CEO_FRIDAY_RUNTIME_PROJECT_ID": "ceo-project",
                "CEO_FRIDAY_RUNTIME_TICKET": "ticket",
                "CEO_FRIDAY_RUNTIME_BASE_URL": base_url,
            }
        )


def test_runtime_duration_settings_are_parsed_from_the_supplied_environment():
    config = load_runtime_config(
        {
            "CEO_RUNTIME_PROBE_INTERVAL": "15m",
            "CEO_RUNTIME_ROUTE_RETRY_DELAY": "2h",
        }
    )

    assert config.probe_interval == timedelta(minutes=15)
    assert config.retry_delay == timedelta(hours=2)


@pytest.mark.parametrize("model", ["gpt-6-astra", "gpt-6-sol", "gpt-6-luna"])
def test_gpt_6_models_are_selectable_for_both_codex_routes(model):
    """Derek 2026-09-24: add the GPT-6 family to the model list."""
    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,codex_api",
            "CEO_CODEX_MODEL": model,
            **codex_api_env("test-key", model=model),
        }
    )

    assert {route.name: route.model for route in config.routes} == {
        "codex_oauth": model,
        "codex_api": model,
    }


def test_a_route_built_directly_gets_the_credential_mode_default():
    from app.agent_runtime_contracts import CredentialMode, RuntimeKind, RuntimeRoute

    def route(mode, **extra):
        return RuntimeRoute(
            name="r", runtime_kind=RuntimeKind.CODEX_CLI,
            credential_mode=mode, model="m", **extra,
        )

    assert route(CredentialMode.LOCAL_OAUTH).automatic_review is True
    assert route(CredentialMode.SERVICE_API).automatic_review is False
    assert route(CredentialMode.SERVICE_API, automatic_review=True).automatic_review is True

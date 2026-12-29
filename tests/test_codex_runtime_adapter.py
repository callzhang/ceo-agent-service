import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from app.agent_runtime_config import load_runtime_config
from app.agent_runtime_contracts import CredentialMode, RuntimeFailureClass, RuntimeKind, RuntimeRoute
from app.codex_runtime_adapter import CodexRuntimeAdapter
from tests.runtime_route_env import claude_api_env, codex_api_env


@pytest.fixture
def config():
    return load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,codex_api",
            **codex_api_env("service-secret"),
        }
    )


@pytest.fixture
def adapter(tmp_path: Path, config):
    return CodexRuntimeAdapter(tmp_path, config, codex_bin="codex-test")


def route(config, name: str) -> RuntimeRoute:
    return next(item for item in config.routes if item.name == name)


@pytest.mark.parametrize("route_name", ["codex_oauth", "codex_api"])
def test_routes_rebuild_environment_without_ambient_credentials(
    adapter, config, monkeypatch, route_name
):
    ambient = {
        "OPENAI_API_KEY": "ambient",
        "CODEX_API_KEY": "ambient-codex",
        **codex_api_env("service-secret"),
        **claude_api_env("claude"),
        "ANTHROPIC_API_KEY": "anthropic",
        "ANTHROPIC_AUTH_TOKEN": "anthropic-token",
        "AZURE_OPENAI_API_KEY": "azure",
        "EXA_API_KEY": "exa",
        "TAILSCALE_API_KEY": "tailscale",
        "AWS_SECRET_ACCESS_KEY": "aws",
        "SSH_AUTH_SOCK": "/private/ssh-agent.sock",
        "HTTPS_PROXY": "http://proxy.invalid",
        "LC_UNREVIEWED": "blocked",
        "LC_BACKDOOR": "blocked",
    }
    for key, value in ambient.items():
        monkeypatch.setenv(key, value)

    base_env = adapter.runner.build_env()
    env = adapter.build_env(route(config, route_name))

    blocked = set(ambient) - {"OPENAI_API_KEY"}
    assert not blocked.intersection(env)
    if route_name == "codex_oauth":
        assert "OPENAI_API_KEY" not in env
    else:
        assert env["OPENAI_API_KEY"] == "service-secret"
    assert os.environ["SSH_AUTH_SOCK"] == ambient["SSH_AUTH_SOCK"]
    assert all(base_env[key] == value for key, value in ambient.items())


@pytest.mark.parametrize("route_name", ["codex_oauth", "codex_api"])
def test_native_child_keeps_proxy_configured_by_service_startup(adapter, config, monkeypatch, route_name):
    from app import service_supervisor

    monkeypatch.setattr(
        service_supervisor, "_macos_proxy_settings",
        lambda: ({"http": "http://system:7897", "https": "http://system:7897"}, ("*.local",)),
    )
    # The startup helper edits os.environ directly, including previously absent
    # keys. Keep the entire environment local to this test.
    with patch.dict(os.environ):
        for key in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "no_proxy",
                    "NO_PROXY", "ALL_PROXY", "all_proxy", "CEO_SYSTEM_PROXY_CONFIGURED"):
            os.environ.pop(key, None)
        service_supervisor.configure_system_proxy()
        env = adapter.build_env(route(config, route_name))

    assert env["http_proxy"] == env["https_proxy"] == "http://system:7897"
    assert env["NO_PROXY"] == "localhost,127.0.0.1,::1,.local"
    assert "ALL_PROXY" not in env


def test_child_environment_retains_only_reviewed_locale_keys(adapter, config, monkeypatch):
    monkeypatch.setenv("LC_TIME", "en_US.UTF-8")
    monkeypatch.setenv("LC_UNREVIEWED", "blocked")
    monkeypatch.setenv("LC_BACKDOOR", "blocked")

    env = adapter.build_env(route(config, "codex_oauth"))

    assert env["LC_TIME"] == "en_US.UTF-8"
    assert "LC_UNREVIEWED" not in env
    assert "LC_BACKDOOR" not in env


@pytest.mark.parametrize("route_name", ["codex_oauth", "codex_api"])
def test_child_environment_keeps_configured_okr_source_command(
    adapter, config, monkeypatch, route_name
):
    command = "/service/python /service/scripts/dingteam_okr_headless_source.py fetch"
    monkeypatch.setenv("CEO_OKR_LIVE_SOURCE_COMMAND", command)
    monkeypatch.setenv("UNRELATED_CONFIGURATION", "must-not-pass")

    env = adapter.build_env(route(config, route_name))

    assert env["CEO_OKR_LIVE_SOURCE_COMMAND"] == command
    assert "UNRELATED_CONFIGURATION" not in env


def test_api_route_injects_only_selected_secret(adapter, config):
    env = adapter.build_env(route(config, "codex_api"), api_key="service-secret")

    assert env["OPENAI_API_KEY"] == "service-secret"
    assert "CEO_RUNTIME_CODEX_API_API_KEY" not in env
    assert "ANTHROPIC_API_KEY" not in env
    assert "ANTHROPIC_AUTH_TOKEN" not in env


def test_api_environment_is_allowlisted_and_parent_environment_is_unchanged(
    adapter, config, monkeypatch
):
    monkeypatch.setenv("CODEX_HOME", "/safe/codex-home")
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.setenv("UNRELATED_CONFIGURATION", "must-not-pass")

    base_env = adapter.runner.build_env()
    env = adapter.build_env(route(config, "codex_api"))

    assert env["OPENAI_API_KEY"] == "service-secret"
    assert env["CODEX_HOME"] == "/safe/codex-home"
    assert env["LANG"] == "en_US.UTF-8"
    assert "UNRELATED_CONFIGURATION" not in env
    assert "OPENAI_API_KEY" not in base_env
    assert "OPENAI_API_KEY" not in os.environ


def test_child_environment_sets_default_codex_home_from_preserved_home(
    adapter, config, tmp_path, monkeypatch
):
    home = tmp_path / "installing-user"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)

    env = adapter.build_env(route(config, "codex_oauth"))

    assert env["CODEX_HOME"] == str((home / ".codex").resolve())
    assert "CODEX_HOME" not in os.environ


def test_child_environment_resolves_explicit_codex_home_without_parent_mutation(
    adapter, config, tmp_path, monkeypatch
):
    home = tmp_path / "installing-user"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", "runtime-codex-home")

    env = adapter.build_env(route(config, "codex_oauth"))

    assert env["CODEX_HOME"] == str((home / "runtime-codex-home").resolve())
    assert os.environ["CODEX_HOME"] == "runtime-codex-home"


def test_child_environment_resolves_exact_tilde_to_preserved_home(
    adapter, config, tmp_path, monkeypatch
):
    home = tmp_path / "installing-user"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", "~")

    env = adapter.build_env(route(config, "codex_oauth"))

    assert env["CODEX_HOME"] == str(home.resolve())


def test_api_route_uses_configured_secret_when_no_override_is_supplied(adapter, config):
    env = adapter.build_env(route(config, "codex_api"))

    assert env["OPENAI_API_KEY"] == "service-secret"


def test_api_route_rejects_a_secret_that_does_not_match_its_route(adapter, config):
    with pytest.raises(ValueError, match="does not match") as exc_info:
        adapter.build_env(route(config, "codex_api"), api_key="different")

    assert "service-secret" not in str(exc_info.value)
    assert "service-secret" not in repr(adapter)
    assert "service-secret" not in adapter.config.model_dump_json()


def test_oauth_route_rejects_an_api_key(adapter, config):
    with pytest.raises(ValueError, match="does not accept"):
        adapter.build_env(route(config, "codex_oauth"), api_key="service-secret")


def test_adapter_builds_an_added_route_against_its_own_endpoint(tmp_path: Path, monkeypatch):
    """An added OpenAI-compatible route must reach its own provider."""

    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,qwen_gpu4",
            "CEO_RUNTIME_QWEN_GPU4_KIND": "codex_api",
            "CEO_RUNTIME_QWEN_GPU4_BASE_URL": "http://100.93.145.69:8002/v1",
            "CEO_RUNTIME_QWEN_GPU4_MODEL": "qwen3.8-27b",
            "CEO_RUNTIME_QWEN_GPU4_REASONING_EFFORT": "medium",
            "CEO_RUNTIME_QWEN_GPU4_API_KEY": "gateway-key",
        }
    )
    adapter = CodexRuntimeAdapter(tmp_path, config, codex_bin="codex-test")
    monkeypatch.setenv("CEO_CODEX_MODEL_REASONING_EFFORT", "high")

    command = adapter.build_command(
        route(config, "qwen_gpu4"),
        prompt="hello",
        session_id=None,
        image_paths=None,
        output_schema_path=None,
        use_output_schema=False,
        approval_policy="never",
        developer_instructions=None,
        use_approval_bypass=False,
    )

    assert "qwen3.8-27b" in command
    assert 'model_reasoning_effort="medium"' in command
    assert 'model_reasoning_effort="high"' not in command
    assert any("http://100.93.145.69:8002/v1" in item for item in command)

    oauth_command = adapter.build_command(
        route(config, "codex_oauth"), prompt="hello", session_id=None,
        image_paths=None, output_schema_path=None, use_output_schema=False,
        approval_policy="never", developer_instructions=None,
        use_approval_bypass=False,
    )
    assert 'model_reasoning_effort="high"' in oauth_command

    task_override = adapter.build_command(
        route(config, "qwen_gpu4"), prompt="hello", session_id=None,
        image_paths=None, output_schema_path=None, use_output_schema=False,
        approval_policy="never", developer_instructions=None,
        use_approval_bypass=False, reasoning_effort="low",
    )
    assert 'model_reasoning_effort="low"' in task_override


def test_adapter_rejects_runtime_and_credential_mismatches(adapter):
    invalid_route = RuntimeRoute(
        name="codex_oauth",
        runtime_kind=RuntimeKind.CLAUDE_CLI,
        credential_mode=CredentialMode.LOCAL_OAUTH,
        model="gpt-5.5",
    )

    with pytest.raises(ValueError, match="unsupported runtime route"):
        adapter.build_env(invalid_route)


@pytest.mark.parametrize("session_id", [None, "session-1"])
def test_added_codex_route_disables_desktop_apps_through_role_command(
    tmp_path, monkeypatch, session_id,
):
    from app.codex_role_commands import make_consumer_agent_command

    config = load_runtime_config({
        "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,compact_api",
        **codex_api_env("test-key", name="compact_api"),
        "CEO_RUNTIME_COMPACT_API_APPS": "false",
    })
    adapter = CodexRuntimeAdapter(tmp_path, config, codex_bin="codex-test")
    options = dict(
        prompt="Read a test marker.", session_id=session_id, image_paths=None,
        output_schema_path=None, use_output_schema=False,
        approval_policy="on-failure", developer_instructions=None, use_approval_bypass=False,
    )
    monkeypatch.setattr("app.codex_role_commands.inherited_native_server_names", lambda: ())
    command = adapter.build_command(route(config, "compact_api"), **options)

    assert "features.apps=false" in command
    make_consumer_agent_command(command, task_workspace=str(tmp_path))
    assert command.count("features.apps=false") == 1
    assert 'features.code_mode.direct_only_tool_namespaces=["mcp__agent_cli", "mcp__ai_services"]' in command
    other = adapter.build_command(route(config, "codex_oauth"), **options)
    assert [option for option in other if option.startswith("features.apps=")] == ["features.apps=true"]


@pytest.mark.parametrize("session_id", [None, "session-1"])
def test_adapter_builds_equivalent_route_command_options(adapter, config, tmp_path, session_id):
    (tmp_path / "result.schema.json").write_text('{"type":"object"}')
    command = adapter.build_command(
        route(config, "codex_api"),
        prompt="hello",
        session_id=session_id,
        image_paths=[tmp_path / "image.png"],
        output_schema_path=tmp_path / "result.schema.json",
        use_output_schema=True,
        approval_policy="on-failure",
        developer_instructions="Follow the contract.",
        use_approval_bypass=True,
    )

    assert command[: 5 if session_id else 2] == (
        ["codex-test", "--cd", str(tmp_path), "exec", "resume"]
        if session_id else ["codex-test", "exec"]
    )
    assert command[command.index("-m") + 1] == "gpt-5.5"
    assert 'model_provider="ceo_openai_api"' in command
    assert 'model_providers.ceo_openai_api.name="CEO OpenAI API fallback"' in command
    assert 'model_providers.ceo_openai_api.base_url="https://api.openai.com/v1"' in command
    assert 'model_providers.ceo_openai_api.env_key="OPENAI_API_KEY"' in command
    assert 'model_providers.ceo_openai_api.wire_api="responses"' in command
    assert not any("requires_openai_auth" in item for item in command)
    assert 'shell_environment_policy.inherit="core"' in command
    assert "shell_environment_policy.ignore_default_excludes=false" in command
    assert all("service-secret" not in item for item in command)
    assert "--image" in command
    assert str(tmp_path / "image.png") in command
    assert "--output-schema" not in command
    assert "# Output JSON Schema" in " ".join(command)
    assert "Follow the contract." in " ".join(command)
    assert 'features.multi_agent=false' in command
    assert not any(option.startswith('features.apps=') for option in command)
    assert "--dangerously-bypass-approvals-and-sandbox" in command


@pytest.mark.parametrize("session_id", [None, "session-1"])
@pytest.mark.parametrize("route_name", ["codex_oauth", "codex_api"])
def test_supported_provider_defers_tools_without_forcing_direct_namespaces(
    adapter, config, monkeypatch, session_id, route_name,
):
    monkeypatch.delenv("CEO_CODEX_MODEL_PROVIDER", raising=False)
    options = dict(
        route=route(config, route_name), prompt="hello", session_id=session_id,
        image_paths=None, output_schema_path=None, use_output_schema=False,
        approval_policy="on-failure", developer_instructions="Use the requested tools.",
        use_approval_bypass=False,
    )
    compact = adapter.build_command(**options)
    direct = adapter.build_command(**options, direct_mcp_namespaces=("mcp__ai_services",))
    flags = {
        "features.code_mode.enabled=true",
        "features.code_mode_only=true",
        "features.code_mode_tool_search=true",
        "features.code_mode_only_strict_3p_tools=true",
    }
    assert flags.intersection(compact) == (flags if route_name == "codex_oauth" else set())
    assert not flags.intersection(direct)
    assert 'features.code_mode.direct_only_tool_namespaces=["mcp__ai_services"]' in direct


@pytest.mark.parametrize("session_id", [None, "session-1"])
def test_native_mcp_transport_is_scoped_to_the_requested_namespace(adapter, config, session_id):
    options = dict(
        route=route(config, "codex_oauth"), prompt="ASR", session_id=session_id,
        image_paths=None, output_schema_path=None, use_output_schema=False,
        approval_policy="on-failure", developer_instructions="Read the receipt.",
        use_approval_bypass=False,
    )
    direct = adapter.build_command(**options, direct_mcp_namespaces=("mcp__ai_services",))
    i = direct.index('features.code_mode.direct_only_tool_namespaces=["mcp__ai_services"]')
    assert direct[i - 1] == "-c"
    assert direct[-(2 if session_id else 1):] == ([session_id, "-"] if session_id else ["-"])


@pytest.mark.parametrize("session_id", [None, "session-1"])
@pytest.mark.parametrize("role_name", ["consumer", "audit"])
def test_role_command_keeps_native_apps_and_existing_approval_boundary(
    adapter, config, tmp_path, monkeypatch, session_id, role_name,
):
    from app.codex_role_commands import make_role_agent_command

    monkeypatch.setattr("app.codex_role_commands.inherited_native_server_names", lambda: ())
    command = adapter.build_command(
        route(config, "codex_oauth"), prompt="read the requested document",
        session_id=session_id, image_paths=None, output_schema_path=None,
        use_output_schema=False, approval_policy="on-failure",
        developer_instructions="Return the candidate.", use_approval_bypass=True,
    )
    make_role_agent_command(
        command, role=role_name,
        task_workspace=str(tmp_path) if role_name == "consumer" else None,
    )

    assert "--dangerously-bypass-approvals-and-sandbox" not in command
    if role_name == "consumer":
        assert [option for option in command if option.startswith("features.apps=")] == ["features.apps=true"]
        assert 'approvals_reviewer="auto_review"' in command
        assert 'approval_policy="on-failure"' in command
        assert 'sandbox_mode="workspace-write"' in command
    else:
        assert "features.apps=false" in command
        assert "features.browser_use=false" in command
        assert 'approval_policy="never"' in command
        assert 'sandbox_mode="read-only"' in command


def test_oauth_route_keeps_the_existing_provider_selection(adapter, config, monkeypatch):
    monkeypatch.setenv("CEO_CODEX_MODEL_PROVIDER", "minimax")

    command = adapter.build_command(
        route(config, "codex_oauth"),
        prompt="hello",
        session_id=None,
        image_paths=None,
        output_schema_path=None,
        use_output_schema=True,
        approval_policy="never",
        developer_instructions="Read only.",
        use_approval_bypass=False,
    )

    assert 'model_provider="minimax"' in command
    assert not any("model_providers.ceo_openai_api" in item for item in command)


def test_api_route_command_uses_the_configured_base_url(tmp_path):
    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "codex_api",
            **codex_api_env(
                "service-secret", base_url="https://gateway.example/v1/"
            ),
        }
    )
    adapter = CodexRuntimeAdapter(tmp_path, config, codex_bin="codex-test")

    command = adapter.build_command(
        route(config, "codex_api"),
        prompt="hello",
        session_id=None,
        image_paths=None,
        output_schema_path=None,
        use_output_schema=False,
        approval_policy="never",
        developer_instructions=None,
        use_approval_bypass=False,
    )

    assert (
        'model_providers.ceo_openai_api.base_url="https://gateway.example/v1"'
        in command
    )


def test_local_oauth_expiration_allows_failover(adapter):
    failure = adapter.classify_failure(
        stderr="failed to refresh token: session has ended",
        stdout="",
        returncode=1,
    )

    assert failure.code == "codex_login_required"
    assert failure.failover_permitted is True


def test_provider_capacity_is_typed_and_allows_failover(adapter):
    failure = adapter.classify_failure(
        stderr="workspace is out of credits",
        stdout="",
        returncode=1,
    )

    assert failure.code == "codex_provider_capacity_exhausted"
    assert failure.failure_class.value == "capacity"
    assert failure.failover_permitted is True
    assert failure.route_pause_required is True


def test_model_at_capacity_fails_over_and_pauses_route(adapter):
    stdout = "\n".join(
        (
            json.dumps({"type": "thread.started", "thread_id": "thread-1"}),
            json.dumps({"type": "turn.started"}),
            json.dumps(
                {
                    "type": "error",
                    "message": (
                        "Selected model is at capacity. Please try a different model."
                    ),
                }
            ),
            json.dumps({"type": "turn.failed"}),
        )
    )

    failure = adapter.classify_failure(stdout=stdout, stderr="", returncode=1)

    assert failure.code == "codex_provider_overloaded"
    assert failure.failure_class.value == "capacity"
    assert failure.retryable_on_same_route is True
    assert failure.failover_permitted is True
    assert failure.route_pause_required is True


def test_structured_provider_429_enters_existing_same_session_capacity_retry(
    adapter, config
):
    from types import SimpleNamespace

    from app.runtime_fallback import plan_runtime_fallback

    stdout = "\n".join(
        (
            json.dumps({"type": "thread.started", "thread_id": "thread-429"}),
            json.dumps({"type": "turn.started"}),
            json.dumps({
                "type": "error",
                "message": "exceeded retry limit, last status: 429 Too Many Requests",
            }),
            json.dumps({"type": "turn.failed", "error": {
                "message": "exceeded retry limit, last status: 429 Too Many Requests",
            }}),
        )
    )
    failure = adapter.classify_failure(stdout=stdout, stderr="", returncode=1)

    assert failure.failure_class is RuntimeFailureClass.CAPACITY
    assert failure.retryable_on_same_route is True
    plan = plan_runtime_fallback(
        route=route(config, "codex_api"),
        failure=failure,
        attempts=[SimpleNamespace(
            route_name="codex_api", failure_class="capacity",
        )],
        select_next_route=lambda: pytest.fail("429 should retry the same route first"),
    )
    assert plan.retry_same_route is True
    assert plan.fresh_session is False


def test_tool_output_429_does_not_become_provider_capacity(adapter):
    failure = adapter.classify_failure(
        stdout=json.dumps({
            "type": "response_item",
            "item": {"type": "function_call_output", "output": json.dumps({
                "error": {"message": "Too Many Requests", "code": 429},
            })},
        }),
        stderr="",
        returncode=1,
    )
    assert failure.code == "runtime_unclassified"


@pytest.mark.parametrize("route_name", ["codex_oauth", "codex_api"])
@pytest.mark.parametrize("session_id", [None, "session-1"])
def test_route_commands_carry_the_service_mcp_manifest(
    adapter, config, tmp_path, monkeypatch, route_name, session_id
):
    manifest = tmp_path / "service-mcp.json"
    manifest.write_text(
        json.dumps(
            {
                "servers": {"exa": {"url": "https://mcp.exa.ai/mcp"}},
                "disabled_servers": ["cua_repl"],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CEO_SERVICE_MCP_CONFIG_PATH", str(manifest))

    command = adapter.build_command(
        route(config, route_name),
        prompt="hello",
        session_id=session_id,
        image_paths=None,
        output_schema_path=None,
        use_output_schema=False,
        approval_policy="on-failure",
        developer_instructions="Read only.",
        use_approval_bypass=False,
    )

    assert 'mcp_servers.exa.url="https://mcp.exa.ai/mcp"' in command
    assert (
        'mcp_servers.cua_repl={"enabled" = false, "command" = "/usr/bin/false"}'
        in command
    )
    assert command[-1] == "-"
    if session_id:
        assert command[-2] == session_id


def test_provider_authentication_is_typed_and_allows_failover(adapter):
    failure = adapter.classify_failure(
        stderr="missing bearer or basic authentication for /v1/responses",
        stdout="",
        returncode=1,
    )

    assert failure.code == "codex_provider_auth_failed"
    assert failure.failure_class.value == "authentication"
    assert failure.failover_permitted is True


@pytest.mark.parametrize(
    "stderr",
    [
        (
            "unexpected status 401 Unauthorized: Invalid API key, url: "
            "https://api.openai.com/v1/responses"
        ),
        (
            "unexpected status 403 Forbidden: blocked, url: "
            "https://chatgpt.com/backend-api/codex/responses"
        ),
    ],
)
def test_existing_provider_auth_signatures_allow_failover(adapter, stderr):
    failure = adapter.classify_failure(stderr=stderr, stdout="", returncode=1)

    assert failure.failure_class.value == "authentication"
    assert failure.code == "codex_provider_auth_failed"
    assert failure.failover_permitted is True
    assert failure.route_pause_required is True


def test_near_miss_auth_signature_remains_unclassified_but_allows_failover(adapter):
    failure = adapter.classify_failure(
        stderr=(
            "unexpected status 401 Unauthorized: Invalid API key, url: "
            "https://api.openai.com/v1/chat/completions"
        ),
        stdout="",
        returncode=1,
    )

    assert failure.failure_class.value == "unclassified"
    assert failure.code == "runtime_unclassified"
    assert failure.failover_permitted is True
    assert failure.route_pause_required is False


@pytest.mark.parametrize(
    "stderr, stdout",
    [
        ("workspace is out of credits", ""),
        ("failed to refresh token: session has ended", ""),
        ("stream disconnected before completion", ""),
        ("unexpected status 401 Unauthorized: Invalid API key /v1/responses", ""),
    ],
)
def test_zero_exit_provider_errors_are_classified_for_fallback(
    adapter, stderr, stdout
):
    failure = adapter.classify_failure(stderr=stderr, stdout=stdout, returncode=0)

    assert failure.code != "runtime_unclassified"
    assert failure.failover_permitted is True
    assert failure.route_pause_required is True


def test_invalid_refresh_token_error_code_pauses_route_for_login(adapter):
    stderr = (
        "ERROR codex_login::auth::manager: Failed to refresh token status=401 "
        "Unauthorized detail=TokenErrorDetail { error_code: Some(\"invalid_refresh_token\"), "
        "error_message: Some(\"Could not validate your refresh token. Please try signing in again.\"), .. }"
    )

    failure = adapter.classify_failure(stderr=stderr, stdout="", returncode=1)

    assert failure.code == "codex_login_required"
    assert failure.failure_class.value == "authentication"
    assert failure.failover_permitted is True
    assert failure.route_pause_required is True


def test_terminal_success_never_authorizes_failure_actions(adapter):
    failure = adapter.classify_failure(
        stderr="workspace is out of credits",
        stdout="",
        returncode=1,
        terminal_succeeded=True,
    )

    assert failure.code == "runtime_unclassified"
    assert failure.retryable_on_same_route is False
    assert failure.failover_permitted is False
    assert failure.route_pause_required is False


def test_structured_provider_error_is_classified_but_tool_output_is_not(adapter):
    structured = adapter.classify_failure(
        stderr="",
        stdout=(
            '{"type":"error","error":{"message":"Incorrect API key provided; '
            'code=invalid_api_key; /v1/responses"}}\n'
            '{"type":"response_item","item":{"type":"function_call_output",'
            '"output":"DWS tool failed: quota exceeded"}}'
        ),
        returncode=1,
    )
    tool_output = adapter.classify_failure(
        stderr="",
        stdout='{"type":"response_item","item":{"output":"DWS tool failed: quota exceeded"}}',
        returncode=1,
    )

    assert structured.code == "codex_provider_auth_failed"
    assert tool_output.code == "runtime_unclassified"


def test_structured_invalid_api_key_without_endpoint_has_provider_provenance(adapter):
    failure = adapter.classify_failure(
        stderr="",
        stdout=(
            '{"type":"error","error":{"message":"Incorrect API key provided",'
            '"code":"invalid_api_key"}}'
        ),
        returncode=1,
    )

    assert failure.code == "codex_provider_auth_failed"


def test_structured_invalid_output_schema_is_a_result_contract_failure(adapter):
    failure = adapter.classify_failure(
        stderr="",
        stdout=json.dumps(
            {
                "type": "turn.failed",
                "error": {
                    "message": (
                        "Error code: 400 - invalid_json_schema: Invalid schema for "
                        "response_format; required must include every key in "
                        "properties. Missing risk."
                    )
                },
            }
        ),
        returncode=1,
    )

    assert failure.failure_class.value == "result"
    assert failure.code == "codex_output_schema_invalid"
    assert failure.retryable_on_same_route is False
    assert failure.failover_permitted is False
    assert failure.route_pause_required is False


@pytest.mark.parametrize(
    "stderr, code",
    [
        (
            (
                "stream disconnected before completion; unexpected status 401 "
                "Unauthorized: Invalid API key /v1/responses"
            ),
            "codex_provider_auth_failed",
        ),
        (
            "stream disconnected before completion; workspace is out of credits",
            "codex_provider_capacity_exhausted",
        ),
    ],
)
def test_terminal_cause_precedes_transport(adapter, stderr, code):
    failure = adapter.classify_failure(stderr=stderr, stdout="", returncode=1)

    assert failure.code == code
    assert failure.retryable_on_same_route is False


def test_responses_transport_error_is_typed(adapter):
    failure = adapter.classify_failure(
        stderr="error sending request for url (https://api.openai.com/v1/responses)",
        stdout="",
        returncode=1,
    )

    assert failure.code == "codex_transport_request_failed"
    assert failure.failure_class.value == "transport"


@pytest.mark.parametrize(
    "kwargs, code",
    [
        ({"timed_out": True, "timeout_kind": "idle"}, "codex_idle_timeout"),
        ({"timed_out": True, "timeout_kind": "total"}, "codex_total_timeout"),
        ({}, "codex_transport_disconnected"),
    ],
)
def test_transport_failures_are_typed(adapter, kwargs, code):
    failure = adapter.classify_failure(
        stderr="" if kwargs else "stream disconnected before completion",
        stdout="",
        returncode=1,
        **kwargs,
    )

    assert failure.failure_class.value == "transport"
    assert failure.code == code
    assert failure.retryable_on_same_route is True
    assert failure.failover_permitted is True
    assert failure.route_pause_required is True


def test_empty_nonzero_process_failure_fails_over(adapter):
    failure = adapter.classify_failure(stderr="", stdout="", returncode=1)

    assert failure.failure_class.value == "process"
    assert failure.code == "codex_process_failed"
    assert failure.failover_permitted is True


def test_session_active_writer_conflict_is_retryable_without_pausing_route(adapter):
    failure = adapter.classify_failure(
        stderr="failed to initialize thread persistence: thread x already has an active writer",
        stdout="",
        returncode=1,
    )

    assert failure.failure_class is RuntimeFailureClass.SESSION
    assert failure.code == "codex_session_writer_conflict"
    assert failure.retryable_on_same_route is True
    assert failure.route_pause_required is False


def test_context_compaction_overflow_is_classified_for_one_fresh_session_retry(adapter):
    failure = adapter.classify_failure(
        stderr="",
        stdout=(
            '{"type":"event_msg","payload":{"type":"task_complete",'
            '"error":{"message":"Error running remote compact task: Codex ran '
            'out of room in the model context window.",'
            '"codex_error_info":"context_window_exceeded"}}}'
        ),
        returncode=1,
    )

    assert failure.failure_class is RuntimeFailureClass.SESSION
    assert failure.code == "codex_context_window_exceeded"
    assert failure.retryable_on_same_route is True
    assert failure.failover_permitted is True
    assert failure.route_pause_required is False


def test_terminal_completion_with_context_compaction_error_is_retryable(adapter):
    failure = adapter.classify_failure(
        stderr="",
        stdout=(
            '{"type":"event_msg","payload":{"type":"task_complete",'
            '"error":{"message":"Error running remote compact task: Codex ran '
            'out of room in the model context window.",'
            '"codex_error_info":"context_window_exceeded"}}}'
        ),
        returncode=0,
        terminal_succeeded=True,
    )

    assert failure.failure_class is RuntimeFailureClass.SESSION
    assert failure.code == "codex_context_window_exceeded"
    assert failure.retryable_on_same_route is True
    assert failure.failover_permitted is True


def test_context_compaction_error_with_possessive_model_word_is_classified(adapter):
    failure = adapter.classify_failure(
        stderr=(
            "Error running remote compact task: Codex ran out of room in the "
            "model's context window. Start a new thread or clear earlier history."
        ),
        stdout="",
        returncode=1,
    )

    assert failure.failure_class is RuntimeFailureClass.SESSION
    assert failure.code == "codex_context_window_exceeded"


def test_unknown_failure_allows_failover_without_pausing_or_reclassifying(adapter):
    failure = adapter.classify_failure(
        stderr="unexpected command result",
        stdout="",
        returncode=1,
    )

    assert failure.code == "runtime_unclassified"
    assert failure.failure_class.value == "unclassified"
    assert failure.retryable_on_same_route is False
    assert failure.failover_permitted is True
    assert failure.route_pause_required is False


def test_chatgpt_oauth_rejected_model_is_classified_without_hiding_the_cause(
    adapter,
):
    failure = adapter.classify_failure(
        stderr="",
        stdout=(
            '{"type":"error","error":{"message":"The \'gpt-5.6\' model is '
            'not supported when using Codex with a ChatGPT account."}}'
        ),
        returncode=1,
    )

    assert failure.failure_class.value == "capability"
    assert failure.code == "codex_oauth_model_unsupported"
    assert failure.failover_permitted is False
    assert failure.route_pause_required is False


def _write_skill(root: Path, name: str) -> Path:
    path = root / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nname: {name}\ndescription: {name} description.\n---\n\nBody\n",
        encoding="utf-8",
    )
    return path


def _skill_config_override(command: list[str]) -> str:
    overrides = [
        command[index + 1]
        for index, part in enumerate(command[:-1])
        if part == "-c" and command[index + 1].startswith("skills.config=")
    ]
    return overrides[0] if overrides else ""


def test_task_skill_list_disables_every_other_runtime_skill(
    adapter, config, tmp_path, monkeypatch
):
    home = tmp_path / "home"
    root = home / ".agents" / "skills"
    wanted = _write_skill(root, "dingtalk-oa-approval")
    unwanted = _write_skill(root, "sora")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))

    command = adapter.build_command(
        route(config, "codex_oauth"),
        prompt="hello",
        session_id=None,
        image_paths=None,
        output_schema_path=None,
        use_output_schema=False,
        approval_policy="on-failure",
        developer_instructions="Follow the contract.",
        use_approval_bypass=True,
        skill_names=("dingtalk-oa-approval",),
    )

    override = _skill_config_override(command)
    assert f'{{path="{unwanted}",enabled=false}}' in override
    assert f'{{path="{wanted}",enabled=true}}' in override


def test_run_without_a_task_skill_list_leaves_codex_skills_untouched(
    adapter, config, tmp_path, monkeypatch
):
    home = tmp_path / "home"
    _write_skill(home / ".agents" / "skills", "sora")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))

    command = adapter.build_command(
        route(config, "codex_oauth"),
        prompt="hello",
        session_id=None,
        image_paths=None,
        output_schema_path=None,
        use_output_schema=False,
        approval_policy="on-failure",
        developer_instructions="Follow the contract.",
        use_approval_bypass=True,
    )

    assert _skill_config_override(command) == ""


def test_api_route_gets_the_output_schema_as_instructions_so_tools_stay_callable(
    adapter, config, tmp_path
):
    # An OpenAI-compatible server (vLLM behind the gateway) constrains every
    # token to the schema, so a turn with --output-schema cannot call a tool.
    schema_path = tmp_path / "result.schema.json"
    schema_path.write_text(json.dumps({
        "type": "object", "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"], "additionalProperties": False,
    }))

    def build(route_name):
        return adapter.build_command(
            route(config, route_name), prompt="hello", session_id=None,
            image_paths=None, output_schema_path=schema_path, use_output_schema=True,
            approval_policy="never", developer_instructions="Do the task.",
            use_approval_bypass=False,
        )

    api_command = build("codex_api")
    assert "--output-schema" not in api_command
    instructions = next(item for item in api_command if item.startswith("developer_instructions="))
    assert "Do the task." in instructions
    assert "# Output JSON Schema" in instructions
    assert '\\"required\\":[\\"ok\\"]' in instructions or '"required":["ok"]' in instructions

    oauth_command = build("codex_oauth")
    assert oauth_command[oauth_command.index("--output-schema") + 1] == str(schema_path)
    assert not any("# Output JSON Schema" in item for item in oauth_command)


@pytest.mark.parametrize("route_name", ["codex_oauth", "codex_api"])
@pytest.mark.parametrize("with_schema", [False, True])
def test_role_invocation_returns_final_instructions_and_native_options(
    adapter, config, tmp_path, route_name, with_schema,
):
    schema_path = tmp_path / "role.schema.json"
    schema_path.write_text('{"type":"object"}', encoding="utf-8")
    selected = route(config, route_name)

    def configure(command):
        command[1:1] = ["-c", "features.shell_tool=false"]

    def render_context(command):
        assert "features.shell_tool=false" in command
        return "Effective runtime context."

    command, instructions, runtime_context = adapter.build_role_invocation(
        route=selected,
        configure_command=configure,
        render_context=render_context,
        developer_instructions="Role instructions.",
        output_schema_path=schema_path if with_schema else None,
        prompt="hello",
        session_id=None,
        image_paths=None,
        approval_policy="on-failure",
        use_approval_bypass=True,
    )
    (native_instructions,) = [
        item.removeprefix("developer_instructions=")
        for item in command if item.startswith("developer_instructions=")
    ]
    assert json.loads(native_instructions) == instructions
    assert instructions.startswith("Role instructions.")
    assert instructions.endswith(runtime_context)
    assert instructions.count("# Output JSON Schema") == int(with_schema and route_name == "codex_api")
    assert ("--output-schema" in command) == (with_schema and route_name == "codex_oauth")
    if route_name == "codex_api":
        assert 'approval_policy="never"' in command
        assert 'approvals_reviewer="auto_review"' not in command

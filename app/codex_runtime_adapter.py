"""Route-scoped native Codex command and environment construction."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path

from app.agent_runtime_config import AgentRuntimeConfig
from app.business_skills import codex_inlined_skill_config_override, codex_skill_config_override
from app.agent_runtime_contracts import (
    CredentialMode,
    RuntimeFailure,
    RuntimeFailureClass,
    RuntimeKind,
    RuntimeRoute,
)
from app.codex_capacity import (
    CODEX_PROVIDER_CAPACITY_EXHAUSTED,
    CODEX_PROVIDER_UNAVAILABLE,
    codex_provider_failure_code,
)
from app.codex_failure import (
    is_codex_login_required_error,
    CODEX_PROCESS_FAILED,
    CODEX_PROVIDER_AUTH_FAILED,
    CODEX_PROVIDER_OVERLOADED,
    classify_codex_process_failure,
)
from app.codex_failure import (
    CODEX_PROVIDER_UNAVAILABLE as CODEX_PROCESS_PROVIDER_UNAVAILABLE,
)
from app.codex_runner import (
    CODEX_MODEL_PROVIDER_ENV,
    output_schema_instructions,
    CodexRunner,
    resolved_codex_home,
)
from app.service_codex_config import service_mcp_config_options
from app.service_supervisor import SYSTEM_PROXY_CONFIGURED_ENV, SYSTEM_PROXY_ENV_KEYS

_SAFE_ENV_KEYS = {
    "CEO_OKR_LIVE_SOURCE_COMMAND",
    "CODEX_CA_CERTIFICATE",
    "CODEX_HOME",
    "COLORTERM",
    "CURL_CA_BUNDLE",
    "HOME",
    "LANG",
    "LANGUAGE",
    "LOGNAME",
    "NODE_EXTRA_CA_CERTS",
    "PATH",
    "REQUESTS_CA_BUNDLE",
    "SHELL",
    "SSL_CERT_DIR",
    "SSL_CERT_FILE",
    "TEMP",
    "TERM",
    "TMP",
    "TMPDIR",
    "TZ",
    "USER",
}
_SAFE_LOCALE_ENV_KEYS = {
    "LC_ALL",
    "LC_COLLATE",
    "LC_CTYPE",
    "LC_MESSAGES",
    "LC_MONETARY",
    "LC_NUMERIC",
    "LC_TIME",
}
_API_PROVIDER = "ceo_openai_api"
_API_PROVIDER_METADATA = {
    "name": "CEO OpenAI API fallback",
    "env_key": "OPENAI_API_KEY",
    "wire_api": "responses",
}
_CREDENTIAL_NAME_MARKERS = (
    "KEY",
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "CREDENTIAL",
    "AUTH",
)


def _insert_service_mcp_options(
    command: list[str],
    *,
    session_id: str | None,
    tool_approval_modes_by_server: dict[str, dict[str, str]] | None = None,
    direct_mcp_namespaces: tuple[str, ...] = (),
    defer_tool_discovery: bool = False,
) -> None:
    """Every routed Codex invocation carries the service MCP manifest.

    The manifest adds the service-owned transports and disables the personal
    Codex servers that background Agents must not see, so it belongs to the
    route command itself rather than to any single role or workload.
    """
    prompt_index = len(command) - 1  # the trailing "-" prompt marker
    if session_id:
        prompt_index -= 1  # `exec resume` keeps the session id before "-"
    options = service_mcp_config_options(
        tool_approval_modes_by_server=tool_approval_modes_by_server
    )
    if direct_mcp_namespaces:
        options.extend([
            "-c", "features.code_mode_only_strict_3p_tools=false",
            "-c", "features.code_mode.direct_only_tool_namespaces="
            + json.dumps(direct_mcp_namespaces),
        ])
    elif defer_tool_discovery:
        options.extend([
            "-c", "features.code_mode.enabled=true",
            "-c", "features.code_mode_only=true",
            "-c", "features.code_mode_tool_search=true",
            "-c", "features.code_mode_only_strict_3p_tools=true",
        ])
    command[prompt_index:prompt_index] = options


def _output_instructions(
    openai_responses: bool, instructions: str | None, schema_path: Path | None,
    use_output_schema: bool,
) -> tuple[str | None, bool]:
    # OpenAI limits the schema to the final message. Compatible providers can
    # constrain the whole turn, including tool calls, so give them schema text.
    if use_output_schema and not openai_responses:
        text = "\n\n".join(
            part for part in ((instructions or "").strip(), output_schema_instructions(schema_path))
            if part
        )
        return text, False
    return instructions, use_output_schema


class CodexRuntimeAdapter:
    """Build isolated native Codex invocations for configured runtime routes."""

    def __init__(
        self,
        workspace: Path,
        config: AgentRuntimeConfig,
        codex_bin: str = "codex",
    ):
        self.config = config
        self.runner = CodexRunner(workspace=workspace, codex_bin=codex_bin)

    def build_command(
        self,
        route: RuntimeRoute,
        prompt: str,
        session_id: str | None,
        image_paths: list[Path] | None,
        output_schema_path: Path | None,
        use_output_schema: bool,
        approval_policy: str,
        developer_instructions: str | None,
        use_approval_bypass: bool,
        sandbox_mode: str | None = None,
        skip_git_repo_check: bool = False,
        reasoning_effort: str | None = None,
        skill_names: tuple[str, ...] | None = None,
        inlined_skill_names: tuple[str, ...] = (),
        project_doc_max_bytes: int | None = None,
        tool_approval_modes_by_server: dict[str, dict[str, str]] | None = None,
        direct_mcp_namespaces: tuple[str, ...] = (),
        model_only: bool = False,
    ) -> list[str]:
        configured_route = self._configured_route(route)
        provider = self._provider_for(configured_route)
        openai_responses = provider in {"", "openai"}
        developer_instructions, use_output_schema = _output_instructions(
            openai_responses, developer_instructions, output_schema_path, use_output_schema,
        )
        command = self.runner.build_command(
            prompt=prompt,
            session_id=session_id,
            image_paths=image_paths,
            output_schema_path=output_schema_path,
            use_output_schema=use_output_schema,
            approval_policy=approval_policy,
            developer_instructions=developer_instructions,
            use_approval_bypass=use_approval_bypass,
            model=configured_route.model,
            provider=provider,
            model_provider_settings=(
                self._api_provider_settings(configured_route)
                if configured_route.credential_mode == CredentialMode.SERVICE_API
                else None
            ),
            multi_agent=False,
            apps=configured_route.codex_apps,
            shell_environment_policy_core=True,
            sandbox_mode=sandbox_mode,
            skip_git_repo_check=skip_git_repo_check,
            reasoning_effort=(
                reasoning_effort
                if reasoning_effort is not None
                else configured_route.reasoning_effort or None
            ),
            project_doc_max_bytes=project_doc_max_bytes,
            skill_exclusion_override=codex_skill_config_override(
                skill_names, inlined_names=inlined_skill_names
            )
            if skill_names is not None
            else codex_inlined_skill_config_override(inlined_skill_names),
        )
        _insert_service_mcp_options(
            command,
            session_id=session_id,
            tool_approval_modes_by_server=tool_approval_modes_by_server,
            direct_mcp_namespaces=direct_mcp_namespaces,
            # Native Code Mode needs custom tool calls on the Responses wire.
            # An OpenAI-compatible endpoint does not imply support for them.
            defer_tool_discovery=openai_responses,
        )
        if model_only:
            from app.wechat.codex_safety import make_model_only_agent_command

            make_model_only_agent_command(command)
        return command

    def build_role_invocation(
        self,
        *,
        route: RuntimeRoute,
        configure_command: Callable[[list[str]], None],
        render_context: Callable[[list[str]], str],
        developer_instructions: str,
        output_schema_path: Path | None,
        **options,
    ) -> tuple[list[str], str, str]:
        """Return the settled role command and the text used by its snapshot."""
        from app.prompt_composition import append_runtime_context
        from app.wechat.codex_safety import disable_automatic_review

        provider = self._provider_for(self._configured_route(route))
        instructions, use_schema = _output_instructions(
            provider in {"", "openai"}, developer_instructions, output_schema_path,
            output_schema_path is not None,
        )
        command = self.build_command(
            route=route, developer_instructions=instructions,
            output_schema_path=output_schema_path, use_output_schema=use_schema, **options,
        )
        configure_command(command)
        if not route.automatic_review:
            disable_automatic_review(command)
        runtime_context = render_context(command)
        submitted_instructions = append_runtime_context(instructions or "", runtime_context)
        for i, arg in enumerate(command[:-1]):
            if arg == "-c" and command[i + 1].startswith("developer_instructions="):
                command[i + 1] = "developer_instructions=" + json.dumps(submitted_instructions)
        return command, submitted_instructions, runtime_context

    def build_env(
        self,
        route: RuntimeRoute,
        api_key: str | None = None,
    ) -> dict[str, str]:
        configured_route = self._configured_route(route)
        base_env = self.runner.build_env()
        env = _safe_child_environment(base_env)
        env["CODEX_HOME"] = str(resolved_codex_home(base_env))
        if configured_route.credential_mode == CredentialMode.SERVICE_API:
            env["OPENAI_API_KEY"] = self._api_key_for(configured_route, api_key)
        elif api_key is not None:
            raise ValueError("codex_oauth does not accept an API key")
        return env

    def classify_failure(
        self,
        stdout: str,
        stderr: str,
        returncode: int,
        *,
        timed_out: bool = False,
        timeout_kind: str = "",
        terminal_succeeded: bool = False,
    ) -> RuntimeFailure:
        # A Codex process can exit zero while emitting a structured provider
        # error (notably MCP 401/transport failures during shutdown).  Treat
        # terminal-success as authoritative, but inspect stdout/stderr before
        # classifying a nominally successful process so configured fallback
        # routes can take over genuine provider failures.
        if terminal_succeeded:
            detail, _ = _provider_failure_text(stdout, stderr)
            if _is_codex_context_window_exceeded(detail):
                return RuntimeFailure(
                    failure_class=RuntimeFailureClass.SESSION,
                    code="codex_context_window_exceeded",
                    detail="Codex context compaction exceeded the selected model's context window.",
                    retryable_on_same_route=True,
                    failover_permitted=True,
                )
            return RuntimeFailure(
                failure_class=RuntimeFailureClass.UNCLASSIFIED,
                code="runtime_unclassified",
                detail="Codex completed without a classified runtime failure.",
                failover_permitted=False,
            )
        if timed_out:
            timeout_code = {
                "idle": "codex_idle_timeout",
                "total": "codex_total_timeout",
            }.get(timeout_kind)
            if timeout_code is not None:
                return _transport_failure(timeout_code, "Codex execution timed out.")
        if not stdout.strip() and not stderr.strip():
            return RuntimeFailure(
                failure_class=RuntimeFailureClass.PROCESS,
                code=CODEX_PROCESS_FAILED,
                detail="Codex exited without output.",
                failover_permitted=True,
            )
        detail, structured_messages = _provider_failure_text(stdout, stderr)
        if is_codex_login_required_error(detail):
            return RuntimeFailure(
                failure_class=RuntimeFailureClass.AUTHENTICATION,
                code="codex_login_required",
                detail="Native Codex login needs attention.",
                failover_permitted=True,
                route_pause_required=True,
            )
        if _is_invalid_output_schema(detail, structured_messages):
            return RuntimeFailure(
                failure_class=RuntimeFailureClass.RESULT,
                code="codex_output_schema_invalid",
                detail="Codex rejected the configured structured-output schema.",
            )
        if (
            "failed to initialize thread persistence" in detail.casefold()
            and "already has an active writer" in detail.casefold()
        ):
            return RuntimeFailure(
                failure_class=RuntimeFailureClass.SESSION,
                code="codex_session_writer_conflict",
                detail="Codex session persistence has another active writer.",
                retryable_on_same_route=True,
            )
        if _is_codex_context_window_exceeded(detail):
            return RuntimeFailure(
                failure_class=RuntimeFailureClass.SESSION,
                code="codex_context_window_exceeded",
                detail="Codex context compaction exceeded the selected model's context window.",
                retryable_on_same_route=True,
                failover_permitted=True,
            )
        process_code = classify_codex_process_failure(detail, "")
        if process_code == CODEX_PROVIDER_AUTH_FAILED or _is_structured_invalid_api_key(
            structured_messages
        ):
            return RuntimeFailure(
                failure_class=RuntimeFailureClass.AUTHENTICATION,
                code=CODEX_PROVIDER_AUTH_FAILED,
                detail="Codex provider authentication failed.",
                failover_permitted=True,
                route_pause_required=True,
            )
        if process_code == CODEX_PROVIDER_OVERLOADED or (
            _is_structured_provider_rate_limited(structured_messages)
        ):
            # A model at capacity is a transient provider condition: let the
            # router move this turn to the configured fallback route and keep
            # new work off the overloaded route until the probe sees it healthy.
            return RuntimeFailure(
                failure_class=RuntimeFailureClass.CAPACITY,
                code=CODEX_PROVIDER_OVERLOADED,
                detail="Codex provider reports the selected model is at capacity.",
                retryable_on_same_route=True,
                failover_permitted=True,
                route_pause_required=True,
            )
        if _is_chatgpt_oauth_model_unsupported(detail):
            return RuntimeFailure(
                failure_class=RuntimeFailureClass.CAPABILITY,
                code="codex_oauth_model_unsupported",
                detail="Selected Codex OAuth model is not available for this ChatGPT account.",
            )
        if process_code == CODEX_PROCESS_PROVIDER_UNAVAILABLE:
            provider_code = codex_provider_failure_code(detail)
            if provider_code in {
                CODEX_PROVIDER_CAPACITY_EXHAUSTED,
                CODEX_PROVIDER_UNAVAILABLE,
            }:
                return RuntimeFailure(
                    failure_class=RuntimeFailureClass.CAPACITY,
                    code=provider_code,
                    detail="Codex provider capacity is unavailable.",
                    failover_permitted=True,
                    route_pause_required=True,
                )
        if "stream disconnected before completion" in detail.casefold():
            return _transport_failure(
                "codex_transport_disconnected",
                "Codex provider connection ended before completion.",
            )
        if _is_responses_transport_error(detail):
            return _transport_failure(
                "codex_transport_request_failed",
                "Codex provider request could not be sent.",
            )
        return RuntimeFailure(
            failure_class=RuntimeFailureClass.UNCLASSIFIED,
            code="runtime_unclassified",
            detail=_unclassified_failure_detail(returncode),
            failover_permitted=True,
        )

    def _configured_route(self, route: RuntimeRoute) -> RuntimeRoute:
        if route.runtime_kind != RuntimeKind.CODEX_CLI:
            raise ValueError("unsupported runtime route")
        # A route's credential mode comes from the configuration that built it,
        # so an added route is as valid here as a built-in one.
        configured = next(
            (item for item in self.config.routes if item.name == route.name), None
        )
        if configured != route:
            raise ValueError("runtime route is not configured")
        return configured

    def _provider_for(self, route: RuntimeRoute) -> str:
        if route.credential_mode == CredentialMode.SERVICE_API:
            return _API_PROVIDER
        return os.environ.get(CODEX_MODEL_PROVIDER_ENV, "").strip()

    def _api_provider_settings(self, route: RuntimeRoute) -> dict[str, str]:
        return {
            **_API_PROVIDER_METADATA,
            "base_url": route.base_url,
        }

    def _api_key_for(self, route: RuntimeRoute, api_key: str | None) -> str:
        configured_secret = self.config.secret_for(route.name)
        if configured_secret is None:
            raise ValueError("codex_api route has no configured API key")
        selected_key = configured_secret.get_secret_value()
        if api_key is not None and api_key != selected_key:
            raise ValueError("API key does not match the configured runtime route")
        return selected_key


def _unclassified_failure_detail(returncode: int) -> str:
    if returncode == 0:
        return "Codex did not return a classified runtime failure."
    return "Codex exited without a classified runtime failure."


def _safe_child_environment(base_env: dict[str, str]) -> dict[str, str]:
    allowed = _SAFE_ENV_KEYS | _SAFE_LOCALE_ENV_KEYS
    if base_env.get(SYSTEM_PROXY_CONFIGURED_ENV) == "1":
        allowed.update(SYSTEM_PROXY_ENV_KEYS)
    return {
        key: value
        for key, value in base_env.items()
        if key in allowed
        and not any(marker in key.upper() for marker in _CREDENTIAL_NAME_MARKERS)
    }


def _provider_failure_text(stdout: str, stderr: str) -> tuple[str, list[str]]:
    messages = [stderr]
    structured_messages: list[str] = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("type") not in {
            "error",
            "turn.failed",
            "event_msg",
        }:
            continue
        payload = event.get("payload")
        if (
            event.get("type") == "event_msg"
            and isinstance(payload, dict)
            and payload.get("type") == "task_complete"
        ):
            event_messages = _event_error_messages(payload)
        else:
            event_messages = _event_error_messages(event)
        messages.extend(event_messages)
        structured_messages.extend(event_messages)
    return "\n".join(message for message in messages if message), structured_messages


def _event_error_messages(event: dict[str, object]) -> list[str]:
    values: list[str] = []
    for key in ("message", "error"):
        value = event.get(key)
        if isinstance(value, str):
            values.append(value)
        elif isinstance(value, dict):
            for nested_key in ("message", "code", "codex_error_info"):
                nested = value.get(nested_key)
                if isinstance(nested, str):
                    values.append(nested)
    return values


def _is_codex_context_window_exceeded(detail: str) -> bool:
    normalized = detail.casefold().replace("model's", "model").replace(
        "model’s", "model"
    )
    return (
        "context_window_exceeded" in normalized
        or "out of room in the model context window" in normalized
    )


def _is_structured_invalid_api_key(messages: list[str]) -> bool:
    detail = "\n".join(messages).casefold()
    return "incorrect api key provided" in detail and "invalid_api_key" in detail


def _is_structured_provider_rate_limited(messages: list[str]) -> bool:
    for message in messages:
        # Codex's JSONL error for a Responses API 429 carries this terminal
        # status string rather than a numeric JSON error code.
        _, separator, status = message.casefold().partition("last status: ")
        if separator and status.split(maxsplit=1)[0] == "429":
            return True
    return False


def _is_invalid_output_schema(detail: str, messages: list[str]) -> bool:
    normalized = "\n".join((detail, *messages)).casefold()
    return "invalid_json_schema" in normalized or (
        "invalid schema for response_format" in normalized
        and "required" in normalized
        and "properties" in normalized
    )


def _is_chatgpt_oauth_model_unsupported(detail: str) -> bool:
    return (
        "model is not supported when using codex with a chatgpt account"
        in detail.casefold()
    )


def _is_responses_transport_error(detail: str) -> bool:
    normalized = detail.casefold()
    return "error sending request" in normalized and "/v1/responses" in normalized


def _transport_failure(code: str, detail: str) -> RuntimeFailure:
    return RuntimeFailure(
        failure_class=RuntimeFailureClass.TRANSPORT,
        code=code,
        detail=detail,
        retryable_on_same_route=True,
        failover_permitted=True,
        route_pause_required=True,
    )

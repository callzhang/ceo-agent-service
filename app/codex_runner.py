import json
import os
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path

from app.config import codex_model, codex_model_reasoning_effort
from app.dws_client import dws_noninteractive_environment

CODEX_DECISION_SCHEMA_PATH = (
    Path(__file__).resolve().parent / "schemas" / "codex_decision.schema.json"
)
AGENT_ENVELOPE_SCHEMA_PATH = (
    Path(__file__).resolve().parent / "schemas" / "agent_envelope.schema.json"
)


def output_schema_instructions(schema_path: Path | None) -> str:
    """The output JSON Schema as instruction text, for a turn that cannot take it natively."""
    schema = json.dumps(
        json.loads((schema_path or CODEX_DECISION_SCHEMA_PATH).read_text(encoding="utf-8")),
        ensure_ascii=False, separators=(",", ":"),
    )
    return (
        "# Output JSON Schema\n\n"
        "Return exactly one JSON object that validates against this schema.\n\n"
        f"```json\n{schema}\n```"
    )


# The CEO worker owns DWS readiness and authorization gating. Codex exec resume
# does not support `-s`, so use the explicit bypass flag for both new and resumed
# decision threads.
CODEX_BYPASS_APPROVALS_AND_SANDBOX = "--dangerously-bypass-approvals-and-sandbox"
DWS_CLI_AUTH_ENV_KEYS = {
    "DWS_CLIENT_ID",
    "DWS_CLIENT_SECRET",
    "DINGTALK_APP_KEY",
    "DINGTALK_APP_SECRET",
}
CODEX_MODEL_ENV = "CEO_CODEX_MODEL"
CODEX_MODEL_PROVIDER_ENV = "CEO_CODEX_MODEL_PROVIDER"
CODEX_MODEL_REASONING_EFFORT_ENV = "CEO_CODEX_MODEL_REASONING_EFFORT"


def native_codex_login_available(
    *,
    executor: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> bool:
    """Return whether the native CLI can currently use its persisted login."""
    try:
        completed = executor(
            ["codex", "login", "status"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def recover_native_codex_auth_failures(
    store: object,
    *,
    channel: str,
    auth_probe: Callable[[], bool] = native_codex_login_available,
) -> list[int]:
    """Requeue no-effect native-auth failures only after the login recovers."""
    if selected_codex_model_provider() != "openai":
        return []
    has_failures = getattr(store, "has_failed_native_codex_auth_tasks")
    recover = getattr(store, "recover_failed_native_codex_auth_tasks")
    if not has_failures(channel=channel) or not auth_probe():
        return []
    return recover(channel=channel, reason="codex_auth_recovered")


def _config_string(key: str, value: object) -> str:
    return f"{key}={_config_value(value)}"


def _config_value(value: object) -> str:
    if isinstance(value, dict):
        items: list[str] = []
        for item_key, item_value in value.items():
            if not isinstance(item_key, str) or not isinstance(item_value, str):
                raise TypeError(
                    "config inline table values must be string keyed strings"
                )
            items.append(
                f"{json.dumps(item_key, ensure_ascii=False)} = "
                f"{json.dumps(item_value, ensure_ascii=False)}"
            )
        return "{" + ", ".join(items) + "}"
    return json.dumps(value, ensure_ascii=False)


def _codex_home() -> Path:
    return resolved_codex_home(os.environ)


def resolved_codex_home(environment: Mapping[str, str]) -> Path:
    """Resolve Codex home from the child base environment without creating it."""
    home = Path(environment.get("HOME", str(Path.home())))
    configured = environment.get("CODEX_HOME", "")
    if configured == "~":
        candidate = home
    elif configured.startswith("~/"):
        candidate = home / configured[2:]
    elif configured:
        candidate = Path(configured)
        if not candidate.is_absolute():
            candidate = home / candidate
    else:
        candidate = home / ".codex"
    return candidate.resolve()


def selected_codex_model_provider() -> str:
    provider = os.environ.get(CODEX_MODEL_PROVIDER_ENV, "").strip()
    return provider or "openai"


def codex_model_config_options(
    *,
    model: str | None = None,
    provider: str | None = None,
    reasoning_effort: str | None = None,
) -> list[str]:
    selected_model = (
        codex_model()
        if model is None
        else model.strip()
    )
    selected_provider = (
        os.environ.get(CODEX_MODEL_PROVIDER_ENV, "").strip()
        if provider is None
        else provider.strip()
    )
    selected_reasoning_effort = (
        codex_model_reasoning_effort()
        if reasoning_effort is None
        else reasoning_effort.strip()
    )
    options: list[str] = []
    if selected_model:
        options.extend(["-m", selected_model])
        if selected_provider:
            options.extend(["-c", _config_string("model_provider", selected_provider)])
    if selected_reasoning_effort:
        options.extend(
            [
                "-c",
                _config_string("model_reasoning_effort", selected_reasoning_effort),
            ]
        )
    return options


def codex_model_provider_settings_options(
    provider: str | None,
    settings: Mapping[str, str] | None,
) -> list[str]:
    if settings is None:
        return []
    if not provider or not provider.isidentifier():
        raise ValueError("model provider settings require an identifier provider")
    allowed = {"name", "base_url", "env_key", "wire_api"}
    unknown = set(settings) - allowed
    if unknown:
        raise ValueError("unsupported model provider setting")
    if any(not isinstance(value, str) for value in settings.values()):
        raise TypeError("model provider settings must be strings")
    options: list[str] = []
    for key in ("name", "base_url", "env_key", "wire_api"):
        if key in settings:
            options.extend(
                [
                    "-c",
                    _config_string(f"model_providers.{provider}.{key}", settings[key]),
                ]
            )
    return options


def memory_connector_config_issue() -> str:
    """Do not infer native OAuth availability from a copied service config."""
    return ""


class CodexRunner:
    def __init__(self, workspace: Path, codex_bin: str = "codex"):
        self.workspace = workspace
        self.codex_bin = codex_bin

    def build_env(
        self,
        *,
        preserve_local_cli_auth: bool = False,
    ) -> dict[str, str]:
        base_env = os.environ.copy()
        env = (
            base_env
            if preserve_local_cli_auth
            else dws_noninteractive_environment(base_env)
        )
        if preserve_local_cli_auth:
            env.pop("DINGTALK_DWS_AGENTCODE", None)
            env.pop("CEO_DWS_AGENT_CODE", None)
        for key in DWS_CLI_AUTH_ENV_KEYS:
            env.pop(key, None)
        env.pop("MEMORY_CONNECTOR_USER_ID", None)
        return env.copy()

    def build_command(
        self,
        prompt: str,
        session_id: str | None,
        image_paths: list[Path] | None = None,
        output_schema_path: Path | None = None,
        use_output_schema: bool = True,
        approval_policy: str = "on-failure",
        developer_instructions: str | None = None,
        use_approval_bypass: bool = True,
        preserve_native_model_config: bool = False,
        preserve_native_instructions: bool = False,
        preserve_native_approval_config: bool = False,
        ignore_user_config: bool = False,
        model: str | None = None,
        provider: str | None = None,
        reasoning_effort: str | None = None,
        model_provider_settings: Mapping[str, str] | None = None,
        multi_agent: bool | None = None,
        apps: bool | None = None,
        shell_environment_policy_core: bool = False,
        sandbox_mode: str | None = None,
        skip_git_repo_check: bool = False,
        project_doc_max_bytes: int | None = None,
        skill_exclusion_override: str = "",
    ) -> list[str]:
        if approval_policy not in {"on-failure", "never"}:
            raise ValueError("unsupported approval policy")
        if sandbox_mode not in {
            None,
            "read-only",
            "workspace-write",
            "danger-full-access",
        }:
            raise ValueError("unsupported sandbox mode")
        if project_doc_max_bytes is not None and project_doc_max_bytes < 0:
            raise ValueError("project_doc_max_bytes must be non-negative")
        effective_approval_bypass = use_approval_bypass and approval_policy != "never"
        if preserve_native_instructions:
            effective_developer_instructions = ""
        else:
            effective_developer_instructions = (
                developer_instructions
                if developer_instructions is not None
                else ""
            )
        image_options: list[str] = []
        for image_path in image_paths or []:
            image_options.extend(["--image", str(image_path)])
        if not use_output_schema:
            schema_options: list[str] = []
        elif output_schema_path is not None:
            schema_options = ["--output-schema", str(output_schema_path)]
        else:
            schema_options = ["--output-schema", str(CODEX_DECISION_SCHEMA_PATH)]
        instruction_options = (
            []
            if preserve_native_instructions
            else [
                "-c",
                _config_string(
                    "developer_instructions",
                    effective_developer_instructions,
                ),
                "-c",
                "include_permissions_instructions=false",
            ]
        )
        approval_options = (
            []
            if preserve_native_approval_config
            else [
                "-c",
                _config_string("approval_policy", approval_policy),
                *(
                    ["-c", 'approvals_reviewer="auto_review"']
                    if approval_policy == "on-failure"
                    else []
                ),
            ]
        )
        sandbox_options = (
            ["-c", _config_string("sandbox_mode", sandbox_mode)]
            if session_id and sandbox_mode
            else ["--sandbox", sandbox_mode]
            if sandbox_mode
            else []
        )
        common_options = [
            *(
                ["-c", f"project_doc_max_bytes={project_doc_max_bytes}"]
                if project_doc_max_bytes is not None
                else []
            ),
            *sandbox_options,
            *(["--skip-git-repo-check"] if skip_git_repo_check else []),
            "--json",
            # A service turn must end with exactly one typed answer. Plugin
            # hooks in the shared ~/.codex can add a turn after it: the
            # memory-connector Stop hook asks "anything to remember?", the
            # model answers with a second schema-valid result, and that one
            # won (daily-report runs 83977, 83997). The Consumer calls
            # memory_write itself during the turn instead (prompt in
            # consumer_agent.py), so no hook is needed.
            "--disable",
            "hooks",
            *(["--ignore-user-config"] if ignore_user_config else []),
            # Codex always injects its own Skill catalog and has no allow-list;
            # disabling the Skills this run does not need is the only lever, and
            # it matters for quality: over budget Codex truncates the very
            # descriptions the Agent uses to pick a Skill.
            *(["-c", skill_exclusion_override] if skill_exclusion_override else []),
            *(
                []
                if preserve_native_model_config
                else codex_model_config_options(
                    model=model,
                    provider=provider,
                    reasoning_effort=reasoning_effort,
                )
            ),
            *codex_model_provider_settings_options(provider, model_provider_settings),
            *(
                ["-c", _config_string("features.multi_agent", multi_agent)]
                if multi_agent is not None
                else []
            ),
            *(
                ["-c", _config_string("features.apps", apps)]
                if apps is not None
                else []
            ),
            *(
                [
                    "-c",
                    _config_string("shell_environment_policy.inherit", "core"),
                    "-c",
                    _config_string(
                        "shell_environment_policy.ignore_default_excludes",
                        False,
                    ),
                ]
                if shell_environment_policy_core
                else []
            ),
            *approval_options,
            *instruction_options,
        ]
        if session_id:
            return [
                self.codex_bin,
                "--cd",
                str(self.workspace),
                "exec",
                "resume",
                *common_options,
                *(
                    [CODEX_BYPASS_APPROVALS_AND_SANDBOX]
                    if effective_approval_bypass
                    else []
                ),
                *(
                    ["--output-schema", str(output_schema_path)]
                    if use_output_schema and output_schema_path is not None
                    else []
                ),
                *image_options,
                session_id,
                "-",
            ]
        return [
            self.codex_bin,
            "exec",
            *common_options,
            *(
                [CODEX_BYPASS_APPROVALS_AND_SANDBOX]
                if effective_approval_bypass
                else []
            ),
            *schema_options,
            *image_options,
            "--cd",
            str(self.workspace),
            "-",
        ]

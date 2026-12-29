from __future__ import annotations

from enum import StrEnum
from typing import FrozenSet

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class RuntimeKind(StrEnum):
    CODEX_CLI = "codex_cli"
    CLAUDE_CLI = "claude_cli"
    FRIDAY_RUNTIME = "friday_runtime"


class CredentialMode(StrEnum):
    LOCAL_OAUTH = "local_oauth"
    SERVICE_API = "service_api"


class RuntimeFailureClass(StrEnum):
    AUTHENTICATION = "authentication"
    CAPACITY = "capacity"
    TRANSPORT = "transport"
    CAPABILITY = "capability"
    SESSION = "session"
    RESULT = "result"
    PROCESS = "process"
    UNCLASSIFIED = "unclassified"


class RuntimeEventType(StrEnum):
    """Provider-neutral event names accepted by persisted runtime consumers."""

    TURN_STARTED = "turn.started"
    ITEM_STARTED = "item.started"
    ITEM_COMPLETED = "item.completed"
    ITEM_FAILED = "item.failed"
    TURN_COMPLETED = "turn.completed"


class RuntimeRoute(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    runtime_kind: RuntimeKind
    credential_mode: CredentialMode
    model: str
    # Optional per-route override; empty keeps the Codex global default.
    reasoning_effort: str = ""
    # None keeps the CLI home's native desktop connector configuration.
    codex_apps: bool | None = None
    # A service-API route carries its own provider endpoint, so several routes
    # of one kind can point at different providers.
    base_url: str = ""
    # Whether the route's provider serves Codex's automatic reviewer model
    # (`codex-auto-review`). Unset follows the credential mode: the OpenAI-hosted
    # login has it, a provider reached with an API key does not unless the
    # operator says so.
    automatic_review: bool = True

    @model_validator(mode="before")
    @classmethod
    def default_automatic_review(cls, data: object) -> object:
        if isinstance(data, dict) and "automatic_review" not in data:
            mode = data.get("credential_mode")
            data = {
                **data,
                "automatic_review": mode != CredentialMode.SERVICE_API,
            }
        return data

    @field_validator("name", "model")
    @classmethod
    def require_non_empty(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("value must be non-empty")
        return value

    @property
    def is_cli_api_route(self) -> bool:
        """A Codex or Claude CLI route that signs in with its own API key.

        Rules that depend on how a route authenticates follow this kind, not
        the route's name: every such route can be added and renamed.
        """

        return self.credential_mode is CredentialMode.SERVICE_API and self.runtime_kind in {
            RuntimeKind.CODEX_CLI,
            RuntimeKind.CLAUDE_CLI,
        }


class RuntimeFailure(BaseModel):
    model_config = ConfigDict(frozen=True)

    failure_class: RuntimeFailureClass
    code: str
    detail: str
    retryable_on_same_route: bool = False
    failover_permitted: bool = False
    route_pause_required: bool = False


class RuntimeCapabilitySnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    route_name: str
    capabilities: FrozenSet[str] = Field(default_factory=frozenset)
    healthy: bool
    checked_at: str
    expires_at: str
    failure: RuntimeFailure | None = None


class RuntimeRouteSurfaceManifest(BaseModel):
    """Locally reviewed static surfaces, independent of provider health."""

    model_config = ConfigDict(frozen=True)

    route_name: str
    capabilities: frozenset[str] = Field(default_factory=frozenset)


PROBE_VERIFIED_RUNTIME_CAPABILITIES = frozenset(
    {
        "structured_output",
        "local_schema_validation",
    }
)

# Codex CLI and Claude CLI execute on the CEO Agent Service host. These
# capabilities describe that static runtime surface; they are not inferred
# from a provider health probe. Friday Runtime executes behind its HTTP API
# and does not expose this local service surface.
LOCAL_SERVICE_RUNTIME_CAPABILITIES = frozenset(
    {
        "local_process_execution",
        "local_workspace_access",
        "local_service_database_access",
    }
)
ROLE_BOUND_AGENT_TOOLS = "role_bound_agent_tools"
NATIVE_APP_CAPABILITIES = frozenset({"cosens_memory"})


def runtime_route_surface_capabilities(
    route: RuntimeRoute,
) -> frozenset[str]:
    if route.runtime_kind in {RuntimeKind.CODEX_CLI, RuntimeKind.CLAUDE_CLI}:
        capabilities = LOCAL_SERVICE_RUNTIME_CAPABILITIES | {ROLE_BOUND_AGENT_TOOLS}
        if route.codex_apps and route.credential_mode == CredentialMode.LOCAL_OAUTH:
            capabilities |= NATIVE_APP_CAPABILITIES
        return capabilities
    return frozenset()


class RuntimeSelectionRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    required_capabilities: FrozenSet[str] = Field(default_factory=frozenset)

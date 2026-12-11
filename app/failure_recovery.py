"""Recovery decisions from typed failure and current execution facts."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from app.agent_runtime_contracts import RuntimeFailureClass
from app.codex_failure import CODEX_LOGIN_REQUIRED, CODEX_PROVIDER_AUTH_FAILED


class FailureCategory(StrEnum):
    ROUTE = "route"
    CONTRACT = "contract"
    SOURCE = "source"
    EFFECT_UNKNOWN = "effect_unknown"
    BUSINESS = "business"
    BUG = "bug"
    UNCLASSIFIED = "unclassified"


class RecoveryAction(StrEnum):
    RETRY = "retry"
    OPERATOR = "operator"
    STOP = "stop"


@dataclass(frozen=True)
class RecoveryDecision:
    category: FailureCategory
    action: RecoveryAction
    reason: str


def source_read_recovery(
    *, attempts: int, max_attempts: int, login_required: bool = False,
    authorization_required: bool = False,
) -> RecoveryDecision:
    """Decide recovery for a failed source read before planning or dispatch."""
    if login_required or authorization_required:
        reason = "source_login_required" if login_required else "source_authorization_required"
        return RecoveryDecision(FailureCategory.SOURCE, RecoveryAction.OPERATOR, reason)
    if attempts < max_attempts:
        return RecoveryDecision(FailureCategory.SOURCE, RecoveryAction.RETRY, "source_read_retry")
    return RecoveryDecision(FailureCategory.SOURCE, RecoveryAction.STOP, "source_read_retry_exhausted")


_RUNTIME_CLASSES_BY_CODE = {
    CODEX_LOGIN_REQUIRED: RuntimeFailureClass.AUTHENTICATION,
    CODEX_PROVIDER_AUTH_FAILED: RuntimeFailureClass.AUTHENTICATION,
    "claude_credentials_unavailable": RuntimeFailureClass.AUTHENTICATION,
    "claude_authentication_failed": RuntimeFailureClass.AUTHENTICATION,
    "runtime_provider_auth_failed": RuntimeFailureClass.AUTHENTICATION,
}


def runtime_failure_class(
    code: str, declared: RuntimeFailureClass | None = None,
) -> RuntimeFailureClass:
    if declared is not None:
        return declared
    return _RUNTIME_CLASSES_BY_CODE.get(
        code.partition(":")[0].strip(), RuntimeFailureClass.UNCLASSIFIED,
    )


def runtime_failure_category(failure_class: RuntimeFailureClass) -> FailureCategory:
    if failure_class is RuntimeFailureClass.RESULT:
        return FailureCategory.CONTRACT
    if failure_class in {
        RuntimeFailureClass.AUTHENTICATION, RuntimeFailureClass.CAPACITY,
        RuntimeFailureClass.TRANSPORT, RuntimeFailureClass.CAPABILITY,
        RuntimeFailureClass.SESSION,
    }:
        return FailureCategory.ROUTE
    return FailureCategory.UNCLASSIFIED


def is_runtime_authentication_failure(
    code: str, declared: RuntimeFailureClass | None = None,
) -> bool:
    """An authentication failure after route selection cannot be retried as a task."""
    return runtime_failure_class(code, declared) is RuntimeFailureClass.AUTHENTICATION

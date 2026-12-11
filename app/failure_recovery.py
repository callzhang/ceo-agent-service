"""Recovery decisions from typed failure and current execution facts."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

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
    RECORD_EFFECT = "record_effect"
    RESUME_ACTION = "resume_action"
    RECONCILE_EFFECT = "reconcile_effect"
    REFRESH_INPUT = "refresh_input"


@dataclass(frozen=True)
class RecoveryDecision:
    category: FailureCategory
    action: RecoveryAction
    reason: str


def external_effect_recovery(
    outcome: str, *, original_input_valid: bool = True,
) -> RecoveryDecision:
    """Choose the next operation from facts recorded by an action handler."""
    if outcome == "verified":
        return RecoveryDecision(FailureCategory.EFFECT_UNKNOWN, RecoveryAction.RECORD_EFFECT, "")
    if outcome == "confirmed_no_effect":
        if original_input_valid:
            return RecoveryDecision(
                FailureCategory.EFFECT_UNKNOWN, RecoveryAction.RESUME_ACTION, "external_action_no_effect",
            )
        return RecoveryDecision(
            FailureCategory.CONTRACT, RecoveryAction.REFRESH_INPUT, "external_action_input_invalid",
        )
    if outcome == "uncertain":
        return RecoveryDecision(
            FailureCategory.EFFECT_UNKNOWN, RecoveryAction.RECONCILE_EFFECT, "external_action_uncertain",
        )
    if outcome == "business_state_changed":
        return RecoveryDecision(
            FailureCategory.BUSINESS, RecoveryAction.REFRESH_INPUT, "business_state_changed",
        )
    return RecoveryDecision(FailureCategory.UNCLASSIFIED, RecoveryAction.STOP, "external_action_failed")


@dataclass(frozen=True)
class SoftwareDefectEvidence:
    module: str
    function: str
    line: int
    exception_type: str


_SERVICE_SOURCE = Path(__file__).resolve().parent


def software_defect_evidence(exc: Exception | None) -> SoftwareDefectEvidence | None:
    """Recognize an undefined name or local in service-owned Python source."""
    if exc is None or type(exc) not in {NameError, UnboundLocalError}:
        return None
    if type(exc) is NameError and not exc.name:
        return None
    failure = exc.__traceback__
    if failure is None:
        return None
    while failure.tb_next is not None:
        failure = failure.tb_next
    frame = failure.tb_frame
    module = frame.f_globals.get("__name__", "")
    if not isinstance(module, str) or not module.startswith("app."):
        return None
    if not Path(frame.f_code.co_filename).resolve().is_relative_to(_SERVICE_SOURCE):
        return None
    return SoftwareDefectEvidence(
        module, frame.f_code.co_name, failure.tb_lineno, type(exc).__name__,
    )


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

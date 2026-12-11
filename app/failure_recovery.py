"""Recovery decisions from typed failure and current execution facts."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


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

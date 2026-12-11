"""Failures whose cause is outside this service, so nobody here can act on them.

Derek, 2026-09-25: a task that fails because a third party's page rejected
the request stays ``failed`` (History keeps it), but it is not an Attention
item: there is nothing to fix on our side, and rerunning reads the same page.

This is a list in code, not a column: the category of an unsubscribe browser
failure is already a fixed enum recorded in the task's error text
(``email_unsubscribe_browser_failed: category=<name>``), and which categories
count as external can be revised here without a data change.
"""

from __future__ import annotations

from app.email_unsubscribe import UnsubscribeBrowserFailure

# The page or the network answered badly, or did not answer. Categories that
# describe our own browser, session or model (runtime_unavailable,
# session_*_rejected, state_readback_failed, ...) are deliberately absent.
EXTERNAL_UNSUBSCRIBE_CATEGORIES = (
    UnsubscribeBrowserFailure.FORM_RESPONSE_REJECTED,
    UnsubscribeBrowserFailure.ONE_CLICK_RESPONSE_REJECTED,
    UnsubscribeBrowserFailure.OPERATION_FAILED,
    UnsubscribeBrowserFailure.OPERATION_TIMEOUT,
    UnsubscribeBrowserFailure.NAVIGATION_TARGET_INVALID,
    UnsubscribeBrowserFailure.CONTROL_UNAVAILABLE,
)

# Each persisted code can stand alone. Additional detail must follow the
# delimiter used by its writer. Historical browser records use the same enum.
_EXTERNAL_ERROR_FORMS = (
    *(
        (f"{code}: category={category.value}", ";")
        for code in ("email_unsubscribe_browser_failed", "failed_browser")
        for category in EXTERNAL_UNSUBSCRIBE_CATEGORIES
    ),
    ("email_unsubscribe_browser_timeout", ";operation="),
    ("unsubscribe_operation_rejected:TimeoutError", ";operation="),
    ("email_provider_transient", ":"),
    ("email_unsubscribe_external_dependency_unavailable", ":"),
    ("okr_headless_session_expired", ":"),
    ("okr_authorization_required", ":"),
)
_ERROR_WHITESPACE = " \t\n\r\v\f"


def is_external_task_error(error: str | None) -> bool:
    """Return whether the persisted error names a registered external failure."""
    value = (error or "").strip(_ERROR_WHITESPACE)
    return any(value == code or value.startswith(code + delimiter)
               for code, delimiter in _EXTERNAL_ERROR_FORMS)


def external_task_error_sql(column: str = "reply_tasks.error") -> str:
    """Compile the same exact codes and delimiters for an SQL projection."""
    value = f"trim(coalesce({column}, ''), char(9,10,11,12,13,32))"

    def literal(text: str) -> str:
        return "'" + text.replace("'", "''") + "'"

    exact = ", ".join(literal(code) for code, _ in _EXTERNAL_ERROR_FORMS)
    detailed = " or ".join(
        f"instr({value}, {literal(code + delimiter)}) = 1"
        for code, delimiter in _EXTERNAL_ERROR_FORMS
    )
    return f"({value} in ({exact}) or {detailed})"

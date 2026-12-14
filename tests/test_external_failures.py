import sqlite3

import pytest

from app.email_unsubscribe import UnsubscribeBrowserFailure
from app.external_failures import (
    EXTERNAL_UNSUBSCRIBE_CATEGORIES,
    external_task_error_sql,
    is_external_task_error,
)


@pytest.mark.parametrize("category", EXTERNAL_UNSUBSCRIBE_CATEGORIES)
def test_detailed_external_unsubscribe_failure_stays_out_of_internal_attention(
    category,
):
    error = (
        "email_unsubscribe_browser_failed: "
        f"category={category.value};detail=provider connection reset;"
        "operation=open_entry"
    )

    assert is_external_task_error(error)

    db = sqlite3.connect(":memory:")
    db.execute("create table reply_tasks (error text)")
    db.execute("insert into reply_tasks values (?)", (error,))
    assert db.execute(
        f"select {external_task_error_sql()} from reply_tasks"
    ).fetchone()[0]


def test_detailed_internal_unsubscribe_failure_stays_in_internal_attention():
    error = (
        "email_unsubscribe_browser_failed: "
        f"category={UnsubscribeBrowserFailure.RUNTIME_UNAVAILABLE.value};"
        "detail=browser runtime missing;operation=open_entry"
    )

    assert not is_external_task_error(error)

    db = sqlite3.connect(":memory:")
    db.execute("create table reply_tasks (error text)")
    db.execute("insert into reply_tasks values (?)", (error,))
    assert not db.execute(
        f"select {external_task_error_sql()} from reply_tasks"
    ).fetchone()[0]


def test_external_unsubscribe_dependency_failure_stays_out_of_internal_attention():
    error = "email_unsubscribe_external_dependency_unavailable:2"

    assert is_external_task_error(error)

    db = sqlite3.connect(":memory:")
    db.execute("create table reply_tasks (error text)")
    db.execute("insert into reply_tasks values (?)", (error,))
    assert db.execute(
        f"select {external_task_error_sql()} from reply_tasks"
    ).fetchone()[0]


@pytest.mark.parametrize(
    "error",
    (
        "email_provider_transient:TimeoutError:4",
        "email_provider_transient:EmailSourceMessageMissing",
    ),
)
def test_terminal_provider_read_failure_is_classified_as_external(error):

    assert is_external_task_error(error)

    db = sqlite3.connect(":memory:")
    db.execute("create table reply_tasks (error text)")
    db.execute("insert into reply_tasks values (?)", (error,))
    assert db.execute(
        f"select {external_task_error_sql()} from reply_tasks"
    ).fetchone()[0]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (None, False),
        ("", False),
        ("email_provider_transient", True),
        ("email_provider_transient:ConnectionResetError", True),
        ("\t email_provider_transient:ConnectionResetError \n", True),
        ("email_provider_transient_internal_bug", False),
        ("emailXproviderXtransient:ConnectionResetError", False),
        ("EMAIL_PROVIDER_TRANSIENT:ConnectionResetError", False),
        ("failed_browser: category=operation_timeout;operation=open_entry", True),
        ("failed_browser: category=operation_timeout_extra", False),
        ("failed_browser: category=one_click_response_rejected;operation=post_one_click", False),
        ("email_unsubscribe_browser_failed: category=one_click_unverified;operation=post_one_click", False),
        ("unsubscribe_operation_rejected:TimeoutError;operation=open_entry", True),
    ],
)
def test_external_failure_code_has_exact_boundaries_in_python_and_sql(error, expected):
    assert is_external_task_error(error) is expected
    with sqlite3.connect(":memory:") as db:
        db.execute("create table reply_tasks (error text)")
        db.execute("insert into reply_tasks values (?)", (error,))
        assert db.execute(f"select {external_task_error_sql()} from reply_tasks").fetchone()[0] == int(expected)


@pytest.mark.parametrize(
    "outcome,valid,action,reason",
    [
        ("verified", False, "record_effect", ""),
        ("confirmed_no_effect", True, "resume_action", "external_action_no_effect"),
        ("confirmed_no_effect", False, "refresh_input", "external_action_input_invalid"),
        ("uncertain", True, "reconcile_effect", "external_action_uncertain"),
        ("business_state_changed", True, "refresh_input", "business_state_changed"),
        ("unrecognized_provider_result", True, "stop", "external_action_failed"),
    ],
)
def test_known_effect_evidence_drives_recovery_without_inference(outcome, valid, action, reason):
    from app.failure_recovery import external_effect_recovery

    result = external_effect_recovery(outcome, original_input_valid=valid)
    assert result.action.value == action
    assert result.reason == reason

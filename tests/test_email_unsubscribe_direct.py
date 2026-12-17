"""The one-call unsubscribe path: open, operate, and bring back evidence."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.action_storage import update_action, update_email_action
from app.state_definitions import state_projection
from app.email_classifier_contracts import (
    EmailAction,
    EmailCategory,
    EmailClassification,
    EmailClassificationStatus,
    build_versioned_email_action_plan,
)
from app.email_imap_readonly import EmailSourceMessageMissing
from app.email_store import (
    EMAIL_UNSUBSCRIBE_EFFECT_SQL,
    EMAIL_UNSUBSCRIBE_RECEIPT_LOCATOR_SQL,
    EMAIL_UNSUBSCRIBE_STEP_SQL,
    EmailStore,
    email_action_identity,
)
from app.email_task_adapter import email_conversation_id
from app.email_unsubscribe import (
    EmailUnsubscribeEffect,
    UnsubscribeBrowserError,
    UnsubscribeBrowserFailure,
    UnsubscribeDiscoveredControl,
    UnsubscribeObservation,
    UnsubscribeOperationKind,
    UnsubscribeOutcome,
    UnsubscribePageJudgement,
    UnsubscribePageState,
    UnsubscribeTerminalReceipt,
    TRANSIENT_BROWSER_UNSUBSCRIBE_RETRIES,
    extract_unsubscribe_entries,
)
from app.email_unsubscribe_direct import (
    MAX_DIRECT_UNSUBSCRIBE_CONTROLS,
    DirectEmailUnsubscribeOperation,
    opening_operation,
    run_direct_unsubscribe,
    run_unsubscribe_in_dedicated_profile,
)
from app.store import AutoReplyStore

PRIVATE_URL = "https://news.example.com/unsubscribe?token=private-token"
ACCOUNT_ID = "account-primary"
MESSAGE_IDENTITY = "account-primary:message-id:<mail-77@example.com>"
THREAD_IDENTITY = "thread-77"
CLASSIFICATION_ID = 77
PLAN = build_versioned_email_action_plan(
    action_plan_version=1,
    classification_id=CLASSIFICATION_ID,
    account_id=ACCOUNT_ID,
    category=EmailCategory.JUNK,
    classification_source="user",
    confidence=1.0,
    model_id="email-model:test-direct",
    config_version="email-config:test-direct",
    actions=(EmailAction.UNSUBSCRIBE,),
    action_parameters={},
    created_at=datetime(2026, 9, 11, 8, 0, tzinfo=timezone.utc),
)
ACTION_IDENTITY = email_action_identity(
    account_id=ACCOUNT_ID,
    stable_message_identity=MESSAGE_IDENTITY,
    action_type=EmailAction.UNSUBSCRIBE,
    action_plan_version=PLAN.action_plan_version,
)
ENTRY = extract_unsubscribe_entries(list_unsubscribe=f"<{PRIVATE_URL}>")[0]


def _effect() -> EmailUnsubscribeEffect:
    return EmailUnsubscribeEffect(
        action_identity=ACTION_IDENTITY,
        action_plan_id=PLAN.action_plan_id,
        action_plan_version=PLAN.action_plan_version,
        classification_id=CLASSIFICATION_ID,
        account_id=ACCOUNT_ID,
        stable_message_identity=MESSAGE_IDENTITY,
        thread_identity=THREAD_IDENTITY,
        entry_reference=ENTRY.reference,
        operations=(opening_operation(ENTRY, one_click_verified=False),),
    )


def _control(kind: str, intent: str, reference: str) -> UnsubscribeDiscoveredControl:
    return UnsubscribeDiscoveredControl(reference=reference, kind=kind, intent=intent)


def _action_required(
    *controls: UnsubscribeDiscoveredControl,
    text: str = "Are you sure?",
) -> UnsubscribeObservation:
    return UnsubscribeObservation(
        state=UnsubscribePageState.ACTION_REQUIRED,
        state_reference="state-action-required",
        controls=tuple(controls),
        visible_text=text,
    )


def _terminal(
    effect: EmailUnsubscribeEffect,
    state: UnsubscribePageState,
    text: str,
) -> UnsubscribeObservation:
    return UnsubscribeObservation(
        state=state,
        state_reference=f"state-{state.value}",
        receipt=UnsubscribeTerminalReceipt(
            receipt_id=f"unsubscribe-receipt:{effect.effect_digest[:24]}:{state.value}",
            evidence="terminal-page",
            entry_reference=effect.entry_reference,
            effect_digest=effect.effect_digest,
        ),
        visible_text=text,
    )


class ScriptedBrowser:
    """Return one prepared observation per operation, recording the calls."""

    def __init__(self, observations: list[object]) -> None:
        self.observations = list(observations)
        self.calls: list[tuple[str, str]] = []

    def prepare_form_recipient(self, control_reference):
        return control_reference

    def execute_operation(self, effect, private_url, operation):
        del effect, private_url
        self.calls.append((operation.kind.value, operation.target_reference))
        if not self.observations:
            raise AssertionError("browser was driven past its script")
        nxt = self.observations.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def test_a_page_that_is_already_terminal_needs_one_operation() -> None:
    effect = _effect()
    browser = ScriptedBrowser(
        [_terminal(effect, UnsubscribePageState.DONE, "You've unsubscribed.")]
    )

    result = run_direct_unsubscribe(browser, effect, ENTRY)

    assert result.outcome is UnsubscribeOutcome.DONE
    assert browser.calls == [("open_entry", ENTRY.reference)]
    assert "unsubscribed" in result.result_text
    assert result.receipt is not None


def test_a_confirmation_button_is_operated_without_another_agent_turn() -> None:
    effect = _effect()
    browser = ScriptedBrowser(
        [
            _action_required(_control("button", "unsubscribe", "control-confirm")),
            _terminal(effect, UnsubscribePageState.DONE, "You are unsubscribed."),
        ]
    )

    result = run_direct_unsubscribe(browser, effect, ENTRY)

    assert result.outcome is UnsubscribeOutcome.DONE
    assert browser.calls == [
        ("open_entry", ENTRY.reference),
        ("click_confirmation", "control-confirm"),
    ]
    # Both pages are in the journal, so the operation is reviewable end to end.
    assert [step.operation for step in result.journal] == ["open_entry", "click_confirmation"]


def test_the_control_that_says_what_it_does_is_preferred() -> None:
    effect = _effect()
    browser = ScriptedBrowser(
        [
            _action_required(
                _control("link", "continue", "control-cookie-banner"),
                _control("link", "unsubscribe", "control-real"),
            ),
            _terminal(effect, UnsubscribePageState.DONE, "Unsubscribed."),
        ]
    )

    run_direct_unsubscribe(browser, effect, ENTRY)

    assert browser.calls[1] == ("click_confirmation", "control-real")


def test_a_page_offering_nothing_operable_is_a_skip_that_keeps_its_text() -> None:
    effect = _effect()
    # A control this service does not drive: the page was read, and there is
    # still nothing here to click.
    browser = ScriptedBrowser(
        [
            _action_required(
                _control("confirmation_email", "confirm", "control-mail-me"),
                text="Thanks for reading.",
            )
        ]
    )

    result = run_direct_unsubscribe(browser, effect, ENTRY)

    assert result.outcome is UnsubscribeOutcome.SKIPPED_NO_RELIABLE_ENTRY
    assert result.disposition.retryable is False
    # A skip that records nothing cannot be reviewed later.
    assert "Thanks for reading." in result.result_text
    assert result.receipt is not None


def test_a_page_asking_for_a_person_skips_instead_of_clicking() -> None:
    effect = _effect()
    browser = ScriptedBrowser(
        [_action_required(_control("credential_handoff", "continue", "control-login"))]
    )

    result = run_direct_unsubscribe(browser, effect, ENTRY)

    assert result.outcome is UnsubscribeOutcome.SKIPPED_LOGIN_REQUIRED
    assert browser.calls == [("open_entry", ENTRY.reference)]


def test_a_captcha_is_a_terminal_skip() -> None:
    effect = _effect()
    browser = ScriptedBrowser(
        [_action_required(_control("captcha_handoff", "continue", "control-captcha"))]
    )

    result = run_direct_unsubscribe(browser, effect, ENTRY)

    assert result.outcome is UnsubscribeOutcome.SKIPPED_CAPTCHA


def test_a_page_that_never_settles_is_bounded() -> None:
    effect = _effect()
    # Every page offers one more fresh control, forever.
    observations = [
        _action_required(_control("link", "continue", f"control-{index}"))
        for index in range(MAX_DIRECT_UNSUBSCRIBE_CONTROLS + 5)
    ]
    browser = ScriptedBrowser(observations)

    result = run_direct_unsubscribe(browser, effect, ENTRY)

    assert result.outcome is UnsubscribeOutcome.SKIPPED_NO_RELIABLE_ENTRY
    assert len(browser.calls) == MAX_DIRECT_UNSUBSCRIBE_CONTROLS + 1


def test_the_same_control_is_never_operated_twice() -> None:
    effect = _effect()
    browser = ScriptedBrowser(
        [
            _action_required(_control("link", "unsubscribe", "control-loop")),
            _action_required(_control("link", "unsubscribe", "control-loop")),
        ]
    )

    result = run_direct_unsubscribe(browser, effect, ENTRY)

    assert result.outcome is UnsubscribeOutcome.SKIPPED_NO_RELIABLE_ENTRY
    assert browser.calls == [
        ("open_entry", ENTRY.reference),
        ("click_confirmation", "control-loop"),
    ]


def test_a_page_this_service_will_not_operate_is_not_retried() -> None:
    effect = _effect()
    browser = ScriptedBrowser(
        [
            UnsubscribeBrowserError(
                UnsubscribeBrowserFailure.PAGE_CONTROLS_UNMODELLED,
                "unsubscribe page state is unknown",
                observation={"text_preview": "Manage preferences in your account"},
            )
        ]
    )

    result = run_direct_unsubscribe(browser, effect, ENTRY)

    assert result.outcome is UnsubscribeOutcome.SKIPPED_NO_RELIABLE_ENTRY
    assert result.disposition.retryable is False


def test_a_browser_fault_stays_a_retryable_failure_with_its_observation() -> None:
    effect = _effect()
    browser = ScriptedBrowser(
        [
            UnsubscribeBrowserError(
                UnsubscribeBrowserFailure.OPERATION_TIMEOUT,
                "browser operation timed out",
            )
        ]
    )

    result = run_direct_unsubscribe(browser, effect, ENTRY)

    assert result.outcome is UnsubscribeOutcome.FAILED_BROWSER
    assert result.receipt is None
    assert result.error_code


def test_a_verified_one_click_header_posts_instead_of_opening_a_page() -> None:
    from dataclasses import replace

    from app.email_unsubscribe import UnsubscribeEntrySource

    entry = replace(ENTRY, source=UnsubscribeEntrySource.HEADER_ONE_CLICK_HTTPS)

    operation = opening_operation(entry, one_click_verified=True)

    assert operation.kind is UnsubscribeOperationKind.POST_ONE_CLICK
    assert (
        opening_operation(entry, one_click_verified=False).kind
        is UnsubscribeOperationKind.OPEN_ENTRY
    )



@pytest.mark.parametrize("http_status, body", [
    (200, f"Preference disabled for this publication. {PRIVATE_URL}".encode()),
    (204, b""),
    (202, b""),
    (200, b"{}"),
    (200, b" [] \n"),
])
def test_verified_email_posts_once_and_persists_without_opening_ego(tmp_path, monkeypatch, http_status, body):
    from dataclasses import replace

    from app import email_ego_page, email_unsubscribe
    from app.email_browser_profile import EmailBrowserProfile
    from app.email_unsubscribe import UnsubscribeEntrySource
    from app.email_unsubscribe_direct import run_unsubscribe_in_dedicated_profile

    operation, task, email_store, _browser = _operation(tmp_path, [])
    verified = replace(ENTRY, source=UnsubscribeEntrySource.HEADER_ONE_CLICK_HTTPS)
    operation.resolve_entries = lambda _locator, _reference: (verified,)
    profile = EmailBrowserProfile(tmp_path / "runtime")
    sent = []

    class Response:
        status = http_status

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, _limit):
            return body

    class Provider:
        def open(self, request, *, timeout):
            assert request.full_url == PRIVATE_URL
            assert request.get_method() == "POST"
            assert request.data == b"List-Unsubscribe=One-Click"
            assert not request.has_header("Cookie")
            assert not request.has_header("Authorization")
            sent.append(request)
            return Response()

    def unexpected_browser(*_args, **_kwargs):
        pytest.fail("a verified one-click request does not need Ego Lite")

    monkeypatch.setattr(email_ego_page, "open_ego_unsubscribe_session", unexpected_browser)
    monkeypatch.setattr(email_unsubscribe, "build_opener", lambda *handlers: Provider())
    judged = []

    def judge(action_identity, host, text, controls, *, http_status):
        judged.append((action_identity, http_status))
        assert host == "news.example.com"
        assert PRIVATE_URL not in text
        assert controls == ()
        return UnsubscribePageJudgement(UnsubscribePageState.DONE, text or f"HTTP status: {http_status}")

    operation.run_effect = lambda effect, entry, **kwargs: run_unsubscribe_in_dedicated_profile(
        effect, entry, profile=profile, ego_window=True, page_judge=judge, **kwargs,
    )

    assert operation.execute(task.id)["status"] == "done"
    assert operation.execute(task.id)["status"] == "done"
    assert len(sent) == 1
    receipt = email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY)
    assert receipt is not None and receipt["outcome"] == "done"
    # An empty 2xx answer is the provider accepting the POST; nothing to judge.
    assert judged == ([(ACTION_IDENTITY, http_status)] if body.strip() not in {b"", b"{}", b"[]"} else [])
    assert f"HTTP status: {http_status}" in receipt["result_text"]
    assert PRIVATE_URL not in receipt["result_text"]


@pytest.mark.parametrize(
    ("http_status", "response", "failure_category"),
    [(200, b"Thank you.", "one_click_unverified"),
     (202, b"You've unsubscribed.", "one_click_unverified"),
     (200, b'{"status": "pending"}', "one_click_unverified"),
     (200, None, "one_click_response_rejected")],
)
def test_uncertain_one_click_post_is_never_resent(tmp_path, monkeypatch, http_status, response, failure_category):
    from app import email_unsubscribe
    from app.email_browser_profile import EmailBrowserProfile
    from app.email_unsubscribe import UnsubscribeEntrySource
    from app.email_unsubscribe_direct import run_unsubscribe_in_dedicated_profile

    operation, task, email_store, _browser = _operation(tmp_path, [])
    verified = replace(ENTRY, source=UnsubscribeEntrySource.HEADER_ONE_CLICK_HTTPS)
    operation.resolve_entries = lambda _locator, _reference: (verified,)
    profile = EmailBrowserProfile(tmp_path / "runtime")
    sent = []

    class Response:
        status = http_status

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, _limit):
            if response is None:
                raise TimeoutError("connection lost while reading provider response")
            return response

    class Provider:
        def open(self, request, *, timeout):
            assert request.get_method() == "POST"
            sent.append(request)
            return Response()

    monkeypatch.setattr(email_unsubscribe, "build_opener", lambda *handlers: Provider())
    judged = []

    def judge(_action_identity, _host, text, _controls, *, http_status):
        judged.append(http_status)
        return UnsubscribePageJudgement(None, text)

    operation.run_effect = lambda effect, entry, **kwargs: run_unsubscribe_in_dedicated_profile(
        effect, entry, profile=profile, page_judge=judge, **kwargs,
    )

    first = operation.execute(task.id)
    second = operation.execute(task.id)

    assert first["status"] == second["status"] == "failed"
    assert first["error"]["code"] == second["error"]["code"] == "email_unsubscribe_outcome_unresolved"
    assert first["error"]["source_code"] == failure_category
    assert first["error"]["retryable"] is second["error"]["retryable"] is False
    assert "operation=post_one_click" in first["evidence"]
    assert len(sent) == 1
    assert judged == ([http_status] if response is not None else [])
    if response is not None:
        assert f"HTTP status: {http_status}" in first["result_text"]
    assert email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY) is None


def _seed(path: Path) -> EmailStore:
    store = EmailStore(path)
    store.create_account(
        {
            "account_id": ACCOUNT_ID,
            "display_name": "Primary",
            "email_address": "derek@example.com",
            "imap_host": "imap.example.com",
            "imap_port": 993,
            "imap_tls": True,
            "imap_username": "derek@example.com",
            "imap_secret_reference": "keychain://imap-test",
            "smtp_host": "smtp.example.com",
            "smtp_port": 465,
            "smtp_tls": True,
            "smtp_username": "derek@example.com",
            "smtp_secret_reference": "keychain://smtp-test",
            "enabled": True,
            "scan_folders": ["INBOX"],
            "scan_interval_seconds": 60,
        }
    )
    store.upsert_classification(
        EmailClassification.model_validate(
            {
                "classification_id": CLASSIFICATION_ID,
                "stable_message_identity": MESSAGE_IDENTITY,
                "provider_locator": {
                    "account_id": ACCOUNT_ID,
                    "folder": "INBOX",
                    "uidvalidity": 42,
                    "uid": 77,
                    "rfc_message_id": "<mail-77@example.com>",
                    "thread_id": THREAD_IDENTITY,
                },
                "category": EmailCategory.JUNK,
                "confidence": 1.0,
                "margin": 1.0,
                "probabilities": {"junk": 1.0},
                "model_id": PLAN.model_id,
                "config_version": PLAN.config_version,
                "status": EmailClassificationStatus.PROCESSED,
                "classification_source": "user",
                "action_plan": PLAN,
            }
        ),
        sender="sender@example.com",
        subject="Newsletter",
        model_text="__subject__newsletter",
        received_at="2026-09-11T08:00:00+00:00",
    )
    return store


def _payload() -> dict[str, object]:
    return {
        "schema": "email_agent_action.v1",
        "lifecycle_version": "email_unsubscribe_audited_v2",
        "action_type": "unsubscribe",
        "action_identity": ACTION_IDENTITY,
        "action_plan_id": PLAN.action_plan_id,
        "action_plan_version": PLAN.action_plan_version,
        "classification_id": CLASSIFICATION_ID,
        "account_id": ACCOUNT_ID,
        "stable_message_identity": MESSAGE_IDENTITY,
        "thread_identity": THREAD_IDENTITY,
        "unsubscribe_entries": [
            {
                "index": ENTRY.index,
                "source": "header_https",
                "digest": ENTRY.reference.removeprefix("unsubscribe-entry:"),
                "reference": ENTRY.reference,
            }
        ],
        "unsubscribe_authentication": None,
    }


def _operation(tmp_path: Path, observations: list[object]):
    path = tmp_path / "direct-unsubscribe.sqlite3"
    email_store = _seed(path)
    task_store = AutoReplyStore(path)
    task = task_store.ensure_reply_task(
        channel="email",
        conversation_id=email_conversation_id(ACCOUNT_ID, THREAD_IDENTITY),
        conversation_title="Email unsubscribe",
        single_chat=False,
        trigger_message_id=ACTION_IDENTITY,
        trigger_create_time="2026-09-11T08:00:00+00:00",
        trigger_sender="sender@example.com",
        trigger_text="Immutable ActionPlan authorizes unsubscribe.",
        trigger_message_json=json.dumps(_payload(), sort_keys=True),
        execution_generation="generation-direct-1",
    )
    task = task_store.claim_reply_task(task.id)
    assert task is not None
    browser = ScriptedBrowser(observations)

    def resolve_entries(locator, expected_reference, *_args, **_kwargs):
        del locator, expected_reference
        return (ENTRY,)

    def run_effect(effect, entry, *, one_click_verified, executed=None, persist_result=None, start_execution=None):
        if start_execution is not None:
            start_execution()
        result = run_direct_unsubscribe(
            browser,
            effect,
            entry,
            one_click_verified=one_click_verified,
            executed=executed,
        )
        if persist_result is not None:
            persist_result(result)
        return result

    operation = DirectEmailUnsubscribeOperation(
        task_store=task_store,
        email_store=email_store,
        resolve_entries=resolve_entries,
        run_effect=run_effect,
    )
    return operation, task, email_store, browser


def test_one_call_unsubscribes_and_persists_the_receipt(tmp_path: Path) -> None:
    effect = _effect()
    operation, task, email_store, browser = _operation(
        tmp_path,
        [_terminal(effect, UnsubscribePageState.DONE, "You have unsubscribed.")],
    )

    result = operation.execute(task.id)

    assert result["status"] == "done"
    assert result["outcome"] == "done"
    assert "unsubscribed" in result["result_text"]
    receipt = email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY)
    assert receipt is not None and receipt["outcome"] == "done"
    assert len(browser.calls) == 1


def test_retryable_external_browser_failure_allows_only_the_same_bounded_retry(
    tmp_path: Path,
) -> None:
    effect = _effect()
    operation, task, email_store, browser = _operation(
        tmp_path,
        [
            UnsubscribeBrowserError(
                UnsubscribeBrowserFailure.OPERATION_TIMEOUT,
                "provider navigation timed out",
            ),
            _terminal(effect, UnsubscribePageState.DONE, "You have unsubscribed."),
        ],
    )

    first = operation.execute(task.id)

    assert first["status"] == "failed"
    assert first["error"]["retryable"] is True
    assert email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY) is None
    with sqlite3.connect(email_store.path) as db:
        marker = json.loads(
            db.execute(
                f"select value from ({state_projection('service_state')}) where key=?",
                (f"email_unsubscribe_execution_pending:v1:{ACTION_IDENTITY}",),
            ).fetchone()[0]
        )
    assert marker["state"] == "retryable"
    assert marker["error_code"] == "email_unsubscribe_browser_timeout"

    second = operation.execute(task.id)

    assert second["status"] == "done"
    assert email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY)["outcome"] == "done"
    assert len(browser.calls) == 2


def test_typed_retryable_marker_rebinds_to_new_task_generation_for_same_input(
    tmp_path: Path,
) -> None:
    effect = _effect()
    operation, task, email_store, browser = _operation(
        tmp_path,
        [
            UnsubscribeBrowserError(
                UnsubscribeBrowserFailure.OPERATION_TIMEOUT,
                "provider navigation timed out",
            ),
            _terminal(effect, UnsubscribePageState.DONE, "You have unsubscribed."),
        ],
    )

    first = operation.execute(task.id)
    assert first["error"]["retryable"] is True
    operation.task_store.fail_reply_task(
        task.id,
        first["error"]["code"],
        expected_execution_generation=task.execution_generation,
    )
    with sqlite3.connect(email_store.path) as db:
        marker = json.loads(
            db.execute(
                f"select value from ({state_projection('service_state')}) where key=?",
                (f"email_unsubscribe_execution_pending:v1:{ACTION_IDENTITY}",),
            ).fetchone()[0]
        )
        assert marker["state"] == "retryable"
        db.execute(
            "update tasks set status='processing', execution_generation=?, "
            "input_version=input_version+1, error='' where id=?",
            ("generation-direct-2", task.id),
        )

    current = operation.task_store.get_reply_task(task.id)
    assert current is not None
    assert current.execution_generation == "generation-direct-2"
    assert current.input_version == task.input_version + 1

    second = operation.execute(task.id)

    assert second["status"] == "done"
    receipt = email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY)
    assert receipt is not None and receipt["outcome"] == "done"
    assert len(browser.calls) == 2


def test_unclassified_pending_execution_marker_is_still_fenced(tmp_path: Path) -> None:
    from hashlib import sha256

    operation, task, email_store, browser = _operation(
        tmp_path,
        [_terminal(_effect(), UnsubscribePageState.DONE, "You have unsubscribed.")],
    )
    operation.task_store.begin_direct_email_unsubscribe_execution(
        task_id=task.id,
        action_identity=ACTION_IDENTITY,
        execution_generation=task.execution_generation,
        input_version=task.input_version,
        input_digest=sha256(task.trigger_message_json.encode("utf-8")).hexdigest(),
    )
    with sqlite3.connect(email_store.path) as db:
        marker_before = db.execute(
            f"select value from ({state_projection('service_state')}) where key=?",
            (f"email_unsubscribe_execution_pending:v1:{ACTION_IDENTITY}",),
        ).fetchone()[0]

    result = operation.execute(task.id)

    assert result["status"] == "failed"
    assert result["error"]["code"] == "email_unsubscribe_outcome_unresolved"
    assert result["error"]["retryable"] is False
    assert "requires reconciliation" in result["summary"]
    assert browser.calls == []
    assert email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY) is None
    with sqlite3.connect(email_store.path) as db:
        marker_after = db.execute(
            f"select value from ({state_projection('service_state')}) where key=?",
            (f"email_unsubscribe_execution_pending:v1:{ACTION_IDENTITY}",),
        ).fetchone()[0]
    assert marker_after == marker_before


def test_retryable_external_failures_cannot_exceed_the_worker_retry_budget(
    tmp_path: Path,
) -> None:
    operation, task, email_store, browser = _operation(
        tmp_path,
        [
            UnsubscribeBrowserError(
                UnsubscribeBrowserFailure.OPERATION_TIMEOUT,
                "provider navigation timed out",
            )
            for _ in range(5)
        ],
    )

    for attempt in range(4):
        result = operation.execute(task.id)
        assert result["status"] == "failed"
        assert result["error"]["retryable"] is True
        with sqlite3.connect(email_store.path) as db:
            marker = json.loads(
                db.execute(
                    f"select value from ({state_projection('service_state')}) where key=?",
                    (f"email_unsubscribe_execution_pending:v1:{ACTION_IDENTITY}",),
                ).fetchone()[0]
            )
        assert marker["retry_count"] == attempt + 1

    exhausted = operation.execute(task.id)

    assert exhausted["status"] == "failed"
    assert exhausted["error"]["retryable"] is False
    assert exhausted["error"]["code"] == "email_unsubscribe_outcome_unresolved"
    assert "budget exhausted" in exhausted["summary"]
    assert len(browser.calls) == TRANSIENT_BROWSER_UNSUBSCRIBE_RETRIES + 1
    assert email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY) is None


def test_source_message_unavailable_is_not_retryable(tmp_path: Path) -> None:
    operation, task, _email_store, _browser = _operation(tmp_path, [])
    operation.resolve_entries = lambda *_args, **_kwargs: (
        (_ for _ in ()).throw(ValueError("email unsubscribe source message is unavailable"))
    )

    result = operation.execute(task.id)

    assert result["status"] == "failed"
    assert result["error"]["code"] == "unsubscribe_operation_rejected:ValueError"
    assert result["error"]["retryable"] is False


def test_exact_source_absence_uses_bounded_retry_before_any_effect(tmp_path: Path) -> None:
    operation, task, email_store, browser = _operation(tmp_path, [])

    def missing_exact_source(*_args, **_kwargs):
        raise EmailSourceMessageMissing("email source Message-ID is missing")

    operation.resolve_entries = missing_exact_source

    result = operation.execute(task.id)

    assert result["status"] == "failed"
    assert result["error"]["code"] == "email_unsubscribe_external_dependency_unavailable"
    assert result["error"]["retryable"] is True
    assert browser.calls == []
    assert email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY) is None
    with sqlite3.connect(email_store.path) as db:
        marker = db.execute(
            f"select value from ({state_projection('service_state')}) where key=?",
            (f"email_unsubscribe_execution_pending:v1:{ACTION_IDENTITY}",),
        ).fetchone()
    assert marker is None


def test_transient_source_provider_timeout_is_retryable_before_execution_marker(
    tmp_path: Path,
) -> None:
    operation, task, email_store, browser = _operation(tmp_path, [])

    def timeout_before_execution(*_args, **_kwargs):
        raise TimeoutError("provider read timed out")

    operation.resolve_entries = timeout_before_execution

    result = operation.execute(task.id)

    assert result["status"] == "failed"
    assert result["error"]["code"] == "email_unsubscribe_external_dependency_unavailable"
    assert result["error"]["retryable"] is True
    assert browser.calls == []
    assert email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY) is None
    with sqlite3.connect(email_store.path) as db:
        marker = db.execute(
            f"select value from ({state_projection('service_state')}) where key=?",
            (f"email_unsubscribe_execution_pending:v1:{ACTION_IDENTITY}",),
        ).fetchone()
    assert marker is None


def test_the_receipt_records_the_entry_this_call_opened(tmp_path: Path) -> None:
    effect = _effect()
    operation, task, email_store, _browser = _operation(
        tmp_path,
        [_terminal(effect, UnsubscribePageState.DONE, "You have unsubscribed.")],
    )

    operation.execute(task.id)

    receipt = email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY)
    assert receipt is not None
    # This is the tool the Audit turn actually calls, so a receipt written here
    # is the only one most unsubscribes ever get: recording the URL on the
    # other lifecycle alone left every real receipt without one.
    assert receipt["entry_url"] == PRIVATE_URL


def test_an_old_receipt_gets_its_address_back_from_the_link_it_was_earned_against(
    tmp_path: Path,
) -> None:
    effect = _effect()
    operation, task, email_store, _browser = _operation(
        tmp_path,
        [_terminal(effect, UnsubscribePageState.DONE, "You have unsubscribed.")],
    )
    operation.execute(task.id)
    with email_store._connect() as db:
        rows = db.execute(
            f"select rowid from ({EMAIL_UNSUBSCRIBE_RECEIPT_LOCATOR_SQL}) where action_identity=?",
            (ACTION_IDENTITY,),
        ).fetchall()
        for (source_rowid,) in rows:
            update_email_action(
                db, "email_unsubscribe_receipts", source_rowid, {"entry_url": ""}
            )

    assert email_store.backfill_email_unsubscribe_entry_url(ACTION_IDENTITY, PRIVATE_URL)
    receipt = email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY)
    assert receipt is not None and receipt["entry_url"] == PRIVATE_URL
    # An address already on the receipt is never replaced.
    assert not email_store.backfill_email_unsubscribe_entry_url(
        ACTION_IDENTITY, PRIVATE_URL
    )


def test_a_second_call_returns_the_receipt_instead_of_unsubscribing_again(
    tmp_path: Path,
) -> None:
    effect = _effect()
    operation, task, _email_store, browser = _operation(
        tmp_path,
        [_terminal(effect, UnsubscribePageState.DONE, "You have unsubscribed.")],
    )
    first = operation.execute(task.id)

    second = operation.execute(task.id)

    assert second["status"] == "done"
    assert second["receipt_id"] == first["receipt_id"]
    # The browser was never opened a second time.
    assert len(browser.calls) == 1


def test_a_rerun_re_reads_a_login_required_skip_and_keeps_it_only_when_it_still_reads_so(
    tmp_path: Path,
) -> None:
    effect = _effect()
    operation, task, email_store, browser = _operation(
        tmp_path,
        [_terminal(effect, UnsubscribePageState.LOGIN_REQUIRED, "Sign in to continue")],
    )
    first = operation.execute(task.id)
    assert first["outcome"] == "skipped_login_required"
    old = email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY)
    assert old is not None

    # Read again and still a login wall: the record does not change.
    browser.observations.append(
        _terminal(
            replace(effect, previous_effect_digest=old["effect_digest"]),
            UnsubscribePageState.LOGIN_REQUIRED,
            "Sign in to continue",
        )
    )
    same = operation.execute(task.id)
    assert same["outcome"] == "skipped_login_required"
    unchanged = email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY)
    assert unchanged is not None and unchanged["receipt_id"] == old["receipt_id"]

    # Read again and the page now says the unsubscribe happened: it replaces the skip.
    browser.observations.append(
        _terminal(
            replace(effect, previous_effect_digest=old["effect_digest"]),
            UnsubscribePageState.DONE,
            "You've been unsubscribed.",
        )
    )
    promoted = operation.execute(task.id)

    assert promoted["outcome"] == "done", promoted
    current = email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY)
    assert current is not None and current["outcome"] == "done"
    assert current["receipt_id"] != old["receipt_id"]


def test_an_explicit_retry_promotes_a_previous_unreliable_entry_skip(
    tmp_path: Path,
) -> None:
    effect = _effect()
    operation, task, email_store, browser = _operation(
        tmp_path,
        [
            _action_required(
                _control("confirmation_email", "confirm", "control-mail-me"),
                text="Nothing operable yet.",
            )
        ],
    )

    first = operation.execute(task.id)
    assert first["outcome"] == "skipped_no_reliable_entry"
    old_receipt = email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY)
    assert old_receipt is not None
    operation.task_store.complete_reply_task(task.id, expected_execution_generation=task.execution_generation)
    assert operation.task_store.get_reply_task(task.id).status == "done"

    browser.observations.append(
        _terminal(
            replace(
                effect,
                previous_effect_digest=old_receipt["effect_digest"],
            ),
            UnsubscribePageState.DONE,
            "You are unsubscribed.",
        )
    )
    second = operation.execute(task.id)

    assert second["outcome"] == "done"
    current = email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY)
    assert current is not None
    assert current["outcome"] == "done"
    assert current["effect_digest"] != old_receipt["effect_digest"]
    assert current["receipt_id"] != old_receipt["receipt_id"]
    assert len(browser.calls) == 2
    # The retry keeps the original effect row and writes a complete new
    # current effect; the lineage format requires one operation per effect
    # row, while a retry can perform several browser operations.
    with email_store._connect() as db:
        row = db.execute(
            f"select previous_effect_digest from ({EMAIL_UNSUBSCRIBE_EFFECT_SQL}) "
            "where action_identity=? and effect_digest=?",
            (ACTION_IDENTITY, current["effect_digest"]),
        ).fetchone()
    assert row is not None
    assert row["previous_effect_digest"] == ""
    assert email_store.get_email_unsubscribe_effect(
        ACTION_IDENTITY, old_receipt["effect_digest"]
    ) is not None


def test_a_claim_left_by_the_audited_lifecycle_no_longer_blocks_the_receipt(
    tmp_path: Path,
) -> None:
    """The live failure this replaces: EmailUnsubscribeClaimConflict.

    Five tasks held an ``uncertain`` claim carrying the audited lifecycle's
    effect digest. Any receipt with a different digest -- which every direct
    run produces -- was refused, so the task could never reach a terminal
    state by any route.
    """

    effect = _effect()
    operation, task, email_store, _browser = _operation(
        tmp_path,
        [_terminal(effect, UnsubscribePageState.DONE, "You have unsubscribed.")],
    )
    stale = email_store.claim_email_unsubscribe_write(
        action_identity=ACTION_IDENTITY,
        effect_digest=_stale_effect().effect_digest,
        action_plan_id=PLAN.action_plan_id,
        action_plan_version=PLAN.action_plan_version,
        classification_id=CLASSIFICATION_ID,
        account_id=ACCOUNT_ID,
        stable_message_identity=MESSAGE_IDENTITY,
        thread_identity=THREAD_IDENTITY,
        entry_reference=ENTRY.reference,
        operations=_stale_effect().operation_mappings,
        owner={
            "owner_id": "audited-owner",
            "generation": 1,
            "lease_token": "audited-lease",
        },
    )
    assert stale is not None and stale["acquired"]

    result = operation.execute(task.id)

    assert result["status"] == "done"
    assert email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY) is not None


def _stale_effect() -> EmailUnsubscribeEffect:
    from app.email_unsubscribe import UnsubscribeOperation

    return EmailUnsubscribeEffect(
        action_identity=ACTION_IDENTITY,
        action_plan_id=PLAN.action_plan_id,
        action_plan_version=PLAN.action_plan_version,
        classification_id=CLASSIFICATION_ID,
        account_id=ACCOUNT_ID,
        stable_message_identity=MESSAGE_IDENTITY,
        thread_identity=THREAD_IDENTITY,
        entry_reference=ENTRY.reference,
        operations=(
            UnsubscribeOperation(
                operation_reference="unsubscribe-operation:audited-open",
                kind=UnsubscribeOperationKind.OPEN_ENTRY,
                target_reference=ENTRY.reference,
            ),
        ),
    )


def test_a_browser_failure_writes_no_receipt(tmp_path: Path) -> None:
    operation, task, email_store, _browser = _operation(
        tmp_path,
        [
            UnsubscribeBrowserError(
                UnsubscribeBrowserFailure.OPERATION_TIMEOUT,
                "browser operation timed out",
            )
        ],
    )

    result = operation.execute(task.id)

    assert result["status"] == "failed"
    assert email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY) is None


def test_an_unexpected_browser_exception_leaves_its_class_in_the_evidence(
    tmp_path: Path,
) -> None:
    # Reply task 384835 (2026-09-25) failed twice as the fallback
    # email_unsubscribe_browser_failed with nothing recorded about why.
    operation, task, email_store, _browser = _operation(
        tmp_path,
        [
            ConnectionResetError(
                "peer reset while loading https://mail.example.com/unsub?token="
                "AbCdEf0123456789AbCdEf0123456789xyz cookie=session-secret"
            )
        ],
    )

    result = operation.execute(task.id)

    assert result["status"] == "failed"
    assert result["error"]["code"] == "email_unsubscribe_browser_failed"
    assert result["evidence"].startswith("ConnectionResetError: peer reset while loading")
    assert "://" not in result["evidence"]
    assert "session-secret" not in result["evidence"]
    assert "AbCdEf0123456789" not in result["evidence"]
    assert email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY) is None


def test_a_modelled_browser_failure_names_its_category_as_the_detail() -> None:
    browser = ScriptedBrowser(
        [
            UnsubscribeBrowserError(
                UnsubscribeBrowserFailure.OPERATION_TIMEOUT,
                "browser operation timed out",
            )
        ]
    )

    result = run_direct_unsubscribe(browser, _effect(), ENTRY)

    assert result.error_code == "email_unsubscribe_browser_timeout"
    assert result.error_detail == "category=operation_timeout;operation=open_entry"


def test_a_browser_failure_records_the_safe_operation_stage() -> None:
    browser = ScriptedBrowser(
        [
            UnsubscribeBrowserError(
                UnsubscribeBrowserFailure.OPERATION_TIMEOUT,
                "browser operation timed out",
            )
        ]
    )

    effect = _effect()
    result = run_direct_unsubscribe(browser, effect, ENTRY)

    assert result.error_detail == "category=operation_timeout;operation=open_entry"


def test_a_category_without_its_own_code_still_says_which_it_was() -> None:
    browser = ScriptedBrowser(
        [
            UnsubscribeBrowserError(
                UnsubscribeBrowserFailure.CONTROL_UNAVAILABLE,
                "the control could not be clicked",
            )
        ]
    )

    result = run_direct_unsubscribe(browser, _effect(), ENTRY)

    assert result.error_code == "email_unsubscribe_browser_failed"
    assert result.error_detail == "category=control_unavailable;operation=open_entry"


def test_a_missing_task_fails_closed(tmp_path: Path) -> None:
    operation, _task, _email_store, _browser = _operation(tmp_path, [])

    result = operation.execute(9_999_999)

    assert result["status"] == "failed"
    assert result["error"]["code"] == "unsubscribe_task_missing"


@pytest.mark.parametrize("task_id", [0, -1, True])
def test_an_invalid_task_id_fails_closed(tmp_path: Path, task_id: object) -> None:
    operation, _task, _email_store, _browser = _operation(tmp_path, [])

    result = operation.execute(task_id)

    assert result["status"] == "failed"


def _journal_prefix_violations(store) -> list[tuple]:
    """Replay the durable invariant the whole-table integrity check enforces."""

    import json as _json

    with store._connect() as db:
        effects = {
            (r["action_identity"], r["effect_digest"]): _json.loads(r["operations_json"])
            for r in db.execute(
                "select action_identity, effect_digest, operations_json "
                f"from ({EMAIL_UNSUBSCRIBE_EFFECT_SQL})"
            )
        }
        bad = []
        for row in db.execute(
            f"select * from ({EMAIL_UNSUBSCRIBE_STEP_SQL}) order by action_identity, sequence"
        ):
            ops = effects.get((row["action_identity"], row["effect_digest"]))
            if ops is None:
                bad.append((row["sequence"], row["operation"], "no effect row"))
                continue
            if row["state"] != "action_required":
                continue
            if (
                row["sequence"] > len(ops)
                or row["operation"] != ops[row["sequence"] - 1]["kind"]
            ):
                bad.append((row["sequence"], row["operation"], [o["kind"] for o in ops]))
        return bad


def test_a_run_that_clicks_a_control_stays_inside_the_journal_invariant(
    tmp_path: Path,
) -> None:
    """A click wrote a step at sequence 2 against a one-operation effect.

    email_unsubscribe_steps rows are validated against
    `operations[sequence - 1]` of the effect they are bound to. The opening
    entry operation is the only thing this lifecycle knows up front, so a run
    that operated one control left an out-of-range step. That check scans the
    WHOLE table, so the single bad row then raised
    "unsubscribe journal does not match its audited operation prefix" on every
    later call for every action -- seven requeued tasks failed in a row behind
    one row.
    """

    effect = _effect()
    operation, task, email_store, browser = _operation(
        tmp_path,
        [
            # Page one asks for confirmation; the click lands on a page that
            # is still action-required, then the third page is terminal.
            _action_required(_control("form", "unsubscribe", "control-one")),
            _action_required(_control("link", "confirm", "control-two")),
            _terminal(effect, UnsubscribePageState.DONE, "You have unsubscribed."),
        ],
    )

    result = operation.execute(task.id)

    assert result["outcome"] == "done"
    assert len(browser.calls) == 3
    steps = email_store.list_email_unsubscribe_steps(ACTION_IDENTITY)
    assert [s["operation"] for s in steps] == [
        "open_entry",
        "submit_form",
        "click_confirmation",
    ]
    assert _journal_prefix_violations(email_store) == []


def test_the_effect_records_every_operation_the_run_performed(
    tmp_path: Path,
) -> None:
    effect = _effect()
    operation, task, email_store, _browser = _operation(
        tmp_path,
        [
            _action_required(_control("form", "unsubscribe", "control-one")),
            _terminal(effect, UnsubscribePageState.DONE, "Unsubscribed."),
        ],
    )

    operation.execute(task.id)

    with email_store._connect() as db:
        rows = db.execute(
            f"select operations_json from ({EMAIL_UNSUBSCRIBE_EFFECT_SQL}) "
            "where action_identity=?",
            (ACTION_IDENTITY,),
        ).fetchall()
    assert len(rows) == 1
    kinds = [item["kind"] for item in json.loads(rows[0]["operations_json"])]
    assert kinds == ["open_entry", "submit_form"]


def test_an_effect_that_underdeclares_its_journal_can_be_repaired(
    tmp_path: Path,
) -> None:
    """The shape that took the whole email subsystem down.

    A direct run wrote a step at sequence 2 bound to an effect declaring one
    operation. _validate_durable_rows scans EVERY step in the table, so that
    single row made EmailStore refuse to open at all -- not just the
    unsubscribe tool, the entire email subsystem, for every action.
    """

    effect = _effect()
    operation, task, email_store, _browser = _operation(
        tmp_path,
        [
            # The middle page stays action-required, which is the only state
            # the prefix invariant actually checks.
            _action_required(_control("form", "unsubscribe", "control-one")),
            _action_required(_control("link", "confirm", "control-two")),
            _terminal(effect, UnsubscribePageState.DONE, "Unsubscribed."),
        ],
    )
    operation.execute(task.id)

    # Recreate the corruption: shrink the effect back to the single entry
    # operation the broken code declared, keeping its digest.
    with email_store._connect() as db:
        row = db.execute(
            f"select effect_digest, operations_json from ({EMAIL_UNSUBSCRIBE_EFFECT_SQL}) "
            "where action_identity=?",
            (ACTION_IDENTITY,),
        ).fetchone()
        shrunk = json.dumps(json.loads(row["operations_json"])[:1])
        update_action(
            db,
            "email_unsubscribe_effects",
            (ACTION_IDENTITY, row["effect_digest"]),
            {"operations_json": shrunk},
        )
    assert _journal_prefix_violations(email_store) != []

    result = email_store.repair_email_unsubscribe_effect_journal(ACTION_IDENTITY)

    assert result["repaired"] is True
    assert result["operations"] == ["open_entry", "submit_form", "click_confirmation"]
    assert _journal_prefix_violations(email_store) == []
    # The store opens again, which is the whole point.
    from app.email_store import EmailStore

    reopened = EmailStore(email_store.path)
    assert reopened.get_email_unsubscribe_receipt(ACTION_IDENTITY) is not None


def test_repairing_a_healthy_action_changes_nothing(tmp_path: Path) -> None:
    effect = _effect()
    operation, task, email_store, _browser = _operation(
        tmp_path,
        [_terminal(effect, UnsubscribePageState.DONE, "You have unsubscribed.")],
    )
    operation.execute(task.id)
    before = email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY)

    result = email_store.repair_email_unsubscribe_effect_journal(ACTION_IDENTITY)

    assert result["repaired"] is False
    assert email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY) == before


def test_a_body_with_a_malformed_link_is_not_an_extraction_failure():
    """One message with a stray "https://[" used to fail the whole account scan."""

    entries = extract_unsubscribe_entries(
        body_text="see https://[not-a-host/x and https://[::1/unsubscribe for details",
        body_html='<a href="https://[bad">unsubscribe</a>',
    )

    assert entries == ()


def test_a_malformed_link_does_not_hide_a_good_one():
    good = "https://mail.example.test/unsubscribe/abc"

    entries = extract_unsubscribe_entries(
        body_text=f"broken https://[nope then real {good}",
    )

    assert [entry for entry in entries if good in getattr(entry, "private_url", "")]


def test_principal_cancellation_preserves_subscription_without_provider_receipt(tmp_path):
    from app.email_browser_profile import EmailBrowserProfile
    from app.email_store import EmailUnsubscribeClaimConflict

    operation, task, email_store, browser = _operation(tmp_path, [])
    operation.task_store.fail_reply_task(
        task.id, "original-browser-failure",
        expected_execution_generation=task.execution_generation,
    )
    profile = EmailBrowserProfile(tmp_path / "runtime")
    preview = email_store.cancel_failed_email_unsubscribe_task(
        task_id=task.id, expected_action_identity=ACTION_IDENTITY,
        expected_execution_generation=task.execution_generation,
        expected_input_version=task.input_version, reason="Keep subscription.", profile=profile,
    )
    assert preview["decision"] == "retain_subscription"
    assert operation.task_store.get_reply_task(task.id).status == "failed"
    assert email_store.get_email_unsubscribe_cancellation(ACTION_IDENTITY) is None
    result = email_store.cancel_failed_email_unsubscribe_task(
        task_id=task.id, expected_action_identity=ACTION_IDENTITY,
        expected_execution_generation=task.execution_generation,
        expected_input_version=task.input_version,
        reason="Principal explicitly chose to retain this subscription.",
        profile=profile, apply=True,
    )
    assert result["decision"] == "retain_subscription"
    assert result["previous_error"] == "original-browser-failure"
    current = operation.task_store.get_reply_task(task.id)
    assert current.status == "skipped"
    assert current.execution_generation == task.execution_generation
    assert email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY) is None
    assert email_store.list_terminal_unsubscribe_tasks_missing_receipts() == []
    assert operation.execute(task.id)["error"]["code"] == "unsubscribe_cancelled_by_principal"
    assert browser.calls == []
    assert email_store.cancel_failed_email_unsubscribe_task(
        task_id=task.id, expected_action_identity=ACTION_IDENTITY,
        expected_execution_generation=task.execution_generation,
        expected_input_version=task.input_version, reason="Keep subscription.", profile=profile, apply=True,
    ) == result
    effect = _effect()
    with pytest.raises(EmailUnsubscribeClaimConflict, match="cancelled by principal"):
        email_store.claim_email_unsubscribe_write(
            action_identity=ACTION_IDENTITY, effect_digest=effect.effect_digest,
            action_plan_id=PLAN.action_plan_id, action_plan_version=PLAN.action_plan_version,
            classification_id=CLASSIFICATION_ID, account_id=ACCOUNT_ID,
            stable_message_identity=MESSAGE_IDENTITY, thread_identity=THREAD_IDENTITY,
            entry_reference=ENTRY.reference, operations=effect.operation_mappings,
            owner={"owner_id": "owner", "generation": 1, "lease_token": "lease"},
        )


@pytest.mark.parametrize("changed", ["generation", "input", "action", "active_task", "profile_busy"])
def test_principal_cancellation_rejects_changed_or_active_identity(tmp_path, changed):
    from app.email_browser_profile import EmailBrowserProfile, EmailBrowserProfileError
    from app.email_store import EmailActionPlanConflict

    operation, task, email_store, browser = _operation(tmp_path, [])
    if changed != "active_task":
        operation.task_store.fail_reply_task(task.id, "original-browser-failure", expected_execution_generation=task.execution_generation)
    profile = EmailBrowserProfile(tmp_path / "runtime")
    args = dict(
        task_id=task.id, expected_action_identity=ACTION_IDENTITY,
        expected_execution_generation=task.execution_generation,
        expected_input_version=task.input_version, reason="Keep subscription.", profile=profile, apply=True,
    )
    if changed == "generation":
        args["expected_execution_generation"] = "other"
    elif changed == "input":
        args["expected_input_version"] = task.input_version + 1
    elif changed == "action":
        args["expected_action_identity"] = "other-action"
    if changed == "profile_busy":
        with profile.lock():
            with pytest.raises(EmailBrowserProfileError):
                email_store.cancel_failed_email_unsubscribe_task(**args)
    else:
        with pytest.raises(EmailActionPlanConflict):
            email_store.cancel_failed_email_unsubscribe_task(**args)
    assert operation.task_store.get_reply_task(task.id).status == ("processing" if changed == "active_task" else "failed")
    assert email_store.get_email_unsubscribe_cancellation(ACTION_IDENTITY) is None
    assert email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY) is None
    assert browser.calls == []






@pytest.mark.parametrize("adapter", ["reply", "scheduled_execution", "meeting"])
def test_cancellation_owner_check_uses_dispatcher_namespace(tmp_path, adapter):
    from app.email_browser_profile import EmailBrowserProfile
    from app.email_store import EmailActionPlanConflict
    from app.state_storage import insert_state

    operation, task, email_store, _browser = _operation(tmp_path, [])
    operation.task_store.fail_reply_task(task.id, "failed", expected_execution_generation=task.execution_generation)
    with sqlite3.connect(tmp_path / "direct-unsubscribe.sqlite3") as db:
        db.execute("begin")
        insert_state(db, "dispatcher_claim_leases", {
            "adapter_name": adapter, "source_id": str(task.id),
            "owner": "owner", "lease_expires_at": "2099-01-01T00:00:00Z",
        })
    args = dict(
        task_id=task.id, expected_action_identity=ACTION_IDENTITY,
        expected_execution_generation=task.execution_generation, expected_input_version=task.input_version,
        reason="Retain subscription.", profile=EmailBrowserProfile(tmp_path / "runtime"),
    )
    if adapter == "meeting":
        assert email_store.cancel_failed_email_unsubscribe_task(**args)["decision"] == "retain_subscription"
    else:
        with pytest.raises(EmailActionPlanConflict, match="active owner"):
            email_store.cancel_failed_email_unsubscribe_task(**args)


def test_cancellation_cannot_interleave_before_direct_receipt_persistence(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from app import email_unsubscribe
    from app.email_browser_profile import EmailBrowserProfile, EmailBrowserProfileError
    from app.email_unsubscribe_direct import run_unsubscribe_in_dedicated_profile

    effect = _effect()
    operation, task, email_store, browser = _operation(
        tmp_path, [_terminal(effect, UnsubscribePageState.DONE, "Unsubscribed.")],
    )
    operation.task_store.fail_reply_task(task.id, "failed", expected_execution_generation=task.execution_generation)
    profile = EmailBrowserProfile(tmp_path / "runtime")
    monkeypatch.setattr(email_unsubscribe, "open_live_unsubscribe_session", lambda *_args, **_kwargs: (None, None, browser, lambda: None))
    operation.run_effect = lambda effect, entry, **kwargs: run_unsubscribe_in_dedicated_profile(
        effect, entry, profile=profile, one_click_verified=kwargs["one_click_verified"], executed=kwargs["executed"],
        persist_result=kwargs["persist_result"],
        start_execution=kwargs["start_execution"],
    )
    reached_persist, release_persist = Event(), Event()
    original_persist = operation._persist
    def paused_persist(*args, **kwargs):
        reached_persist.set()
        assert release_persist.wait(10)
        return original_persist(*args, **kwargs)
    monkeypatch.setattr(operation, "_persist", paused_persist)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(operation.execute, task.id)
        try:
            assert reached_persist.wait(10)
            with pytest.raises(EmailBrowserProfileError, match="busy"):
                email_store.cancel_failed_email_unsubscribe_task(
                    task_id=task.id, expected_action_identity=ACTION_IDENTITY,
                    expected_execution_generation=task.execution_generation,
                    expected_input_version=task.input_version, reason="Retain subscription.",
                    profile=profile, apply=True,
                )
        finally:
            release_persist.set()
        assert future.result(timeout=10)["status"] == "done"
    assert email_store.get_email_unsubscribe_cancellation(ACTION_IDENTITY) is None
    assert email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY) is not None


def test_current_schema_cli_preview_reads_without_constructing_execution_context(tmp_path, monkeypatch, capsys):
    import sys
    from types import SimpleNamespace
    from app import cli, email_worker

    operation, task, email_store, _browser = _operation(tmp_path, [])
    operation.task_store.fail_reply_task(task.id, "failed", expected_execution_generation=task.execution_generation)
    database = tmp_path / "direct-unsubscribe.sqlite3"
    with sqlite3.connect(database) as db:
        before = db.execute("select type,name,sql from sqlite_master order by name").fetchall()
        original_task = db.execute("select * from tasks where kind='reply' and id=?", (task.id,)).fetchone()
    def forbidden(_settings):
        raise AssertionError("preview constructed writable execution stores")
    monkeypatch.setattr(email_worker, "_build_email_unsubscribe_context", forbidden)
    monkeypatch.setattr(cli, "settings_from_args", lambda _args: SimpleNamespace(db_path=database, dry_run=True))
    monkeypatch.setattr(sys, "argv", [
        "ceo", "cancel-failed-email-unsubscribe", "--task-id", str(task.id),
        "--action-identity", ACTION_IDENTITY, "--execution-generation", task.execution_generation,
        "--input-version", str(task.input_version), "--reason", "Retain subscription.",
    ])
    cli.main()
    assert json.loads(capsys.readouterr().out) == {
        "task_id": task.id, "decision": "retain_subscription", "applied": False,
    }
    with sqlite3.connect(database) as db:
        assert db.execute("select type,name,sql from sqlite_master order by name").fetchall() == before
        assert db.execute("select * from tasks where kind='reply' and id=?", (task.id,)).fetchone() == original_task
    assert email_store.get_email_unsubscribe_cancellation(ACTION_IDENTITY) is None


def test_active_browser_action_keeps_profile_lease_across_reentrant_expiry(tmp_path):
    from types import SimpleNamespace
    from app.email_browser_profile import EmailBrowserProfile, EmailBrowserSessionManager, EmailBrowserProfileError

    clock = [0.0]
    profile = EmailBrowserProfile(tmp_path / "runtime")
    manager = EmailBrowserSessionManager(profile, clock=lambda: clock[0], lease_ttl_seconds=1)
    _reference, browser = manager.start(
        action_identity=ACTION_IDENTITY, effect_digest=_effect().effect_digest,
        open_session=lambda: (None, None, SimpleNamespace(ping=lambda: "ok"), lambda: None),
    )
    def operation():
        clock[0] = 2.0
        assert browser.ping() == "ok"
        with pytest.raises(EmailBrowserProfileError, match="busy"):
            with profile.lock(timeout_seconds=0):
                pass
    try:
        manager.run_action(ACTION_IDENTITY, operation)
    finally:
        manager.close_action(ACTION_IDENTITY)
    with profile.lock(timeout_seconds=0):
        pass


def test_failed_receipt_persistence_requires_reconciliation_before_cancellation(tmp_path, monkeypatch):
    from app.email_browser_profile import EmailBrowserProfile
    from app.email_store import EmailActionPlanConflict

    operation, task, email_store, _browser = _operation(
        tmp_path, [_terminal(_effect(), UnsubscribePageState.DONE, "Unsubscribed.")],
    )
    operation.task_store.fail_reply_task(task.id, "failed", expected_execution_generation=task.execution_generation)
    def failed_persist(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(operation, "_persist", failed_persist)
    assert operation.execute(task.id)["status"] == "failed"
    assert email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY) is None
    with pytest.raises(EmailActionPlanConflict, match="execution requires reconciliation"):
        email_store.cancel_failed_email_unsubscribe_task(
            task_id=task.id, expected_action_identity=ACTION_IDENTITY,
            expected_execution_generation=task.execution_generation,
            expected_input_version=task.input_version, reason="Retain subscription.",
            profile=EmailBrowserProfile(tmp_path / "runtime"), apply=True,
        )
    assert operation.task_store.get_reply_task(task.id).status == "failed"


def test_terminal_page_evidence_is_saved_before_the_execution_marker_is_settled(tmp_path, monkeypatch):
    from app.action_storage import REPLY_ATTEMPT_COMMON_SQL

    operation, task, _, _ = _operation(tmp_path, [_action_required(_control("confirmation_email", "confirm", "control-manual"), text="Fresh provider page")])
    settle = operation.task_store.settle_direct_email_unsubscribe_execution

    def check_saved(identity, execution_record):
        with operation.task_store._connect() as db:
            row = db.execute(
                f"select mail_action_result_json from ({REPLY_ATTEMPT_COMMON_SQL}) where trigger_message_id=? order by id desc limit 1",
                (identity,),
            ).fetchone()
        assert row is not None, "execution evidence must precede marker settlement"
        local = json.loads(row["mail_action_result_json"])
        assert "Fresh provider page" in local["result_text"]
        assert local["journal"][0]["operation"] == "open_entry"
        settle(identity, execution_record)

    monkeypatch.setattr(operation.task_store, "settle_direct_email_unsubscribe_execution", check_saved)
    result = operation.execute(task.id)
    assert result["status"] == "done", result
    assert result["attempt_id"] > 0


def test_same_outcome_recovery_preserves_distinct_local_page_results(tmp_path):
    from app.action_storage import REPLY_ATTEMPT_COMMON_SQL
    from app.email_worker import _finalize_direct_email_unsubscribe_task

    operation, task, email_store, browser = _operation(tmp_path, [_action_required(_control("confirmation_email", "confirm", "control-manual"), text="First observed page")])
    first = operation.execute(task.id)
    _finalize_direct_email_unsubscribe_task(operation.task_store, task, first)
    original_receipt = email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY)
    restored = operation.task_store.retry_email_unsubscribe_task(
        task.id, expected_execution_generation=task.execution_generation,
    )
    second_task = operation.task_store.claim_reply_task(restored.id)
    assert second_task is not None
    browser.observations.append(_action_required(_control("confirmation_email", "confirm", "control-manual"), text="Newly observed page"))
    second = operation.execute(second_task.id)
    _finalize_direct_email_unsubscribe_task(operation.task_store, second_task, second)

    with operation.task_store._connect() as db:
        rows = db.execute(
            f"select id,send_status,mail_action_result_json from ({REPLY_ATTEMPT_COMMON_SQL}) where trigger_message_id=? order by id",
            (ACTION_IDENTITY,),
        ).fetchall()
    assert len(rows) == 2, "one factual Attempt per completed browser execution"
    snapshots = [json.loads(row["mail_action_result_json"]) for row in rows]
    assert all(row["send_status"] == "skipped" for row in rows)
    assert "First observed page" in snapshots[0]["result_text"]
    assert "Newly observed page" in snapshots[1]["result_text"]
    assert snapshots[0]["completed_at"] != snapshots[1]["completed_at"]
    assert all(len(value["journal"]) == 1 for value in snapshots)
    assert first["attempt_id"] == rows[0]["id"] and second["attempt_id"] == rows[1]["id"]
    assert email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY) == original_receipt
    assert len(browser.calls) == 2


def test_failed_attempt_evidence_write_keeps_the_execution_marker(tmp_path, monkeypatch):
    operation, task, _, _ = _operation(tmp_path, [_terminal(_effect(), UnsubscribePageState.DONE, "Unsubscribed.")])

    def fail_write(**_kwargs):
        raise sqlite3.OperationalError("attempt write interrupted")

    monkeypatch.setattr(operation.task_store, "record_reply_attempt", fail_write)
    result = operation.execute(task.id)
    assert result["status"] == "failed"
    with operation.task_store._connect() as db:
        marker = db.execute(
            f"select value from ({state_projection('service_state')}) where key=?",
            (f"email_unsubscribe_execution_pending:v1:{ACTION_IDENTITY}",),
        ).fetchone()
    assert json.loads(marker["value"])["state"] == "pending"


def test_cached_terminal_receipt_is_not_recorded_as_a_new_page_observation(tmp_path):
    from app.action_storage import REPLY_ATTEMPT_COMMON_SQL
    from app.email_worker import _finalize_direct_email_unsubscribe_task

    operation, task, _, browser = _operation(tmp_path, [_terminal(_effect(), UnsubscribePageState.DONE, "Original confirmation page.")])
    operation.execute(task.id)
    cached = operation.execute(task.id)
    _finalize_direct_email_unsubscribe_task(operation.task_store, task, cached)
    with operation.task_store._connect() as db:
        row = db.execute(f"select mail_action_result_json from ({REPLY_ATTEMPT_COMMON_SQL}) where trigger_message_id=? order by id desc limit 1", (ACTION_IDENTITY,)).fetchone()
    local = json.loads(row["mail_action_result_json"])
    assert local["reused_receipt"] is True
    assert "result_text" not in local
    assert "completed_at" not in local
    assert len(browser.calls) == 1


def test_settlement_failure_keeps_the_recorded_attempt_without_a_duplicate(tmp_path, monkeypatch):
    from app.action_storage import REPLY_ATTEMPT_COMMON_SQL
    from app.email_worker import _finalize_direct_email_unsubscribe_task

    operation, task, _, _ = _operation(tmp_path, [_terminal(_effect(), UnsubscribePageState.DONE, "Observed confirmation.")])

    def fail_settle(*_args):
        raise sqlite3.OperationalError("marker settlement interrupted")

    monkeypatch.setattr(operation.task_store, "settle_direct_email_unsubscribe_execution", fail_settle)
    result = operation.execute(task.id)
    assert result["status"] == "failed"
    _finalize_direct_email_unsubscribe_task(operation.task_store, task, result)
    with operation.task_store._connect() as db:
        rows = db.execute(f"select id,send_status,mail_action_result_json from ({REPLY_ATTEMPT_COMMON_SQL}) where trigger_message_id=?", (ACTION_IDENTITY,)).fetchall()
    assert len(rows) == 1
    assert result["attempt_id"] == rows[0]["id"]
    assert rows[0]["send_status"] == "completed"
    assert "Observed confirmation." in json.loads(rows[0]["mail_action_result_json"])["result_text"]


def test_a_profile_that_will_not_open_records_why_not_just_that_it_did_not() -> None:
    class _Manager:
        def start(self, **_kwargs: object) -> object:
            raise OSError(
                "launch failed for https://secret.example.com/x?token=abc123"
            )

        def close_action(self, _identity: str) -> None:
            return None

    result = run_unsubscribe_in_dedicated_profile(
        _effect(), ENTRY, profile=object(), session_manager=_Manager()
    )

    assert result.outcome is UnsubscribeOutcome.FAILED_BROWSER
    assert result.error_code == "email_unsubscribe_browser_session_unavailable"
    # The code alone left Attempt 19332 undiagnosable: the cause was dropped.
    assert "OSError" in result.error_detail
    assert "secret.example.com" not in result.error_detail
    assert "abc123" not in result.error_detail


@pytest.mark.parametrize(("http_status", "body"), [(202, b""), (200, b"{}")])
def test_stored_empty_2xx_one_click_answer_is_settled_without_a_second_post(
    tmp_path, monkeypatch, http_status, body,
):
    """Tasks 423997 and 424004 ended unresolved before empty 2xx answers counted."""
    from app import email_unsubscribe
    from app.email_browser_profile import EmailBrowserProfile
    from app.email_unsubscribe import UnsubscribeEntrySource
    from app.email_unsubscribe_direct import (
        record_direct_unsubscribe_attempt, run_unsubscribe_in_dedicated_profile,
    )

    operation, task, email_store, _browser = _operation(tmp_path, [])
    verified = replace(ENTRY, source=UnsubscribeEntrySource.HEADER_ONE_CLICK_HTTPS)
    operation.resolve_entries = lambda _locator, _reference: (verified,)
    profile = EmailBrowserProfile(tmp_path / "runtime")
    sent = []

    class Response:
        status = http_status

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, _limit):
            return body

    class Provider:
        def open(self, request, *, timeout):
            sent.append(request)
            return Response()

    monkeypatch.setattr(email_unsubscribe, "build_opener", lambda *handlers: Provider())

    def judge(_action_identity, _host, text, _controls, *, http_status):
        return UnsubscribePageJudgement(None, text)

    operation.run_effect = lambda effect, entry, **kwargs: run_unsubscribe_in_dedicated_profile(
        effect, entry, profile=profile, page_judge=judge, **kwargs,
    )
    # The rule as it stood when the POST was sent: any answer needs the judge.
    monkeypatch.setattr(email_unsubscribe, "_one_click_body_is_empty", lambda _body: False)
    first = operation.execute(task.id)
    assert first["status"] == "failed"
    record_direct_unsubscribe_attempt(operation.task_store, task, first)
    operation.task_store.fail_reply_task(
        task.id, "email_unsubscribe_outcome_unresolved",
        expected_execution_generation=task.execution_generation,
    )
    monkeypatch.undo()
    monkeypatch.setattr(email_unsubscribe, "build_opener", lambda *handlers: Provider())
    assert len(sent) == 1
    assert email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY) is None

    preview = operation.settle_recorded_one_click_response(task.id)

    assert preview["applied"] is False and preview["http_status"] == http_status
    assert email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY) is None

    applied = operation.settle_recorded_one_click_response(task.id, apply=True)

    assert applied["applied"] is True and applied["outcome"] == "done"
    receipt = email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY)
    assert receipt is not None and receipt["outcome"] == "done"
    assert len(sent) == 1
    assert operation.task_store.get_direct_email_unsubscribe_execution_record(ACTION_IDENTITY) is None
    assert operation.task_store.get_reply_task(task.id).status == "done"
    with pytest.raises(ValueError, match="not a failed email unsubscribe"):
        operation.settle_recorded_one_click_response(task.id, apply=True)


def test_settling_refuses_an_answer_that_was_not_an_empty_2xx(tmp_path, monkeypatch):
    from app import email_unsubscribe
    from app.email_browser_profile import EmailBrowserProfile
    from app.email_unsubscribe import UnsubscribeEntrySource
    from app.email_unsubscribe_direct import (
        record_direct_unsubscribe_attempt, run_unsubscribe_in_dedicated_profile,
    )

    operation, task, email_store, _browser = _operation(tmp_path, [])
    verified = replace(ENTRY, source=UnsubscribeEntrySource.HEADER_ONE_CLICK_HTTPS)
    operation.resolve_entries = lambda _locator, _reference: (verified,)
    profile = EmailBrowserProfile(tmp_path / "runtime")

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, _limit):
            return b"Thank you."

    class Provider:
        def open(self, request, *, timeout):
            return Response()

    monkeypatch.setattr(email_unsubscribe, "build_opener", lambda *handlers: Provider())
    operation.run_effect = lambda effect, entry, **kwargs: run_unsubscribe_in_dedicated_profile(
        effect, entry, profile=profile,
        page_judge=lambda _a, _h, text, _c, *, http_status: UnsubscribePageJudgement(None, text), **kwargs,
    )
    first = operation.execute(task.id)
    assert first["status"] == "failed"
    record_direct_unsubscribe_attempt(operation.task_store, task, first)
    operation.task_store.fail_reply_task(
        task.id, "email_unsubscribe_outcome_unresolved",
        expected_execution_generation=task.execution_generation,
    )

    with pytest.raises(ValueError, match="not an empty 2xx"):
        operation.settle_recorded_one_click_response(task.id, apply=True)
    assert email_store.get_email_unsubscribe_receipt(ACTION_IDENTITY) is None

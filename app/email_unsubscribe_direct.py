"""Unsubscribe in one call and bring back the page's own words as evidence.

The audited lifecycle asked the Consumer to propose one exact browser
operation, the Audit to accept it, and the executor to replay it under an
effect digest held by a leased claim.  Every further click - the confirm
button behind the first page, the OTP form, the second confirmation - cost
another full Consumer/Audit round trip through a durable continuation, and a
continuation that went stale failed the task instead of the page.

Unsubscribing is idempotent at the provider, so that scaffolding bought
nothing that the terminal receipt does not already buy.  This module drives
the whole operation in one pass: open the authorized entry, read the page,
operate what it offers, and stop at the first terminal state.  The receipt is
the only durable fence, and the page's own redacted text is the evidence.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, replace
from hashlib import sha256
from datetime import datetime, timezone
import json
from types import SimpleNamespace

from app.email_unsubscribe import (
    DEFAULT_UNSUBSCRIBE_BROWSER_TIMEOUT_MS,
    EmailUnsubscribeEffect,
    RedactedUnsubscribeStep,
    UnsubscribeAuthenticationControlsError,
    UnsubscribeDiscoveredControl,
    UnsubscribeEntry,
    UnsubscribeEntrySource,
    UnsubscribeExecutionResult,
    UnsubscribeObservation,
    UnsubscribeOperation,
    UnsubscribeOperationKind,
    UnsubscribeOutcome,
    UnsubscribePageState,
    UnsubscribeProviderAuthError,
    UnsubscribeOutcomeUnresolvedError,
    UnsubscribeTerminalReceipt,
    browser_failure_code,
    browser_failure_category,
    browser_failure_detail,
    browser_failure_observation_fields,
    is_unoperable_page,
    make_unsubscribe_result,
    post_one_click_unsubscribe,
    submit_one_click_unsubscribe,
    terminal_unsubscribe_result,
)

# A real unsubscribe page needs one or two clicks: open, maybe confirm, maybe
# submit a reason form.  Anything past this is a page operating us.
MAX_DIRECT_UNSUBSCRIBE_CONTROLS = 4

# What this service will operate, and what each control kind costs.  A kind
# missing from here is a page this service does not drive; the two handoff
# kinds are terminal skips because the page is asking for a human.
_OPERABLE_CONTROL_KINDS: dict[str, UnsubscribeOperationKind] = {
    "form": UnsubscribeOperationKind.SUBMIT_FORM,
    "email_otp": UnsubscribeOperationKind.SUBMIT_FORM,
    "link": UnsubscribeOperationKind.CLICK_CONFIRMATION,
    "button": UnsubscribeOperationKind.CLICK_CONFIRMATION,
}
_HANDOFF_OUTCOMES: dict[str, UnsubscribeOutcome] = {
    "credential_handoff": UnsubscribeOutcome.SKIPPED_LOGIN_REQUIRED,
    "captcha_handoff": UnsubscribeOutcome.SKIPPED_CAPTCHA,
}
# Prefer the control that says what it does.  "continue" is last because it
# is as likely to be a cookie banner as a step in the unsubscribe.
_INTENT_RANK = {"unsubscribe": 0, "confirm": 1, "continue": 2}
_KIND_RANK = {"form": 0, "email_otp": 1, "link": 2}


def opening_operation(
    entry: UnsubscribeEntry,
    *,
    one_click_verified: bool,
) -> UnsubscribeOperation:
    """Return the one operation that reaches the authorized entry.

    A List-Unsubscribe-Post header that the message's own DKIM alignment
    covers is answered with the header's POST, which needs no page at all.
    Everything else opens the entry in the locked profile.
    """

    kind = (
        UnsubscribeOperationKind.POST_ONE_CLICK
        if one_click_verified
        and entry.source is UnsubscribeEntrySource.HEADER_ONE_CLICK_HTTPS
        else UnsubscribeOperationKind.OPEN_ENTRY
    )
    return UnsubscribeOperation(
        operation_reference=_operation_reference(kind.value, entry.reference),
        kind=kind,
        target_reference=entry.reference,
    )


def _operation_reference(kind: str, target_reference: str) -> str:
    return "unsubscribe-op:" + sha256(f"{kind}\n{target_reference}".encode()).hexdigest()


def _next_control(
    controls: tuple[UnsubscribeDiscoveredControl, ...],
    operated: frozenset[str],
) -> UnsubscribeDiscoveredControl | None:
    candidates = [
        control
        for control in controls
        if control.reference not in operated
        and (control.kind in _OPERABLE_CONTROL_KINDS or control.kind in _HANDOFF_OUTCOMES)
    ]
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda control: (
            _INTENT_RANK.get(control.intent, len(_INTENT_RANK)),
            _KIND_RANK.get(control.kind, len(_KIND_RANK)),
            control.reference,
        ),
    )


_SKIP_STATES = {
    UnsubscribeOutcome.SKIPPED_LOGIN_REQUIRED: UnsubscribePageState.LOGIN_REQUIRED,
    UnsubscribeOutcome.SKIPPED_CAPTCHA: UnsubscribePageState.CAPTCHA,
}


def _skip(
    effect: EmailUnsubscribeEffect,
    outcome: UnsubscribeOutcome,
    journal: list[RedactedUnsubscribeStep],
    *,
    evidence: str,
    visible_text: str,
) -> UnsubscribeExecutionResult:
    """End the operation at a page this service will not drive further."""

    receipt = UnsubscribeTerminalReceipt(
        receipt_id=(
            f"unsubscribe-receipt:{effect.effect_digest[:24]}:{outcome.value}"
        ),
        evidence=evidence,
        entry_reference=effect.entry_reference,
        effect_digest=effect.effect_digest,
    )
    observation = UnsubscribeObservation(
        state=_SKIP_STATES[outcome],
        state_reference=receipt.receipt_id,
        receipt=receipt,
        visible_text=visible_text,
    )
    terminal = terminal_unsubscribe_result(effect, observation, journal)
    assert terminal is not None
    return terminal




def _no_reliable_entry(
    effect: EmailUnsubscribeEffect,
    journal: list[RedactedUnsubscribeStep],
    *,
    evidence: str,
    visible_text: str,
) -> UnsubscribeExecutionResult:
    """End at a page that was read but offers this service nothing to operate.

    This is not a browser fault and must not be retried: a rerun re-reads the
    same page and reaches the same conclusion.  The page's own text is kept
    so the decision is reviewable without reopening the URL.
    """

    receipt = UnsubscribeTerminalReceipt(
        receipt_id=(
            f"unsubscribe-receipt:{effect.effect_digest[:24]}:no_reliable_entry"
        ),
        evidence=evidence,
        entry_reference=effect.entry_reference,
        effect_digest=effect.effect_digest,
    )
    result_text, observation_digest = _redacted(visible_text)
    return make_unsubscribe_result(
        UnsubscribeOutcome.SKIPPED_NO_RELIABLE_ENTRY,
        journal,
        receipt=receipt,
        result_text=result_text,
        observation_digest=observation_digest if visible_text else "",
        result_text_digest=(
            sha256(result_text.encode("utf-8")).hexdigest() if result_text else ""
        ),
        result_text_truncated=bool(result_text)
        and observation_digest != sha256(result_text.encode("utf-8")).hexdigest(),
    )


def _redacted(visible_text: str) -> tuple[str, str]:
    from app.email_unsubscribe import normalize_unsubscribe_result_text

    return normalize_unsubscribe_result_text(visible_text)


def _failure(
    journal: list[RedactedUnsubscribeStep],
    exc: Exception,
    *,
    operation: UnsubscribeOperation | None = None,
) -> UnsubscribeExecutionResult:
    post_dispatched = operation is not None and operation.kind is UnsubscribeOperationKind.POST_ONE_CLICK
    result = make_unsubscribe_result(
        UnsubscribeOutcome.FAILED_BROWSER,
        journal,
        error_code="email_unsubscribe_outcome_unresolved" if post_dispatched else browser_failure_code(exc),
        error_category=browser_failure_category(exc),
        # An exception outside the modelled browser failures otherwise leaves
        # only the fallback code behind (reply task 384835, 2026-09-25).
        error_detail=browser_failure_detail(
            exc,
            operation=operation.kind if operation is not None else None,
        ),
        # The same field a success uses for the page it read: a failure that
        # records nothing cannot be diagnosed later.
        **browser_failure_observation_fields(exc),
    )
    if post_dispatched:
        return replace(result, disposition=replace(result.disposition, retryable=False))
    return result


def run_direct_unsubscribe(
    browser: object,
    effect: EmailUnsubscribeEffect,
    entry: UnsubscribeEntry,
    *,
    one_click_verified: bool = False,
    max_controls: int = MAX_DIRECT_UNSUBSCRIBE_CONTROLS,
    executed: list[UnsubscribeOperation] | None = None,
) -> UnsubscribeExecutionResult:
    """Open the authorized entry, operate the page, and return the outcome.

    The caller supplies a browser already bound to a locked profile and the
    one entry the ActionPlan authorized.  Nothing here consults a proposal,
    a claim, or a continuation: what happens next is decided by what the page
    shows, which is the only thing that was ever authoritative.
    """

    started_at = datetime.now(timezone.utc).isoformat()
    result = _drive_direct_unsubscribe(
        browser, effect, entry, one_click_verified=one_click_verified,
        max_controls=max_controls, executed=executed,
    )
    return replace(
        result, started_at=started_at,
        completed_at=datetime.now(timezone.utc).isoformat(),
    )


def _drive_direct_unsubscribe(
    browser: object, effect: EmailUnsubscribeEffect, entry: UnsubscribeEntry,
    *, one_click_verified: bool, max_controls: int,
    executed: list[UnsubscribeOperation] | None,
) -> UnsubscribeExecutionResult:
    journal: list[RedactedUnsubscribeStep] = []
    operation = opening_operation(entry, one_click_verified=one_click_verified)
    operated: set[str] = set()
    # The caller persists the effect, and an effect has to say which operations
    # its journal records. In this lifecycle that list is only known once the
    # page has been read, so it is collected here rather than accepted up front.
    performed = executed if executed is not None else []
    for _ in range(max(1, max_controls) + 1):
        try:
            if operation.kind is UnsubscribeOperationKind.SUBMIT_FORM:
                operation = replace(
                    operation,
                    target_reference=browser.prepare_form_recipient(operation.target_reference),
                )
            observation = browser.execute_operation(
                effect, entry.private_url, operation
            )
        except UnsubscribeAuthenticationControlsError:
            return make_unsubscribe_result(
                UnsubscribeOutcome.FAILED_BROWSER,
                journal,
                error_code="email_unsubscribe_authentication_controls_blocked",
            )
        except UnsubscribeProviderAuthError:
            return make_unsubscribe_result(
                UnsubscribeOutcome.FAILED_PROVIDER_AUTH,
                journal,
                error_code="email_unsubscribe_provider_auth_failed",
            )
        except Exception as exc:  # noqa: BLE001 - every browser fault is recorded
            if is_unoperable_page(exc):
                return _no_reliable_entry(
                    effect,
                    journal,
                    evidence="page-not-operable",
                    visible_text=_observation_text(exc),
                )
            return _failure(journal, exc, operation=operation)
        performed.append(operation)
        journal.append(
            RedactedUnsubscribeStep(
                operation=operation.kind.value,
                state=observation.state.value,
                reference=observation.state_reference,
            )
        )
        terminal = terminal_unsubscribe_result(effect, observation, journal)
        if terminal is not None:
            return terminal
        control = _next_control(observation.controls, frozenset(operated))
        if control is None:
            return _no_reliable_entry(
                effect,
                journal,
                evidence="page-offers-no-control",
                visible_text=observation.visible_text,
            )
        handoff = _HANDOFF_OUTCOMES.get(control.kind)
        if handoff is not None:
            # The page is asking for a person.  Say so with the page's own
            # words instead of spending the remaining steps on it.
            return _skip(
                effect,
                handoff,
                journal,
                evidence=f"page-requires-{control.kind}",
                visible_text=observation.visible_text,
            )
        operated.add(control.reference)
        kind = _OPERABLE_CONTROL_KINDS[control.kind]
        operation = UnsubscribeOperation(
            operation_reference=_operation_reference(kind.value, control.reference),
            kind=kind,
            target_reference=control.reference,
        )
    return _no_reliable_entry(
        effect,
        journal,
        evidence="page-did-not-settle",
        visible_text="",
    )


def _observation_text(exc: Exception) -> str:
    fields = browser_failure_observation_fields(exc)
    value = fields.get("result_text", "")
    return value if isinstance(value, str) else ""


def run_unsubscribe_in_dedicated_profile(
    effect: EmailUnsubscribeEffect,
    entry: UnsubscribeEntry,
    *,
    profile: object,
    one_click_verified: bool = False,
    timeout_ms: int = DEFAULT_UNSUBSCRIBE_BROWSER_TIMEOUT_MS,
    connected_recipient: str = "",
    unsubscribe_recipient: str = "",
    email_otp_resolver: object | None = None,
    session_manager: object | None = None,
    executed: list[UnsubscribeOperation] | None = None,
    page_judge: object | None = None,
    before_open: Callable[[], None] | None = None,
    persist_result: Callable[[UnsubscribeExecutionResult], None] | None = None,
    start_execution: Callable[[], None] | None = None,
    ego_window: bool = False,
) -> UnsubscribeExecutionResult:
    """Run one whole unsubscribe inside the locked headless profile.

    The session is opened for this call and closed with it. The direct path
    never resumes a page across turns, so there is no audit session to save,
    restore or validate, and no lease to outlive the call.
    """

    from app.email_browser_profile import email_browser_session_manager
    from app.email_unsubscribe import open_live_unsubscribe_session

    manager = session_manager or email_browser_session_manager(profile)

    def open_session() -> tuple[object, object, object, object]:
        if before_open is not None:
            before_open()
        if opening_operation(entry, one_click_verified=one_click_verified).kind is UnsubscribeOperationKind.POST_ONE_CLICK:
            def execute_operation(effect, private_url, _operation):
                return submit_one_click_unsubscribe(
                    effect, private_url,
                    post=lambda url: post_one_click_unsubscribe(url, timeout_ms=timeout_ms),
                    judge=page_judge,
                )

            return None, None, SimpleNamespace(execute_operation=execute_operation), lambda: None
        if ego_window:
            from app.email_ego_page import open_ego_unsubscribe_session

            return open_ego_unsubscribe_session(
                entry.private_url, timeout_ms=timeout_ms,
                connected_recipient=connected_recipient,
                unsubscribe_recipient=unsubscribe_recipient,
                email_otp_resolver=email_otp_resolver, page_judge=page_judge,
            )
        return open_live_unsubscribe_session(
            profile,
            timeout_ms=timeout_ms,
            connected_recipient=connected_recipient,
            unsubscribe_recipient=unsubscribe_recipient,
            email_otp_resolver=email_otp_resolver,
            page_judge=page_judge,
        )

    try:
        _reference, browser = manager.start(
            action_identity=effect.action_identity,
            effect_digest=effect.effect_digest,
            open_session=open_session,
        )
    except Exception as exc:  # noqa: BLE001 - a profile this service cannot open
        _close_session(manager, profile, effect.action_identity)
        return make_unsubscribe_result(
            UnsubscribeOutcome.FAILED_BROWSER,
            [],
            error_code="email_unsubscribe_browser_session_unavailable",
            # Without the cause, Attempt 19332 and its neighbours recorded only
            # the code and could not be told apart (lock busy, launch failure,
            # profile rejection). The detail is the redacted class and message.
            error_category=browser_failure_category(exc),
            error_detail=browser_failure_detail(exc),
        )
    def execute_and_persist() -> UnsubscribeExecutionResult:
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

    try:
        return manager.run_action(effect.action_identity, execute_and_persist)
    finally:
        _close_session(manager, profile, effect.action_identity)


def _close_session(manager: object, profile: object, action_identity: str) -> None:
    try:
        manager.close_action(action_identity)
    except Exception:  # noqa: BLE001 - closing must not mask the outcome
        pass
    clear = getattr(profile, "clear_audit_session", None)
    if callable(clear):
        try:
            clear(action_identity)
        except Exception:  # noqa: BLE001 - closing must not mask the outcome
            pass


_RETRYABLE_SKIP_OUTCOMES = frozenset({"skipped_no_reliable_entry", "skipped_login_required"})


def _local_run_result(result: UnsubscribeExecutionResult) -> dict[str, object]:
    """The actual local browser result, including every operation it performed."""
    from app.email_unsubscribe_audit import _normalize_result

    payload = _normalize_result(result).model_dump(mode="json")
    payload["journal"] = [asdict(step) for step in result.journal]
    payload["result_text_digest"] = result.result_text_digest
    payload["result_text_truncated"] = result.result_text_truncated
    if result.receipt is not None:
        payload["entry_reference"] = result.receipt.entry_reference
    return payload


def record_direct_unsubscribe_attempt(store, task, result: dict[str, object]) -> int:
    """Keep this local mail-operation result on its own existing Attempt owner."""
    status = str(result.get("status") or "failed")
    outcome = str(result.get("outcome") or "")
    summary = str(result.get("summary") or outcome or "email_unsubscribe_failed")
    detail = str(result.get("evidence") or "").strip() if status != "done" else ""
    return store.record_reply_attempt(
        conversation_id=task.conversation_id,
        conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id,
        trigger_sender=task.trigger_sender,
        trigger_text=task.trigger_text,
        action="direct_unsubscribe",
        sensitivity_kind="email",
        codex_reason=summary,
        audit_summary=f"{summary}: {detail}" if detail else summary,
        send_status=("completed" if outcome == "done" else "skipped") if status == "done" else "failed",
        channel="email",
        mail_action_result_json=json.dumps(result, ensure_ascii=False, sort_keys=True),
    )


class DirectEmailUnsubscribeOperation:
    """Unsubscribe one email task in a single call and record the evidence.

    Everything this needs is already durable before the call: the ActionPlan
    authorized the action, the classification named the entry, and the
    receipt table says whether it has already happened. No proposal is read
    and no acceptance is required, so there is nothing to bind, nothing to
    lease and nothing to continue.
    """

    def __init__(
        self,
        *,
        task_store: object,
        email_store: object,
        resolve_entries: object,
        run_effect: object,
    ) -> None:
        self.task_store = task_store
        self.email_store = email_store
        self.resolve_entries = resolve_entries
        self.run_effect = run_effect

    def execute(self, task_id: int) -> dict[str, object]:
        # These readers validate the task payload against the durable plan and
        # are the same ones the audited lifecycle used; only the ceremony
        # around them is gone.
        from app.email_unsubscribe_audit import (
            _authentication_from_payload,
            _current_action_plan,
            _locator_from_classification,
            _rejection_detail,
            _resolve_entries_with_authentication,
            _task_payload,
            _validate_current_plan,
            _validate_task_identity,
        )
        from app.email_unsubscribe import browser_unsubscribe_entries

        task = (
            self.task_store.get_reply_task(task_id)
            if isinstance(task_id, int) and not isinstance(task_id, bool)
            else None
        )
        if task is None:
            return _failed_call("unsubscribe_task_missing")
        recorded_attempt_id: int | None = None
        try:
            payload = _task_payload(task)
            identity = _validate_task_identity(task, payload)
            action_identity = str(identity["action_identity"])
            if self.email_store.get_email_unsubscribe_cancellation(action_identity) is not None:
                return _failed_call("unsubscribe_cancelled_by_principal")
            existing = self.email_store.get_email_unsubscribe_receipt(action_identity)
            # A skip is a reading of the page at that time, not a fact about the
            # link: "no reliable entry" and "login required" can each be a
            # misreading, or the page can change (a login now covered by the
            # owner's cookie copy). A rerun reads the page again; the previous
            # receipt stays the record unless the new reading differs.
            previous_outcome = (
                str(existing.get("outcome") or "") if existing is not None else ""
            )
            retrying_unreliable_entry = previous_outcome in _RETRYABLE_SKIP_OUTCOMES
            if existing is not None and not retrying_unreliable_entry:
                # Already done once. Unsubscribing twice is harmless but
                # pointless, and the first receipt is the record.
                return _persisted_receipt_result(existing)
            classification = self.email_store.get_classification(
                identity["classification_id"]
            )
            if classification is None:
                return _failed_call("unsubscribe_classification_missing")
            plan = _current_action_plan(classification)
            _validate_current_plan(identity, classification, plan)
            entry_reference = _authorized_entry_reference(payload, identity)
            authentication = _authentication_from_payload(payload)
            try:
                entries = browser_unsubscribe_entries(
                    tuple(
                        _resolve_entries_with_authentication(
                            self.resolve_entries,
                            _locator_from_classification(classification, identity),
                            entry_reference,
                            authentication,
                        )
                    )
                )
            except Exception as exc:  # noqa: BLE001 - preserve provider transport failures
                from app.external_retry import is_transient_external_error

                if not is_transient_external_error(exc):
                    raise
                return _failed_call(
                    "email_unsubscribe_external_dependency_unavailable",
                    detail=_rejection_detail(exc),
                    retryable=True,
                )
            entry = next(
                (item for item in entries if item.reference == entry_reference),
                None,
            )
            if entry is None:
                return _failed_call("unsubscribe_entry_changed")
            one_click_verified = entry.source is UnsubscribeEntrySource.HEADER_ONE_CLICK_HTTPS
            effect = EmailUnsubscribeEffect(
                action_identity=action_identity,
                action_plan_id=str(identity["action_plan_id"]),
                action_plan_version=int(identity["action_plan_version"]),
                classification_id=int(identity["classification_id"]),
                account_id=str(identity["account_id"]),
                stable_message_identity=str(identity["stable_message_identity"]),
                thread_identity=str(identity["thread_identity"]),
                entry_reference=entry_reference,
                operations=(
                    opening_operation(entry, one_click_verified=one_click_verified),
                ),
                previous_effect_digest=(
                    str(existing["effect_digest"])
                    if retrying_unreliable_entry and existing is not None
                    else ""
                ),
            )
            executed: list[UnsubscribeOperation] = []
            execution_record = ""
            def start_execution() -> None:
                nonlocal execution_record
                execution_record = self.task_store.begin_direct_email_unsubscribe_execution(
                    task_id=task.id, action_identity=action_identity,
                    execution_generation=task.execution_generation, input_version=task.input_version,
                    input_digest=sha256(task.trigger_message_json.encode("utf-8")).hexdigest(),
                    previous_receipt_digest=effect.previous_effect_digest,
                    one_click=one_click_verified,
                )

            def persist_result(result: UnsubscribeExecutionResult) -> None:
                nonlocal recorded_attempt_id
                if result.receipt:
                    if not retrying_unreliable_entry or result.outcome.value != previous_outcome:
                        self._persist(
                            self._performed_effect(effect, executed), result,
                            entry_url=entry.private_url,
                        )
                    recorded_attempt_id = record_direct_unsubscribe_attempt(
                        self.task_store, task, _local_run_result(result),
                    )
                    self.task_store.settle_direct_email_unsubscribe_execution(action_identity, execution_record)

            result = self.run_effect(
                effect, entry, one_click_verified=one_click_verified,
                executed=executed, persist_result=persist_result, start_execution=start_execution,
            )
            normalized = _local_run_result(result)
            if recorded_attempt_id is not None:
                normalized["attempt_id"] = recorded_attempt_id
            error = normalized.get("error")
            if (
                not result.receipt
                and execution_record
                and normalized.get("status") == "failed"
                and isinstance(error, dict)
                and error.get("retryable") is True
            ):
                self.task_store.record_direct_email_unsubscribe_retryable_failure(
                    action_identity,
                    execution_record,
                    str(error.get("code") or ""),
                )
            return normalized
        except UnsubscribeOutcomeUnresolvedError as exc:
            return _failed_call(
                "email_unsubscribe_outcome_unresolved",
                detail=str(exc),
            )
        except Exception as exc:  # noqa: BLE001 - a public tool fails closed
            detail = _rejection_detail(exc)
            failed = _failed_call(
                f"unsubscribe_operation_rejected:{type(exc).__name__}",
                detail=detail,
            )
            if recorded_attempt_id is not None:
                failed["attempt_id"] = recorded_attempt_id
            return failed

    def settle_recorded_one_click_response(self, task_id: int, *, apply: bool = False) -> dict[str, object]:
        """Record the receipt for a one-click POST whose 2xx answer was already read.

        Task 423997 (202, empty body) and 424004 (200, `{}`) ended unresolved
        before empty 2xx answers counted as accepted. The POST was sent and the
        answer is stored on the failed Attempt; nothing is sent again. The
        stored answer goes through the same one-click code that now accepts it,
        and the receipt is written the way a live success writes it.
        """

        from app.email_unsubscribe import (
            OneClickUnsubscribeResponse, _one_click_body_is_empty, browser_unsubscribe_entries,
            submit_one_click_unsubscribe,
        )
        from app.email_unsubscribe_audit import (
            _authentication_from_payload, _current_action_plan, _locator_from_classification,
            _resolve_entries_with_authentication, _task_payload, _validate_current_plan,
            _validate_task_identity,
        )

        task = self.task_store.get_reply_task(task_id)
        if task is None or task.channel != "email" or task.status != "failed":
            raise ValueError("task is not a failed email unsubscribe")
        payload = _task_payload(task)
        identity = _validate_task_identity(task, payload)
        action_identity = str(identity["action_identity"])
        if self.email_store.get_email_unsubscribe_receipt(action_identity) is not None:
            raise ValueError("unsubscribe already has a terminal receipt")
        marker = self.task_store.get_direct_email_unsubscribe_execution_record(action_identity)
        if marker is None:
            raise ValueError("unsubscribe has no pending execution fence")
        attempt = self.task_store.get_latest_reply_attempt_for_trigger(
            task.conversation_id, task.trigger_message_id, channel="email",
        )
        recorded = json.loads(attempt.mail_action_result_json) if attempt is not None and attempt.mail_action_result_json else {}
        error = recorded.get("error") if isinstance(recorded, dict) else None
        text = str(recorded.get("result_text") or "") if isinstance(recorded, dict) else ""
        status_line, _, body = text.partition("\n")
        status_text = status_line.removeprefix("HTTP status: ")
        if (
            attempt is None or attempt.action != "direct_unsubscribe"
            or not isinstance(error, dict) or error.get("source_code") != "one_click_unverified"
            or not status_line.startswith("HTTP status: ") or not status_text.isdigit()
            or not 200 <= int(status_text) < 300 or not _one_click_body_is_empty(body)
        ):
            raise ValueError("the stored answer is not an empty 2xx one-click response")
        classification = self.email_store.get_classification(identity["classification_id"])
        if classification is None:
            raise ValueError("unsubscribe classification is missing")
        _validate_current_plan(identity, classification, _current_action_plan(classification))
        entry_reference = _authorized_entry_reference(payload, identity)
        entries = browser_unsubscribe_entries(tuple(_resolve_entries_with_authentication(
            self.resolve_entries, _locator_from_classification(classification, identity),
            entry_reference, _authentication_from_payload(payload),
        )))
        entry = next((item for item in entries if item.reference == entry_reference), None)
        if entry is None or entry.source is not UnsubscribeEntrySource.HEADER_ONE_CLICK_HTTPS:
            raise ValueError("the authorized entry is not a verified one-click header")
        effect = EmailUnsubscribeEffect(
            action_identity=action_identity,
            action_plan_id=str(identity["action_plan_id"]),
            action_plan_version=int(identity["action_plan_version"]),
            classification_id=int(identity["classification_id"]),
            account_id=str(identity["account_id"]),
            stable_message_identity=str(identity["stable_message_identity"]),
            thread_identity=str(identity["thread_identity"]),
            entry_reference=entry_reference,
            operations=(opening_operation(entry, one_click_verified=True),),
        )

        def never_judged(*_args, **_kwargs):
            raise AssertionError("an empty answer is not judged")

        stored = OneClickUnsubscribeResponse(int(status_text), "")
        browser = SimpleNamespace(execute_operation=lambda effect, url, _operation: submit_one_click_unsubscribe(
            effect, url, post=lambda _url: stored, judge=never_judged,
        ))
        executed: list[UnsubscribeOperation] = []
        result = run_direct_unsubscribe(browser, effect, entry, one_click_verified=True, executed=executed)
        if not result.receipt:
            raise ValueError("the stored answer did not produce a terminal receipt")
        report = {
            "task_id": task_id, "action_identity": action_identity, "http_status": int(status_text),
            "outcome": result.outcome.value, "applied": False,
        }
        if not apply:
            return report
        self._persist(self._performed_effect(effect, executed), result, entry_url=entry.private_url)
        record_direct_unsubscribe_attempt(self.task_store, task, _local_run_result(result))
        self.task_store.settle_direct_email_unsubscribe_execution(action_identity, marker)
        report["tasks_closed"] = self.task_store.reconcile_failed_email_unsubscribe_tasks_with_terminal_receipts()
        report["applied"] = True
        return report

    def _performed_effect(
        self,
        effect: EmailUnsubscribeEffect,
        executed: list[UnsubscribeOperation],
    ) -> EmailUnsubscribeEffect:
        """Return the effect whose operations describe this action's journal.

        A durable journal step is checked against `operations[sequence - 1]`
        of the effect it is bound to, where `sequence` counts every step this
        action has ever recorded. The audited lifecycle satisfied that by
        making each continuation effect carry the whole accepted prefix; a
        retry reuses the predecessor effect's exact operation mappings and
        appends this run's operations. Without that, a run that clicked one
        control wrote a step at sequence 2 against an effect declaring one
        operation, and the whole-table integrity check then failed every
        later call for every action.
        """

        from app.email_unsubscribe import UnsubscribeOperationKind

        if effect.previous_effect_digest:
            previous = self.email_store.get_email_unsubscribe_effect(
                effect.action_identity,
                effect.previous_effect_digest,
            )
            if previous is None:
                raise ValueError("unsubscribe retry predecessor effect is missing")
            prefix = [
                UnsubscribeOperation.from_mapping(operation)
                for operation in previous["operations"]
            ]
        else:
            prefix = []
            for step in self.email_store.list_email_unsubscribe_steps(
                effect.action_identity
            ):
                try:
                    kind = UnsubscribeOperationKind(step["operation"])
                except ValueError:
                    # A step this lifecycle never wrote and cannot name. Keep
                    # the position so later indexes stay aligned, and keep its
                    # own reference so the entry still points at something real.
                    kind = UnsubscribeOperationKind.RECONCILE_HANDOFF
                prefix.append(
                    UnsubscribeOperation(
                        operation_reference=_operation_reference(
                            f"journaled:{step['sequence']}", step["reference"]
                        ),
                        kind=kind,
                        target_reference=step["reference"],
                    )
                )
        prefix_references = {operation.operation_reference for operation in prefix}
        appended: list[UnsubscribeOperation] = []
        for offset, operation in enumerate(executed, start=1):
            if operation.operation_reference in prefix_references or any(
                operation.operation_reference == item.operation_reference
                for item in appended
            ):
                operation = replace(
                    operation,
                    operation_reference=_operation_reference(
                        f"retry:{offset}:{operation.kind.value}",
                        operation.target_reference,
                    ),
                )
            appended.append(operation)
        operations = (*prefix, *appended)
        if not operations:
            return effect
        return replace(effect, operations=operations)

    def _persist(
        self,
        effect: EmailUnsubscribeEffect,
        result: UnsubscribeExecutionResult,
        *,
        entry_url: str,
    ) -> None:
        from app.email_unsubscribe_audit import _store_arguments

        # A retry may have more than one browser operation. The durable
        # lineage format appends exactly one operation per effect row, so a
        # multi-step retry is stored as a complete new root effect while the
        # predecessor row remains available as historical evidence.
        if effect.previous_effect_digest:
            effect = replace(effect, previous_effect_digest="")
        store_arguments = _store_arguments(effect)
        receipt = result.receipt
        assert receipt is not None
        # A claim the audited lifecycle left behind carries that lifecycle's
        # digest and would reject this receipt. Move it onto this run first.
        self.email_store.retire_email_unsubscribe_claim_for_direct_run(
            **store_arguments
        )
        # Every page this run touched, appended after whatever the audited
        # lifecycle already wrote for this action.
        start = len(self.email_store.list_email_unsubscribe_steps(effect.action_identity))
        assert start + len(result.journal) <= len(effect.operations)
        journal = [
            {
                "sequence": start + offset,
                "operation": step.operation,
                "state": step.state,
                "reference": step.reference,
            }
            for offset, step in enumerate(result.journal, start=1)
        ]
        final_step = journal.pop() if journal else None
        explicit = bool(result.result_text)
        self.email_store.persist_email_unsubscribe_terminal(
            **store_arguments,
            entry_url=entry_url,
            outcome=result.outcome.value,
            receipt_id=receipt.receipt_id,
            evidence=receipt.evidence,
            result_text=result.result_text,
            observation_digest=result.observation_digest,
            result_text_digest=result.result_text_digest if explicit else None,
            result_text_truncated=result.result_text_truncated if explicit else None,
            started_at=result.started_at,
            completed_at=result.completed_at,
            final_step=final_step,
            journal_steps=journal,
            claim_owner=None,
        )


def _authorized_entry_reference(
    payload: object,
    identity: dict[str, object],
) -> str:
    """Return the entry the classification authorized for this action.

    The ActionPlan already chose one candidate and froze its reference in the
    task payload, so no agent turn has to choose it again.
    """

    references = identity["entry_references"]
    assert isinstance(references, tuple) and references
    parameters = payload.get("action_parameters")
    chosen = (
        parameters.get("candidate_reference")
        if isinstance(parameters, dict)
        else None
    )
    if isinstance(chosen, str) and chosen in references:
        return chosen
    return references[0]


def _persisted_receipt_result(receipt: dict[str, object]) -> dict[str, object]:
    from app.agent_result import AgentError

    return {
        "status": "done",
        "outcome": receipt["outcome"],
        "receipt_id": receipt["receipt_id"],
        "reused_receipt": True,
        "summary": str(receipt["outcome"]),
        "error": AgentError().model_dump(mode="json"),
    }


def _failed_call(
    code: str, *, detail: str = "", retryable: bool = False
) -> dict[str, object]:
    from app.agent_result import AgentError

    return {
        "status": "failed",
        "summary": f"{code}: {detail}" if detail else code,
        "error": AgentError(code=code, retryable=retryable).model_dump(mode="json"),
    }

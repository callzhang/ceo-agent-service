from pathlib import Path
from dataclasses import replace

import pytest
import sqlite3

from app.email_classifier_contracts import EmailAction
from app.email_store import EMAIL_DIRECT_ACTION_LOCATOR_SQL, EmailStore
from app.email_action_reconcile import ExistingReadOnlyEmailStore, release_source_verified_retry
from tests.test_email_action_reconcile import (
    ACCOUNT, ReadOnlyFakeSession, _action_row, _factory, _seed_failed as _seed_original,
)
from tests.test_email_store import _task2_account_values
from app.email_store import email_imap_configuration_snapshot
from app.configs_definitions import config_projection
from app.configs_storage import update_config


def _change_account(store, values):
    with store._connect() as db:
        db.execute("begin immediate")
        rowid = db.execute(
            f"select rowid from ({config_projection('email_accounts', include_rowid=True)}) where account_id=?",
            (ACCOUNT,),
        ).fetchone()[0]
        assert update_config(db, "email_accounts", rowid, values) == 1


def _release(store, failed, **kwargs):
    return store.release_source_verified_direct_action(
        failed, **kwargs,
        account_configuration_snapshot=email_imap_configuration_snapshot(store.get_account(failed.action.account_id)),
    )


def _attested_factory(store, session):
    factory = _factory(session)
    factory.account_configuration_snapshot = email_imap_configuration_snapshot(store.get_account(ACCOUNT))
    return factory


def test_missing_configuration_evidence_cannot_release(tmp_path):
    store = EmailStore(tmp_path / "mail.sqlite3")
    action_id = _seed_failed(store, "unattested", uid=9)
    factory = _factory(ReadOnlyFakeSession(messages={"INBOX": {9: ("<unattested@example.com>", set())}}))
    report = release_source_verified_retry(
        store, account_id=ACCOUNT, action_id=action_id, provider_factory=factory, apply=True,
    )
    assert not report["released"]
    failed = store.list_failed_direct_actions(account_id=ACCOUNT, action_types=(EmailAction.MOVE,), limit=1)[0]
    with pytest.raises(TypeError, match="account_configuration_snapshot"):
        EmailStore.release_source_verified_direct_action(store,
            failed, source_locator=failed.action.locator, source_revision="source-v1",
            requested_at="2026-10-12T06:00:00+00:00", apply=True,
        )


def _seed_failed(store, *args, **kwargs):
    if store.get_account(ACCOUNT) is None:
        store.create_account(_task2_account_values(ACCOUNT))
    return _seed_original(store, *args, **kwargs)


def test_account_changed_during_readback_cannot_release(tmp_path):
    store = EmailStore(tmp_path / "mail.sqlite3")
    action_id = _seed_failed(store, "account-race", uid=9)
    session = ReadOnlyFakeSession(messages={"INBOX": {9: ("<account-race@example.com>", set())}})

    def changed_connection():
        _change_account(store, {"imap_username": "different"})
        return _factory(session)()

    changed_connection.account_configuration_snapshot = email_imap_configuration_snapshot(store.get_account(ACCOUNT))

    report = release_source_verified_retry(
        store, account_id=ACCOUNT, action_id=action_id,
        provider_factory=changed_connection, apply=True,
    )
    assert not report["released"]
    assert not _action_row(store.path, action_id)["next_attempt_at"]


def test_factory_configuration_changed_before_command_cannot_release(tmp_path):
    from app.email_store import email_imap_configuration_snapshot

    store = EmailStore(tmp_path / "mail.sqlite3")
    action_id = _seed_failed(store, "old-factory", uid=9)
    session = ReadOnlyFakeSession(messages={"INBOX": {9: ("<old-factory@example.com>", set())}})
    factory = _factory(session)
    factory.account_configuration_snapshot = email_imap_configuration_snapshot(store.get_account(ACCOUNT))
    _change_account(store, {"imap_username": "different"})
    report = release_source_verified_retry(
        store, account_id=ACCOUNT, action_id=action_id, provider_factory=factory, apply=True,
    )
    assert not report["released"]


@pytest.mark.parametrize("claim_exact", [True, False])
def test_account_changed_after_release_cannot_claim(tmp_path, claim_exact):
    store = EmailStore(tmp_path / "mail.sqlite3")
    action_id = _seed_failed(store, "account-change", uid=9)
    failed = store.list_failed_direct_actions(account_id=ACCOUNT, action_types=(EmailAction.MOVE,), limit=1)[0]
    assert _release(store,
        failed, source_locator=failed.action.locator, source_revision="source-v1",
        requested_at="2026-10-12T06:00:00+00:00", apply=True,
    )
    _change_account(store, {"imap_host": "other.example.com"})
    if claim_exact:
        claim = store.claim_direct_action(action_id=action_id, claimed_at="2026-10-12T07:00:00+00:00")
    else:
        claim = store.claim_next_direct_action(claimed_at="2026-10-12T07:00:00+00:00")
    assert claim is None
    states = store.list_mailbox_action_states([failed.action.classification_id])
    assert states[failed.action.classification_id][0]["retriable"] is False
    from app.email_store import direct_action_retriable_sql
    with store._connect() as db:
        count = db.execute(
            f"select count(*) from ({EMAIL_DIRECT_ACTION_LOCATOR_SQL}) a where a.action_id=? and "
            + direct_action_retriable_sql("a"), (action_id,),
        ).fetchone()[0]
    assert count == 0


def test_readback_error_closes_connection_created_in_worker(monkeypatch):
    from app import email_action_reconcile as reconcile

    class Connection:
        closed = False

        def close(self):
            self.closed = True

    connection = Connection()

    def fail_read(_provider, _failed):
        raise OSError("read unavailable")

    monkeypatch.setattr(reconcile, "_examine", fail_read)
    with pytest.raises(OSError, match="read unavailable"):
        reconcile._examine_with_deadline(None, lambda: connection, None, 1)
    assert connection.closed


def test_source_verified_retry_preserves_history_and_is_single_use(tmp_path: Path):
    store = EmailStore(tmp_path / "mail.sqlite3")
    action_id = _seed_failed(store, "retry-source", uid=7)
    failed = store.list_failed_direct_actions(
        account_id=ACCOUNT, action_types=(EmailAction.MOVE,), limit=1,
    )[0]
    before = _action_row(store.path, action_id)
    assert _release(store,
        failed, source_locator=failed.action.locator, source_revision="source-v1",
        requested_at="2026-10-12T06:00:00+00:00", apply=False,
    )
    assert _action_row(store.path, action_id)["status"] == "failed"
    assert _release(store,
        failed, source_locator=failed.action.locator, source_revision="source-v1",
        requested_at="2026-10-12T06:00:00+00:00", apply=True,
    )
    after = _action_row(store.path, action_id)
    assert after["status"] == "failed"
    assert after["next_attempt_at"] == "2026-10-12T06:00:00+00:00"
    assert after["error"] == before["error"]
    assert after["attempt_count"] == before["attempt_count"]
    assert after["provider_result_id"] == before["provider_result_id"]
    EmailStore(store.path)
    assert not _release(store,
        failed, source_locator=failed.action.locator, source_revision="source-v1",
        requested_at="2026-10-12T06:00:00+00:00", apply=True,
    )


def test_source_verified_retry_rejects_changed_failure(tmp_path: Path):
    store = EmailStore(tmp_path / "mail.sqlite3")
    action_id = _seed_failed(store, "retry-changed", uid=7)
    failed = store.list_failed_direct_actions(
        account_id=ACCOUNT, action_types=(EmailAction.MOVE,), limit=1,
    )[0]
    with store._connect() as db:
        # The failure the operator inspected is no longer the recorded one.
        assert db.execute(
            "update action_receipts set error_text='new failure' where action_id=?",
            (action_id,),
        ).rowcount == 1
    assert not _release(store,
        failed, source_locator=failed.action.locator, source_revision="source-v1",
        requested_at="2026-10-12T06:00:00+00:00", apply=True,
    )
    assert _action_row(store.path, action_id)["status"] == "failed"


def test_retry_entry_reads_only_the_exact_source_before_release(tmp_path: Path):
    store = EmailStore(tmp_path / "mail.sqlite3")
    action_id = _seed_failed(store, "still", uid=9)
    other = _seed_failed(store, "other", uid=10)
    session = ReadOnlyFakeSession(messages={"INBOX": {9: ("<still@example.com>", set())}})
    report = release_source_verified_retry(
        store, account_id=ACCOUNT, action_id=action_id,
        provider_factory=_attested_factory(store, session), apply=True,
    )
    assert report == {"outcome": "in_source", "eligible": True, "released": True}
    assert _action_row(store.path, action_id)["status"] == "failed"
    assert _action_row(store.path, action_id)["next_attempt_at"]
    assert _action_row(store.path, other)["status"] == "failed"
    assert [row["status"] for row in store.list_action_attempts(action_id)] == ["failed"]


@pytest.mark.parametrize("location", ["Projects", "Archive", "absent"])
def test_retry_entry_does_not_release_non_source_results(tmp_path: Path, location: str):
    store = EmailStore(tmp_path / "mail.sqlite3")
    action_id = _seed_failed(store, "elsewhere", uid=9)
    messages = {} if location == "absent" else {location: {31: ("<elsewhere@example.com>", set())}}
    report = release_source_verified_retry(
        store, account_id=ACCOUNT, action_id=action_id,
        provider_factory=_attested_factory(store, ReadOnlyFakeSession(messages=messages)), apply=True,
    )
    assert not report["released"]
    assert _action_row(store.path, action_id)["status"] == "failed"


def test_retry_rejects_a_different_source_identity(tmp_path: Path):
    store = EmailStore(tmp_path / "mail.sqlite3")
    action_id = _seed_failed(store, "identity", uid=7)
    failed = store.list_failed_direct_actions(
        account_id=ACCOUNT, action_types=(EmailAction.MOVE,), limit=1,
    )[0]
    with pytest.raises(ValueError, match="exact move/trash source"):
        _release(store,
            failed, source_locator=replace(failed.action.locator, uid=8),
            source_revision="source-v1", requested_at="2026-10-12T06:00:00+00:00",
            apply=True,
        )
    assert _action_row(store.path, action_id)["status"] == "failed"


def test_exhausted_retry_is_consumed_once_without_resetting_budget(tmp_path: Path):
    store = EmailStore(tmp_path / "mail.sqlite3")
    action_id = _seed_failed(store, "exhausted", uid=7)
    for index in range(3):
        failed = store.list_failed_direct_actions(
            account_id=ACCOUNT, action_types=(EmailAction.MOVE,), limit=1,
        )[0]
        assert _release(store,
            failed, source_locator=failed.action.locator, source_revision="source-v1",
            requested_at=f"2026-10-12T06:00:0{index}+00:00", apply=True,
        )
        claimed = store.claim_direct_action(
            action_id=action_id, claimed_at=f"2026-10-12T06:00:0{index}+00:00",
        )
        assert claimed is not None
        store.complete_direct_action_attempt(
            claimed, status="failed", provider_operation="MOVE",
            provider_target=claimed.locator.stable_message_identity,
            provider_result_id="", error="provider_apply_failed:TimeoutError",
            finished_at=f"2026-10-12T06:00:0{index}+00:00", retryable=False,
        )
        assert not _action_row(store.path, action_id)["next_attempt_at"]
    assert _action_row(store.path, action_id)["attempt_count"] == 4
    assert store.claim_direct_action(
        action_id=action_id, claimed_at="2026-10-12T07:00:00+00:00",
    ) is None
    assert len(store.list_action_attempts(action_id)) == 4
    EmailStore(store.path)


def test_read_only_preview_never_initializes_or_writes(tmp_path: Path, monkeypatch):
    store = EmailStore(tmp_path / "mail.sqlite3")
    _seed_failed(store, "readonly", uid=7)

    def no_initialization(*args, **kwargs):
        raise AssertionError("preview initialized the schema")

    monkeypatch.setattr(EmailStore, "_initialize", no_initialization)
    preview = ExistingReadOnlyEmailStore(store.path)
    failed = preview.list_failed_direct_actions(
        account_id=ACCOUNT, action_types=(EmailAction.MOVE,), limit=1,
    )[0]
    assert _release(preview,
        failed, source_locator=failed.action.locator, source_revision="source-v1",
        requested_at="2026-10-12T06:00:00+00:00", apply=False,
    )
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        with preview._connect() as db:
            db.execute("update actions set payload_json=payload_json where record_type='action'")


@pytest.mark.parametrize("change", [{"action_plan_id": "changed-plan"}, {"config_version": "changed-config"}, {"parameters": {"target_folder": "Other"}}])
def test_retry_rejects_changed_plan_config_or_parameters(tmp_path: Path, change):
    store = EmailStore(tmp_path / "mail.sqlite3")
    action_id = _seed_failed(store, "scope", uid=7)
    failed = store.list_failed_direct_actions(
        account_id=ACCOUNT, action_types=(EmailAction.MOVE,), limit=1,
    )[0]
    stale = replace(failed, action=replace(failed.action, **change))
    assert not _release(store,
        stale, source_locator=failed.action.locator, source_revision="source-v1",
        requested_at="2026-10-12T06:00:00+00:00", apply=True,
    )
    assert not _action_row(store.path, action_id)["next_attempt_at"]


def test_retry_rejects_a_now_claimed_action(tmp_path: Path):
    store = EmailStore(tmp_path / "mail.sqlite3")
    action_id = _seed_failed(store, "claimed", uid=7)
    failed = store.list_failed_direct_actions(
        account_id=ACCOUNT, action_types=(EmailAction.MOVE,), limit=1,
    )[0]
    assert _release(store,
        failed, source_locator=failed.action.locator, source_revision="source-v1",
        requested_at="2026-10-12T06:00:00+00:00", apply=True,
    )
    assert store.claim_direct_action(
        action_id=action_id, claimed_at="2026-10-12T06:00:00+00:00",
    ) is not None
    assert not _release(store,
        failed, source_locator=failed.action.locator, source_revision="source-v1",
        requested_at="2026-10-12T06:00:00+00:00", apply=True,
    )


@pytest.mark.parametrize("initial_attempts", [1, 3])
@pytest.mark.parametrize("operation,error", [
    ("MOVE", "provider_apply_failed:TimeoutError"),
    ("provider_factory", "provider_factory_failed:TimeoutError"),
    ("startup_recovery", "stale_processing_recovered"),
])
def test_explicit_attempt_does_not_renew_even_for_retryable_errors(tmp_path: Path, operation, error, initial_attempts):
    store = EmailStore(tmp_path / "mail.sqlite3")
    action_id = _seed_failed(store, "one-shot", uid=7)
    for _ in range(initial_attempts - 1):
        previous = store.list_failed_direct_actions(
            account_id=ACCOUNT, action_types=(EmailAction.MOVE,), limit=1,
        )[0]
        assert _release(store,
            previous, source_locator=previous.action.locator, source_revision="source-v1",
            requested_at="2026-10-12T06:00:00+00:00", apply=True,
        )
        claim = store.claim_direct_action(action_id=action_id, claimed_at="2026-10-12T06:00:00+00:00")
        assert claim is not None
        store.complete_direct_action_attempt(
            claim, status="failed", provider_operation="MOVE",
            provider_target=claim.locator.stable_message_identity, provider_result_id="",
            error="provider_apply_failed:TimeoutError", finished_at="2026-10-12T06:00:00+00:00", retryable=False,
        )
    failed = store.list_failed_direct_actions(
        account_id=ACCOUNT, action_types=(EmailAction.MOVE,), limit=1,
    )[0]
    assert _release(store,
        failed, source_locator=failed.action.locator, source_revision="source-v1",
        requested_at="2026-10-12T06:00:00+00:00", apply=True,
    )
    claimed = store.claim_direct_action(action_id=action_id, claimed_at="2026-10-12T06:00:00+00:00")
    assert claimed is not None
    store.complete_direct_action_attempt(
        claimed, status="failed", provider_operation=operation,
        provider_target=claimed.locator.stable_message_identity, provider_result_id="",
        error=error, finished_at="2026-10-12T06:00:01+00:00", retryable=True,
    )
    assert not _action_row(store.path, action_id)["next_attempt_at"]
    assert store.claim_direct_action(action_id=action_id, claimed_at="2026-10-12T08:00:00+00:00") is None
    assert not store.list_mailbox_action_states([failed.action.classification_id])[failed.action.classification_id][0]["retriable"]
    EmailStore(store.path)


def test_interrupted_explicit_claim_does_not_renew(tmp_path: Path):
    store = EmailStore(tmp_path / "mail.sqlite3")
    action_id = _seed_failed(store, "interrupted", uid=7)
    failed = store.list_failed_direct_actions(
        account_id=ACCOUNT, action_types=(EmailAction.MOVE,), limit=1,
    )[0]
    assert _release(store,
        failed, source_locator=failed.action.locator, source_revision="source-v1",
        requested_at="2026-10-12T06:00:00+00:00", apply=True,
    )
    assert store.claim_direct_action(action_id=action_id, claimed_at="2026-10-12T06:00:00+00:00") is not None
    assert store.recover_stale_processing_actions(
        stale_before="2026-10-12T07:00:00+00:00", recovered_at="2026-10-12T07:00:00+00:00",
    ) == 1
    assert not _action_row(store.path, action_id)["next_attempt_at"]
    assert store.claim_direct_action(action_id=action_id, claimed_at="2026-10-12T09:00:00+00:00") is None
    EmailStore(store.path)


@pytest.mark.parametrize("delivered", [True, False])
def test_restarted_mail_move_reads_original_outcome_without_dispatch(tmp_path, delivered):
    from app.email_classifier_contracts import EmailClassificationStatus
    from app.email_provider_actions import DeterministicEmailActionExecutor
    from app.email_worker import _run_next_direct_action
    from tests.test_email_action_reconcile import _classification, _persist_scan

    store = EmailStore(tmp_path / "mail.sqlite3")
    store.create_account(_task2_account_values(ACCOUNT))
    classification = _classification(
        status=EmailClassificationStatus.PROCESSED, message_id="restarted-move",
        actions=(EmailAction.MOVE,), action_parameters={EmailAction.MOVE: {"target_folder": "Projects"}}, uid=7,
    )
    _persist_scan(store, classification)
    action_id, = store.direct_action_ids_for_plan(classification.action_plan.action_plan_id)
    first = store.claim_direct_action(action_id=action_id, claimed_at="2026-09-25T09:10:00+00:00")
    assert first is not None
    assert store.recover_stale_processing_actions(
        stale_before="2026-09-25T09:20:00+00:00", recovered_at="2026-09-25T09:25:00+00:00",
    ) == 1

    reopened = EmailStore(store.path)
    messages = (
        {"Projects": {19: ("<restarted-move@example.com>", set())}}
        if delivered else {"INBOX": {7: ("<restarted-move@example.com>", set())}}
    )
    session = ReadOnlyFakeSession(messages=messages)
    result = _run_next_direct_action(
        reopened, lambda _account: DeterministicEmailActionExecutor(_factory(session)()),
        action_id=action_id,
    )

    assert result is not None
    assert result.status == ("done" if delivered else "failed")
    attempts = reopened.list_action_attempts(action_id)
    assert [attempt["provider_operation"] for attempt in attempts] == [
        "startup_recovery", "reconciled_readback" if delivered else "move_readback_unresolved",
    ]
    assert not _action_row(reopened.path, action_id)["next_attempt_at"]
    assert _run_next_direct_action(reopened, lambda _account: pytest.fail("already settled"), action_id=action_id) is None


@pytest.mark.parametrize(("kind", "parameters", "flags"), [
    (EmailAction.MARK_READ, {}, {"\\Seen"}),
    (EmailAction.FLAG_IMPORTANT, {}, {"\\Flagged", "$Important"}),
    (EmailAction.LABEL, {"labels": ["work"]}, {"work"}),
    (EmailAction.ARCHIVE, {}, set()),
])
@pytest.mark.parametrize("satisfied", [True, False])
def test_restarted_mail_state_records_only_exact_current_state(
    tmp_path, kind, parameters, flags, satisfied,
):
    from app.email_classifier_contracts import EmailClassificationStatus
    from app.email_provider_actions import DeterministicEmailActionExecutor
    from app.email_worker import _run_next_direct_action
    from tests.test_email_action_reconcile import _classification, _persist_scan

    store = EmailStore(tmp_path / "mail.sqlite3")
    store.create_account(_task2_account_values(ACCOUNT))
    classification = _classification(
        status=EmailClassificationStatus.PROCESSED, message_id="interrupted-state",
        actions=(kind,), action_parameters={kind: parameters}, uid=7,
    )
    _persist_scan(store, classification)
    action_id, = store.direct_action_ids_for_plan(classification.action_plan.action_plan_id)
    assert store.claim_direct_action(action_id=action_id, claimed_at="2026-09-25T09:10:00+00:00")
    assert store.recover_stale_processing_actions(
        stale_before="2026-09-25T09:20:00+00:00", recovered_at="2026-09-25T09:25:00+00:00",
    ) == 1
    message_id = "<interrupted-state@example.com>"
    messages = {"INBOX": {7: (message_id, set())}}
    if kind is EmailAction.ARCHIVE:
        messages["Archive"] = {19: (message_id, set())}
        if satisfied:
            del messages["INBOX"]
    elif satisfied:
        messages["INBOX"][7] = (message_id, flags)
    session = ReadOnlyFakeSession(
        messages=messages, permanent_flags={"\\Seen", "\\Flagged", "$Important", "\\*"},
    )
    reopened = EmailStore(store.path)
    result = _run_next_direct_action(
        reopened, lambda _account: DeterministicEmailActionExecutor(_factory(session)()), action_id=action_id,
    )

    assert result is not None
    assert bool(result.provider_result_id) is satisfied
    assert result.status == ("done" if satisfied else "failed")
    assert result.provider_operation == (
        ("reconciled_readback" if kind is EmailAction.ARCHIVE else "reconciled_state_readback")
        if satisfied else "state_readback_unresolved"
    )
    assert [row["provider_operation"] for row in reopened.list_action_attempts(action_id)] == [
        "startup_recovery", result.provider_operation,
    ]
    assert not _action_row(reopened.path, action_id)["next_attempt_at"]
    assert not {"UID STORE", "UID MOVE", "UID COPY", "SELECT"} & set(session.commands)


def test_lost_store_response_and_read_timeout_only_repeat_the_read(tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    from app.email_classifier_contracts import EmailClassificationStatus
    from app.email_provider_actions import DeterministicEmailActionExecutor, ImapDeterministicProvider
    from app import email_worker
    from tests.test_email_action_reconcile import _classification, _persist_scan
    from tests.test_email_provider_actions import FakeWritableImapSession

    class Clock(datetime):
        at = datetime.fromisoformat("2026-09-25T09:25:00+00:00")

        @classmethod
        def now(cls, tz=None):
            return cls.at.astimezone(tz)

    monkeypatch.setattr(email_worker, "datetime", Clock)
    store = EmailStore(tmp_path / "mail.sqlite3")
    store.create_account(_task2_account_values(ACCOUNT))
    classification = _classification(
        status=EmailClassificationStatus.PROCESSED, message_id="lost-store",
        actions=(EmailAction.MARK_READ,), action_parameters={}, uid=7,
    )
    _persist_scan(store, classification)
    action_id, = store.direct_action_ids_for_plan(classification.action_plan.action_plan_id)
    write = FakeWritableImapSession(
        timeout_after_store=True, messages={"INBOX": {7: ("<lost-store@example.com>", set())}},
    )
    timed_out = ReadOnlyFakeSession(messages=write.messages, fail_fetch_uids={7})
    read = ReadOnlyFakeSession(messages=write.messages)
    for session, expected in [(write, "failed"), (timed_out, "failed"), (read, "done")]:
        result = email_worker._run_next_direct_action(
            EmailStore(store.path),
            lambda _account: DeterministicEmailActionExecutor(ImapDeterministicProvider(session, account_id=ACCOUNT)),
            action_id=action_id,
        )
        assert result is not None and result.status == expected
        Clock.at += timedelta(minutes=1)
        if session is write:
            timed_out.messages = read.messages = write.messages

    assert [call[:2] for call in write.calls].count(("uid", "STORE")) == 1
    assert [entry["provider_operation"] for entry in store.list_action_attempts(action_id)] == [
        "state_readback_unresolved", "state_readback_unresolved", "reconciled_state_readback",
    ]
    assert not {"UID STORE", "SELECT"} & (set(timed_out.commands) | set(read.commands))

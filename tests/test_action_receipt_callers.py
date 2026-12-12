"""Real runtime callers retain their contracts after the receipt-table cutover."""

from tests.sent_fixtures import historical_sent_delivery

import hashlib
import json

import pytest

from app import run_entity_storage, task_entity_storage
from app.action_storage import NATIVE_EXTERNAL_ACTION_RESULT_SQL
from app.store import AgentRole, AutoReplyStore, NATIVE_AGENT_RUN_SQL
from tests.test_action_receipt_source import source_values
from tests.test_agent_turn_store import _claim_consumer, _task
from tests.test_reply_task_deferral import (
    _insert_native_external_action_result,
    _insert_retained_action_fact,
)
from tests.test_reviewed_candidate_store import _reviewed


def _update_reply_task_fixture(db, task_id, values):
    current = task_entity_storage.get_task(db, task_id)
    assert current is not None
    return task_entity_storage.update_task_cas(
        db,
        task_id=task_id,
        expected={field: current[field] for field in values},
        changes=values,
    )


def _insert_receipt_fixture(db, kind, values, *, run_id):
    if kind == "external_action_results":
        return _insert_native_external_action_result(db, values, run_id=run_id)
    return _insert_retained_action_fact(db, kind, values, run_id=run_id)


@pytest.fixture
def receipt_store(tmp_path):
    return AutoReplyStore(tmp_path / "receipt-callers.sqlite3")


@pytest.mark.parametrize("late", [False, True])
def test_candidate_receipt_idempotency_conflicts_and_late_result(receipt_store, late):
    store = receipt_store
    task, candidate, review, _ = _reviewed(store, options=False)
    execution = store.claim_candidate_execution(candidate["id"], review["id"], "worker", 60)
    attempt = store.begin_candidate_action(execution["id"], "worker", 0, "01")
    assert attempt["status"] == "dispatched"
    if late:
        store.invalidate_review_candidate(candidate["id"], "new source fact")
        with store._connect() as db:
            _update_reply_task_fixture(db, task.id, {
                "execution_generation": "next-generation", "status": "pending",
            })
    args = (execution["id"], "worker", 0, "01", "send", {"user_id": "x"})
    saved = store.record_candidate_external_action(*args, {"receipt": "原始"})
    assert store.record_candidate_external_action(*args, {"receipt": "原始"}) == saved
    with pytest.raises(ValueError, match="conflicting external action result"):
        store.record_candidate_external_action(*args, {"receipt": "different"})
    assert store.get_candidate_external_action("01") == saved
    assert store.get_candidate_external_action("1") is None
    assert store.get_verified_action_source("01")["candidate_id"] == candidate["id"]
    assert store.list_verified_candidate_actions(task.id)[0]["provider_result_json"] == '{"receipt":"原始"}'
    acknowledged = store.list_candidate_action_attempts(execution["id"])[0]
    assert (
        acknowledged["status"], acknowledged["result_json"],
        acknowledged["provider_receipt_id"], acknowledged["agent_run_id"],
    ) == ("verified", '{"receipt":"原始"}', saved["provider_receipt_id"], candidate["id"])
    outcome = store.record_candidate_action_outcome(
        execution["id"], "worker", 0, "verified", {"receipt": "原始"},
    )
    assert (
        outcome["status"], outcome["result_json"], outcome["provider_receipt_id"]
    ) == ("verified", '{"receipt":"原始"}', saved["provider_receipt_id"])
    assert store.finish_candidate_execution(execution["id"], "worker", "done", {})["status"] == "done"
    if late:
        assert store.get_reply_task(task.id).status == "pending"
    with store._connect() as db:
        assert db.execute(
            f"select count(*) from ({NATIVE_EXTERNAL_ACTION_RESULT_SQL})"
        ).fetchone()[0] == 1
        assert not db.execute("pragma foreign_key_check").fetchall()


def test_independent_delivery_receipt_keeps_first_result_and_recovery_projection(receipt_store):
    store = receipt_store
    task = _task(store)
    run = _claim_consumer(store, task).run
    store.complete_agent_run(run.id, {"outcome": "proposal"}, owner="consumer")
    values = dict(agent_run_id=run.id, external_action_key="01",
                  business_object_key=task.business_object_key, action_identity="reply",
                  operation="message.send", target_identifiers={"conversation_id": task.conversation_id},
                  conversation_id=task.conversation_id, trigger_message_id=task.trigger_message_id,
                  reply_text="Already delivered.", provider_result={"receipt": "first"})
    sent = store.record_completed_agent_message_delivery(**values)
    repeated = store.record_completed_agent_message_delivery(**(values | {"provider_result": {"receipt": "later"}}))
    assert repeated.id == sent.id
    saved = store.get_candidate_external_action("01")
    assert saved["provider_result_json"] == '{"receipt":"first"}'
    assert store.get_verified_action_source("01") is None
    with pytest.raises(ValueError, match="conflicting sent Action identity"):
        store.record_completed_agent_message_delivery(**(values | {"operation": "another-operation"}))
    with store._connect() as db:
        _update_reply_task_fixture(db, task.id, {"status": "failed", "error": "later failure"})
    assert store.resolve_reconciled_failed_reply_task(task.id, external_action_key="01")
    with store._connect() as db:
        current_run = run_entity_storage.get_run(db, run.id)
        assert current_run is not None
        assert run_entity_storage.update_run_cas(
            db,
            run_id=run.id,
            expected={"status": "completed"},
            changes={
                "status": "failed",
                "structured_error_json": '{"code":"later_failure"}',
            },
        ) is not None
    assert store.reconcile_done_reply_tasks_with_failed_current_run() == 0
    with store._connect() as db:
        _update_reply_task_fixture(db, task.id, {"status": "needs_human"})
    assert store.reconcile_failed_reply_tasks_with_recorded_deliveries() == 1
    assert store.get_reply_task(task.id).status == "done"
    assert store.get_candidate_external_action("01") == saved


@pytest.mark.parametrize("recovery", ["manual", "startup"])
@pytest.mark.parametrize("stage", ["uncertain", "continues"])
def test_message_receipt_cannot_settle_unfinished_reviewed_execution(receipt_store, recovery, stage):
    store = receipt_store
    target = {"user_id": "recipient"}
    plan = {"outcome": "proposal", "continue_after_execution": stage == "continues", "proposal": {"actions": [
        {"action_identity": "notice", "operation": "send", "target": target},
        {"action_identity": "follow-up", "operation": "update", "target": {"id": "event"}},
    ]}}
    task, candidate, review, _ = _reviewed(store, options=False, result=plan)
    execution = store.claim_candidate_execution(candidate["id"], review["id"], "worker", 60)
    store.begin_candidate_action(execution["id"], "worker", 0, "message-key")
    provider_result = {"receipt": "delivered"}
    store.record_candidate_external_action(
        execution["id"], "worker", 0, "message-key", "send", target, provider_result,
    )
    sent = store.record_completed_agent_message_delivery(
        agent_run_id=review["audit_run_id"], external_action_key="message-key",
        business_object_key=task.business_object_key, action_identity="notice", operation="send",
        target_identifiers=target, conversation_id=task.conversation_id,
        trigger_message_id=task.trigger_message_id, reply_text="Delivered notice.",
        provider_result=provider_result,
    )
    store.begin_candidate_action(execution["id"], "worker", 1, "event-key")
    if stage == "uncertain":
        error = "external_action_uncertain"
        progress_status = "uncertain"
        store.finish_candidate_execution(
            execution["id"], "worker", progress_status, {"outcome": "failed", "error": {"code": error}},
            action_outcome=(1, "uncertain", {"reason": "unknown"}),
        )
    else:
        error = "next_stage_unavailable"
        progress_status = "done"
        store.record_candidate_external_action(
            execution["id"], "worker", 1, "event-key", "update", {"id": "event"}, {"receipt": "updated"},
        )
        store.finish_candidate_execution(execution["id"], "worker", progress_status, {"outcome": "executed"})
    store.fail_reply_task(task.id, error, expected_execution_generation=task.execution_generation)

    if recovery == "manual":
        assert not store.resolve_reconciled_failed_reply_task(task.id, external_action_key="message-key")
    else:
        assert store.reconcile_failed_reply_tasks_with_recorded_deliveries() == 0

    current = store.get_reply_task(task.id)
    assert (current.status, current.error) == ("failed", error)
    assert store.get_candidate_execution(candidate["id"])["status"] == progress_status
    assert store.get_candidate_external_action(sent.external_action_key)["provider_result_json"] == '{"receipt":"delivered"}'


def test_failed_audit_receipt_preserves_the_raw_recorded_provider_body(receipt_store, monkeypatch):
    from app.business_identity import external_action_key
    from app.dingtalk_send_evidence import DingTalkSendEvidenceDriver

    store = receipt_store
    task = _task(store)
    consumer = _claim_consumer(store, task).run
    action = {"action_identity": "send", "operation": "send", "target": {"user_id": "derek"}}
    store.complete_agent_run(consumer.id, {"outcome": "proposal", "proposal": {"actions": [action]}}, owner="consumer")
    audit = store.claim_agent_run(
        task.id, task.execution_generation, role=AgentRole.AUDIT,
        proposal_revision=0, turn_attempt=0, parent_agent_run_id=consumer.id,
        operation_id="operation", owner="audit",
    ).run
    key = external_action_key(business_object_key=task.business_object_key, action_identity="send",
                              operation="send", target_identifiers=action["target"])
    raw = ' { "verification": {"state": "sent"}, "原始": [2, 1] } '
    sent = historical_sent_delivery(store,
        agent_run_id=audit.id, external_action_key=key, conversation_id=task.conversation_id,
        trigger_message_id=task.trigger_message_id, reply_text="Delivered report",
        provider_result={"verification": {"state": "sent"}},
        provider_result_json=raw, observed_at="provider-observed-clock",
    )
    with store._connect() as db:
        before = db.execute(
            "select id,action_operation,action_action_identity,action_prepared_at "
            "from actions where id=?", (sent.id,),
        ).fetchone()
        body = db.execute(
            "select id,provider_result_json,observed_at,result_digest from action_receipts "
            "where action_id=? and provider_result_json is not null", (sent.id,),
        ).fetchone()
    assert tuple(before[1:3]) == (None, None)
    assert before[3] is None and sent.sent_at == "provider-observed-clock"
    assert tuple(body[1:]) == (raw, "provider-observed-clock", None)
    store.fail_agent_run(audit.id, {"code": "codex_result_invalid"}, owner="audit")
    store.fail_reply_task(task.id, "codex_result_invalid", expected_execution_generation=task.execution_generation)
    monkeypatch.setattr(DingTalkSendEvidenceDriver, "audit_run_has_execution_evidence", lambda *args, **kwargs: True)
    assert store.reconcile_failed_audit_with_verified_delivery(task.id, audit.id)
    assert store.get_candidate_external_action(key)["provider_result_json"] == raw
    assert store.get_candidate_external_action(key)["first_agent_run_id"] == audit.id
    assert store.get_agent_run(audit.id).status == "failed"
    with store._connect() as db:
        after = db.execute(
            "select id,action_operation,action_action_identity "
            "from actions where id=?", (sent.id,),
        ).fetchone()
        body_after = db.execute(
            "select id,provider_result_json,observed_at,result_digest from action_receipts "
            "where action_id=? and provider_result_json is not null", (sent.id,),
        ).fetchone()
        binding = db.execute(
            f"select provider_receipt_id,operation,target_identifiers_json,result_digest,created_at "
            f"from ({NATIVE_EXTERNAL_ACTION_RESULT_SQL}) "
            "where external_action_key=? and provider_receipt_id=?",
            (key, body_after[0]),
        ).fetchone()
    assert after[0] == sent.id and tuple(after[1:]) == ("send", "send")
    assert tuple(body_after[:3]) == tuple(body[:3])
    assert binding[0] == body_after[0]
    digest = hashlib.sha256(json.dumps(
        {"verification": {"state": "sent"}, "原始": [2, 1]},
        sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()
    assert tuple(binding[1:4]) == ("send", '{"user_id":"derek"}', digest)
    assert binding[4]


@pytest.mark.parametrize("kind", [None, "agent_effect_intents", "agent_execution_receipts"])
def test_unstarted_run_discard_respects_independent_native_facts(receipt_store, kind):
    store = receipt_store
    task = _task(store)
    run = _claim_consumer(store, task).run
    if kind:
        with store._connect() as db:
            _insert_retained_action_fact(
                db, kind, source_values(kind, run_id=run.id), run_id=run.id,
            )
    assert store.discard_unstarted_agent_run(run.id, owner="consumer") is (kind is None)
    assert (store.get_agent_run(run.id) is None) is (kind is None)


@pytest.mark.parametrize("kind,blocker", [
    (None, None),
    ("external_action_results", "external_action_result"),
    ("agent_effect_intents", "prepared_or_dispatched_effect"),
    ("agent_execution_receipts", "prior_execution_receipt"),
])
def test_deferral_reads_each_independent_receipt_type(tmp_path, kind, blocker):
    from app.reply_task_deferral import preview_deferral
    from tests.test_reply_task_deferral import NOW, ready

    path, task_id, _ = ready(tmp_path)
    store = AutoReplyStore(path)
    task = store.get_reply_task(task_id)
    if kind:
        with store._connect() as db:
            run_id = db.execute(
                f"select id from ({NATIVE_AGENT_RUN_SQL}) where reply_task_id=?", (task_id,)
            ).fetchone()[0]
            values = source_values(kind, run_id=run_id)
            if kind == "external_action_results":
                values["business_object_key"] = task.business_object_key
            _insert_receipt_fixture(db, kind, values, run_id=run_id)
    preview = preview_deferral(path, task_id, now=NOW)
    if blocker:
        assert blocker in preview["blockers"]
        assert not preview["eligible"]
    else:
        assert preview["eligible"]


@pytest.mark.parametrize("kind", [None, "external_action_results", "agent_effect_intents", "agent_execution_receipts"])
def test_maintenance_reads_each_independent_receipt_type(tmp_path, kind):
    from app.deploy_maintenance import check_maintenance
    from app.email_store import EmailStore
    from app.repository_updater import UpgradePreconditionError
    from tests.test_reply_task_deferral import ready

    path, task_id, _ = ready(tmp_path)
    EmailStore(path)
    store = AutoReplyStore(path)
    task = store.get_reply_task(task_id)
    if kind:
        with store._connect() as db:
            run_id = db.execute(
                f"select id from ({NATIVE_AGENT_RUN_SQL}) where reply_task_id=?", (task_id,)
            ).fetchone()[0]
            values = source_values(kind, run_id=run_id)
            if kind == "external_action_results":
                values["business_object_key"] = task.business_object_key
            _insert_receipt_fixture(db, kind, values, run_id=run_id)
        reason = "prepared or completed action" if kind == "external_action_results" else "effect identity"
        with pytest.raises(UpgradePreconditionError, match=reason):
            check_maintenance(path, (task_id,))
    else:
        assert check_maintenance(path, (task_id,)).task_bindings[0][0] == task_id

from datetime import datetime, timedelta, timezone

from app.audit_web import _queue_attention_rows
from app.reviewed_sources import capture_candidate_sources
from app.store import AgentRole
from app.system_executor import SystemExecutor
from tests.test_oa_return_readback import Source, action
from tests.test_reviewed_orchestration import setup
from tests.test_system_executor import _candidate


def _failed_oa_attempt(store, *, process_id, suffix):
    from app.action_storage import update_action

    attempt_id = store.record_reply_attempt(
        conversation_id=f"oa_pending_scan:{suffix}",
        conversation_title="OA approval",
        trigger_message_id=f"scan:{suffix}",
        trigger_sender="Derek OA",
        trigger_text="Review the pending OA process",
        action="agent_run",
        sensitivity_kind="oa_approval",
        oa_process_instance_id=process_id,
        oa_task_id="original",
        send_status="failed",
    )
    with store._immediate_write_transaction() as db:
        update_action(db, "reply_attempts", attempt_id, {
            "updated_at": "2000-01-01 00:00:00",
            "send_error": "consumer_purpose_retry_exhausted",
        })
    return attempt_id


def _verified_return(store, task, context, monkeypatch, *, withhold_readback=False):
    from app.dws_client import DINGTALK_MESSAGE_TIME_ZONE

    class Clock(datetime):
        offset = timedelta()

        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + cls.offset

    monkeypatch.setattr("app.system_action_handlers.datetime", Clock)

    class SourceWithReviewedForm(Source):
        withhold = withhold_readback

        def read_oa_process_instance_openapi(self, process_id):
            result = super().read_oa_process_instance_openapi(process_id)
            if self.withhold:
                result["process_instance"]["operation_records"] = []
            return result

        def read_oa_approval_detail(self, process_id):
            value = super().read_oa_approval_detail(process_id)
            value["result"]["processInstanceId"] = process_id
            value["result"]["formValueVOS"] = [{"id": "amount", "value": "900" if self.returned else "100"}]
            return value

        def revert_oa_approval_task(self, **kwargs):
            self.calls.append(kwargs)
            self.returned = True
            event = datetime.now(timezone.utc) + timedelta(seconds=2)
            self.records[0]["date"] = event.astimezone(DINGTALK_MESSAGE_TIME_ZONE).strftime("%Y-%m-%d %H:%M:%S")
            self.destination["create_time"] = (event + timedelta(seconds=1)).astimezone(
                DINGTALK_MESSAGE_TIME_ZONE
            ).strftime("%Y-%m-%d %H:%M:%S")
            Clock.offset = timedelta(seconds=4)
            return {"success": True, "dingOpenErrcode": 0, "result": True}

    source = SourceWithReviewedForm()
    proposal = capture_candidate_sources(
        _candidate(actions=[action().model_dump(mode="json")]), context, source
    )
    consumer = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=None,
        operation_id="",
        owner="consumer",
    ).run
    store.complete_agent_run(consumer.id, proposal.model_dump(mode="json"), owner="consumer")
    candidate = store.persist_review_candidate(task, consumer, proposal)
    audit = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=consumer.id,
        operation_id="review",
        owner="audit",
    ).run
    approval = {"outcome": "approve", "candidate_digest": candidate["candidate_digest"]}
    store.complete_agent_run(audit.id, approval, owner="audit")
    review = store.record_candidate_review(candidate["id"], audit.id, approval)

    result = SystemExecutor(store, dws=source).execute(
        task, candidate["id"], review["id"], context=context
    )
    assert result.outcome == ("failed" if withhold_readback else "executed"), result.model_dump(mode="json")
    attempt_id = store.record_reply_attempt(
        conversation_id=task.conversation_id,
        conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id,
        trigger_sender=task.trigger_sender,
        trigger_text=task.trigger_text,
        action="agent_run",
        sensitivity_kind="oa_approval",
        oa_process_instance_id="process",
        oa_task_id="original",
        oa_remark="Need exact handover facts",
        send_status="uncertain",
    )
    from app.action_storage import update_action

    with store._immediate_write_transaction() as db:
        update_action(db, "reply_attempts", attempt_id, {"agent_run_id": audit.id})

    if withhold_readback:
        store.fail_reply_task(
            task.id, "external_action_uncertain",
            expected_execution_generation=task.execution_generation,
        )
        return attempt_id, source
    from app.oa_reconciliation import reconcile_oa_return_attempt

    reconciliation = reconcile_oa_return_attempt(
        store,
        source,
        attempt_id=attempt_id,
        candidate_id=candidate["id"],
        review_id=review["id"],
    )
    assert reconciliation.outcome == "executed"


def test_verified_oa_return_preserves_historical_failures_without_attention(tmp_path, monkeypatch):
    store, task, context = setup(tmp_path)
    original = _failed_oa_attempt(store, process_id="process", suffix="old")
    assert _queue_attention_rows(store) == []

    _verified_return(store, task, context, monkeypatch)

    assert _queue_attention_rows(store) == []
    assert store.get_reply_attempt(original).send_status == "failed"


def test_verified_return_for_another_process_does_not_hide_current_failed_task(tmp_path, monkeypatch):
    store, task, context = setup(tmp_path)
    other = store.ensure_reply_task(
        conversation_id="oa_pending_scan:different",
        conversation_title="Different OA approval",
        trigger_message_id="scan:different",
        trigger_create_time="2000-01-01 00:00:00",
        trigger_sender="Derek OA",
        trigger_text="Review the other pending OA process",
        single_chat=True,
        business_object_key="oa:different-process:original",
    )
    assert store.claim_reply_task(other.id) is not None
    store.fail_reply_task(
        other.id, "consumer_purpose_retry_exhausted",
        expected_execution_generation=other.execution_generation,
    )

    _verified_return(store, task, context, monkeypatch)

    assert [(row["category"], row["id"]) for row in _queue_attention_rows(store)] == [
        ("Reply task", str(other.id)),
    ]



def test_recovery_options_keep_oa_readback_bound_to_one_prior_action(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.web_api.recovery import register_reply_attempt_recovery_routes

    store, task, context = setup(tmp_path)
    attempt_id, source = _verified_return(store, task, context, monkeypatch, withhold_readback=True)
    assert len(source.calls) == 1
    reads_before_preview = source.read_calls
    app = FastAPI()
    register_reply_attempt_recovery_routes(app, lambda: store, dws_factory=lambda: source)
    client = TestClient(app)
    url = f"/api/console/recovery/reply-attempt/{attempt_id}"

    current = client.get(url).json()["item"]
    assert current["status"] == "failed"
    choice, = current["operations"]
    binding = {key: choice[key] for key in ("operation", "candidate_id", "review_id", "action_attempt_id")}
    binding["execution_generation"] = current["execution_generation"]
    assert source.read_calls == reads_before_preview

    stale = client.post(url, json={**binding, "action_attempt_id": binding["action_attempt_id"] + 1})
    assert stale.status_code == 409
    assert source.read_calls == reads_before_preview
    unknown = client.post(url, json=binding)
    assert unknown.status_code == 409, unknown.text
    assert store.get_reply_task(task.id).status == "failed"
    assert source.read_calls > reads_before_preview
    assert len(source.calls) == 1

    source.withhold = False
    verified = client.post(url, json=binding)
    assert verified.status_code == 200, verified.text
    assert verified.json()["item"]["current"]["status"] == "done"
    assert store.get_reply_attempt(attempt_id).send_status == "uncertain"

    duplicate = client.post(url, json=binding)
    assert duplicate.status_code == 409
    assert duplicate.json()["details"]["current"]["operations"] == []
    assert len(source.calls) == 1

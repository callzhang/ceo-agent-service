import json
import pytest

from app.action_storage import update_action
from app.audit_web import _queue_attention_rows
from app.web_api.attempts import build_attempt_detail
from app.web_api.status import AttentionRow
from app.store import AgentRole, AutoReplyStore
from app.dws_client import DwsClient, DwsOaApprovalCandidate
from app.task_scanners import (
    _pending_oa_task_ids_for_current_user,
    scan_pending_oa_approvals,
)


def test_current_oa_pending_node_without_attempt_is_not_attention(tmp_path):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    task = store.ensure_reply_task(
        conversation_id="oa_pending_scan:instance", conversation_title="OA",
        single_chat=True, trigger_message_id="message", trigger_sender="OA",
        trigger_text="Review leave", trigger_create_time="2026-10-13T00:00:00Z",
        business_object_key="oa:instance:node",
    )
    with store._connect() as db:
        db.execute("update tasks set status='done', updated_at='2026-10-13 00:00:00' where id=?", (task.id,))
    store.set_daily_scan_state("oa_pending", last_success_at="2026-10-13T01:00:00Z",
        cursor_json=json.dumps({"pending_business_object_keys": ["oa:instance:node"]}),
        last_error="")
    rows = _queue_attention_rows(store)
    assert not any(r["category"] == "OA approval" and r["id"] == str(task.id) for r in rows)
    store.set_daily_scan_state("oa_pending", last_success_at="2026-10-13T02:00:00Z",
        cursor_json=json.dumps({"pending_business_object_keys": []}), last_error="")
    assert _queue_attention_rows(store) == []


@pytest.mark.parametrize(
    "oa_action,show_pending,waiting_message",
    [
        ("comment", True, "钉钉仍待你审批。已在原单留言。"),
        ("comment", True, "钉钉仍待发起人补正。已在原单留言。"),
        ("approve", False, ""),
    ],
)
def test_locally_completed_oa_comment_keeps_the_current_node_pending(
    tmp_path, oa_action, show_pending, waiting_message,
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    key = "oa:instance:node"
    task = store.ensure_reply_task(
        conversation_id="oa_pending_scan:instance", conversation_title="OA",
        single_chat=True, trigger_message_id="message", trigger_sender="OA",
        trigger_text="Review expenses", trigger_create_time="2026-11-23T00:00:00Z",
        business_object_key=key,
    )
    attempt_id = store.record_reply_attempt(
        conversation_id=task.conversation_id, conversation_title="OA",
        trigger_message_id=task.trigger_message_id, trigger_sender="OA",
        trigger_text="Review expenses", action="agent_run", sensitivity_kind="general",
        oa_process_instance_id="instance", oa_task_id="node", oa_action=oa_action,
        send_status="completed",
    )
    with store._connect() as db:
        db.execute("update tasks set status='done' where id=?", (task.id,))

    def scan(keys):
        store.set_daily_scan_state(
            "oa_pending", last_success_at="2026-11-23T01:00:00Z",
            cursor_json=json.dumps({
                "pending_business_object_keys": keys,
                "pending_oa_resubmission_keys": keys if "发起人补正" in waiting_message else [],
            }), last_error="",
        )

    scan([key])
    rows = _queue_attention_rows(store)
    detail = build_attempt_detail(store, attempt_id)[1]
    if show_pending:
        assert [r["detail_url"] for r in rows if r["category"] == "OA approval"] == [f"/attempts/{attempt_id}"]
        assert detail["status"]["raw"] == "pending"
        assert waiting_message in detail["status"]["message"]
    else:
        assert not rows
        assert detail["status"]["raw"] != "pending"
    scan(["oa:instance:other-node"])
    assert _queue_attention_rows(store) == []
    assert build_attempt_detail(store, attempt_id)[1]["status"]["raw"] != "pending"
    assert store.get_reply_attempt(attempt_id).send_status == "completed"


def test_scan_names_the_exact_applicant_resubmission_node_in_the_trigger(tmp_path):
    class Provider:
        def list_pending_oa_approvals(self, **kwargs):
            return DwsClient.parse_pending_oa_approvals({"result": {"values": [
                {"processInstanceId": "instance", "title": "Account access",
                 "taskId": "rework", "activityId": "sid-startevent"},
                {"processInstanceId": "instance", "taskId": "someone-else",
                 "activityId": "sid-startevent"},
            ]}})

        def get_current_user_id(self):
            return "principal"

        def read_oa_approval_tasks(self, instance):
            return {"result": {"tasks": []}}

        def read_oa_process_instance_openapi(self, instance):
            return {"result": {"status": "RUNNING", "originatorUserid": "principal", "tasks": [
                {"taskId": "rework", "userId": "principal", "taskStatus": "RUNNING"},
                {"taskId": "someone-else", "userId": "other", "taskStatus": "RUNNING"},
            ]}}

        def read_oa_approval_records(self, instance):
            return {"result": {"operationRecords": []}}

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    assert scan_pending_oa_approvals(store, Provider()) == 1
    task, = store.list_reply_tasks(statuses=("pending",), channel="dingtalk")
    assert "发起人补正节点" in task.trigger_text
    assert "属于审批人 Derek" not in task.trigger_text
    cursor = json.loads(store.get_daily_scan_state("oa_pending")["cursor_json"])
    assert cursor["pending_oa_resubmission_keys"] == ["oa:instance:rework"]


def test_completed_oa_from_previous_cursor_is_removed_from_attention(tmp_path):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    key = "oa:instance:node"
    store.set_daily_scan_state(
        "oa_pending",
        last_success_at="2026-10-13T01:00:00Z",
        cursor_json=json.dumps({"pending_business_object_keys": [key]}),
        last_error="",
    )

    class Provider:
        def list_pending_oa_approvals(self, **kwargs):
            return []

        def read_oa_approval_tasks(self, instance):
            raise AssertionError("no task-list read is needed for an empty pending page")

        def read_oa_process_instance_openapi(self, instance):
            assert instance == "instance"
            return {
                "result": {
                    "status": "COMPLETED",
                    "processInstanceResult": "agree",
                    "tasks": [{"taskId": "node", "status": "COMPLETED"}],
                }
            }

        def get_current_user_id(self):
            return "principal"

    scan_pending_oa_approvals(store, Provider())
    assert _queue_attention_rows(store) == []
    cursor = json.loads(store.get_daily_scan_state("oa_pending")["cursor_json"])
    assert cursor["pending_business_object_keys"] == []


@pytest.mark.parametrize("new_input_during_review", [False, True])
def test_skipped_review_still_shows_a_verified_pending_oa_node(tmp_path, new_input_during_review):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    key = "oa:instance:node"
    task = store.ensure_reply_task(
        conversation_id="oa_pending_scan:instance", conversation_title="OA",
        single_chat=True, trigger_message_id="message", trigger_sender="OA",
        trigger_text="Review travel", trigger_create_time="2026-10-13T00:00:00Z",
        business_object_key=key,
    )
    claimed = store.claim_reply_task(task.id)
    assert claimed is not None
    run = store.claim_agent_run(
        task.id, task.execution_generation, role=AgentRole.CONSUMER,
        proposal_revision=0, turn_attempt=0, parent_agent_run_id=None,
        operation_id="", owner="consumer",
    ).run
    store.complete_agent_run(run.id, {"outcome": "no_action"}, owner="consumer")
    attempt_id = store.record_reply_attempt(
        conversation_id=task.conversation_id, conversation_title="OA",
        trigger_message_id=task.trigger_message_id, trigger_sender="OA",
        trigger_text=task.trigger_text, action="agent_run", sensitivity_kind="general",
        oa_process_instance_id="instance", oa_task_id="node", send_status="skipped",
    )
    if new_input_during_review:
        updated = store.ensure_reply_task(
            conversation_id=task.conversation_id, conversation_title="OA",
            single_chat=True, trigger_message_id="second-message", trigger_sender="OA",
            trigger_text="Applicant added information", trigger_create_time="2026-10-13T01:00:00Z",
            business_object_key=key,
        )
        assert updated.id == claimed.id and updated.input_version > claimed.input_version
    with store._connect() as db:
        update_action(db, "reply_attempts", attempt_id, {"agent_run_id": run.id})
        db.execute("update tasks set status='done' where id=?", (task.id,))

    def scan(keys):
        store.set_daily_scan_state("oa_pending", last_success_at="2026-10-13T01:00:00Z",
                                   cursor_json=json.dumps({"pending_business_object_keys": keys}),
                                   last_error="")

    scan([key])
    rows = [row for row in _queue_attention_rows(store) if row["category"] == "OA approval"]
    assert [row["detail_url"] for row in rows] == [f"/attempts/{attempt_id}"]
    assert AttentionRow.model_validate(rows[0]).error == ""
    detail = build_attempt_detail(store, attempt_id)[1]
    assert detail["status"]["raw"] == "pending"
    assert "钉钉仍待你审批" in detail["status"]["message"]
    assert store.get_reply_attempt(attempt_id).send_status == "skipped"
    scan(["oa:instance:other-node"])
    assert _queue_attention_rows(store) == []
    assert build_attempt_detail(store, attempt_id)[1]["status"]["raw"] == "skipped"


def test_verified_pending_node_without_a_local_task_is_not_attention_yet(tmp_path):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    store.set_daily_scan_state("oa_pending", last_success_at="2026-10-13T01:00:00Z",
        cursor_json=json.dumps({"pending_business_object_keys": ["oa:instance:second"]}),
        last_error="")
    # Attention lists a pending node through its tracked Task, and only once that
    # Task has been quiet for an hour (fe50e1176); no Task yet means nothing to show.
    assert _queue_attention_rows(store) == []


def test_scanner_retains_pending_nodes_when_detail_read_fails_after_pending_disappears(tmp_path):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    store.set_daily_scan_state("oa_pending", last_success_at="2026-10-13T01:00:00Z",
        cursor_json=json.dumps({"pending_business_object_keys": ["oa:instance:node"]}),
        last_error="")
    class Provider:
        present = True
        def list_pending_oa_approvals(self, **kwargs):
            return [DwsOaApprovalCandidate(process_instance_id="instance", title="Leave")] if self.present else []
        def read_oa_approval_tasks(self, instance):
            raise ValueError("source unavailable")
        def read_oa_process_instance_openapi(self, instance):
            raise ValueError("source unavailable")
        def get_current_user_id(self):
            return "principal"
    provider = Provider()
    scan_pending_oa_approvals(store, provider)
    cursor = json.loads(store.get_daily_scan_state("oa_pending")["cursor_json"])
    assert cursor["pending_business_object_keys"] == ["oa:instance:node"]
    provider.present = False
    scan_pending_oa_approvals(store, provider)
    cursor = json.loads(store.get_daily_scan_state("oa_pending")["cursor_json"])
    assert cursor["pending_business_object_keys"] == ["oa:instance:node"]
    assert not any(row["category"] == "OA approval" for row in _queue_attention_rows(store))


def test_pending_list_failure_cannot_erase_last_verified_pending_nodes(tmp_path):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    cursor = json.dumps({"pending_business_object_keys": ["oa:instance:node"]})
    store.set_daily_scan_state("oa_pending", last_success_at="2026-10-13T01:00:00Z",
        cursor_json=cursor, last_error="")
    class Provider:
        def list_pending_oa_approvals(self, **kwargs):
            raise ValueError("provider read failed")
        def read_oa_approval_tasks(self, instance):
            raise AssertionError("not reached")
        def read_oa_process_instance_openapi(self, instance):
            raise AssertionError("not reached")
    assert scan_pending_oa_approvals(store, Provider()) == 0
    state = store.get_daily_scan_state("oa_pending")
    assert state["cursor_json"] == cursor
    assert state["last_error"] == "provider read failed"


def test_scanner_captures_all_verified_nodes_and_never_guesses_principal(tmp_path):
    class Provider:
        principal = "principal"
        def list_pending_oa_approvals(self, **kwargs):
            return [DwsOaApprovalCandidate(process_instance_id="instance", title="Leave")]
        def get_current_user_id(self):
            if not self.principal:
                raise ValueError("identity unavailable")
            return self.principal
        def read_oa_approval_tasks(self, instance):
            return {"result": {"tasks": []}}
        def read_oa_process_instance_openapi(self, instance):
            return {"result": {"status": "RUNNING", "tasks": [
                {"taskId": "first", "userId": "principal", "taskStatus": "RUNNING"},
                {"taskId": "second", "userId": "principal", "taskStatus": "RUNNING"},
                {"taskId": "unconfirmed", "userId": "principal"},
                {"taskId": "other", "userId": "other-person", "taskStatus": "RUNNING"},
            ]}}
        def read_oa_approval_records(self, instance):
            return {"result": {"operationRecords": []}}
    provider = Provider()
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    scan_pending_oa_approvals(store, provider, max_new_items=0)
    cursor = json.loads(store.get_daily_scan_state("oa_pending")["cursor_json"])
    assert cursor["pending_business_object_keys"] == [
        "oa:instance:first", "oa:instance:second", "oa:instance:unconfirmed"
    ]
    assert _pending_oa_task_ids_for_current_user(
        {"result": {"tasks": [{"taskId": "other", "status": "RUNNING"}]}},
        current_user_id="",
    ) == []
    provider.principal = ""
    store = AutoReplyStore(tmp_path / "unknown.sqlite3")
    scan_pending_oa_approvals(store, provider, max_new_items=0)
    cursor = json.loads(store.get_daily_scan_state("oa_pending")["cursor_json"])
    assert cursor["pending_business_object_keys"] == []


@pytest.mark.parametrize("identity_known,status", [(False, "RUNNING"), (True, "")])
def test_unverified_ownership_or_status_cannot_close_human_attempt(tmp_path, identity_known, status):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    attempt_id = store.record_reply_attempt(conversation_id="oa_pending_scan:instance",
        conversation_title="OA", trigger_message_id="message", trigger_sender="OA",
        trigger_text="Review leave", action="agent_run", sensitivity_kind="general",
        oa_process_instance_id="instance", oa_task_id="node", send_status="needs_human")
    store.set_daily_scan_state("oa_pending", last_success_at="2026-10-13T01:00:00Z",
        cursor_json=json.dumps({"pending_business_object_keys": ["oa:instance:node"]}), last_error="")
    class Provider:
        def list_pending_oa_approvals(self, **kwargs):
            return [DwsOaApprovalCandidate(process_instance_id="instance", title="Leave")]
        def get_current_user_id(self):
            if not identity_known:
                raise ValueError("identity unavailable")
            return "principal"
        def read_oa_approval_tasks(self, instance):
            return {"result": {"tasks": []}}
        def read_oa_process_instance_openapi(self, instance):
            return {"result": {"status": "RUNNING", "tasks": [
                {"taskId": "node", "userId": "principal", "taskStatus": status}]}}
        def read_oa_approval_records(self, instance):
            return {"result": {"operationRecords": []}}
    scan_pending_oa_approvals(store, Provider(), max_new_items=0)
    assert store.get_reply_attempt(attempt_id).send_status == "needs_human"
    cursor = json.loads(store.get_daily_scan_state("oa_pending")["cursor_json"])
    assert cursor["pending_business_object_keys"] == ["oa:instance:node"]


def test_no_action_oa_review_is_not_a_principal_attention_candidate():
    from app.audit_web import _oa_review_candidate_action

    class Store:
        def reviewed_candidate_for_audit_run(self, run_id):
            assert run_id == 42
            return {"candidate_json": json.dumps({
                "purpose_output": {"action": "no_action"},
            })}

    assert _oa_review_candidate_action(Store(), 42) == "no_action"

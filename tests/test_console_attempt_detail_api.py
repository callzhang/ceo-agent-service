"""Evidence the Attempt detail DTO must carry for a run to be reviewable."""

import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from app.agent_contracts import AuditAgentResult, ConsumerAgentResult
from app.action_storage import insert_action, update_action
from app.audit_web import create_audit_app, handle_rerun_attempt_post
from app.dws_client import DingTalkMessage
from app.reviewed_candidates import candidate_digest
from app.store import AgentRole, AutoReplyStore
from app.web_api.attempts import (
    _consumer_result_payload as build_consumer_result_payload,
    _linked_consumer_run,
    _oa_permission_wait_projection,
    _runtime_payload,
    build_attempt_detail,
)

from app.store import NATIVE_CANDIDATE_EXECUTION_SQL


def test_attempt_detail_uses_only_public_ids(tmp_path: Path):
    store = AutoReplyStore(tmp_path / "attempt-reference.db")
    with store._connect() as db:
        def insert(public_id, title):
            insert_action(db, "reply_attempts", {
                "id": public_id, "conversation_id": title,
                "conversation_title": title, "trigger_message_id": "message",
                "trigger_sender": "sender", "trigger_text": "request",
                "action": "reply", "sensitivity_kind": "normal", "send_status": "skipped",
            })
        insert(9800, "first")
        physical_id = db.execute(
            "select id from actions where record_type='reply_attempts' and legacy_key='9800'"
        ).fetchone()[0]
    assert physical_id != 9800
    client = TestClient(create_audit_app(store.path), follow_redirects=False)
    assert build_attempt_detail(store, 9800)[0] == 200
    assert client.get("/attempts/9800").status_code == 200
    assert build_attempt_detail(store, physical_id)[0] == 404
    assert client.get(f"/attempts/{physical_id}").status_code == 404
    with store._connect() as db:
        insert(physical_id, "collision")
    assert store.get_reply_attempt(physical_id).conversation_title == "collision"
    assert build_attempt_detail(store, physical_id)[0] == 200
    response = client.get(f"/attempts/{physical_id}")
    assert response.status_code == 200
    assert "collision" in response.text


CONVERSATION = "email-thread:thread-digest"
TRIGGER = "email-action:action-digest"


def _compacted_trigger_attempt(store):
    task = _consumer_result_task(store)
    attempt_id = store.record_reply_attempt(
        conversation_id=task.conversation_id,
        conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id,
        trigger_sender=task.trigger_sender,
        trigger_text=task.trigger_text,
        action="skip", sensitivity_kind="general", send_status="skipped",
    )
    store.complete_reply_task(task.id, expected_execution_generation=task.execution_generation)
    assert store.get_reply_attempt(attempt_id).trigger_text == ""
    return attempt_id, task


def test_compacted_oa_scan_trigger_shows_recorded_source_without_chat_read(tmp_path, monkeypatch):
    from app.dws_client import DwsClient

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    oa_url = "https://aflow.dingtalk.com/detail?procInstId=process-1&taskId=node-1"
    message = DingTalkMessage(
        open_conversation_id="oa_pending_scan:process-1",
        open_message_id="oa-pending:process-1:revision:2026-11-23",
        conversation_title="审批待办",
        single_chat=True,
        sender_name="Derek OA",
        create_time="2026-11-23 10:00:00",
        content="审批待办扫描发现一条待处理审批。",
        raw_payload={"source": "oa_pending_scan"},
    )
    assert store.enqueue_reply_task(
        conversation_id=message.open_conversation_id,
        conversation_title=message.conversation_title,
        single_chat=True,
        trigger_message_id=message.open_message_id,
        trigger_create_time=message.create_time,
        trigger_sender=message.sender_name,
        trigger_text=message.content,
        trigger_message_json=message.model_dump_json(),
        channel="dingtalk",
        oa_url=oa_url,
    )
    task = store.claim_reply_task(1)
    attempt_id = store.record_reply_attempt(
        conversation_id=task.conversation_id,
        conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id,
        trigger_sender=task.trigger_sender,
        trigger_text=task.trigger_text,
        oa_url=oa_url,
        action="skip", sensitivity_kind="general", send_status="skipped",
    )
    store.complete_reply_task(task.id, expected_execution_generation=task.execution_generation)
    assert store.get_reply_attempt(attempt_id).trigger_text == ""
    monkeypatch.setattr(DwsClient, "read_exact_message_by_id", lambda *_, **__: pytest.fail("unexpected chat read"))

    client = TestClient(create_audit_app(store.path))
    detail = client.get(f"/api/console/history/{attempt_id}").json()["item"]
    assert detail["actions"]["dingtalk_url"] == "/open-dingtalk-oa-popup?url=" + quote(oa_url, safe="")
    response = client.get(detail["trigger"]["source_url"])
    assert response.status_code == 200
    trigger = response.json()["item"]
    assert trigger["title"] == "Trigger · 审批待办扫描"
    assert message.create_time in trigger["text"]
    assert "查看审批" in trigger["text"]
    assert store.get_reply_task(task.id).status == "done"
    assert store.get_reply_attempt(attempt_id).trigger_text == ""


def test_compacted_attempt_trigger_loads_exact_native_message_without_rerunning(
    tmp_path, monkeypatch,
):
    from app.dws_client import DwsClient, DwsError

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    attempt_id, task = _compacted_trigger_attempt(store)
    calls = []

    def read_message(_self, command):
        calls.append(command[1:])
        return {
            "contractVersion": "im.message-list.v1",
            "complete": True,
            "messagesComplete": True,
            "hasMore": False,
            "failures": [],
            "messages": [{
                "conversationId": task.conversation_id,
                "messageId": task.trigger_message_id,
                "sender": "Avery",
                "senderId": "native-sender",
                "createTime": task.trigger_create_time,
                "text": task.trigger_text,
            }],
        }

    def unresolved_reply_sender(_self, _message):
        raise DwsError("sender directory lookup failed", code="native_reply_sender_unresolved")

    monkeypatch.setattr(DwsClient, "run_json", read_message)
    monkeypatch.setattr(DwsClient, "resolve_native_reply_sender", unresolved_reply_sender)
    client = TestClient(create_audit_app(store.path))
    detail = client.get(f"/api/console/history/{attempt_id}").json()["item"]
    assert detail["trigger"]["source_url"] == f"/api/console/history/{attempt_id}/trigger"
    assert calls == []  # Source I/O does not block the rest of the Attempt page.
    response = client.get(detail["trigger"]["source_url"])
    assert response.status_code == 200
    assert response.json()["item"]["text"] == f"Avery: {task.trigger_text}"
    assert "钉钉" in response.json()["item"]["title"]
    assert calls == [[
        "chat", "+messages-mget", "--msg-ids", task.trigger_message_id,
        "--no-reactions", "--no-threads", "--format", "json",
    ]]
    assert store.get_reply_task(task.id).status == "done"
    assert store.get_reply_task(task.id).input_compacted
    assert store.get_reply_attempt(attempt_id).trigger_text == ""


@pytest.mark.parametrize("outcome", ["missing", "wrong_identity", "wrong_conversation", "provider_error", "empty"])
def test_compacted_attempt_trigger_reports_source_read_result(tmp_path, monkeypatch, outcome):
    from app.dws_client import DwsClient, DwsError

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    attempt_id, task = _compacted_trigger_attempt(store)

    def read_message(*_args, **_kwargs):
        if outcome == "provider_error":
            raise DwsError("provider unavailable")
        if outcome == "missing":
            return None
        message = DingTalkMessage.model_validate_json(task.trigger_message_json)
        return message.model_copy(update={
            "open_message_id": "other-message" if outcome == "wrong_identity" else task.trigger_message_id,
            "open_conversation_id": "other-conversation" if outcome == "wrong_conversation" else task.conversation_id,
            "content": "" if outcome == "empty" else "Other source",
        })

    monkeypatch.setattr(DwsClient, "read_exact_message_by_id", read_message)
    response = TestClient(create_audit_app(store.path)).get(f"/api/console/history/{attempt_id}/trigger")
    if outcome == "provider_error":
        assert response.status_code == 503
        assert response.json()["code"] == "trigger_source_unavailable"
    else:
        assert response.status_code == 200
        text = response.json()["item"]["text"]
        assert ("无文本内容" if outcome == "empty" else "无法读取") in text
        assert "Other source" not in text


def test_compacted_trigger_uses_bound_input_native_conversation_not_queue_alias(tmp_path, monkeypatch):
    from app.dws_client import DwsClient

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    message = DingTalkMessage(
        open_conversation_id="native-conversation", open_message_id="native-message",
        conversation_title="Direct chat", single_chat=True, sender_name="Sender",
        create_time="2026-11-06 10:00:00", content="Original request",
    )
    store.enqueue_reply_task(
        conversation_id="queue-alias", conversation_title=message.conversation_title,
        single_chat=True, trigger_message_id=message.open_message_id,
        trigger_sender=message.sender_name, trigger_create_time=message.create_time,
        trigger_text=message.content, trigger_message_json=message.model_dump_json(),
    )
    task = store.claim_reply_task(1)
    attempt_id = store.record_reply_attempt(
        conversation_id=task.conversation_id, conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id, trigger_sender=task.trigger_sender,
        trigger_text=task.trigger_text, action="skip", sensitivity_kind="general", send_status="skipped",
    )
    store.complete_reply_task(task.id, expected_execution_generation=task.execution_generation)
    calls = []

    def read_message(_self, message_id, *, conversation_title, single_chat):
        calls.append((message_id, conversation_title, single_chat))
        return message

    monkeypatch.setattr(DwsClient, "read_exact_message_by_id", read_message)
    response = TestClient(create_audit_app(store.path)).get(f"/api/console/history/{attempt_id}/trigger")
    assert response.status_code == 200
    assert response.json()["item"]["text"] == "Sender: Original request"
    assert calls == [("native-message", "Direct chat", True)]


def test_stored_attempt_trigger_never_calls_provider(tmp_path, monkeypatch):
    from app.dws_client import DwsClient

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    task = _consumer_result_task(store)
    attempt_id = store.record_reply_attempt(
        conversation_id=task.conversation_id, conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id, trigger_sender=task.trigger_sender,
        trigger_text=task.trigger_text, action="reply", sensitivity_kind="general",
    )
    monkeypatch.setattr(DwsClient, "read_exact_message_by_id", lambda *_, **__: pytest.fail("unexpected provider read"))
    client = TestClient(create_audit_app(store.path))
    response = client.get(f"/api/console/history/{attempt_id}/trigger")
    assert response.status_code == 200
    assert response.json()["item"]["text"] == f"Avery: {task.trigger_text}"
    assert client.get("/api/console/history/99999999/trigger").status_code == 404

CONSUMER_EVENTS = [
    {
        "tool": "read_thread",
        "call_id": "call-consumer",
        "args": {"conversation_id": CONVERSATION},
        "output": "3 条邮件",
    }
]
AUDIT_EVENTS = [
    {
        "tool": "unsubscribe_email",
        "call_id": "call-audit",
        "args": {"task_id": 1},
        "output": '{"outcome": "skipped_no_reliable_entry"}',
    }
]


@pytest.mark.parametrize("run_status", ["completed", "failed", "running"])
def test_runtime_payload_preserves_business_status_separately(
    tmp_path: Path, run_status: str
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    task = _consumer_result_task(store)
    run = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=None,
        operation_id="audit-result-status",
        owner="audit-status-test",
    ).run
    runtime = store.claim_agent_runtime_attempt(
        run.id, "codex_oauth", "codex_cli", "local_oauth", "test-model"
    )
    store.complete_agent_runtime_attempt(runtime.id, "", "", 0, 0)
    if run_status == "failed":
        run = store.fail_agent_run(
            run.id, {"code": "provider_risk_rejected"}, owner="audit-status-test"
        )
    elif run_status == "completed":
        run = store.complete_agent_run(
            run.id, {"outcome": "returned"}, owner="audit-status-test"
        )
    before = store.list_agent_runtime_attempts(run.id)

    payload = _runtime_payload([run], store)

    assert payload[0]["status"] == "completed"
    assert payload[0]["run_status"] == run_status
    assert store.get_agent_run(run.id) == run
    assert store.list_agent_runtime_attempts(run.id) == before


def test_claude_native_range_has_runtime_neutral_viewer_link(
    tmp_path: Path, monkeypatch,
) -> None:
    from app import native_trajectory

    native = tmp_path / "claude.jsonl"
    native.write_text('{"type":"assistant","message":{"content":[]}}\n')
    monkeypatch.setattr(native_trajectory, "claude_session_path", lambda *_: native)
    run = SimpleNamespace(
        id=1, role=AgentRole.CONSUMER, execution_generation="initial",
        proposal_revision=0, turn_attempt=0, status="completed",
    )
    attempt = SimpleNamespace(
        id=72, runtime_kind="claude_cli", session_id="claude-session",
        transcript_start=0, transcript_end=1, attempt_number=1,
        route_name="claude", credential_mode="local_oauth", model="test",
        status="completed", failure_code="", failover_permitted=False,
        first_effect_started_at="", created_at="", finished_at="",
    )
    store = SimpleNamespace(
        list_agent_runtime_attempts_for_runs=lambda _ids: {1: [attempt]}
    )

    [entry] = _runtime_payload([run], store)
    assert entry["session_available"] is True
    assert entry["session_url"] == "/runtime-attempts/72/trajectory"
    assert entry["native_reason"] == ""


def test_runtime_payload_uses_batch_runtime_attempt_lookup(tmp_path: Path, monkeypatch):
    store = AutoReplyStore(tmp_path / "runtime-payload-batch.sqlite3")
    task = _consumer_result_task(store)
    run = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=None,
        operation_id="runtime-batch",
        owner="audit-runtime-batch",
    ).run
    runtime = store.claim_agent_runtime_attempt(
        run.id, "codex_oauth", "codex_cli", "local_oauth", "test-model"
    )
    batch_calls = []
    original_batch = store.list_agent_runtime_attempts_for_runs

    def record_batch(run_ids):
        batch_calls.append(run_ids)
        return original_batch(run_ids)

    monkeypatch.setattr(store, "list_agent_runtime_attempts_for_runs", record_batch)
    monkeypatch.setattr(
        store,
        "list_agent_runtime_attempts",
        lambda _run_id: pytest.fail("per-run runtime attempt query was used"),
    )

    payload = _runtime_payload([run], store)

    assert [item["attempt_number"] for item in payload] == [runtime.attempt_number]
    assert batch_calls == [[run.id]]


def test_attempt_detail_distinguishes_verified_wechat_delivery_from_failed_execution(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from app import task_entity_storage
    from tests.wechat.support import approve_delivery, create_wechat_delivery

    store = AutoReplyStore(tmp_path / "wechat-delivery.sqlite3")
    task = store.ensure_reply_task(
        channel="wechat", conversation_id="wx-peer", conversation_title="Alex",
        single_chat=True, trigger_message_id="wx-trigger",
        trigger_create_time="2026-07-28T10:00:00", trigger_sender="Alex", trigger_text="Question",
    )
    delivery_id = create_wechat_delivery(
        store, reply_task_id=task.id, account_id="acct", target_type="direct",
        target_id="wx-peer", conversation_id="wx-peer", reply_text="Answer",
    )
    approve_delivery(store, delivery_id)
    reviewed = store.current_reviewed_candidate(task.id, task.execution_generation)
    execution = store.claim_candidate_execution(reviewed["id"], reviewed["review_id"], "worker", 60)
    store.finish_candidate_execution(
        execution["id"], "worker", "failed", {"summary": "target_open_failed"},
    )
    attempt_id = store.record_reply_attempt(
        conversation_id=task.conversation_id, conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id, trigger_sender="Alex", trigger_text="Question",
        action="agent_run", sensitivity_kind="normal", send_status="failed", channel="wechat",
    )
    store.mark_wechat_delivery_sending(delivery_id)
    store.set_wechat_delivery_status(delivery_id, "sent")
    with store._connect() as db:
        update_action(db, "reply_attempts", attempt_id, {"agent_run_id": reviewed["audit_run_id"]})
        assert task_entity_storage.update_task_cas(
            db, task_id=task.id, expected={"status": "pending"},
            changes={"status": "failed", "error": "external_action_failed"},
        )
    client = TestClient(create_audit_app(store.path))
    url = f"/api/console/history/{attempt_id}"
    initial = client.get(url).json()["item"]
    assert initial["system_execution"]["status"] == "failed"
    assert initial["what_happened"]["reached_the_outside_world"] is False
    assert initial["system_execution"].get("verified_wechat_delivery") is None

    sent_at = datetime.now(timezone.utc).isoformat()
    delivery = store.get_wechat_delivery_by_id(delivery_id)
    assert store.settle_failed_wechat_task_from_delivery(
        task.id, expected_execution_generation=task.execution_generation,
        delivery_id=delivery_id, task_status="done",
        evidence={"delivery_id": delivery_id, "readback": {
            "message_id": "wx-outbound", "account_id": "acct", "conversation_id": "wx-peer",
            "direction": "outbound", "sent_at": sent_at, "text": delivery.reply_text,
        }},
    )
    item = client.get(url).json()["item"]
    assert item["status"]["raw"] == "done"
    assert item["system_execution"]["verified_wechat_delivery"] == {
        "message_id": "wx-outbound", "sent_at": sent_at,
    }
    assert item["what_happened"]["reached_the_outside_world"] is True
    assert item["status"]["attention"]["external_effect"] == "已通过微信读回核验回复已发送。"
    assert item["system_execution"]["status"] == "failed"
    assert item["system_execution"]["summary"] == "target_open_failed"

    monkeypatch.setattr(
        store, "get_wechat_delivery_for_task",
        lambda _task_id: delivery.model_copy(update={"execution_generation": "superseded"}),
    )
    _, mismatched = build_attempt_detail(store, attempt_id)
    assert mismatched["system_execution"].get("verified_wechat_delivery") is None
    assert mismatched["what_happened"]["reached_the_outside_world"] is False
    assert "已通过微信读回" not in mismatched["status"]["message"]


def test_attempt_detail_does_not_promote_current_uncertain_execution_to_done(tmp_path: Path):
    store = AutoReplyStore(tmp_path / "uncertain-current-execution.sqlite3")
    task = _consumer_result_task(store)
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
    candidate_body = {"outcome": "proposal", "proposal": {"actions": []}}
    store.complete_agent_run(consumer.id, candidate_body, owner="consumer")
    candidate = store.persist_review_candidate(task, consumer, candidate_body)
    audit = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=consumer.id,
        operation_id="uncertain-projection-audit",
        owner="audit",
    ).run
    audit_body = {"outcome": "approve", "candidate_digest": candidate["candidate_digest"]}
    store.complete_agent_run(audit.id, audit_body, owner="audit")
    review = store.record_candidate_review(candidate["id"], audit.id, audit_body)
    execution = store.claim_candidate_execution(candidate["id"], review["id"], "executor", 60)
    store.finish_candidate_execution(
        execution["id"], "executor", "uncertain",
        {"summary": "Provider receipt is pending", "error": {"code": "external_action_uncertain"}},
    )
    attempt_id = store.record_reply_attempt(
        conversation_id=task.conversation_id,
        conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id,
        trigger_sender="Avery",
        trigger_text="Publish the reviewed update.",
        action="agent_run",
        sensitivity_kind="general",
        send_status="failed",
    )
    with store._connect() as db:
        update_action(db, "reply_attempts", attempt_id, {
            "agent_run_id": audit.id,
            "send_error": "external_action_uncertain",
            "resolved_at": "2026-10-16 00:00:00",
            "resolution": "Business follow-up closed; original external receipt remains unverified.",
        })
        assert db.execute(
            "update tasks set status='done' where id=? and kind='reply'",
            (task.id,),
        ).rowcount == 1

    status, payload = build_attempt_detail(store, attempt_id)

    assert status == 200
    assert payload["status"]["raw"] == "uncertain"
    assert payload["system_execution"]["status"] == "uncertain"
    assert next(item["value"] for item in payload["metadata"] if item["label"] == "send status") == "uncertain"


def test_oa_access_wait_projects_verified_request_and_current_retry_state():
    from app.consumer_purpose_retry import PurposeRetryBudget, RETRY_REQUESTED

    business_key = "oa:test-process:task-104"
    task = SimpleNamespace(
        id=104, business_object_key=business_key, status="pending",
        error=RETRY_REQUESTED,
    )
    budget = PurposeRetryBudget
    key = budget(None, business_key, "oa").key
    state = {
        "receipt": "verified-request-key",
        "requested_at": "2026-10-20T21:21:24+00:00",
        "deadline": "2026-10-23T21:21:24+00:00",
        "next_at": "2026-10-20T21:26:24+00:00",
        "count": 1,
        "reservations": ["104:g:1:1"],
        "review": "1117",
    }
    store = SimpleNamespace(get_service_state=lambda requested: json.dumps(state) if requested == key else "")
    reviewed = {
        "candidate_json": json.dumps({
            "purpose_output": {"purpose": "oa", "action": "request_access"}
        })
    }
    execution = {
        "actions": [{
            "operation": "comment", "status": "verified",
            "receipt": {
                "external_action_key": "verified-request-key",
                "provider_result": {"operation_record": {"date": 1792531284020}},
            },
        }]
    }

    projected = _oa_permission_wait_projection(
        store, task, reviewed, execution,
        historical_error="external_action_uncertain",
        audit_note="Action request_access was not verified",
    )

    assert projected is not None
    assert projected["current_status"] == "pending"
    assert projected["current_error"] == RETRY_REQUESTED
    assert projected["historical_error"] == "external_action_uncertain"
    assert projected["operation_time"] == "2026-10-20T21:21:24Z"
    assert "等待权限开通" in projected["status_message"]
    assert "尚不表示权限已开通" in projected["status_message"]
    assert "系统执行回执随后确认评论已送达" in projected["audit_explanation"]


@pytest.mark.parametrize(
    ("task_status", "task_error", "budget_receipt", "budget_closed"),
    [
        ("done", "", "verified-request-key", False),
        ("pending", "external_action_uncertain", "verified-request-key", False),
        ("pending", "consumer_purpose_retry_requested", "different-request-key", False),
        ("pending", "consumer_purpose_retry_requested", "verified-request-key", True),
    ],
)
def test_oa_access_wait_does_not_project_without_current_bound_retry_receipt(
    task_status: str, task_error: str, budget_receipt: str, budget_closed: bool,
):
    from app.consumer_purpose_retry import PurposeRetryBudget

    business_key = "oa:test-process:task-104"
    task = SimpleNamespace(
        id=104, business_object_key=business_key, status=task_status, error=task_error,
    )
    key = PurposeRetryBudget(None, business_key, "oa").key
    state = {
        "receipt": budget_receipt,
        "requested_at": "2026-10-20T21:21:24+00:00",
        "deadline": "2026-10-23T21:21:24+00:00",
        "next_at": "2026-10-20T21:26:24+00:00",
        "count": 1,
        "reservations": ["104:g:1:1"],
        "review": "1117",
        "closed": budget_closed,
    }
    store = SimpleNamespace(
        get_service_state=lambda requested: json.dumps(state) if requested == key else ""
    )
    reviewed = {
        "candidate_json": json.dumps({
            "purpose_output": {"purpose": "oa", "action": "request_access"}
        })
    }
    execution = {
        "actions": [{
            "operation": "comment", "status": "verified",
            "receipt": {
                "external_action_key": "verified-request-key",
                "provider_result": {"operation_record": {"date": 1792531284020}},
            },
        }]
    }

    projected = _oa_permission_wait_projection(
        store, task, reviewed, execution,
        historical_error="external_action_uncertain",
        audit_note="Action request_access was not verified",
    )

    assert projected is None


def test_linked_consumer_run_falls_back_to_latest_consumer_sibling():
    audit = type("Run", (), {"id": 3, "role": "audit", "parent_agent_run_id": None})()
    old = type("Run", (), {"id": 1, "role": "consumer", "turn_attempt": 0, "proposal_revision": 0})()
    latest = type("Run", (), {"id": 2, "role": "consumer", "turn_attempt": 1, "proposal_revision": 0})()
    assert _linked_consumer_run(audit, [old, latest, audit]) is latest


def test_consumer_result_prefers_current_generation_when_attempt_has_no_run_id():
    old_failed = type(
        "Run",
        (),
        {
            "id": 99,
            "role": "consumer",
            "status": "failed",
            "turn_attempt": 4,
            "proposal_revision": 0,
            "final_result_json": "",
                "adopted_result_json": "",
            "structured_error_json": '{"code":"service_restart_before_effect"}',
        },
    )()
    partial_result = _consumer_result_payload(confidence=0.97, risk="low")
    partial_result.pop("information_completeness")
    partial_result.pop("rule_coverage")
    current = type(
        "Run",
        (),
        {
            "id": 100,
            "role": "consumer",
            "status": "completed",
            "turn_attempt": 0,
            "proposal_revision": 0,
                "adopted_result_json": json.dumps(partial_result),
            "structured_error_json": "",
        },
    )()

    result = build_consumer_result_payload(None, [old_failed, current], [current], None)

    assert result["confidence"] == "97%"
    assert result["risk"] == "low"
    assert result["error_reason"] == ""


def test_attempt_detail_loads_task_runs_when_attempt_has_no_run_id(tmp_path: Path):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    task = _consumer_result_task(store)
    consumer = _complete_consumer_run(store, task, owner="task-run-fallback")
    attempt_id = _finalize_consumer_result_attempt(store, task, consumer)
    with store._immediate_write_transaction() as db:
        update_action(db, "reply_attempts", attempt_id, {"agent_run_id": None})
    _, item = build_attempt_detail(store, attempt_id)
    assert item is not None
    assert item["consumer_result"]["confidence"] == "82%"


TRIGGER_PAYLOAD = {
    "schema": "email_agent_action.v1",
    "lifecycle_version": "email_unsubscribe_audited_v2",
    "account_id": "mailbox",
    "action_identity": TRIGGER,
    "action_type": "unsubscribe",
    "category": "junk",
    "classification_id": 42,
    "action_plan_id": "email-action-plan:plan-digest",
    "action_plan_version": 1,
    "stable_message_identity": "mailbox:message-id:<msg@host>",
    "thread_identity": "thread-digest",
    "action_parameters": {
        "candidate_source": "body_html_https",
        "instruction": "Private execution detail that must not remain in completed input",
    },
}


def _consumer_result_payload(
    *,
    confidence: float = 0.82,
    information_completeness: float = 0.75,
    rule_coverage: float = 1.0,
    risk: str = "medium",
) -> dict[str, object]:
    return {
        "outcome": "proposal",
        "summary": "Publish the reviewed update.",
        "proposal": {
            "objective": "Publish the reviewed update.",
            "actions": [
                {
                    "description": "Publish the update.",
                    "action_identity": "publish-reviewed-update",
                    "capability": "dingtalk-chat",
                    "operation": "send_to_group",
                    "target": {"conversation_id": "cid-consumer-api-result"},
                    "payload": {"text": "Reviewed update"},
                }
            ],
            "sourced_facts": [],
            "authored_judgment": "The update is ready to publish.",
        },
        "decision_options": [],
        "error": {
            "code": "",
            "retryable": False,
            "authorization_required": False,
        },
        "risk": risk,
        "confidence": confidence,
        "rule_coverage": rule_coverage,
        "information_completeness": information_completeness,
    }


def _consumer_result_task(store: AutoReplyStore, *, business_object_key: str = ''):
    assert store.enqueue_reply_task(
        conversation_id="cid-consumer-api-result",
        conversation_title="Consumer API result",
        single_chat=False,
        trigger_message_id="msg-consumer-api-result",
        trigger_create_time="2026-09-14 09:00:00",
        trigger_sender="Avery",
        trigger_text="Publish the reviewed update.",
        trigger_message_json=json.dumps(
            {
                "open_conversation_id": "cid-consumer-api-result",
                "open_message_id": "msg-consumer-api-result",
                "conversation_title": "Consumer API result",
                "single_chat": False,
                "sender_name": "Avery",
                "create_time": "2026-09-14 09:00:00",
                "content": "Publish the reviewed update.",
            }
        ),
        execution_generation="consumer-api-result-generation",
        business_object_key=business_object_key,
    )
    task = store.claim_reply_task(1)
    assert task is not None
    return task


def _complete_consumer_run(
    store: AutoReplyStore,
    task,
    *,
    owner: str,
    payload: dict[str, object] | None = None,
    proposal_revision: int = 0,
    parent_agent_run_id: int | None = None,
):
    run = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=proposal_revision,
        turn_attempt=0,
        parent_agent_run_id=parent_agent_run_id,
        operation_id="",
        owner=owner,
    ).run
    return store.complete_agent_run(
        run.id, payload or _consumer_result_payload(), owner=owner
    )


def _complete_audit_run(store: AutoReplyStore, task, consumer, *, owner: str, proposal_revision: int = 0):
    candidate = store.adopted_candidate_for_consumer_run(consumer.id)
    assert candidate is not None
    run = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=proposal_revision,
        turn_attempt=0,
        parent_agent_run_id=consumer.id,
        operation_id=f"audit-{owner}",
        owner=owner,
    ).run
    return store.complete_agent_run(
        run.id,
        {
            "outcome": "approve",
            "summary": "The reviewed update was published.",
            "proposal_revision": proposal_revision,
            "candidate_digest": candidate["candidate_digest"],
            "feedback": None,
            "error": {"code": "", "retryable": False, "authorization_required": False},
            "risk": "low",
            "confidence": 1.0,
            "rule_coverage": 1.0,
            "information_completeness": 1.0,
        },
        owner=owner,
    )


def _finalize_consumer_result_attempt(store: AutoReplyStore, task, terminal_run) -> int:
    return store.finalize_orchestrated_reply_task(
        task_id=task.id,
        expected_execution_generation=task.execution_generation,
        run_id=terminal_run.id,
        task_status="done",
        task_error="",
        available_at="",
        conversation_id=task.conversation_id,
        conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id,
        trigger_sender=task.trigger_sender,
        trigger_text=task.trigger_text,
        audit_tool_events_json="[]",
        audit_summary="The reviewed update was published.",
        send_status="completed",
        send_error="",
        channel="dingtalk",
    )


def _failed_provider_risk_attempt(
    store: AutoReplyStore, *, error: dict[str, object]
):
    task = _consumer_result_task(store)
    consumer = _complete_consumer_run(store, task, owner="risk-guard-consumer")
    audit = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=consumer.id,
        operation_id="audit-risk-guard",
        owner="risk-guard-audit",
    ).run
    audit = store.fail_agent_run(audit.id, error, owner="risk-guard-audit")
    attempt_id = store.finalize_orchestrated_reply_task(
        task_id=task.id,
        expected_execution_generation=task.execution_generation,
        run_id=audit.id,
        task_status="failed",
        task_error="provider_risk_rejected",
        available_at="",
        conversation_id=task.conversation_id,
        conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id,
        trigger_sender=task.trigger_sender,
        trigger_text=task.trigger_text,
        audit_tool_events_json="[]",
        audit_summary="The runtime refused this outbound action.",
        send_status="failed",
        send_error="agent_reported_failure",
        channel="dingtalk",
    )
    return task, audit, attempt_id


@pytest.mark.parametrize(
    "error",
    [
        {"code": "provider_risk_rejected"},
        {"code": "agent_reported_failure", "source_code": "provider_risk_rejected"},
    ],
)
def test_provider_risk_rejection_disables_history_rerun_and_explains_why(
    tmp_path: Path, error: dict[str, object]
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    _task, _run, attempt_id = _failed_provider_risk_attempt(store, error=error)

    status, item = build_attempt_detail(store, attempt_id)

    assert status == 200
    assert item is not None
    assert item["actions"]["can_rerun"] is False
    assert "此入口不能重放历史候选" in item["actions"]["rerun_block_reason"]
    assert "此入口不能重放历史候选" in item["status"]["message"]
    assert "提交新候选并重新审核" in item["failure_reason"]


def test_provider_risk_rejection_is_blocked_at_the_rerun_handler(tmp_path: Path):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    task, _run, attempt_id = _failed_provider_risk_attempt(
        store,
        error={"code": "agent_reported_failure", "source_code": "provider_risk_rejected"},
    )

    status, _headers, body = handle_rerun_attempt_post(store, attempt_id)

    unchanged_task = store.get_reply_task(task.id)
    assert status == 409
    assert "此入口不能重放历史候选" in body
    assert unchanged_task is not None
    assert unchanged_task.status == "failed"
    assert unchanged_task.manual_rerun_attempt_id == 0


def test_same_attempt_and_reviewer_revision_allow_only_three_manual_reruns(
    tmp_path: Path,
):
    from app.store import ManualRerunConflict

    store = AutoReplyStore(tmp_path / "manual-rerun-budget.sqlite3")
    original = _consumer_result_task(store)
    consumer = _complete_consumer_run(store, original, owner="manual-budget-original")
    attempt_id = store.finalize_orchestrated_reply_task(
        task_id=original.id,
        expected_execution_generation=original.execution_generation,
        run_id=consumer.id,
        task_status="failed",
        task_error="consumer_source_failed",
        available_at="",
        conversation_id=original.conversation_id,
        conversation_title=original.conversation_title,
        trigger_message_id=original.trigger_message_id,
        trigger_sender=original.trigger_sender,
        trigger_text=original.trigger_text,
        audit_tool_events_json="[]",
        audit_summary="Source read failed.",
        send_status="failed",
        send_error="consumer_source_failed",
        channel="dingtalk",
    )

    def rerun(source_attempt_id: int):
        return store.enqueue_manual_rerun_reply_task(
            conversation_id=original.conversation_id,
            conversation_title=original.conversation_title,
            single_chat=original.single_chat,
            trigger_message_id=original.trigger_message_id,
            trigger_create_time=original.trigger_create_time,
            trigger_sender=original.trigger_sender,
            trigger_text=original.trigger_text,
            trigger_message_json=original.trigger_message_json,
            oa_url=original.oa_url,
            attempt_id=source_attempt_id,
            channel=original.channel,
        )

    task = None
    for _ in range(3):
        task = rerun(attempt_id)
        duplicate = rerun(attempt_id)
        assert duplicate.execution_generation == task.execution_generation
        assert duplicate.input_version == task.input_version
        claimed = store.claim_reply_task(task.id)
        assert claimed is not None
        store.fail_reply_task(
            task.id,
            "consumer_source_failed",
            expected_execution_generation=claimed.execution_generation,
        )

    assert task is not None
    before_exhausted_rerun = store.get_reply_task(task.id)
    assert before_exhausted_rerun is not None
    with pytest.raises(ManualRerunConflict, match="three manual retries"):
        rerun(attempt_id)
    after_exhausted_rerun = store.get_reply_task(task.id)
    assert after_exhausted_rerun is not None
    assert (
        after_exhausted_rerun.execution_generation
        == before_exhausted_rerun.execution_generation
    )
    assert after_exhausted_rerun.input_version == before_exhausted_rerun.input_version

    new_attempt_id = store.record_reply_attempt(
        conversation_id=original.conversation_id,
        conversation_title=original.conversation_title,
        trigger_message_id=original.trigger_message_id,
        trigger_sender=original.trigger_sender,
        trigger_text=original.trigger_text,
        action="agent_run",
        sensitivity_kind="low",
        codex_reason="A new reviewer correction is available.",
        send_status="failed",
        channel=original.channel,
    )
    revised_task = rerun(new_attempt_id)
    assert revised_task.status == "pending"


class _FakeEmailStore:
    """The two email reads the Attempt DTO needs, with real row shapes."""

    def get_classification(self, classification_id: int) -> dict[str, object] | None:
        if classification_id != 42:
            return None
        return {
            "subject": "有 4 种新图像风格等你尝试",
            "sender": "noreply@email.openai.com",
            "folder": "已删除邮件",
            "received_at": "Sat, 12 Sep 2026 06:18:39 +0000",
            "rfc_message_id": "<msg@host>",
        }

    def get_email_unsubscribe_receipt(self, action_identity: str) -> dict[str, object] | None:
        if action_identity != TRIGGER:
            return None
        return {
            "outcome": "skipped_no_reliable_entry",
            "evidence": "page-not-operable",
            "result_text": "host='r.openai.com' control_count=0 modelled_controls=0",
            "receipt_id": "unsubscribe-receipt:5fd912d9:no_reliable_entry",
            "entry_reference": "unsubscribe-entry:870a914f",
            "entry_url": "https://r.openai.com/asm/unsubscribe?token=private-token",
            "started_at": "2026-09-12T06:21:29+00:00",
            "completed_at": "2026-09-12T06:21:29+00:00",
        }

    def list_email_unsubscribe_steps(self, action_identity: str) -> list[dict[str, object]]:
        if action_identity != TRIGGER:
            return []
        return [
            {
                "sequence": 1,
                "operation": "open_entry",
                "state": "skipped_no_reliable_entry",
            }
        ]


def _seed_email_attempt(store: AutoReplyStore, *, with_agent_runs: bool) -> int:
    store.enqueue_reply_task(
        conversation_id=CONVERSATION,
        conversation_title="Email unsubscribe",
        single_chat=True,
        trigger_message_id=TRIGGER,
        trigger_create_time="2026-09-12 06:18:39",
        trigger_sender="noreply@email.openai.com",
        trigger_text="Immutable ActionPlan authorizes unsubscribe.",
        execution_generation="initial",
        channel="email",
        trigger_message_json=json.dumps(TRIGGER_PAYLOAD),
    )
    attempt_id = store.record_reply_attempt(
        conversation_id=CONVERSATION,
        conversation_title="Email unsubscribe",
        trigger_message_id=TRIGGER,
        trigger_sender="noreply@email.openai.com",
        trigger_text="Immutable ActionPlan authorizes unsubscribe.",
        action="agent_run",
        sensitivity_kind="general",
        send_status="skipped",
        channel="email",
        codex_session_id="session-audit",
        codex_transcript_start_line=0,
        codex_transcript_end_line=59,
        audit_tool_events_json=json.dumps(AUDIT_EVENTS),
    )
    if not with_agent_runs:
        return attempt_id
    task = next(
        task for task in store.list_reply_tasks(limit=10)
        if task.conversation_id == CONVERSATION
        and task.trigger_message_id == TRIGGER
    )
    consumer = store.claim_agent_run(
        task.id, task.execution_generation, role=AgentRole.CONSUMER,
        proposal_revision=0, turn_attempt=0, parent_agent_run_id=None,
        operation_id="", owner="history-fixture",
    ).run
    consumer_runtime = store.claim_agent_runtime_attempt(
        consumer.id, "codex_oauth", "codex_cli", "local_oauth", "test-model"
    )
    store.complete_agent_runtime_attempt(
        consumer_runtime.id, "session-consumer", "", 0, 42
    )
    with store._connect() as db:
        db.execute(
            "update runs set session_id=?,transcript_start=0,transcript_end=42 where id=?",
            ("session-consumer", consumer.id),
        )
    candidate_body = {"outcome": "proposal", "proposal": {"actions": []}}
    store.complete_agent_run(consumer.id, candidate_body, owner="history-fixture")
    candidate = store.persist_review_candidate(task, consumer, candidate_body)
    audit = store.claim_agent_run(
        task.id, task.execution_generation, role=AgentRole.AUDIT,
        proposal_revision=0, turn_attempt=0, parent_agent_run_id=consumer.id,
        operation_id="history-fixture-audit", owner="history-fixture",
    ).run
    audit_runtime = store.claim_agent_runtime_attempt(
        audit.id, "codex_oauth", "codex_cli", "local_oauth", "test-model"
    )
    store.complete_agent_runtime_attempt(
        audit_runtime.id, "session-audit", "", 0, 59
    )
    with store._connect() as db:
        db.execute(
            "update runs set session_id=?,transcript_start=0,transcript_end=59 where id=?",
            ("session-audit", audit.id),
        )
    audit_body = {"outcome": "approve", "candidate_digest": candidate["candidate_digest"]}
    store.complete_agent_run(audit.id, audit_body, owner="history-fixture")
    store.record_candidate_review(candidate["id"], audit.id, audit_body)
    with store._connect() as db:
        update_action(db, "reply_attempts", attempt_id, {"agent_run_id": audit.id})
    return attempt_id


@pytest.fixture
def readable_transcripts(monkeypatch):
    """Serve both roles' transcript slices without a Codex session on disk."""
    slices = {
        ("session-consumer", 0, 42): CONSUMER_EVENTS,
        ("session-audit", 0, 59): AUDIT_EVENTS,
    }
    monkeypatch.setattr(
        "app.codex_history.find_codex_session_path",
        lambda session_id, **_kwargs: Path(f"/sessions/{session_id}.jsonl"),
    )
    monkeypatch.setattr(
        "app.audit_web.extract_codex_audit_events_from_session",
        lambda session_id, start_line=0, end_line=None: slices.get(
            (session_id, start_line, end_line or 0), []
        ),
    )


def test_email_attempt_is_not_presented_as_a_dingtalk_conversation(tmp_path: Path):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    attempt_id = _seed_email_attempt(store, with_agent_runs=False)

    status, item = build_attempt_detail(store, attempt_id)

    assert status == 200
    assert item is not None
    # An email thread identity cannot open a DingTalk conversation, so the page
    # must not offer one.
    assert item["conversation"]["label"] == "邮件"
    assert item["actions"]["dingtalk_url"] == ""


def test_failed_direct_unsubscribe_detail_stays_failed_without_attention_or_retry(
    tmp_path: Path,
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    store.enqueue_reply_task(
        conversation_id="email-thread:unsubscribe-fence",
        conversation_title="Email unsubscribe",
        single_chat=True,
        trigger_message_id="unsubscribe-fence-message",
        trigger_create_time="2026-10-16 00:00:00",
        trigger_sender="recommendations@example.test",
        trigger_text="Immutable ActionPlan authorizes unsubscribe.",
        execution_generation="initial",
        channel="email",
    )
    task = store.get_reply_task_for_message(
        "email-thread:unsubscribe-fence", "unsubscribe-fence-message", channel="email"
    )
    assert task is not None
    error = "email_unsubscribe_outcome_unresolved: unsubscribe execution requires reconciliation"
    attempt_id = store.record_reply_attempt(
        conversation_id=task.conversation_id,
        conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id,
        trigger_sender=task.trigger_sender,
        trigger_text=task.trigger_text,
        action="direct_unsubscribe",
        sensitivity_kind="email",
        send_status="failed",
        codex_reason=error,
        audit_summary=error,
        channel="email",
    )
    claimed = store.claim_reply_task(task.id)
    assert claimed is not None
    store.fail_reply_task(
        task.id, error, expected_execution_generation=task.execution_generation
    )

    status, item = build_attempt_detail(
        store, attempt_id, email_store_factory=_FakeEmailStore
    )

    assert status == 200
    assert item is not None
    assert item["status"]["raw"] == "failed"
    assert item["status"]["attention"]["kind"] == ""
    assert item["status"]["requires_decision"] is False
    assert item["actions"]["action_label"] == "失败已记录"
    assert item["actions"]["can_rerun"] is False
    assert item["what_happened"]["open_for_human"] is False
    assert "执行结果未确认" in item["status"]["message"]


def test_oa_attempt_detail_opens_the_original_approval_link(tmp_path: Path):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    approval_url = (
        "https://aflow.dingtalk.com/dingtalk/mobile/homepage.htm?"
        "corpid=ding-example&procInstId=proc-1&taskId=&dinghash=approval#approval"
    )
    stored_url = "https://aflow.dingtalk.com/detail?procInstId=proc-1&taskId="
    trigger_text = f"审批通知\n[{approval_url}]({approval_url})"
    trigger_json = json.dumps(
        {"content": trigger_text, "raw_payload": {"source": "dingtalk_notification"}},
        ensure_ascii=False,
    )
    store.enqueue_reply_task(
        conversation_id="cid-oa-link",
        conversation_title="OA审批",
        single_chat=False,
        trigger_message_id="msg-oa-link",
        trigger_create_time="2026-09-28 09:00:00",
        trigger_sender="OA审批",
        trigger_text=trigger_text,
        trigger_message_json=trigger_json,
        oa_url=stored_url,
        channel="dingtalk",
    )
    attempt_id = store.record_reply_attempt(
        conversation_id="cid-oa-link",
        conversation_title="OA审批",
        trigger_message_id="msg-oa-link",
        trigger_sender="OA审批",
        trigger_text=trigger_text,
        action="oa_approval",
        sensitivity_kind="general",
        send_status="completed",
        channel="dingtalk",
        oa_process_instance_id="proc-1",
        oa_url=stored_url,
    )

    status, item = build_attempt_detail(store, attempt_id)

    assert status == 200
    assert item is not None
    assert item["oa"]["url"] == approval_url
    assert item["actions"]["dingtalk_url"] == (
        "/open-dingtalk-oa-popup?url=" + quote(approval_url, safe="")
    )


def test_attempt_detail_reaches_every_role_transcript(
    tmp_path: Path, readable_transcripts
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    attempt_id = _seed_email_attempt(store, with_agent_runs=True)

    _, item = build_attempt_detail(store, attempt_id)

    assert item is not None
    sessions = {session["role"]: session for session in item["agent_sessions"]}
    assert set(sessions) == {"consumer", "audit"}
    # The Consumer transcript exists on disk; linking only the Attempt's own
    # session id made it unreachable from the console.
    assert sessions["consumer"]["url"].startswith("/runtime-attempts/")
    assert sessions["audit"]["url"].startswith("/runtime-attempts/")
    # The calls live in the Agent record at those URLs, not copied here.
    assert "tool_uses" not in sessions["consumer"]
    assert item["tool_uses"] == []


def test_missing_transcript_does_not_resurrect_copied_attempt_calls(
    tmp_path: Path, monkeypatch
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    attempt_id = _seed_email_attempt(store, with_agent_runs=True)
    monkeypatch.setattr(
        "app.codex_history.find_codex_session_path",
        lambda _session_id, **_kwargs: None,
    )

    _, item = build_attempt_detail(store, attempt_id)

    assert item is not None
    assert all(session["url"].startswith("/runtime-attempts/") for session in item["agent_sessions"])
    assert item["tool_uses"] == []


def test_email_attempt_carries_its_message_and_unsubscribe_receipt(tmp_path: Path):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    attempt_id = _seed_email_attempt(store, with_agent_runs=False)

    local = _FakeEmailStore().get_email_unsubscribe_receipt(TRIGGER)
    local.pop("entry_url")
    local["journal"] = _FakeEmailStore().list_email_unsubscribe_steps(TRIGGER)
    store.update_reply_attempt(attempt_id, mail_action_result_json=json.dumps(local))

    _, item = build_attempt_detail(store, attempt_id, email_store_factory=_FakeEmailStore)

    assert item is not None
    email = item["email"]
    assert email["classification_url"] == "/email?tab=list&selected=42"
    assert email["subject"] == "有 4 种新图像风格等你尝试"
    assert email["folder"] == "已删除邮件"
    assert email["action_type"] == "unsubscribe"
    assert email["candidate_source"] == "body_html_https"
    # Without the receipt, the page cannot say what the authorized action did.
    assert email["unsubscribe"]["outcome"] == "skipped_no_reliable_entry"
    assert email["unsubscribe"]["evidence"] == "page-not-operable"
    assert "r.openai.com" in email["unsubscribe"]["result_text"]
    # The private entry is execution input, not receipt evidence.  It must
    # never cross the Attempt API boundary, where clicking it would bypass the
    # recorded skipped outcome and start a separate external operation.
    assert "entry_url" not in email["unsubscribe"]
    assert email["unsubscribe"]["steps"] == [
        {"sequence": 1, "operation": "open_entry", "state": "skipped_no_reliable_entry"}
    ]


def test_completed_email_attempt_keeps_adopted_metadata_after_input_compaction(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    attempt_id = _seed_email_attempt(store, with_agent_runs=False)
    _, before = build_attempt_detail(
        store, attempt_id, email_store_factory=_FakeEmailStore,
    )
    assert before is not None
    original_email = before["email"]
    assert original_email["category"] == "junk"
    assert original_email["candidate_source"] == "body_html_https"

    task = store.get_reply_task_for_message(CONVERSATION, TRIGGER, channel="email")
    assert task is not None
    claimed = store.claim_reply_task(task.id)
    assert claimed is not None
    store.complete_reply_task(
        task.id, expected_execution_generation=claimed.execution_generation,
    )
    compacted = store.get_reply_task(task.id)
    assert compacted is not None and compacted.input_compacted
    assert compacted.trigger_text == ""
    projection = json.loads(compacted.trigger_message_json)
    assert projection["category"] == "junk"
    assert projection["action_parameters"] == {
        "candidate_source": "body_html_https"
    }

    _, after = build_attempt_detail(
        store, attempt_id, email_store_factory=_FakeEmailStore,
    )
    assert after is not None
    assert after["email"] == original_email


def test_non_email_attempt_has_no_email_context(tmp_path: Path):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    attempt_id = store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="技术部",
        trigger_message_id="msg-1",
        trigger_sender="Xiaomin",
        trigger_text="这个怎么处理？",
        action="send_reply",
        sensitivity_kind="general",
        send_status="sent",
    )

    _, item = build_attempt_detail(store, attempt_id, email_store_factory=_FakeEmailStore)

    assert item is not None
    assert item["email"] is None


@pytest.mark.parametrize("channel", ["dingtalk", "wechat", None])
def test_history_detail_does_not_initialize_unrelated_email_store(
    tmp_path: Path, monkeypatch, channel
):
    from tests.test_console_web_api import _client

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    attempt_id = 999999
    if channel is not None:
        attempt_id = store.record_reply_attempt(
            channel=channel,
            conversation_id="context-test",
            conversation_title="Context test",
            trigger_message_id="message-test",
            trigger_sender="Sender",
            trigger_text="Status request",
            action="send_reply",
            sensitivity_kind="general",
            send_status="failed",
        )

    def unrelated_email_store(_path):
        raise AssertionError("non-email history must not scan email durable state")

    with _client(tmp_path) as client:
        monkeypatch.setattr("app.audit_web.EmailStore", unrelated_email_store)
        response = client.get(f"/api/console/history/{attempt_id}")

    assert response.status_code == (404 if channel is None else 200)
    if channel is not None:
        assert response.json()["item"]["email"] is None


def test_email_history_detail_reuses_initialized_store_and_reads_fresh_context(
    tmp_path: Path, monkeypatch
):
    from tests.test_console_web_api import _client

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    attempt_id = _seed_email_attempt(store, with_agent_runs=False)
    local = _FakeEmailStore().get_email_unsubscribe_receipt(TRIGGER)
    local.pop("entry_url")
    local["journal"] = _FakeEmailStore().list_email_unsubscribe_steps(TRIGGER)
    store.update_reply_attempt(attempt_id, mail_action_result_json=json.dumps(local))
    initializations = []
    reads = []

    class FreshEmailStore(_FakeEmailStore):
        def get_classification(self, classification_id):
            reads.append(classification_id)
            result = super().get_classification(classification_id)
            return {**result, "subject": f"Revision {len(reads)}"}

    def email_store_factory(path, **kwargs):
        initializations.append((path, kwargs))
        return FreshEmailStore()

    monkeypatch.setattr("app.audit_web.EmailStore", email_store_factory)
    with _client(tmp_path) as client:
        assert len(initializations) == 1
        first = client.get(f"/api/console/history/{attempt_id}")
        second = client.get(f"/api/console/history/{attempt_id}")

    assert first.status_code == second.status_code == 200
    assert len(initializations) == 1
    assert initializations[0][1]["validate_rows"] is False
    assert len(reads) == 2
    assert first.json()["item"]["email"]["subject"] == "Revision 1"
    assert second.json()["item"]["email"]["subject"] == "Revision 2"
    assert second.json()["item"]["email"]["unsubscribe"]["evidence"] == "page-not-operable"


def test_email_store_validation_failure_does_not_block_unrelated_web_routes(
    tmp_path: Path, monkeypatch
):
    from app.email_store import EmailPersistenceCorruption
    from tests.test_console_web_api import _client

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    attempt_id = _seed_email_attempt(store, with_agent_runs=False)

    def invalid_email_store(_path, **_kwargs):
        raise EmailPersistenceCorruption("test-invalid-email-state")

    monkeypatch.setattr("app.audit_web.EmailStore", invalid_email_store)
    with _client(tmp_path) as client:
        assert client.get("/healthz").status_code == 200
        with pytest.raises(EmailPersistenceCorruption, match="test-invalid-email-state"):
            client.get(f"/api/console/history/{attempt_id}")


def test_codex_session_roles_resolve_both_transcripts_of_one_attempt(tmp_path: Path):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    attempt_id = _seed_email_attempt(store, with_agent_runs=True)

    consumer = store.list_codex_session_attempt_roles("session-consumer")
    audit = store.list_codex_session_attempt_roles("session-audit")

    # The Attempt row stores only the last role's session, so matching on it
    # left the Consumer transcript with no business record at all.
    assert consumer == [{"id": attempt_id, "status": "skipped", "role": "consumer"}]
    assert audit == [{"id": attempt_id, "status": "skipped", "role": "audit"}]


def test_attempt_detail_api_projects_latest_effective_run_result_read_only(
    tmp_path: Path,
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    task = _consumer_result_task(store)
    consumer = _complete_consumer_run(store, task, owner="consumer-api")
    audit = _complete_audit_run(store, task, consumer, owner="audit-api")
    _complete_consumer_run(
        store,
        task,
        owner="later-consumer-api",
        proposal_revision=1,
        parent_agent_run_id=audit.id,
        payload=_consumer_result_payload(
            confidence=0.10,
            information_completeness=0.20,
            rule_coverage=0.30,
            risk="high",
        ),
    )
    attempt_id = _finalize_consumer_result_attempt(store, task, audit)
    before = {
        "attempt": store.get_reply_attempt(attempt_id),
        "task": store.get_reply_task(task.id),
        "consumer": store.get_agent_run(consumer.id),
        "audit": store.get_agent_run(audit.id),
        "runs": store.list_agent_runs_for_task_generation(
            task.id, task.execution_generation
        ),
    }

    status, item = build_attempt_detail(store, attempt_id)

    assert status == 200
    assert item is not None
    assert store.get_reply_attempt(attempt_id) == before["attempt"]
    assert store.get_reply_task(task.id) == before["task"]
    assert store.get_agent_run(consumer.id) == before["consumer"]
    assert store.get_agent_run(audit.id) == before["audit"]
    assert store.list_agent_runs_for_task_generation(
        task.id, task.execution_generation
    ) == before["runs"]
    assert item["consumer_result"] == {
        "confidence": "10%",
        "information_completeness": "20%",
        "rule_coverage": "30%",
        "risk": "high",
        "error_reason": "",
        "current_run": None,
        "from_run_id": audit.id + 1,
    }


def test_attempt_detail_api_projects_direct_terminal_consumer_result(tmp_path: Path):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    task = _consumer_result_task(store)
    consumer = _complete_consumer_run(store, task, owner="direct-consumer-api")
    attempt_id = _finalize_consumer_result_attempt(store, task, consumer)

    status, item = build_attempt_detail(store, attempt_id)

    assert status == 200
    assert item is not None
    assert item["consumer_result"] == {
        "confidence": "82%",
        "information_completeness": "75%",
        "rule_coverage": "100%",
        "risk": "medium",
        "error_reason": "",
        "current_run": None,
        "from_run_id": consumer.id,
    }


def test_attempt_detail_names_a_recorded_delivery_when_the_task_is_done(
    tmp_path: Path,
):
    """A queue-level `done` must not hide a chat reply the ledger proves sent."""
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    task = _consumer_result_task(store)
    consumer = _complete_consumer_run(store, task, owner="delivery-status-api")
    attempt_id = _finalize_consumer_result_attempt(store, task, consumer)
    store.record_sent_reply(
        task.conversation_id,
        task.trigger_message_id,
        "The reviewed update was sent.",
        send_result_json='{"openTaskId":"provider-task-1"}',
    )

    status, item = build_attempt_detail(store, attempt_id)

    assert status == 200
    assert item is not None
    assert item["status"]["raw"] == "done"
    assert item["status"]["message"] == "已向 Consumer API result 发送回复，并已记录投递回执。"


def test_attempt_detail_labels_a_manual_rerun_as_not_audit_feedback(tmp_path: Path, monkeypatch):
    from app.dws_client import DingTalkMessage, DwsClient
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    task = _consumer_result_task(store)
    monkeypatch.setattr(DwsClient, "read_message_by_id",
                        lambda *_: DingTalkMessage.model_validate_json(task.trigger_message_json))
    consumer = _complete_consumer_run(store, task, owner="manual-rerun-api")
    attempt_id = _finalize_consumer_result_attempt(store, task, consumer)

    status, _, _ = handle_rerun_attempt_post(store, attempt_id)
    assert status == 303

    _, item = build_attempt_detail(store, attempt_id)

    assert item is not None
    assert {"label": "当前批次", "value": "人工重新处理：不是审核反馈后的复审。"} in item["metadata"]


@pytest.mark.parametrize(
    ("stored_result", "failure", "expected_error"),
    [
        ({"outcome": "proposal", "raw_marker": "raw-malformed-marker"}, None, "Consumer 结果不符合当前契约"),
        (None, {"code": "consumer_source_failed", "detail": "Source read failed"}, "Source read failed"),
    ],
)
def test_attempt_detail_api_marks_unavailable_consumer_result_per_field(
    tmp_path: Path,
    stored_result: dict[str, object] | None,
    failure: dict[str, str] | None,
    expected_error: str,
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    task = _consumer_result_task(store)
    if failure is None:
        consumer = _complete_consumer_run(store, task, owner="malformed-api")
        with store._immediate_write_transaction() as db:
            db.execute(
                "update run_adopted_results set candidate_json=? where consumer_run_id=?",
                (json.dumps(stored_result), consumer.id),
            )
    else:
        claimed = store.claim_agent_run(
            task.id,
            task.execution_generation,
            role=AgentRole.CONSUMER,
            proposal_revision=0,
            turn_attempt=0,
            parent_agent_run_id=None,
            operation_id="",
            owner="failed-api",
        ).run
        consumer = store.fail_agent_run(claimed.id, failure, owner="failed-api")
    attempt_id = _finalize_consumer_result_attempt(store, task, consumer)

    status, item = build_attempt_detail(store, attempt_id)

    assert status == 200
    assert item is not None
    result = item["consumer_result"]
    assert result["confidence"] == "—"
    assert result["information_completeness"] == "—"
    assert result["rule_coverage"] == "—"
    assert result["risk"] == "—"
    assert result["error_reason"] == expected_error
    assert "raw-malformed-marker" not in json.dumps(result)


def test_attempt_detail_api_preserves_valid_metrics_from_partial_consumer_result(
    tmp_path: Path,
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    task = _consumer_result_task(store)
    consumer = _complete_consumer_run(store, task, owner="partial-api")
    partial = _consumer_result_payload(confidence=0.97, risk="low")
    partial.pop("information_completeness")
    partial.pop("rule_coverage")
    with store._immediate_write_transaction() as db:
        db.execute(
            "update run_adopted_results set candidate_json=? where consumer_run_id=?",
            (json.dumps(partial), consumer.id),
        )
    attempt_id = _finalize_consumer_result_attempt(store, task, consumer)

    status, item = build_attempt_detail(store, attempt_id)

    assert status == 200
    assert item is not None
    assert item["consumer_result"] == {
        "confidence": "97%",
        "information_completeness": "100%",
        "rule_coverage": "100%",
        "risk": "low",
        "error_reason": "",
        "current_run": None,
        "from_run_id": consumer.id,
    }


def test_attempt_detail_api_marks_completed_consumer_without_result_unavailable(
    tmp_path: Path,
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    task = _consumer_result_task(store)
    consumer = _complete_consumer_run(store, task, owner="missing-result-api")
    with store._immediate_write_transaction() as db:
        db.execute(
            "update run_adopted_results set candidate_json='' where consumer_run_id=?",
            (consumer.id,),
        )
    attempt_id = _finalize_consumer_result_attempt(store, task, consumer)

    _, item = build_attempt_detail(store, attempt_id)

    assert item is not None
    assert item["consumer_result"] == {
        "confidence": "—",
        "information_completeness": "—",
        "rule_coverage": "—",
        "risk": "—",
            "error_reason": "Consumer 已采用业务结果不可用",
        "current_run": None,
    }


def test_attempt_detail_api_recovers_consumer_when_audit_parent_link_is_missing(
    tmp_path: Path,
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    task = _consumer_result_task(store)
    consumer = _complete_consumer_run(store, task, owner="missing-consumer-api")
    audit = _complete_audit_run(store, task, consumer, owner="missing-audit-api")
    attempt_id = _finalize_consumer_result_attempt(store, task, audit)
    with store._immediate_write_transaction() as db:
        db.execute("update runs set parent_id=null where id=?", (audit.id,))

    _, item = build_attempt_detail(store, attempt_id)

    assert item is not None
    assert item["consumer_result"]["confidence"] == "100%"
    assert item["consumer_result"]["from_run_id"] == audit.id
    assert item["consumer_result"]["error_reason"] == ""


def test_attempt_detail_api_recovers_consumer_when_audit_parent_is_invalid(
    tmp_path: Path,
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    task = _consumer_result_task(store)
    consumer = _complete_consumer_run(store, task, owner="wrong-role-consumer-api")
    audit = _complete_audit_run(store, task, consumer, owner="wrong-role-audit-api")
    attempt_id = _finalize_consumer_result_attempt(store, task, audit)
    with store._immediate_write_transaction() as db:
        db.execute("update runs set parent_id=? where id=?", (audit.id, audit.id))

    _, item = build_attempt_detail(store, attempt_id)

    assert item is not None
    assert item["consumer_result"]["confidence"] == "100%"
    assert item["consumer_result"]["from_run_id"] == audit.id
    assert item["consumer_result"]["error_reason"] == ""


def test_attempt_detail_api_keeps_old_metrics_while_current_generation_is_pending_then_running(
    tmp_path: Path,
    monkeypatch,
):
    from app.dws_client import DingTalkMessage, DwsClient
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    task = _consumer_result_task(store)
    monkeypatch.setattr(DwsClient, "read_message_by_id",
                        lambda *_: DingTalkMessage.model_validate_json(task.trigger_message_json))
    consumer = _complete_consumer_run(store, task, owner="completed-api")
    attempt_id = _finalize_consumer_result_attempt(store, task, consumer)

    status, _, _ = handle_rerun_attempt_post(store, attempt_id)
    assert status == 303
    _, pending = build_attempt_detail(store, attempt_id)

    assert pending is not None
    assert pending["consumer_result"] == {
        "confidence": "82%",
        "information_completeness": "75%",
        "rule_coverage": "100%",
        "risk": "medium",
        "error_reason": "",
        "current_run": {"id": None, "status": "pending"},
        "from_run_id": consumer.id,
    }

    current_task = store.claim_reply_task(task.id)
    assert current_task is not None
    running = store.claim_agent_run(
        current_task.id,
        current_task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=None,
        operation_id="",
        owner="running-api",
    ).run

    _, running_detail = build_attempt_detail(store, attempt_id)

    assert running_detail is not None
    assert running_detail["consumer_result"] == {
        "confidence": "82%",
        "information_completeness": "75%",
        "rule_coverage": "100%",
        "risk": "medium",
        "error_reason": "",
        "current_run": {"id": running.id, "status": "running"},
        "from_run_id": consumer.id,
    }


@pytest.mark.parametrize('error,refused', [
    ({'code': 'provider_risk_rejected', 'retryable': False}, True),
    ({'code': 'agent_reported_failure', 'source_code': 'provider_risk_rejected'}, True),
    ({
        'code': 'operation_unavailable',
        'source': 'agent',
        'source_code': 'operation_unavailable',
        'reported_summary': '已定位原会议。录制接口找不到录制件，当前任务无法读取独立摘要。',
    }, False),
    ({'code': 'source_read_failed', 'detail': 'provider_risk_rejected'}, False),
    ({'code': 'source_read_failed', 'nested': {'code': 'provider_risk_rejected'}}, False),
    (['provider_risk_rejected'], False),
    ('malformed-json', False),
])
def test_failed_attempt_rerun_presentation_uses_structured_historical_refusal(
    tmp_path: Path, error, refused: bool,
):
    from app.audit_web import render_attempt_detail
    store = AutoReplyStore(tmp_path / 'worker.sqlite3')
    task = _consumer_result_task(store)
    run = store.claim_agent_run(task.id, task.execution_generation, role=AgentRole.AUDIT,
        proposal_revision=0, turn_attempt=0, parent_agent_run_id=None,
        operation_id='refusal-display', owner='test').run
    # A later failed generation must still describe the original refusal.
    raw = error if error == 'malformed-json' else json.dumps(error)
    with store._connect() as db:
        db.execute(
            "update runs set status='failed',structured_error_json=? where id=?",
            (raw, run.id),
        )
        assert db.execute(
            "update tasks set status='failed',error='agent_reported_failure' "
            "where id=? and kind='reply'",
            (task.id,),
        ).rowcount == 1
    attempt_id = store.record_reply_attempt(
        conversation_id=task.conversation_id, conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id, trigger_sender=task.trigger_sender,
        trigger_text=task.trigger_text, action='send_reply', sensitivity_kind='normal',
        send_status='failed', channel='dingtalk',
    )
    with store._connect() as db:
        update_action(db, "reply_attempts", attempt_id, {"agent_run_id": run.id})
    before = store.get_agent_run(run.id)
    _, item = build_attempt_detail(store, attempt_id)
    assert item['actions']['can_rerun'] is (not refused)
    assert item['actions']['rerun_url'] == f'/api/console/history/{attempt_id}/rerun'
    expected_label = '重新评估候选' if refused else '重新处理'
    assert item['actions']['rerun_label'] == expected_label
    assert item['actions']['rerun_confirmation'] == (
        '确认重新评估候选？不会重放历史被拒执行。' if refused else '确认重新处理这条 Attempt？'
    )
    if refused:
        assert '此入口不能重放历史候选' in item['status']['message']
        assert item['actions']['rerun_block_reason'] == item['status']['message']
    else:
        assert item['status']['message'] == '这次处理没有完成。'
    if isinstance(error, dict) and 'reported_summary' in error:
        assert item['what_happened']['stopped_because'] == {
            'kind': 'agent',
            'code': 'operation_unavailable',
            'sentence': error['reported_summary'],
        }
        assert error['reported_summary'] in item['failure_reason']
        assert '重试或反馈' not in item['failure_reason']
    status, html = render_attempt_detail(store, attempt_id)
    assert status == 200
    assert (f'>{expected_label}</button>' in html) is (not refused)
    assert ('此入口不能重放历史候选' in html) is refused
    assert ('历史候选不可重放' in html) is refused
    assert store.get_agent_run(run.id) == before
    assert store.get_reply_task(task.id).status == 'failed'
    with store._connect() as db:
        assert db.execute(f'select count(*) from ({NATIVE_CANDIDATE_EXECUTION_SQL})').fetchone()[0] == 0


def test_resolved_terminal_oa_attempt_has_no_history_rerun_action(tmp_path: Path):
    store = AutoReplyStore(tmp_path / "terminal-oa-rerun.sqlite3")
    process_id = "terminal-process"
    task_id = "terminal-task"
    conversation_id = f"oa_pending_scan:{process_id}"
    trigger_id = f"oa-pending:{process_id}:revision-1:2026-10-24"
    trigger = {
        "open_conversation_id": conversation_id,
        "open_message_id": trigger_id,
        "conversation_title": "审批待办",
        "single_chat": True,
        "sender_name": "Derek OA",
        "create_time": "2026-10-24T10:00:00Z",
        "content": "Review this OA process.",
    }
    store.enqueue_reply_task(
        conversation_id=conversation_id,
        conversation_title="审批待办",
        single_chat=True,
        trigger_message_id=trigger_id,
        trigger_create_time="2026-10-24T10:00:00Z",
        trigger_sender="Derek OA",
        trigger_text="Review this OA process.",
        trigger_message_json=json.dumps(trigger),
        oa_url=f"https://aflow.dingtalk.com/detail?procInstId={process_id}&taskId={task_id}",
        business_object_key=f"oa:{process_id}:{task_id}",
        execution_generation="terminal-review-generation",
    )
    task = store.claim_reply_task(1)
    assert task is not None
    store.complete_reply_task(
        task.id, expected_execution_generation=task.execution_generation
    )
    with store._connect() as db:
        db.execute("update tasks set status='skipped' where id=?", (task.id,))
    attempt_id = store.record_reply_attempt(
        conversation_id=conversation_id,
        conversation_title="审批待办",
        trigger_message_id=trigger_id,
        trigger_sender="Derek OA",
        trigger_text="Review this OA process.",
        action="agent_run",
        sensitivity_kind="general",
        send_status="skipped",
        channel="dingtalk",
        oa_process_instance_id=process_id,
        oa_task_id=task_id,
        oa_url=f"https://aflow.dingtalk.com/detail?procInstId={process_id}&taskId={task_id}",
        oa_action="review",
    )
    with store._connect() as db:
        update_action(db, "reply_attempts", attempt_id, {
            "reviewer_feedback": "Review again.",
            "resolved_at": "2026-10-24 18:00:00",
            "resolution": "The source OA task was verified terminal.",
        })

    status, item = build_attempt_detail(store, attempt_id)

    assert status == 200
    assert item is not None
    assert item["status"]["raw"] == "skipped"
    assert item["actions"]["can_rerun"] is False
    assert item["actions"]["rerun_block_reason"] == "The source OA task was verified terminal."
    response_status, _, response_body = handle_rerun_attempt_post(store, attempt_id)
    assert response_status == 409
    assert "The source OA task was verified terminal." in response_body


@pytest.mark.parametrize("resolved,matching_task,task_closed", [
    (False, True, False), (True, True, False), (False, False, False), (False, True, True),
])
def test_current_unresolved_oa_needs_human_exposes_manual_reassessment_only_when_bound(
    tmp_path: Path, resolved: bool, matching_task: bool, task_closed: bool,
):
    store = AutoReplyStore(tmp_path / "oa-needs-human-rerun.sqlite3")
    process_id = "policy-review-process"
    oa_task_id = "policy-review-task"
    conversation_id = f"oa_pending_scan:{process_id}"
    trigger_id = f"oa-pending:{process_id}:revision-1:2026-11-05"
    business_key = (
        f"oa:{process_id}:{oa_task_id}"
        if matching_task else f"oa:{process_id}:another-task"
    )
    trigger = {
        "open_conversation_id": conversation_id,
        "open_message_id": trigger_id,
        "conversation_title": "审批待办",
        "single_chat": True,
        "sender_name": "Derek OA",
        "create_time": "2026-11-05T10:00:00Z",
        "content": "Review this pending OA task.",
    }
    store.enqueue_reply_task(
        conversation_id=conversation_id,
        conversation_title="审批待办",
        single_chat=True,
        trigger_message_id=trigger_id,
        trigger_create_time="2026-11-05T10:00:00Z",
        trigger_sender="Derek OA",
        trigger_text="Review this pending OA task.",
        trigger_message_json=json.dumps(trigger),
        oa_url=f"https://aflow.dingtalk.com/detail?procInstId={process_id}&taskId={oa_task_id}",
        business_object_key=business_key,
        execution_generation="oa-needs-human-generation",
    )
    task = store.claim_reply_task(1)
    assert task is not None
    consumer_result = ConsumerAgentResult.model_validate({
        "outcome": "needs_human",
        "summary": "Choose the reusable OA review rule.",
        "proposal": None,
        "decision_options": [
            {"key": "ask_applicant", "label": "请申请人补充", "instruction": "先补齐依据。",
             "consequence": "不执行审批动作。", "applies_to": "task_class",
             "terminal_outcome": "skipped", "reason": "事实缺口"},
            {"key": "stop", "label": "停止处理", "instruction": "停止本事项。",
             "consequence": "不执行审批动作。", "applies_to": "task_class",
             "terminal_outcome": "skipped", "reason": "规则选择"},
        ],
        "error": {"code": "", "retryable": False, "authorization_required": False},
        "risk": "medium", "confidence": 0.8, "rule_coverage": 0.4,
        "information_completeness": 1.0,
        "needs_human_reason": "需要选择以后如何处理这一类 OA 事实缺口。",
        "decision_basis": {
            "verified_facts": [{"assertion": "当前 OA 事项尚未执行", "references": ["provider:none"]}],
            "rule_evidence": [{"assertion": "当前没有可复用规则", "references": ["skill:missing"]}],
            "quality_explanation": "需要形成可复用处理规则。",
            "no_external_action_evidence": [{"assertion": "未执行审批动作", "references": ["provider:none"]}],
            "conclusion": "等待规则选择。",
        },
        "requested_input": None, "stage_index": 0, "predecessor_review_id": None,
        "continue_after_execution": False,
    })
    consumer_run = store.claim_agent_run(
        task.id, task.execution_generation, role=AgentRole.CONSUMER,
        proposal_revision=0, turn_attempt=0, parent_agent_run_id=None,
        operation_id="", owner="consumer",
    ).run
    store.complete_agent_run(
        consumer_run.id, consumer_result.model_dump(mode="json"), owner="consumer",
    )
    candidate = store.persist_review_candidate(task, consumer_run, consumer_result)
    audit_run = store.claim_agent_run(
        task.id, task.execution_generation, role=AgentRole.AUDIT,
        proposal_revision=0, turn_attempt=0, parent_agent_run_id=consumer_run.id,
        operation_id="audit-current-oa", owner="audit",
    ).run
    audit_result = AuditAgentResult(
        outcome="approve", summary="Candidate reviewed", proposal_revision=0,
        candidate_digest=candidate_digest(consumer_result), evidence_refs=(),
        feedback=None, error={"code": "", "retryable": False}, risk="low",
        confidence=1.0, rule_coverage=1.0, information_completeness=1.0,
    )
    store.complete_agent_run(audit_run.id, audit_result.model_dump(mode="json"), owner="audit")
    store.record_candidate_review(
        candidate["id"], audit_run.id, audit_result.model_dump(mode="json"),
    )
    with store._connect() as db:
        db.execute(
            "update task_inputs set trigger_message_id=? where id=?",
            (f"{trigger_id}:new-scan", task.current_input_id),
        )
    with store._connect() as db:
        db.execute("update tasks set status=? where id=?", ("done" if task_closed else "needs_human", task.id))
    attempt_id = store.record_reply_attempt(
        conversation_id=conversation_id,
        conversation_title="审批待办",
        trigger_message_id=trigger_id,
        trigger_sender="Derek OA",
        trigger_text="Review this pending OA task.",
        action="agent_run",
        sensitivity_kind="general",
        send_status="needs_human",
        channel="dingtalk",
        oa_process_instance_id=process_id,
        oa_task_id=oa_task_id,
        oa_url=f"https://aflow.dingtalk.com/detail?procInstId={process_id}&taskId={oa_task_id}",
        oa_action="review",
    )
    with store._connect() as db:
        update_action(db, "reply_attempts", attempt_id, {"agent_run_id": audit_run.id})
    if resolved:
        with store._connect() as db:
            update_action(db, "reply_attempts", attempt_id, {
                "resolved_at": "2026-11-05 10:30:00",
                "resolution": "This review was explicitly resolved.",
            })

    status, item = build_attempt_detail(store, attempt_id)

    assert status == 200
    assert item is not None
    assert item["actions"]["can_rerun"] is (not resolved and matching_task and not task_closed)
    if task_closed:
        assert item["status"]["raw"] == "done"
        assert item["status"]["requires_decision"] is False
        assert item["historical_attempt"]["status"] == "needs_human"
        assert "原人工处理结论" in item["status"]["message"]
    elif not resolved and matching_task:
        assert item["actions"]["rerun_label"] == "重新评估当前审批"
        assert "新的执行修订" in item["actions"]["rerun_confirmation"]
        assert "不会直接同意、拒绝或退回" in item["actions"]["rerun_confirmation"]


def test_rerun_endpoint_rejects_non_oa_needs_human(tmp_path: Path):
    store = AutoReplyStore(tmp_path / "non-oa-needs-human-rerun.sqlite3")
    task = _consumer_result_task(store)
    with store._connect() as db:
        db.execute("update tasks set status='needs_human' where id=?", (task.id,))
    attempt_id = store.record_reply_attempt(
        conversation_id=task.conversation_id,
        conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id,
        trigger_sender=task.trigger_sender,
        trigger_text=task.trigger_text,
        action="agent_run",
        sensitivity_kind="general",
        send_status="needs_human",
        channel="dingtalk",
        oa_process_instance_id="not-an-oa-process",
        oa_task_id="not-an-oa-task",
        oa_action="review",
    )

    status, _, body = handle_rerun_attempt_post(store, attempt_id)

    assert status == 409
    assert "只有仍未解决、且对应当前 OA 审批候选的事项可以重新评估" in body
    assert store.get_reply_task(task.id).status == "needs_human"


def test_oa_needs_human_rerun_uses_current_task_scan_trigger(monkeypatch):
    from app import audit_web

    process_id = "same-oa-process"
    oa_task_id = "same-oa-task"
    old_trigger = f"oa-pending:{process_id}:old-scan"
    current_trigger = f"oa-pending:{process_id}:current-scan"
    trigger = DingTalkMessage(
        open_conversation_id=f"oa_pending_scan:{process_id}",
        open_message_id=current_trigger,
        conversation_title="审批待办",
        single_chat=True,
        sender_name="Derek OA",
        create_time="2026-11-05T10:00:00Z",
        content="Review this pending OA task.",
    )
    attempt = SimpleNamespace(
        id=16838,
        agent_run_id=402113,
        conversation_id=f"oa_pending_scan:{process_id}",
        conversation_title="审批待办",
        trigger_message_id=old_trigger,
        trigger_sender="Derek OA",
        trigger_text="Review this pending OA task.",
        channel="dingtalk",
        send_status="needs_human",
        resolved_at="",
        resolution="",
        action="agent_run",
        oa_action="review",
        oa_action_result_json="{}",
        oa_process_instance_id=process_id,
        oa_task_id=oa_task_id,
        oa_url=(
            f"https://aflow.dingtalk.com/detail?procInstId={process_id}"
            f"&taskId={oa_task_id}"
        ),
    )
    current_task = SimpleNamespace(
        id=418164,
        execution_generation="generation-current",
        trigger_message_id=current_trigger,
        trigger_message_json=trigger.model_dump_json(),
        trigger_text=trigger.content,
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        conversation_id=trigger.open_conversation_id,
        conversation_title=trigger.conversation_title,
        single_chat=trigger.single_chat,
        channel="dingtalk",
        business_object_key=f"oa:{process_id}:{oa_task_id}",
        status="needs_human",
        manual_rerun_attempt_id=0,
        input_compacted=False,
    )
    terminal_run = SimpleNamespace(reply_task_id=current_task.id)
    captured = {}
    store = SimpleNamespace(
        get_reply_attempt=lambda _attempt_id: attempt,
        get_agent_run=lambda _run_id, **_kwargs: terminal_run,
        get_reply_task=lambda _task_id: current_task,
        get_latest_reply_attempt_for_trigger=lambda *_args: attempt,
        current_reviewed_candidate=lambda *_args: {
            "selection_id": None,
            "audit_run_id": attempt.agent_run_id,
        },
        get_conversation=lambda _conversation_id: SimpleNamespace(),
        enqueue_manual_rerun_reply_task=lambda **kwargs: captured.update(kwargs),
    )
    monkeypatch.setattr(audit_web, "refresh_oa_rerun_skill_snapshot", lambda payload, **_kwargs: payload)

    status, _headers, _body = handle_rerun_attempt_post(
        store, attempt.id, skill_options_factory=lambda: object(),
    )

    assert status == 303
    assert captured["trigger_message_id"] == current_trigger
    assert captured["source_attempt_trigger_message_id"] == attempt.trigger_message_id
    assert captured["attempt_id"] == attempt.id


def test_oa_manual_rerun_accepts_older_attempt_for_latest_business_input(tmp_path: Path):
    store = AutoReplyStore(tmp_path / "oa-rerun-latest-input.sqlite3")
    process_id = "proc-latest-input"
    oa_task_id = "task-latest-input"
    conversation_id = f"oa_pending_scan:{process_id}"
    business_object_key = f"oa:{process_id}:{oa_task_id}"
    oa_url = (
        "https://aflow.dingtalk.com/detail?"
        f"procInstId={process_id}&taskId={oa_task_id}"
    )
    source_trigger = "scan-v1"
    current_trigger = "scan-v2"

    original_task = store.ensure_reply_task(
        conversation_id=conversation_id,
        conversation_title="审批待办",
        single_chat=True,
        trigger_message_id=source_trigger,
        trigger_create_time="2026-11-05T10:00:00Z",
        trigger_sender="Derek OA",
        trigger_text="Review this OA process.",
        trigger_message_json=json.dumps({"message_id": source_trigger}),
        channel="dingtalk",
        oa_url=oa_url,
        business_object_key=business_object_key,
    )
    attempt_id = store.record_reply_attempt(
        conversation_id=conversation_id,
        conversation_title="审批待办",
        trigger_message_id=source_trigger,
        trigger_sender="Derek OA",
        trigger_text="Review this OA process.",
        action="agent_run",
        sensitivity_kind="general",
        oa_process_instance_id=process_id,
        oa_task_id=oa_task_id,
        oa_url=oa_url,
        oa_action="review",
        oa_action_result_json="{}",
        send_status="needs_human",
        channel="dingtalk",
    )
    current_task = store.ensure_reply_task(
        conversation_id=conversation_id,
        conversation_title="审批待办",
        single_chat=True,
        trigger_message_id=current_trigger,
        trigger_create_time="2026-11-05T10:05:00Z",
        trigger_sender="Derek OA",
        trigger_text="Review the current OA scan.",
        trigger_message_json=json.dumps({"message_id": current_trigger}),
        channel="dingtalk",
        oa_url=oa_url,
        business_object_key=business_object_key,
    )

    assert current_task.id == original_task.id
    assert current_task.trigger_message_id == current_trigger
    rerun = store.enqueue_manual_rerun_reply_task(
        conversation_id=conversation_id,
        conversation_title="审批待办",
        single_chat=True,
        trigger_message_id=current_trigger,
        source_attempt_trigger_message_id=source_trigger,
        trigger_create_time="2026-11-05T10:05:00Z",
        trigger_sender="Derek OA",
        trigger_text="Review the current OA scan.",
        trigger_message_json=json.dumps({"message_id": current_trigger}),
        oa_url=oa_url,
        attempt_id=attempt_id,
        channel="dingtalk",
        expected_execution_generation=original_task.execution_generation,
    )

    assert rerun.id == original_task.id
    assert rerun.trigger_message_id == current_trigger
    assert rerun.manual_rerun_attempt_id == attempt_id


@pytest.mark.parametrize("execution_status", ["done", "uncertain"])
def test_old_oa_attempt_displays_current_decision_and_keeps_original_failure(
    tmp_path: Path, execution_status: str,
):
    store = AutoReplyStore(tmp_path / "current-oa-result.sqlite3")
    task = _consumer_result_task(store)
    failed = store.claim_agent_run(
        task.id, task.execution_generation, role=AgentRole.CONSUMER,
        proposal_revision=0, turn_attempt=0, parent_agent_run_id=None,
        operation_id="", owner="original",
    ).run
    store.fail_agent_run(failed.id, {"code": "operation_unavailable"}, owner="original")
    original_id = store.record_reply_attempt(
        conversation_id=task.conversation_id, conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id, trigger_sender="Derek OA",
        trigger_text="Review leave.", action="agent_run", sensitivity_kind="general",
        send_status="skipped",
        oa_process_instance_id="process-current", oa_task_id="task-current",
        oa_action="review",
    )
    resolution = json.dumps({
        "source": "exact original DingTalk OA process and task readback",
        "delivery": "unverified; no delivery conclusion",
        "process_status": "COMPLETED", "oa_task_status": "COMPLETED",
        "process_instance_id": "process-current", "oa_task_id": "task-current",
        "external_action_count": 0,
    })
    with store._connect() as db:
        update_action(db, "reply_attempts", original_id, {
            "agent_run_id": failed.id, "send_error": "operation_unavailable",
            "resolved_at": "2026-10-26 05:00:30",
            "resolution": resolution,
        })
        db.execute("update tasks set execution_generation='current-oa' where id=?", (task.id,))
        db.execute("update task_inputs set trigger_message_id='new-oa-trigger' where task_id=?", (task.id,))
    task = store.get_reply_task(task.id)
    target = {"process_instance_id": "process-current", "task_id": "task-current"}
    body = _consumer_result_payload(confidence=0.93, information_completeness=1.0, risk="low")
    body["summary"] = "建议同意一天病假。"
    body["proposal"]["authored_judgment"] = "已读病假证明，交接安排符合要求。"
    body["proposal"]["actions"] = [{
        "action_identity": "approve-leave", "capability": "dingtalk-oa",
        "operation": "approve", "description": "同意病假", "target": target,
        "payload": {"remark": "同意。病假证明与交接安排齐备。"},
    }]
    consumer = _complete_consumer_run(store, task, owner="current-consumer", payload=body)
    candidate = store.adopted_candidate_for_consumer_run(consumer.id)
    audit = _complete_audit_run(store, task, consumer, owner="current-audit")
    reviewed = store.current_reviewed_candidate(task.id, task.execution_generation)
    execution = store.claim_candidate_execution(candidate["id"], reviewed["review_id"], "executor", 60)
    store.begin_candidate_action(execution["id"], "executor", 0, "leave-receipt")
    if execution_status == "done":
        store.record_candidate_external_action(
            execution["id"], "executor", 0, "leave-receipt", "approve", target,
            {"readback": {"taskResult": "AGREE", "taskStatus": "COMPLETED"}},
        )
    else:
        store.record_candidate_action_outcome(
            execution["id"], "executor", 0, "uncertain", {"reason": "timeout"},
        )
    store.finish_candidate_execution(execution["id"], "executor", execution_status, {})
    _finalize_consumer_result_attempt(store, task, audit)

    _, item = build_attempt_detail(store, original_id)

    assert item["system_execution"]["candidate_id"] == consumer.id
    assert item["system_execution"]["is_current"] is True
    decision = item["oa"]["decision"]
    assert decision["label"] == "同意"
    assert decision["status"] == ("verified" if execution_status == "done" else "uncertain")
    assert decision["reason"] == body["proposal"]["authored_judgment"]
    assert decision["remark"] == "同意。病假证明与交接安排齐备。"
    assert decision["receipt"] is not None if execution_status == "done" else decision["receipt"] is None
    assert "unverified" not in item["status"]["message"]
    assert "unverified" not in item["actions"]["rerun_block_reason"]
    assert item["consumer_result"]["error_reason"] == ""
    assert item["consumer_result"]["confidence"] == "93%"
    assert item["historical_attempt"]["run_id"] == failed.id
    assert item["historical_attempt"]["resolution"] == json.loads(resolution)
    assert item["historical_attempt"]["error"] == "operation_unavailable"
    assert store.get_reply_attempt(original_id).send_status == "skipped"
    assert store.get_reply_attempt(original_id).resolution == resolution
    if execution_status == "done":
        assert "审批已同意" in item["status"]["message"]
        assert item["what_happened"]["reached_the_outside_world"] is True
    else:
        assert item["status"]["raw"] == "uncertain"
        assert "尚未核验" in item["status"]["message"]


@pytest.mark.parametrize("same_node", [True, False])
def test_oa_read_only_followup_preserves_verified_decision(tmp_path: Path, same_node: bool):
    from app.audit_web import _queue_attention_rows

    store = AutoReplyStore(tmp_path / "oa-stage-receipt.sqlite3")
    node = "approved-node" if same_node else "different-node"
    business_key = f"oa:process:{node}"
    task = _consumer_result_task(store, business_object_key=business_key)
    store.set_daily_scan_state(
        "oa_pending",
        last_success_at="2026-11-26T10:00:00+00:00",
        cursor_json=json.dumps({"pending_business_object_keys": [business_key]}),
    )
    target = {"process_instance_id": "process", "task_id": "approved-node"}
    proposal = _consumer_result_payload(information_completeness=1.0, risk="low")
    proposal["continue_after_execution"] = True
    proposal["proposal"]["actions"] = [{
        "action_identity": "approve-leave", "capability": "dingtalk-oa",
        "operation": "approve", "description": "同意调休", "target": target,
        "payload": {"remark": "一天调休符合短期请假规则。"},
    }]
    proposal["proposal"]["sourced_facts"] = [
        {"assertion": "申请一天调休。", "references": ["form:duration"]},
    ]
    acting = _complete_consumer_run(store, task, owner="consumer", payload=proposal)
    _complete_audit_run(store, task, acting, owner="audit")
    review = store.current_reviewed_candidate(task.id, task.execution_generation)
    execution = store.claim_candidate_execution(acting.id, review["review_id"], "executor", 60)
    store.begin_candidate_action(execution["id"], "executor", 0, "approve-effect")
    store.record_candidate_external_action(
        execution["id"], "executor", 0, "approve-effect", "approve", target,
        {"readback": {"taskResult": "AGREE", "taskStatus": "COMPLETED"}},
    )
    store.finish_candidate_execution(execution["id"], "executor", "done", {})
    follow_up = {
        **_consumer_result_payload(information_completeness=0.5),
        "outcome": "no_action", "proposal": None,
        "summary": "当前没有新的待办。", "stage_index": 1,
        "purpose_output": {"action": "no_action", "reason": "等待财务和人力核实事前记录。"},
        "predecessor_review_id": review["review_id"],
    }
    last_consumer = _complete_consumer_run(
        store, task, owner="follow-up-consumer", payload=follow_up, proposal_revision=1,
        parent_agent_run_id=review["audit_run_id"],
    )
    last_audit = _complete_audit_run(
        store, task, last_consumer, owner="follow-up-audit", proposal_revision=1,
    )
    attempt_id = store.finalize_orchestrated_reply_task(
        task_id=task.id, expected_execution_generation=task.execution_generation,
        run_id=last_audit.id, task_status="done", task_error="", available_at="",
        conversation_id=task.conversation_id, conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id, trigger_sender=task.trigger_sender,
        trigger_text=task.trigger_text, audit_tool_events_json="[]",
        audit_summary="当前没有新的待办。", send_status="skipped", send_error="",
        channel="dingtalk", oa_process_instance_id="process",
        oa_task_id=node,
        oa_action="review",
    )

    _, item = build_attempt_detail(store, attempt_id)

    oa_rows = [row for row in _queue_attention_rows(store) if row["category"] == "OA approval"]
    assert [row["id"] for row in oa_rows] == ([] if same_node else [str(task.id)])
    assert item["status"]["raw"] == ("done" if same_node else "pending")
    decision = item["approval_review"]["decision"]
    if same_node:
        assert decision["label"] == "同意"
        assert decision["receipt"]["external_action_key"] == "approve-effect"
        assert item["approval_review"]["summary"] == ["申请一天调休。"]
        assert item["approval_review"]["scores"]["information_completeness"] == "100%"
    else:
        assert decision is None
        assert item["action_pills"][0]["status"] == "pending"
        assert item["actions"]["terminal"] is False
        assert item["status"]["requires_decision"] is False
        assert "等待财务和人力核实事前记录。" in item["approval_review"]["status_message"]
        assert {entry["label"]: entry["value"] for entry in item["metadata"]}["send status"] == "skipped"
    assert store.get_reply_attempt(attempt_id).send_status == "skipped"


def test_failed_attempt_does_not_inherit_another_business_objects_refusal(tmp_path: Path):
    store = AutoReplyStore(tmp_path / 'worker.sqlite3')
    task = _consumer_result_task(store)
    run = store.claim_agent_run(task.id, task.execution_generation, role=AgentRole.AUDIT,
        proposal_revision=0, turn_attempt=0, parent_agent_run_id=None,
        operation_id='other-object', owner='test').run
    store.fail_agent_run(run.id, {'code': 'provider_risk_rejected'}, owner='test')
    # Create an unrelated failed Attempt with no risk-bearing business object.
    other = store.record_reply_attempt(conversation_id='other', conversation_title='Other',
        trigger_message_id='other-message', trigger_sender='Avery', trigger_text='provider_risk_rejected',
        action='send_reply', sensitivity_kind='normal', send_status='failed', channel='dingtalk')
    _, item = build_attempt_detail(store, other)
    assert item['actions']['rerun_label'] == '重新处理'
    assert item['actions']['can_rerun'] is True
    assert '不重放历史被拒执行' not in item['status']['message']


def test_email_attempt_without_local_evidence_never_borrows_the_current_action_receipt(tmp_path):
    store = AutoReplyStore(tmp_path / "no-local-evidence.sqlite3")
    attempt_id = _seed_email_attempt(store, with_agent_runs=False)
    _, item = build_attempt_detail(store, attempt_id, email_store_factory=_FakeEmailStore)
    assert item["email"]["unsubscribe"] is None


def test_email_attempt_reads_its_exact_local_result_not_a_later_action_result(tmp_path):
    store = AutoReplyStore(tmp_path / "local-evidence.sqlite3")
    ids = [_seed_email_attempt(store, with_agent_runs=False) for _ in range(2)]
    for number, attempt_id in enumerate(ids, start=1):
        store.update_reply_attempt(attempt_id, mail_action_result_json=json.dumps({
            "status": "done", "outcome": "skipped_no_reliable_entry", "summary": "skipped_no_reliable_entry",
            "receipt_id": f"local-receipt:{number}", "evidence": "page-offers-no-control",
            "result_text": f"Observed page {number}", "started_at": f"start-{number}", "completed_at": f"end-{number}",
            "journal": [{"operation": "open_entry", "state": "action_required", "reference": f"page-{number}"}],
        }))
    for number, attempt_id in enumerate(ids, start=1):
        _, item = build_attempt_detail(store, attempt_id, email_store_factory=_FakeEmailStore)
        receipt = item["email"]["unsubscribe"]
        assert receipt["result_text"] == f"Observed page {number}"
        assert receipt["receipt_id"] == f"local-receipt:{number}"
        assert receipt["completed_at"] == f"end-{number}"
        assert receipt["steps"] == [{"sequence": 1, "operation": "open_entry", "state": "action_required"}]


def test_email_send_result_is_not_presented_as_an_unsubscribe_result():
    from app.web_api.attempts import _email_payload

    attempt = SimpleNamespace(channel="email", mail_action_result_json=json.dumps({"outcome": "sent"}))
    assert _email_payload(attempt, None, None)["unsubscribe"] is None


@pytest.mark.parametrize("result", [
    {"status": "failed", "outcome": "failed_browser", "error": {"code": "email_unsubscribe_browser_timeout"}, "operation": "submit_form"},
    {"status": "done", "outcome": "done", "receipt_id": "existing-receipt", "reused_receipt": True},
])
def test_email_attempt_keeps_failure_or_cached_receipt_without_inventing_page_evidence(tmp_path, result):
    store = AutoReplyStore(tmp_path / "local-without-page.sqlite3")
    attempt_id = _seed_email_attempt(store, with_agent_runs=False)
    store.update_reply_attempt(attempt_id, mail_action_result_json=json.dumps(result))
    _, item = build_attempt_detail(store, attempt_id, email_store_factory=_FakeEmailStore)
    actual = item["email"]["unsubscribe"]
    assert actual["result_text"] == ""
    assert actual["completed_at"] == ""
    assert actual["steps"] == []
    assert actual["reused_receipt"] is result.get("reused_receipt", False)
    assert actual["error_code"] == result.get("error", {}).get("code", "")
    assert actual["operation"] == result.get("operation", "")


def test_native_entry_opens_recorded_claude_range_and_does_not_mutate_run(tmp_path, monkeypatch):
    store = AutoReplyStore(tmp_path/'native-entry.sqlite3')
    attempt_id = _seed_email_attempt(store, with_agent_runs=True)
    reply = store.get_reply_attempt(attempt_id)
    native = store.list_agent_runtime_attempts(reply.agent_run_id)[0]
    transcript = tmp_path/'claude.jsonl'
    transcript.write_text(''.join(json.dumps({'type':'assistant','message':{'content':[{'type':'text','text':f'visible-{n}'}]}})+'\n' for n in range(59)))
    with store._connect() as db:
        db.execute("update runtime_attempts set runtime_kind='claude_cli',transcript_reference='claude_session:session-audit' where id=?", (native.id,))
    monkeypatch.setattr('app.native_trajectory_view.claude_session_path',lambda _:transcript)
    before = store.get_agent_runtime_attempt(native.id)
    client = TestClient(create_audit_app(store.path))
    detail = client.get(f'/api/console/history/{attempt_id}').json()['item']
    entry = next(item for item in detail['runtime_attempts'] if item['id']==native.id)
    assert entry['session_url'] == f'/runtime-attempts/{native.id}/trajectory'
    result = client.get(f'/api/console/runtime-attempts/{native.id}/trajectory')
    assert result.status_code == 200
    page = result.json()['item']
    assert page['available'] and not page['has_more']
    assert page['events'][-1]['body'] == 'visible-58'
    assert page['attempt']['runtime'] == 'claude_cli'
    assert client.get(f'/api/console/runtime-attempts/{native.id}/trajectory?after=60').status_code==422
    assert client.get('/api/console/runtime-attempts/9999999/trajectory').status_code==404
    assert store.get_agent_runtime_attempt(native.id) == before


def test_service_error_does_not_attach_other_inputs_of_same_task(tmp_path):
    from app.web_api.native_trajectory import error_trajectory_links
    store = AutoReplyStore(tmp_path/'error-input-identity.sqlite3')
    identity = _seed_email_attempt(store, with_agent_runs=True)
    run = store.get_agent_run(store.get_reply_attempt(identity).agent_run_id)
    with store._connect() as db:
        source = dict(db.execute('select * from task_inputs where task_id=?', (run.reply_task_id,)).fetchone())
        source.update(id=source['id']+1000, trigger_message_id='different-trigger', input_revision_key='different')
        names = ','.join(source)
        marks = ','.join('?' for _ in source)
        db.execute(f'insert into task_inputs({names}) values({marks})', tuple(source.values()))
    assert error_trajectory_links(store, SimpleNamespace(conversation_id=CONVERSATION,message_id='different-trigger')) == []
    assert len(error_trajectory_links(store, SimpleNamespace(conversation_id=CONVERSATION,message_id=TRIGGER))) == 2


def test_legacy_session_entry_survives_attempt_without_new_session(monkeypatch):
    from app.web_api.attempts import _agent_sessions
    monkeypatch.setattr('app.codex_history.find_codex_session_path', lambda _:Path('/native/legacy.jsonl'))
    run=SimpleNamespace(id=1,role=AgentRole.CONSUMER,codex_session_id='legacy-session')
    sessions=_agent_sessions(SimpleNamespace(codex_session_id='legacy-session'),[run],
                             [{'run_id':1,'session_url':'','session_id':'','role':'consumer'}])
    assert sessions == [{'role':'consumer','label':'处理过程','session_id':'legacy-session','url':'/codex/legacy-session'}]



def test_oa_review_uses_the_deciding_runs_facts_and_keeps_missing_scores_unknown():
    from types import SimpleNamespace

    from app.web_api.attempts import _oa_review_payload

    latest = SimpleNamespace(
        id=3, adopted_result_json='{"proposal": {"sourced_facts": [{"assertion": "后续处理"}]}}'
    )
    deciding = SimpleNamespace(
        id=2,
        adopted_result_json='{"risk":"medium","proposal":{"sourced_facts":[{"assertion":"申请加班半天"}]}}',
    )
    payload = _oa_review_payload(
        {"from_run_id": 2, "information_completeness": "100%", "risk": "medium",
         "confidence": "85%", "rule_coverage": "95%"},
        [latest, deciding], latest, {"label": "同意"}, "已执行",
        {"from_run_id": 2, "confidence": 0.85, "rule_coverage": 0.95},
    )
    assert payload["summary"] == ["申请加班半天"]
    assert payload["scores"] == {
        "information_completeness": "—", "risk": "medium", "confidence": "85%",
        "rule_coverage": "95%",
    }
    assert payload["decision"] == {"label": "同意"}

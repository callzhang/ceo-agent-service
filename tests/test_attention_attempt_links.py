"""Attention links to current tasks and their dedicated approval or meeting views."""

import json

import pytest

from app.audit_web import _queue_attention_rows
from app.action_storage import insert_action
from app.run_entity_storage import create_run
from app.store import AutoReplyStore
from app.web_api.history_tasks import build_task_history


def reply(store, key, *, generation="initial", status="failed", business_key=""):
    task = store.ensure_reply_task(
        conversation_id=key,
        conversation_title=key,
        single_chat=True,
        trigger_message_id=key,
        trigger_sender="sender",
        trigger_text="request",
        trigger_create_time="2026-10-01",
        business_object_key=business_key,
    )
    with store._connect() as db:
        db.execute(
            "update tasks set status=?,updated_at=? where id=? and kind='reply'",
            (status, "2026-10-01 00:00:00", task.id),
        )
        run = create_run(db, values=dict(
            task_id=task.id, execution_generation=generation, role="consumer",
            status="failed", proposal_revision=0, turn_attempt=0, parent_id=None,
            operation_id="", session_id="", transcript_start=0, transcript_end=0,
            structured_error_json="{}", error=None, lease_owner="", lease_expires_at="",
            started_at="2026-10-01 00:00:00", completed_at="2026-10-01 00:00:00",
            created_at="2026-10-01 00:00:00", updated_at="2026-10-01 00:00:00",
        ))
        attempt = insert_action(
            db,
            "reply_attempts",
            dict(
                agent_run_id=run["id"],
                conversation_id=key,
                conversation_title=key,
                trigger_message_id=key,
                trigger_sender="sender",
                trigger_text="request",
                action="reply",
                sensitivity_kind="normal",
                send_status="failed",
            ),
        )
        attempt_id = attempt.lastrowid
    return task, attempt_id


@pytest.mark.parametrize("oa", [False, True])
def test_failed_reply_links_task_and_pending_oa_links_approval(tmp_path, oa):
    store = AutoReplyStore(tmp_path / "links.db")
    store.record_reply_attempt(
        conversation_id="prior",
        conversation_title="Prior",
        trigger_message_id="prior",
        trigger_sender="sender",
        trigger_text="prior",
        action="reply",
        sensitivity_kind="normal",
        send_status="sent",
    )
    key = "oa:process:node" if oa else "chat"
    task, attempt_id = reply(
        store, key, status="processing" if oa else "failed",
        business_key=key if oa else "",
    )
    reply(store, "unrelated")
    if oa:
        store.set_daily_scan_state(
            "oa_pending",
            last_success_at="2026-10-01",
            cursor_json=json.dumps({"pending_business_object_keys": [key]}),
        )
    rows = _queue_attention_rows(store)
    [row] = [
        r
        for r in rows
        if r["id"] == str(task.id)
        and r["category"] == ("OA approval" if oa else "Reply task")
    ]
    expected = f"/attempts/{attempt_id}" if oa else f"/history/tasks/{task.id}"
    assert row.get("detail_url") == expected
    assert attempt_id != task.id


def test_failed_task_links_its_own_history_without_current_attempt(tmp_path):
    store = AutoReplyStore(tmp_path / "links.db")
    task, _ = reply(store, "old", generation="previous")
    [row] = [r for r in _queue_attention_rows(store) if r["category"] == "Reply task"]
    assert row["id"] == str(task.id)
    assert row.get("detail_url") == f"/history/tasks/{task.id}"


def test_completed_oa_task_waiting_for_external_process_is_not_attention(tmp_path):
    store = AutoReplyStore(tmp_path / "links.db")
    key = "oa:process:already-commented"
    reply(store, key, status="done", business_key=key)
    store.set_daily_scan_state(
        "oa_pending",
        last_success_at="2026-10-01",
        cursor_json=json.dumps({"pending_business_object_keys": [key]}),
    )

    rows = _queue_attention_rows(store)

    assert not any(
        row["id"] == "1" and row["category"] == "OA approval"
        for row in rows
    )


@pytest.mark.parametrize("status", ["failed", "needs_human"])
def test_meeting_links_latest_meeting_attempt_not_job_id(tmp_path, status):
    from app.web_api.attention import group_attention_rows
    store = AutoReplyStore(tmp_path / "links.db")
    job = store.upsert_meeting_alignment_job(
        meeting_id="meeting",
        title="Meeting",
        source_json="{}",
        participants_json="[]",
        ended_at="2026-10-01",
        eligible_at="",
        status="processing",
    )
    with store._connect() as db:
        native_job_id = db.execute(
            "select id from tasks where kind='meeting_alignment' and json_extract(parameters_json,'$.meeting_id')='meeting'"
        ).fetchone()[0]
    store.create_professional_run(native_job_id, status="ready_to_send")
    latest_id = store.create_professional_run(
        native_job_id, status="failed", error="meeting target missing"
    )
    store.update_meeting_alignment_job(
        job, status=status, error="meeting target missing", target_title="Project group"
    )
    [row] = [r for r in _queue_attention_rows(store) if r["category"] == "Meeting"]
    assert row.get("detail_url") == f"/meeting-attempts/{latest_id}"
    assert str(latest_id) != str(job)
    [group] = group_attention_rows([row])
    assert group.records[0].status == status
    assert group.summary == "Meeting · Project group"
    store.update_meeting_alignment_job(job, status="sent")
    assert not [r for r in _queue_attention_rows(store) if r["category"] == "Meeting"]


def test_standalone_reply_failure_remains_in_history_only(tmp_path):
    store = AutoReplyStore(tmp_path / "links.db")
    attempt_id = store.record_reply_attempt(
        conversation_id="standalone",
        conversation_title="Failure",
        trigger_message_id="message",
        trigger_sender="sender",
        trigger_text="request",
        action="reply",
        sensitivity_kind="normal",
        send_status="failed",
    )
    assert _queue_attention_rows(store) == []
    assert store.get_reply_attempt(attempt_id).send_status == "failed"


def test_attention_links_task_with_all_attempts_available_in_history(tmp_path):
    store = AutoReplyStore(tmp_path / "links.db")
    task, initial_id = reply(store, "current")
    with store._connect() as db:
        run = create_run(db, values=dict(
            task_id=task.id, execution_generation="initial", role="audit", status="failed",
            proposal_revision=0, turn_attempt=0, parent_id=None, operation_id="audit",
            session_id="", transcript_start=0, transcript_end=0, structured_error_json="{}",
            error=None, lease_owner="", lease_expires_at="", started_at="2026-10-01 00:00:00",
            completed_at="2026-10-01 00:00:00", created_at="2026-10-01 00:00:00",
            updated_at="2026-10-01 00:00:00",
        ))
        run_id = run["id"]
        latest = insert_action(
            db,
            "reply_attempts",
            dict(
                agent_run_id=int(run_id),
                conversation_id="current",
                conversation_title="Current",
                trigger_message_id="current",
                trigger_sender="sender",
                trigger_text="request",
                action="reply",
                sensitivity_kind="normal",
                send_status="failed",
            ),
        )
        latest_id = latest.lastrowid
        old = create_run(db, values=dict(
            task_id=task.id, execution_generation="previous", role="audit", status="failed",
            proposal_revision=0, turn_attempt=0, parent_id=None, operation_id="audit-old",
            session_id="", transcript_start=0, transcript_end=0, structured_error_json="{}",
            error=None, lease_owner="", lease_expires_at="", started_at="2026-10-01 00:00:00",
            completed_at="2026-10-01 00:00:00", created_at="2026-10-01 00:00:00",
            updated_at="2026-10-01 00:00:00",
        ))
        old_attempt = insert_action(
            db,
            "reply_attempts",
            dict(
                agent_run_id=int(old["id"]),
                conversation_id="old",
                conversation_title="Old",
                trigger_message_id="old",
                trigger_sender="sender",
                trigger_text="old",
                action="reply",
                sensitivity_kind="normal",
                send_status="failed",
            ),
        )
        before = {
            t: db.execute(f"select * from {t}").fetchall()
            for t in ("tasks", "runs", "actions")
        }
    [row] = [r for r in _queue_attention_rows(store) if r["category"] == "Reply task"]
    assert row["detail_url"] == f"/history/tasks/{task.id}"
    history = build_task_history(store, task.id)
    assert history["task"]["status"] == "failed"
    assert [attempt["id"] for attempt in history["attempts"]] == [
        initial_id, latest_id, old_attempt.lastrowid,
    ]
    with store._connect() as db:
        assert before == {
            t: db.execute(f"select * from {t}").fetchall() for t in before
        }


@pytest.mark.parametrize('case', [
    'authentication', 'already_sent', 'email_approval', 'email_already_sent',
    'principal_decision', 'principal_action', 'principal_already_sent', 'principal_rejected',
    'principal_other_channel',
    'mentions_code', 'expense',
])
def test_operator_handoff_only_leaves_current_unsent_request_in_attention(tmp_path, monkeypatch, case):
    from dataclasses import replace
    from app.agent_orchestrator import AgentOrchestrator
    from app.agent_wire_contracts import consumer_wire_model
    from app.audit_web import _human_decision_attention_rows
    from app.consumer_agent import _prepare_reviewable_candidate
    from app.system_executor import SystemExecutor
    from test_agent_orchestrator import (
        ScriptedAudit, ScriptedConsumer, VerifiedHandler, task_and_context,
    )

    store, task, context = task_and_context(tmp_path)
    target = {'conversation_id': task.conversation_id, 'message_id': task.trigger_message_id}
    action = {
        'authentication': 'handoff_authentication', 'already_sent': 'handoff_authentication',
        'email_approval': 'handoff_email_approval', 'email_already_sent': 'handoff_email_approval',
        'principal_decision': 'handoff_principal', 'principal_action': 'handoff_principal',
        'principal_already_sent': 'handoff_principal', 'principal_rejected': 'handoff_principal',
        'principal_other_channel': 'handoff_principal',
    }.get(case, 'reply')
    handoff = action != 'reply'
    wire = {
        'action': action,
        'reason': 'The principal needs to handle the original request' if handoff else 'The user asked an ordinary policy question',
        'summary': 'Review the original request', 'target': target,
        'payload': {} if handoff else {'content': 'Use the company expense workflow.'},
        'evidence_refs': [f'message:{task.trigger_message_id}'],
        'risk': 'high' if handoff else 'low', 'confidence': 1.0,
        'rule_coverage': 1.0, 'information_completeness': 1.0,
    }
    if handoff:
        wire["handoff_options"] = [{"key": "review", "label": "本人处理", "instruction": "由本人处理原请求", "consequence": "保留原请求"}]
    source_text = {
        'authentication': 'Can you get the login code from the account holder’s phone?',
        'already_sent': 'Can you get the login code from the account holder’s phone?',
        'email_approval': 'Please approve the contract in the original email.',
        'email_already_sent': 'Please approve the contract in the original email.',
        'principal_decision': 'Only you can decide whether the proposed use is allowed.',
        'principal_action': 'Please turn in your key before the building closes.',
        'principal_already_sent': 'Please turn in your key before the building closes.',
        'principal_rejected': 'This is a routine informational note.',
        'principal_other_channel': 'Please turn in your key before the building closes.',
        'mentions_code': 'Our training guide mentions verification codes. What is the expense procedure?',
        'expense': 'What is the expense procedure?',
    }[case]
    context = replace(context, trigger_text=source_text)
    result = consumer_wire_model('general').model_validate(wire).to_result()
    if handoff:
        result = _prepare_reviewable_candidate(result, store=store, task=task,
            context=context, proposal_revision=0, source_client=None)
    if case in {'already_sent', 'email_already_sent', 'principal_already_sent'}:
        store.record_sent_reply(task.conversation_id, task.trigger_message_id, 'An earlier review declined.')
    if case == 'principal_other_channel':
        from app.shared_action_lifecycle import record_sent_action

        with store._immediate_write_transaction() as db:
            record_sent_action(
                db, channel='wechat', conversation_id=task.conversation_id,
                trigger_message_id=task.trigger_message_id, reply_text='Different channel.',
                provider_json=None, result_digest=None, external_action_key='',
                business_object_key=None, action_identity=None, feedback_token='',
                agent_run_id=None, task_id=None,
            )

    rejected = case == 'principal_rejected'
    consumer = ScriptedConsumer(store, result, result) if rejected else ScriptedConsumer(store, result)
    audit = ScriptedAudit(store, 'reject' if rejected else 'approve')
    handler = VerifiedHandler()
    runtime = AgentOrchestrator(store=store, consumer=consumer, audit=audit,
        system_executor=SystemExecutor(store, {('dingtalk-chat', 'reply_to_message'): handler}))
    outcome = runtime.process(task, context, refresh_context=lambda: context)
    assert len(audit.calls) == 1
    if handoff:
        assert outcome.status == ('failed_terminal' if rejected else 'no_action')
        assert not handler.calls
        assert not store.list_verified_candidate_actions(task.id)
    else:
        assert outcome.status == 'executed'
        assert len(handler.calls) == 1
    if action == 'handoff_principal':
        from test_worker import FakeCodex, FakeDws, make_worker
        from app.web_api.attempts import build_attempt_detail

        notifications = []

        def notify(title, message, **kwargs):
            notifications.append((title, message, kwargs))
            return True

        monkeypatch.setattr('app.worker.send_browser_notification', notify)
        dws = FakeDws([], {})
        worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
        worker.store = store
        assert worker._apply_orchestration_result(task, outcome) is not rejected
        stored = store.get_latest_reply_attempt_for_trigger(
            task.conversation_id, task.trigger_message_id,
        )
        assert stored.action == ('agent_run' if rejected else 'handoff_principal')
        assert stored.send_status == ('failed' if rejected else 'skipped')
        assert dws.sent == []
        if rejected or case == 'principal_already_sent':
            assert all(title != 'CEO 待本人处理' for title, _, _ in notifications)
            assert _human_decision_attention_rows(store) == []
        else:
            [(title, message, info)] = notifications
            assert title == 'CEO 待本人处理'
            assert source_text not in message
            assert info['detail_url'] == f'/attempts/{stored.id}'
            [row] = _human_decision_attention_rows(store)
            assert row['id'] == str(task.id)
            assert row['status'] == 'pending'
            _, detail = build_attempt_detail(store, stored.id)
            assert detail['status']['raw'] == 'pending'
            assert detail['operator_reminder']['open']
            assert not detail['actions']['terminal']
            assert detail['actions']['action_label'] == '需要处理'
            assert detail['actions']['can_rerun']
            assert detail['delivery'] is None
        return
    attempt = store.finalize_orchestrated_reply_task(
        task_id=task.id, expected_execution_generation=task.execution_generation,
        run_id=audit.calls[0][0], task_status='done', task_error='', available_at='',
        conversation_id=task.conversation_id, conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id, trigger_sender=task.trigger_sender,
        trigger_text=source_text, audit_tool_events_json='[]', audit_summary='Reviewed',
        send_status='skipped' if handoff else 'completed', send_error='', channel='dingtalk',
    )

    rows = _human_decision_attention_rows(store)
    if case in {'authentication', 'email_approval'}:
        assert len(rows) == 1
        assert rows[0]['status'] == 'pending'
        assert rows[0]['detail_url'] == f'/attempts/{attempt}'
        assert source_text not in rows[0]['summary']
        if case == 'email_approval':
            assert rows[0]['summary'] == '请在原邮件中审阅并回复审批意见。'
            from app.web_api.attempts import build_attempt_detail

            status, detail = build_attempt_detail(store, attempt)
            assert status == 200
            assert detail['status']['raw'] == 'pending'
            assert detail['status']['message'] == '待本人处理。请在原邮件中审阅并回复审批意见。'
            assert not detail['actions']['terminal']
            assert detail['delivery'] is None
    else:
        assert rows == []


def test_attention_aggregates_only_current_pauses_of_all_configured_routes(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from app import agent_runtime_config, task_entity_storage
    from app.audit_web import _queue_attention_rows
    from app.store import AutoReplyStore

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    monkeypatch.setattr(
        agent_runtime_config, "load_runtime_config",
        lambda _env: SimpleNamespace(routes=[SimpleNamespace(name=name) for name in ("one", "two")]),
    )
    now = datetime.now(UTC)
    task_ids = [
        store.ensure_reply_task(
            channel="dingtalk", conversation_id=f"chat-{i}", conversation_title=f"Task {i}",
            single_chat=True, trigger_message_id=f"trigger-{i}", trigger_sender="Sender",
            trigger_text="request", trigger_create_time=now.isoformat(),
        ).id
        for i in range(2)
    ]
    with store._connect() as db:
        task_entity_storage.update_task_cas(
            db, task_id=task_ids[0], expected={"status": "pending"},
            changes={"error": "runtime_provider_unreachable"},
        )
        task_entity_storage.update_task_cas(
            db, task_id=task_ids[1], expected={"status": "pending"},
            changes={"status": "failed", "error": "external_action_uncertain"},
        )

    def incidents():
        return [item for item in _queue_attention_rows(store) if item["context"] == "模型线路"]

    assert store.open_runtime_route_pause("one", "provider_capacity", now + timedelta(hours=1))
    assert store.open_runtime_route_pause("unused", "provider_capacity", now + timedelta(hours=1))
    assert incidents() == []
    assert store.open_runtime_route_pause("two", "provider_capacity", now + timedelta(hours=1))
    route_incident, = incidents()
    assert route_incident["error_code"] == "runtime_provider_unreachable"
    assert [task["id"] for task in route_incident["affected_tasks"]] == [task_ids[0]]
    assert route_incident["detail_url"] == "/status"

    assert store.close_runtime_route_pause("one")
    assert incidents() == []
    assert any(str(row["id"]) == str(task_ids[1]) for row in _queue_attention_rows(store))


def test_dispatcher_recovery_leaves_only_the_unconfirmed_action_in_attention(tmp_path):
    from datetime import UTC, datetime, timedelta

    from app.cli import _record_successful_component_tick
    from app.task_entity_storage import update_task_cas
    from app.web_api.attention import DISPATCHER_COMPONENT, group_attention_rows

    store = AutoReplyStore(tmp_path / "dispatcher-outage.sqlite3")
    now = datetime.now(UTC)
    task_ids = [
        store.ensure_reply_task(
            conversation_id=f"outage-{number}", conversation_title=f"Task {number}",
            single_chat=True, trigger_message_id=f"message-{number}", trigger_sender="Sender",
            trigger_text="Request", trigger_create_time=now.isoformat(),
        ).id
        for number in range(100)
    ]
    store.set_service_health_component(
        DISPATCHER_COMPONENT, state="degraded", status="failed",
        detail="dispatch unavailable", latest_error="dispatch unavailable", latest_error_at=now.isoformat(),
    )

    [incident] = group_attention_rows(_queue_attention_rows(store))
    assert incident.context == DISPATCHER_COMPONENT
    assert incident.count == 1
    assert [task.id for task in incident.affected_tasks] == task_ids

    with store._immediate_write_transaction() as db:
        for task_id in task_ids[:-1]:
            assert update_task_cas(db, task_id=task_id, expected={"status": "pending"}, changes={"status": "done"})
        assert update_task_cas(
            db, task_id=task_ids[-1], expected={"status": "pending"},
            changes={"status": "failed", "error": "external_action_uncertain"},
        )
    _record_successful_component_tick(store, DISPATCHER_COMPONENT, now + timedelta(minutes=1))

    [remaining] = group_attention_rows(_queue_attention_rows(store))
    assert remaining.category == "Reply task"
    assert [record.id for record in remaining.records] == [str(task_ids[-1])]
    assert remaining.records[0].error == "external_action_uncertain"


def test_email_approval_handoffs_count_each_exact_original_message_once(tmp_path):
    from app.agent_orchestrator import AgentOrchestrator
    from app.agent_wire_contracts import consumer_wire_model
    from app.audit_web import _human_decision_attention_rows
    from app.consumer_agent import _prepare_reviewable_candidate
    from app.system_executor import SystemExecutor
    from test_agent_orchestrator import ScriptedAudit, ScriptedConsumer, task_and_context

    expected_ids = []
    for number, mail_refs in enumerate([
        ["mail:owner@example.com:original-1"],
        ["mail:owner@example.com:original-1"],
        ["mail:owner@example.com:original-2"],
        ["mail:other@example.com:original-1"],
        ["mail:owner@example.com:original-1", "mail:owner@example.com:original-2"],
        [],
    ]):
        store, task, context = task_and_context(tmp_path, message_id=f"reminder-{number}")
        wire = {
            "action": "handoff_email_approval",
            "handoff_options": [{"key": "review", "label": "本人处理", "instruction": "由本人处理原请求", "consequence": "保留原请求"}],
            "reason": "Please review and reply to the original email.",
            "summary": "Original email awaiting review.",
            "target": {"conversation_id": task.conversation_id, "message_id": task.trigger_message_id},
            "payload": {},
            "evidence_refs": [f"message:{task.trigger_message_id}", *mail_refs],
            "risk": "high", "confidence": 1.0, "rule_coverage": 1.0, "information_completeness": 1.0,
        }
        result = consumer_wire_model("general").model_validate(wire).to_result()
        result = _prepare_reviewable_candidate(
            result, store=store, task=task, context=context, proposal_revision=0, source_client=None,
        )
        audit = ScriptedAudit(store, "approve")
        runtime = AgentOrchestrator(
            store=store, consumer=ScriptedConsumer(store, result), audit=audit,
            system_executor=SystemExecutor(store, {}),
        )
        assert runtime.process(task, context, refresh_context=lambda: context).status == "no_action"
        attempt_id = store.finalize_orchestrated_reply_task(
            task_id=task.id, expected_execution_generation=task.execution_generation,
            run_id=audit.calls[0][0], task_status="done", task_error="", available_at="",
            conversation_id=task.conversation_id, conversation_title=task.conversation_title,
            trigger_message_id=task.trigger_message_id, trigger_sender=task.trigger_sender,
            trigger_text=context.trigger_text, audit_tool_events_json="[]", audit_summary="Reviewed",
            send_status="skipped", send_error="", channel="dingtalk",
        )
        assert store.get_reply_attempt(attempt_id).action == "handoff_email_approval"
        if number:
            expected_ids.append(str(task.id))

    rows = _human_decision_attention_rows(store)
    assert [row["id"] for row in rows] == expected_ids[::-1]


def _approved_principal_handoff(tmp_path, message_id, process_id, *, typed_binding=False, original_message=None):
    from app.agent_orchestrator import AgentOrchestrator
    from app.agent_wire_contracts import consumer_wire_model
    from app.consumer_agent import _prepare_reviewable_candidate
    from app.system_executor import SystemExecutor
    from test_agent_orchestrator import ScriptedAudit, ScriptedConsumer, task_and_context

    store, task, context = task_and_context(tmp_path, message_id=message_id)
    wire = {
        "action": "handoff_principal",
        "reason": "The principal needs to handle the original OA approval.",
        "summary": "OA approval awaiting decision.",
        "target": {"conversation_id": task.conversation_id, "message_id": task.trigger_message_id},
        "payload": {"oa_process_instance_id": process_id} if typed_binding else {},
        "evidence_refs": [f"message:{task.trigger_message_id}"]
        + ([f"dingtalk-oa:{process_id}"] if process_id else [])
        + ([f"message:{original_message}"] if original_message else []),
        "risk": "high", "confidence": 1.0, "rule_coverage": 1.0, "information_completeness": 1.0,
        "handoff_options": [{"key": "continue", "label": "继续", "instruction": "继续处理", "consequence": "继续执行"}],
    }
    result = consumer_wire_model("general").model_validate(wire).to_result()
    result = _prepare_reviewable_candidate(
        result, store=store, task=task, context=context, proposal_revision=0, source_client=None,
    )
    audit = ScriptedAudit(store, "approve")
    workflow = AgentOrchestrator(
        store=store, consumer=ScriptedConsumer(store, result), audit=audit,
        system_executor=SystemExecutor(store, {}),
    )
    assert workflow.process(task, context, refresh_context=lambda: context).status == "no_action"
    attempt_id = store.finalize_orchestrated_reply_task(
        task_id=task.id, expected_execution_generation=task.execution_generation,
        run_id=audit.calls[0][0], task_status="done", task_error="", available_at="",
        conversation_id=task.conversation_id, conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id, trigger_sender=task.trigger_sender,
        trigger_text=context.trigger_text, audit_tool_events_json="[]", audit_summary="Reviewed",
        send_status="skipped", send_error="", channel="dingtalk",
    )
    return store, task, attempt_id


def test_attention_counts_one_reminder_for_a_bound_oa_process(tmp_path):
    from app.audit_web import _human_decision_attention_rows

    store, _, first = _approved_principal_handoff(tmp_path, "first-reminder", "oa-one")
    _, _, newest = _approved_principal_handoff(tmp_path, "second-reminder", "oa-one")
    _, _, unbound = _approved_principal_handoff(tmp_path, "another-request", "oa-one")
    for attempt in (first, newest):
        store.update_reply_attempt(attempt, oa_process_instance_id="oa-one")

    rows = _human_decision_attention_rows(store)
    assert {row["detail_url"] for row in rows} == {f"/attempts/{newest}", f"/attempts/{unbound}"}
    assert store.get_reply_attempt(first).action == "handoff_principal"


def test_manual_reminder_close_and_undo_preserve_attempts_and_new_work(tmp_path):
    from app.audit_web import _human_decision_attention_rows
    from app.operator_reminders import reminder_events
    from app.web_api.attempts import build_attempt_detail

    store, _, old = _approved_principal_handoff(tmp_path, "old", "shared", typed_binding=True)
    _, _, newest = _approved_principal_handoff(tmp_path, "newest", "shared", typed_binding=True)
    _, _, unrelated = _approved_principal_handoff(tmp_path, "different", "unrelated", typed_binding=True)
    _, failure = reply(store, "failed-delivery")

    token = store.change_operator_reminder(newest, note="Handled in person")
    assert store.change_operator_reminder(newest) == token
    assert {row["reminder_id"] for row in _human_decision_attention_rows(store)} == {str(unrelated)}
    assert any(row["status"] == "failed" for row in _queue_attention_rows(store))
    for attempt in (old, newest):
        record = store.get_reply_attempt(attempt)
        assert record.resolved_at and record.send_status == "skipped"
        assert reminder_events(record.resolution)[0]["message"] == "Handled in person"
    status, detail = build_attempt_detail(store, newest)
    assert status == 200 and detail["operator_reminder"]["can_undo"]
    assert detail["actions"]["terminal"]
    with pytest.raises(ValueError):
        store.change_operator_reminder(failure)

    _, _, later = _approved_principal_handoff(tmp_path, "reassigned", "shared", typed_binding=True)
    assert {row["reminder_id"] for row in _human_decision_attention_rows(store)} == {
        str(later), str(unrelated),
    }
    store.change_operator_reminder(newest, undo_token=token)
    store.change_operator_reminder(newest, undo_token=token)
    for attempt in (old, newest):
        record = store.get_reply_attempt(attempt)
        assert not record.resolved_at
        assert [event["action"] for event in reminder_events(record.resolution)] == ["close", "reopen"]
    assert not store.get_reply_attempt(later).resolved_at


def test_exact_terminal_oa_readback_only_resolves_bound_current_handoffs(tmp_path):
    from app.task_scanners import reconcile_bound_oa_handoffs

    class OA:
        def __init__(self):
            self.calls = []

        def read_oa_process_instance_openapi(self, process_id):
            self.calls.append(process_id)
            if process_id == "inaccessible":
                raise TimeoutError("DingTalk timeout")
            status = "RUNNING" if process_id == "running" else "COMPLETED"
            identity = "wrong-process" if process_id == "mismatched" else process_id
            return {"errcode": 0, "process_instance": {"process_instance_id": identity, "status": status}}

    store, _, old = _approved_principal_handoff(tmp_path, "finished-old", "finished")
    _, _, new = _approved_principal_handoff(tmp_path, "finished-new", "finished", typed_binding=True)
    _, _, running = _approved_principal_handoff(tmp_path, "running", "running", typed_binding=True)
    _, _, unavailable = _approved_principal_handoff(
        tmp_path, "inaccessible", "inaccessible", typed_binding=True,
    )
    _, _, mismatch = _approved_principal_handoff(
        tmp_path, "mismatched", "mismatched", typed_binding=True,
    )
    assert store.get_reply_attempt(new).oa_process_instance_id == "finished"
    with pytest.raises(ValueError, match="引用"):
        store.bind_legacy_oa_handoff(old, "different-process")
    assert store.bind_legacy_oa_handoff(old, "finished")
    dws = OA()
    resolved, failed = reconcile_bound_oa_handoffs(store, dws)
    assert set(resolved) == {old, new}
    assert set(failed) == {"inaccessible", "mismatched"}
    assert dws.calls.count("finished") == 1
    for attempt in (old, new):
        persisted = store.get_reply_attempt(attempt)
        assert persisted.resolved_at and "COMPLETED" in persisted.resolution
        assert persisted.action == "handoff_principal" and persisted.send_status == "skipped"
    for attempt in (running, unavailable, mismatch):
        assert not store.get_reply_attempt(attempt).resolved_at
    assert reconcile_bound_oa_handoffs(store, dws)[0] == []


@pytest.mark.parametrize(
    ("later_owner", "later_status", "finish_time", "resolved"),
    [
        ("someone-else", "RUNNING", "2026-10-04T00:01:00+08:00", True),
        ("principal", "RUNNING", "2026-10-04 00:01:00", False),
        ("principal", "PAUSED", "2026-10-04 00:01:00", False),
        ("", "RUNNING", "2026-10-04 00:01:00", False),
        ("someone-else", "RUNNING", "2026-10-03 23:59:59", False),
    ],
)
def test_oa_handoff_resolves_only_after_principal_decision(
    tmp_path, later_owner, later_status, finish_time, resolved,
):
    from app.task_scanners import reconcile_bound_oa_handoffs

    class OA:
        def get_current_user_id(self):
            return "principal"

        def read_oa_process_instance_openapi(self, process_id):
            return {
                "process_instance_id": process_id,
                "status": "RUNNING",
                "tasks": [
                    {"task_id": "first", "user_id": "principal", "status": "COMPLETED",
                     "task_result": "AGREE", "finish_time": finish_time},
                    {"task_id": "later", "user_id": later_owner, "status": later_status},
                ],
            }

    store, _, attempt = _approved_principal_handoff(
        tmp_path, "reminder", "process", typed_binding=True,
    )
    assert reconcile_bound_oa_handoffs(store, OA()) == ([attempt] if resolved else [], [])
    row = store.get_reply_attempt(attempt)
    assert bool(row.resolved_at) is resolved
    if resolved:
        assert "first" in row.resolution and "OA_NODE_APPROVED" in row.resolution
        assert row.action == "handoff_principal" and row.send_status == "skipped"


def test_legacy_oa_handoff_binds_only_to_the_reviewed_original_message(tmp_path):
    from urllib.parse import urlencode

    from app.dingtalk_models import DingTalkMessage

    store, task, attempt = _approved_principal_handoff(
        tmp_path, "reminder", "", original_message="original-card",
    )
    link = "https://aflow.dingtalk.com/dingtalk/pc/query/pchomepage.htm?procInstId=exact"
    card_link = "dingtalk://dingtalkclient/action/open_platform_link?" + urlencode({"pcLink": link})
    message = DingTalkMessage(
        open_conversation_id=task.conversation_id, open_message_id="original-card",
        conversation_title=task.conversation_title, single_chat=True, sender_name="OA",
        create_time="2026-10-04 00:00:00", content=f"[审批详情]({card_link})",
    )
    for source in (
        message.model_copy(update={"open_message_id": "unreviewed"}),
        message.model_copy(update={"open_conversation_id": "other-conversation"}),
        message.model_copy(update={"content": "https://example.test/?procInstId=exact"}),
        message.model_copy(update={"content": f"{link} {link.replace('exact', 'different')}"}),
    ):
        with pytest.raises(ValueError, match="引用"):
            store.bind_legacy_oa_handoff(attempt, "exact", source_message=source)
        assert not store.get_reply_attempt(attempt).oa_process_instance_id
    assert store.bind_legacy_oa_handoff(attempt, "exact", source_message=message)
    assert store.get_reply_attempt(attempt).oa_process_instance_id == "exact"


def test_attention_prefers_the_current_oa_queue_record_over_its_chat_reminder(tmp_path, monkeypatch):
    from app import audit_web

    store, _, bound = _approved_principal_handoff(
        tmp_path, "oa-reminder", "oa-one", typed_binding=True,
    )
    _, _, unrelated = _approved_principal_handoff(
        tmp_path, "other-reminder", "oa-other", typed_binding=True,
    )
    approval, _ = reply(store, "approval", business_key="oa:oa-one:node-1")
    queue = [{"category": "OA approval", "id": str(approval.id)}]
    monkeypatch.setattr(audit_web, "_queue_attention_rows", lambda _: queue)
    actual_queue, handoffs = audit_web._attention_sections(store)
    assert actual_queue == queue
    assert [row["detail_url"] for row in handoffs] == [f"/attempts/{unrelated}"]
    assert not store.get_reply_attempt(bound).resolved_at


def test_reviewed_chat_reminder_supersession_preserves_history_and_requires_shared_source(tmp_path):
    from app.audit_web import _human_decision_attention_rows

    store, _, old = _approved_principal_handoff(tmp_path, "old-context", "ao-ignored")
    _, _, successor = _approved_principal_handoff(
        tmp_path, "new-context", "ao-ignored", original_message="old-context",
    )
    _, _, unrelated = _approved_principal_handoff(tmp_path, "other-context", "ao-ignored")
    with pytest.raises(ValueError, match="原消息"):
        store.supersede_current_operator_handoff(old, unrelated)
    assert store.supersede_current_operator_handoff(old, successor)
    assert not store.supersede_current_operator_handoff(old, successor)
    routes = {row["detail_url"] for row in _human_decision_attention_rows(store)}
    assert routes == {f"/attempts/{successor}", f"/attempts/{unrelated}"}
    record = store.get_reply_attempt(old)
    assert record.action == "handoff_principal" and record.send_status == "skipped"
    assert record.resolved_at and str(successor) in record.resolution

import pytest
import json

from app.meeting_alignment import reconcile_confirmed_meeting_delivery
from app.store import AutoReplyStore


def test_recovery_requires_provider_confirmation_and_never_sends(tmp_path):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    # The real job fixture is provided by the existing store helper.
    job_id = store.upsert_meeting_alignment_job(
        meeting_id="meeting", title="Meeting", participants_json="[]",
        source_json="{}", ended_at="2026-10-12 00:00:00",
        eligible_at="2026-10-12 00:10:00", status="pending",
    )
    class Provider:
        def send_message(self, *args, **kwargs):
            pytest.fail("reconciliation must never send")
    report = reconcile_confirmed_meeting_delivery(store, Provider(), job_id)
    assert report["eligible"] is False


@pytest.mark.parametrize("state", ["sent", "ambiguous", "failed"])
@pytest.mark.parametrize("scoped_key", [False, True])
def test_only_confirmed_receipt_restores_exact_body_without_new_send(tmp_path, state, scoped_key):
    from test_meeting_alignment_delivery import send_decision
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    job_id = store.upsert_meeting_alignment_job(meeting_id="meeting", title="Meeting",
        source_json="{}", participants_json="[]", ended_at="2026-10-12 00:00:00",
        eligible_at="2026-10-12 00:10:00", status="failed")
    decision = send_decision(target="direct", mention_names=[])
    decision = decision.model_copy(update={"final_message": "Later revised unsent content"})
    store.update_meeting_alignment_job(job_id, decision_json=decision.model_dump_json(),
        target_kind="direct", target_id="u-a", target_title="A", error="body mismatch")
    key = f"meeting-alignment:{job_id}:meeting"
    if scoped_key:
        key = store.resolve_meeting_alignment_delivery_key(key, target_kind="user", target_id="u-a")
    prepared = store.prepare_meeting_alignment_message(delivery_key=key,
        body="Original delivered content", original_text="", target_kind="user", target_id="u-a",
        feedback_base_url="")
    receipt = {"result": {"openTaskId": "exact-original-task"}}
    store.record_outbound_postfix_receipt("dingtalk", key, receipt, operation="send_message")
    class Provider:
        def verify_message_send_result(self, value):
            assert value == receipt
            return {"state": state}
        def send_message(self, *args, **kwargs):
            pytest.fail("must never resend")
    before = store.get_meeting_alignment_job(job_id)
    assert reconcile_confirmed_meeting_delivery(store, Provider(), job_id)["eligible"] == (state == "sent")
    assert store.get_meeting_alignment_job(job_id) == before
    report = reconcile_confirmed_meeting_delivery(store, Provider(), job_id, apply=True)
    assert report["applied"] == (state == "sent")
    after = store.get_meeting_alignment_job(job_id)
    if state == "sent":
        assert after.status == "ready_to_send"
        result = json.loads(after.send_result_json)
        assert result["message_text"] == prepared.final_body
        assert after.decision_json == before.decision_json
        assert result["send_result"] == receipt
    else:
        assert after == before


def test_restore_cas_rejects_source_change_and_ignores_unrelated_claim(tmp_path):
    from test_meeting_alignment_delivery import send_decision
    from app.meeting_alignment_delivery import MeetingDeliveryResult
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    job_id = store.upsert_meeting_alignment_job(meeting_id="meeting", title="Meeting",
        source_json='{"event":"original"}', participants_json="[]", ended_at="2026-10-12 00:00:00",
        eligible_at="2026-10-12 00:10:00", status="failed")
    decision = send_decision(target="direct", mention_names=[])
    store.update_meeting_alignment_job(job_id, decision_json=decision.model_dump_json(),
        target_kind="direct", target_id="u-a", target_title="A", error="body mismatch")
    key = f"meeting-alignment:{job_id}:meeting"
    prepared = store.prepare_meeting_alignment_message(delivery_key=key,
        body="Delivered body", original_text="", target_kind="user", target_id="u-a",
        feedback_base_url="")
    receipt = {"result": {"openMessageId": "original-message"}}
    store.record_outbound_postfix_receipt("dingtalk", key, receipt, operation="send_message")
    job = store.get_meeting_alignment_job(job_id)
    result_json = MeetingDeliveryResult(target_kind="direct", target_id="u-a", target_title="A",
        resolved_mentions=[], unresolved_mention_names=[], send_result=receipt,
        message_text=prepared.final_body).model_dump_json()
    from app.state_storage import insert_state
    store.update_meeting_alignment_job(job_id, source_json='{"event":"different"}')
    assert not store.restore_confirmed_meeting_delivery(job, key=key, prepared=prepared,
        receipt=receipt, result_json=result_json)
    job = store.get_meeting_alignment_job(job_id)
    with store._connect() as db:
        db.execute("begin immediate")
        insert_state(db, "dispatcher_claim_leases", {
            "adapter_name": "scheduled", "source_id": str(job_id), "owner": "unrelated",
            "owner_pid": 1, "generation": 1, "lease_expires_at": "2099-01-01",
            "terminal_at": "", "last_error": "", "created_at": "2026-10-12", "updated_at": "2026-10-12",
        })
    assert store.restore_confirmed_meeting_delivery(job, key=key, prepared=prepared,
        receipt=receipt, result_json=result_json)


@pytest.mark.parametrize("corrupt_binding", [False, True])
def test_confirmed_receipt_recovery_parses_only_a_bound_audit_envelope(
    tmp_path, corrupt_binding,
):
    from app.meeting_alignment_delivery import MeetingDeliveryResult
    from app.meeting_alignment_models import (
        MeetingAlignmentAuditResult,
        persist_audited_meeting_decision,
    )
    from test_meeting_alignment_delivery import send_decision

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    job_id = store.upsert_meeting_alignment_job(
        meeting_id="meeting", title="Meeting", source_json='{"event":"original"}',
        participants_json="[]", ended_at="2026-10-12 00:00:00",
        eligible_at="2026-10-12 00:10:00", status="failed",
    )
    decision = send_decision(target="direct", mention_names=[])
    saved_decision = persist_audited_meeting_decision(
        decision,
        MeetingAlignmentAuditResult(
            outcome="approve",
            summary="The exact prepared message and recipient are supported.",
            feedback=None,
        ),
    )
    if corrupt_binding:
        payload = json.loads(saved_decision)
        payload["_service_audit"]["candidate_sha256"] = "0" * 64
        saved_decision = json.dumps(payload, ensure_ascii=False)
    store.update_meeting_alignment_job(
        job_id, decision_json=saved_decision, target_kind="direct",
        target_id="u-a", target_title="A", final_message=decision.final_message,
        error="provider receipt needs restoration",
    )
    key = f"meeting-alignment:{job_id}:meeting"
    prepared = store.prepare_meeting_alignment_message(
        delivery_key=key, body="Delivered body", original_text="",
        target_kind="user", target_id="u-a", feedback_base_url="",
    )
    receipt = {"result": {"openMessageId": "confirmed-original-message"}}
    store.record_outbound_postfix_receipt(
        "dingtalk", key, receipt, operation="send_message"
    )
    job = store.get_meeting_alignment_job(job_id)
    result_json = MeetingDeliveryResult(
        target_kind="direct", target_id="u-a", target_title="A",
        resolved_mentions=[], unresolved_mention_names=[], send_result=receipt,
        message_text=prepared.final_body,
    ).model_dump_json()

    restored = store.restore_confirmed_meeting_delivery(
        job, key=key, prepared=prepared, receipt=receipt, result_json=result_json,
    )

    assert restored is (not corrupt_binding)
    current = store.get_meeting_alignment_job(job_id)
    if corrupt_binding:
        assert current == job
    else:
        assert current.status == "ready_to_send"
        assert current.decision_json == saved_decision
        assert json.loads(current.send_result_json)["send_result"] == receipt



def test_console_meeting_receipt_check_binds_current_run_and_has_no_writes(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.web_api.recovery import register_meeting_recovery_routes
    from test_meeting_alignment_delivery import send_decision

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    job_id = store.upsert_meeting_alignment_job(
        meeting_id="meeting", title="Meeting", source_json="{}", participants_json="[]",
        ended_at="2026-10-12T00:00:00Z", eligible_at="2026-10-12T00:10:00Z", status="failed",
    )
    run_id = store.create_professional_run(job_id, session_id="", status="failed", error="delivery pending")
    store.update_meeting_alignment_job(
        job_id, decision_json=send_decision(target="direct", mention_names=[]).model_dump_json(),
        target_kind="direct", target_id="u-a", target_title="A",
    )
    key = store.get_meeting_delivery_key(job_id)
    store.prepare_meeting_alignment_message(
        delivery_key=key, body="Exact previously delivered message", original_text="",
        target_kind="user", target_id="u-a", feedback_base_url="",
    )
    receipt = {"result": {"openTaskId": "original-task"}}
    store.record_outbound_postfix_receipt("dingtalk", key, receipt, operation="send_message")

    class Provider:
        def verify_message_send_result(self, original_receipt):
            assert original_receipt == receipt
            reads.append(True)
            return {"state": "sent"}

        def send_message(self, *args, **kwargs):
            pytest.fail("verification must never send")

        def update_calendar_event_description(self, *args, **kwargs):
            pytest.fail("verification must never update the calendar")

    reads = []
    app = FastAPI()
    register_meeting_recovery_routes(app, lambda: store, dws_factory=Provider)
    client = TestClient(app)
    url = f"/api/console/recovery/meeting-attempt/{run_id}"
    response = client.get(url)
    assert response.status_code == 200, response.text
    current = response.json()["item"]
    choice, = current["operations"]
    command = {"version": current["version"], "operation": choice["operation"], "delivery_key": choice["delivery_key"]}
    assert reads == []
    before = store.get_meeting_alignment_job(job_id)
    result = client.post(url, json=command)
    assert result.status_code == 200, result.text
    assert result.json()["item"]["delivery_confirmed"] is True
    assert store.get_meeting_alignment_job(job_id) == before
    assert store.get_outbound_postfix_receipt("dingtalk", key) == receipt

    store.update_meeting_alignment_job(job_id, source_json='{"changed": true}')
    stale = client.post(url, json=command)
    assert stale.status_code == 409, stale.text
    assert len(reads) == 1


def test_console_meeting_recovery_without_a_stable_direct_target_has_no_option(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.web_api.recovery import register_meeting_recovery_routes
    from test_meeting_alignment_delivery import send_decision

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    job_id = store.upsert_meeting_alignment_job(
        meeting_id="no-stable-target", title="Meeting", source_json="{}", participants_json="[]",
        ended_at="2026-10-12T00:00:00Z", eligible_at="2026-10-12T00:10:00Z", status="failed",
    )
    run_id = store.create_professional_run(job_id, session_id="", status="failed", error="meeting_target")
    decision = send_decision(target="direct", mention_names=[])
    target = decision.target.model_copy(update={"direct_user_id": ""})
    store.update_meeting_alignment_job(
        job_id, decision_json=decision.model_copy(update={"target": target}).model_dump_json(),
        target_kind="direct", target_id="", target_title=target.title,
    )
    before = store.get_meeting_alignment_job(job_id)

    def unexpected_provider():
        pytest.fail("Preview of an unbound target cannot query the provider")

    app = FastAPI()
    register_meeting_recovery_routes(app, lambda: store, dws_factory=unexpected_provider)
    result = TestClient(app).get(f"/api/console/recovery/meeting-attempt/{run_id}")
    assert result.status_code == 200, result.text
    assert result.json()["item"]["operations"] == []
    assert store.get_meeting_alignment_job(job_id) == before


def test_console_continues_original_calendar_after_exact_scoped_delivery_readback(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.web_api.recovery import register_meeting_recovery_routes
    from test_meeting_alignment_delivery import send_decision

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    evidence = {
        "source": "calendar", "event_id": "original-event", "title": "Meeting",
        "started_at": "2026-10-12T00:00:00Z", "ended_at": "2026-10-12T00:10:00Z", "participants": [],
    }
    job_id = store.upsert_meeting_alignment_job(
        meeting_id="calendar-meeting", title="Meeting", source_json=json.dumps({"calendar_evidence": evidence}),
        participants_json="[]", ended_at=evidence["ended_at"], eligible_at=evidence["ended_at"], status="failed",
    )
    run_id = store.create_professional_run(job_id, session_id="", status="failed")
    decision = send_decision(target="direct", mention_names=[])
    store.update_meeting_alignment_job(
        job_id, decision_json=decision.model_dump_json(), target_kind="direct", target_id="u-a",
        final_message="Later candidate text",
    )
    key = store.resolve_meeting_alignment_delivery_key(store.get_meeting_delivery_key(job_id),
                                                       target_kind="user", target_id="u-a")
    prepared = store.prepare_meeting_alignment_message(
        delivery_key=key, body="Original delivered text", original_text="", target_kind="user",
        target_id="u-a", feedback_base_url="",
    )
    receipt = {"result": {"openTaskId": "original-send-task"}}
    store.record_outbound_postfix_receipt("dingtalk", key, receipt, operation="send_message")
    reads = []

    class Provider:
        def verify_message_send_result(self, result):
            assert result == receipt
            reads.append(result)
            return {"state": "sent"}

        def send_message(self, *args, **kwargs):
            pytest.fail("this request cannot re-dispatch the message")

        def update_calendar_event_description(self, *args, **kwargs):
            pytest.fail("the calendar work belongs to the normal delivery queue")

    app = FastAPI()
    register_meeting_recovery_routes(app, lambda: store, dws_factory=Provider)
    client = TestClient(app)
    url = f"/api/console/recovery/meeting-attempt/{run_id}"
    preview = client.get(url).json()["item"]
    assert {choice["operation"] for choice in preview["operations"]} == {
        "check_meeting_delivery", "continue_meeting_calendar",
    }
    command = {"operation": "continue_meeting_calendar", "version": preview["version"], "delivery_key": key}
    response = client.post(url, json=command)
    assert response.status_code == 200, response.text
    assert response.json()["item"]["current"]["operations"] == []
    job = store.get_meeting_alignment_job(job_id)
    assert job.status == "ready_to_send"
    assert job.final_message == prepared.final_body
    assert json.loads(job.send_result_json)["send_result"] == receipt
    assert store.get_meeting_alignment_run(run_id).status == "failed"
    assert client.post(url, json=command).status_code == 409
    assert reads == [receipt]


@pytest.mark.parametrize(
    ("state", "approved", "body_changed", "calendar_done", "expected"),
    [
        ("sent", True, False, False, "ready_to_send"),
        ("sent", True, False, True, "sent"),
        ("ambiguous", True, False, False, "failed"),
        ("sent", False, False, False, "failed"),
        ("sent", True, True, False, "failed"),
    ],
)
def test_automatic_meeting_recovery_requires_the_current_approved_receipt(
    tmp_path, state, approved, body_changed, calendar_done, expected,
):
    from app.meeting_alignment import reconcile_failed_meeting_receipts
    from app.meeting_alignment_models import MeetingAlignmentAuditResult, persist_audited_meeting_decision
    from test_meeting_alignment_delivery import send_decision

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    evidence = {"source": "calendar", "event_id": "original-event", "title": "Meeting",
                "started_at": "2026-10-12T00:00:00Z", "ended_at": "2026-10-12T00:10:00Z",
                "participants": []}
    job_id = store.upsert_meeting_alignment_job(
        meeting_id="automatic-receipt", title="Meeting", source_json=json.dumps({"calendar_evidence": evidence}),
        participants_json="[]", ended_at=evidence["ended_at"], eligible_at=evidence["ended_at"], status="failed",
    )
    decision = send_decision(target="direct", mention_names=[])
    audit = MeetingAlignmentAuditResult(outcome="approve", summary="Reviewed", feedback=None)
    decision_json = (persist_audited_meeting_decision(decision, audit, audit_session_id="audit")
                     if approved else decision.model_dump_json())
    store.update_meeting_alignment_job(
        job_id, decision_json=decision_json, target_kind="direct", target_id="u-a",
        final_message=decision.final_message, calendar_summary_status="updated" if calendar_done else "not_started",
    )
    key = store.resolve_meeting_alignment_delivery_key(
        store.get_meeting_delivery_key(job_id), target_kind="user", target_id="u-a",
    )
    text = "A different candidate." if body_changed else decision.final_message.strip()
    title = " ".join(decision.message_title.split())
    header = (f"# {title}\n" if title else "") + "*时间：2026-10-12 08:00-08:10*"
    prepared = store.prepare_meeting_alignment_message(
        delivery_key=key, body=header + "\n\n---\n\n" + text, original_text="",
        target_kind="user", target_id="u-a", feedback_base_url="",
    )
    receipt = {"result": {"openTaskId": "original-dingtalk-receipt"}}
    store.record_outbound_postfix_receipt("dingtalk", key, receipt, operation="send_message")
    reads = []

    class Provider:
        def verify_message_send_result(self, original):
            reads.append(original)
            assert original == receipt
            return {"state": state}

        def __getattr__(self, name):
            pytest.fail(f"automatic receipt checks may only read the original delivery, got {name}")

    cursor = reconcile_failed_meeting_receipts(store, Provider(), after_id=0, limit=5)
    assert cursor == job_id
    job = store.get_meeting_alignment_job(job_id)
    assert job.status == expected
    if expected != "failed":
        assert json.loads(job.send_result_json)["send_result"] == receipt
        assert job.final_message == prepared.final_body
        assert job.decision_json == decision_json
        reconcile_failed_meeting_receipts(store, Provider(), after_id=cursor, limit=5)
        assert reads == [receipt]
    elif approved and not body_changed:
        assert reads == [receipt]
    else:
        assert not reads

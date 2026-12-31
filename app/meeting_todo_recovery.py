"""Resume remaining approved work on failed meetings without entering chat delivery."""

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.dws_client import DingTalkConversation, DwsError
from app.feedback_spike import extract_feedback_link_context
from app.meeting_alignment_delivery import (
    MeetingDeliveryResult,
    meeting_followup_delivery_plan,
)
from app.meeting_alignment_models import (
    load_persisted_meeting_alignment_decision,
    meeting_decision_audit_is_approved,
)
from app.meeting_follow_up import (
    deliver_meeting_todos,
    meeting_todo_key,
    meeting_todo_record,
)


def _read_message(dws, receipt, group, updated_at, sender):
    link = extract_feedback_link_context(receipt.message_text)
    if not link or not sender:
        raise ValueError("Missing original message identity")
    target = receipt.target_id
    conversation = DingTalkConversation(
        open_conversation_id=target if group else "",
        title="",
        single_chat=not group,
        unread_point=0,
        direct_user_id="" if group else target,
    )
    dt = (
        datetime.fromisoformat(updated_at)
        .replace(tzinfo=timezone.utc)
        .astimezone(ZoneInfo("Asia/Shanghai"))
    )
    messages = dws.read_complete_message_window(
        conversation,
        (dt - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S"),
        (dt + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S"),
    )
    ids = {
        m.open_message_id
        for m in messages
        if m.open_message_id
        and (not group or m.open_conversation_id == target)
        and (m.sender_open_dingtalk_id or m.raw_payload.get("senderId")) == sender
        and extract_feedback_link_context(m.content) == link
    }
    if len(ids) != 1:
        raise DwsError("Could not confirm unique delivered meeting message")
    return ids.pop()


def _verify_chat(store, dws, job, decision):
    sent = MeetingDeliveryResult.model_validate_json(job.send_result_json)
    group = sent.target_kind == "group"
    target = decision.target
    if (
        not target
        or target.kind != sent.target_kind
        or job.target_id != sent.target_id
        or (target.conversation_id if group else target.direct_user_id)
        != sent.target_id
        or job.final_message != sent.message_text
    ):
        raise ValueError("Original meeting target or body changed")
    base = store.get_meeting_delivery_key(job.id)
    key = store.resolve_meeting_alignment_delivery_key(
        base,
        target_kind="group" if group else "user",
        target_id=sent.target_id,
    )
    ordinary, private = meeting_followup_delivery_plan(decision, base, key)
    separate = [
        (msg, k)
        for msg, k in private
        if group or msg.target.direct_user_id != sent.target_id
    ]
    if sent.sensitive_private_merged != (len(separate) != len(private)):
        raise ValueError("Private delivery plan changed")
    checks = [(key, sent, group)]
    for plan, results in [
        (ordinary, sent.ordinary_follow_up_deliveries),
        (separate, sent.sensitive_private_deliveries),
    ]:
        for (msg, k), receipt in zip(plan, results, strict=True):
            if msg.target.direct_user_id != receipt.target_id:
                raise ValueError("Original private target changed")
            checks.append((k, receipt, False))
    sender = dws.get_current_user_profile().open_dingtalk_id
    ids = []
    for k, receipt, is_group in checks:
        store.verify_meeting_alignment_target(
            k,
            target_kind="group" if is_group else "user",
            target_id=receipt.target_id,
        )
        prepared = store.get_outbound_postfix("dingtalk", k)
        if (
            not prepared
            or prepared.final_body != receipt.message_text
            or not receipt.send_result
            or store.get_outbound_postfix_receipt("dingtalk", k) != receipt.send_result
        ):
            raise ValueError("Original meeting delivery binding changed")
        ids.append(_read_message(dws, receipt, is_group, job.updated_at, sender))
    if len(set(ids)) != len(ids):
        raise ValueError("Repeated message identity")
    return ids


def recover_meeting_todos(store, dws, job_id, *, active_keys=frozenset(), apply=False):
    """Only explicitly reviewed, still-current original TODO keys may be created."""
    job = store.get_meeting_alignment_job(job_id)
    if (
        not job
        or job.status != "failed"
        or job.locked_at
        or json.loads(job.error or "{}").get("kind") != "meeting_todo"
        or job.calendar_summary_status != "not_started"
        or job.calendar_summary_result_json != "{}"
        or not meeting_decision_audit_is_approved(job.decision_json)
    ):
        raise ValueError("Not an approved failed follow-up")
    decision, _ = load_persisted_meeting_alignment_decision(job.decision_json)
    todos = {meeting_todo_key(job.id, t): t for t in decision.follow_up_todos}
    if not todos or decision.action != "send" or not set(active_keys) <= todos.keys():
        raise ValueError("No matching approved TODO plan")
    messages = _verify_chat(store, dws, job, decision)
    inventory = dws.list_created_todos()
    if store.get_meeting_alignment_job(job_id) != job:
        raise ValueError("Meeting changed during readback")
    result = {"messages": messages, "todos": {}, "queued": False}
    for key, todo in todos.items():
        if apply:
            deliver_meeting_todos(
                store,
                dws,
                job_id,
                [todo],
                inventory=inventory,
                allow_create=key in active_keys,
            )
        result["todos"][key] = meeting_todo_record(store, job_id, todo)
    if apply and all(r.get("status") == "verified" for r in result["todos"].values()):
        result["queued"] = store.resume_verified_meeting_calendar(job)
    return result

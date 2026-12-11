"""Read-only reconciliation of reviewed WeChat deliveries and Task outcomes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
import json
from typing import Any

from app.agent_contracts import parse_persisted_consumer_result
from app.system_action_handlers import WechatSendMessageHandler
from app.wechat.standard_review import DELIVERY_RECONCILIATION_REQUIRED


NO_SEND_READBACK_FIELDS = (
    "account_id", "conversation_id", "target_type", "target_id",
    "execution_generation", "action_started_at", "status", "error",
)


def _settle_skipped_chain(store, handler, task, deliveries):
    readbacks = []
    root = deliveries[0]
    for delivery in deliveries:
        result = handler._readback_delivery(delivery, delivery.reply_text, require_scope=True)
        readback = result.provider_result
        if (result.status != "uncertain"
                or readback.get("match_count") != 0
                or readback.get("window_complete") is not True):
            return {
                "outcome": "failed", "task_id": task.id, "delivery_id": root.id,
                "reason": "wechat_no_send_readback_unproven",
            }
        readbacks.append({
            **readback,
            "reply_text_sha256": sha256(delivery.reply_text.encode()).hexdigest(),
            **{field: getattr(delivery, field) for field in NO_SEND_READBACK_FIELDS},
        })
    evidence = {"delivery_id": root.id, "no_send_readbacks": readbacks}
    settled = store.settle_failed_wechat_task_from_delivery(
        task.id, expected_execution_generation=task.execution_generation,
        delivery_id=root.id, task_status="skipped", evidence=evidence,
    )
    return {
        "outcome": "skipped" if settled else "failed",
        "task_id": task.id, "delivery_id": root.id, "evidence": evidence,
    }


def _reviewed_wechat_action(store: Any, task: Any):
    review = store.current_reviewed_candidate(task.id, task.execution_generation)
    if (review is None or review.get("decision") != "approve"
            or review.get("execution_generation") != task.execution_generation):
        raise ValueError("wechat_review_not_current")
    try:
        candidate = parse_persisted_consumer_result(review["candidate_json"])
    except (KeyError, ValueError):
        raise ValueError("wechat_candidate_invalid") from None
    proposal = candidate.proposal
    if proposal is None or len(proposal.actions) != 1:
        raise ValueError("wechat_action_not_unique")
    action = proposal.actions[0]
    if action.capability != "wechat" or action.operation != "send_message":
        raise ValueError("wechat_action_mismatch")
    return review, action


def _current_wechat_action(store: Any, task_id: int):
    task = store.get_reply_task(task_id)
    if task is None or task.channel != "wechat":
        raise ValueError("wechat_task_missing")
    review, action = _reviewed_wechat_action(store, task)
    delivery = store.get_wechat_delivery_for_task(task.id)
    if (delivery is None or delivery.execution_generation != task.execution_generation
            or delivery.reply_text != action.payload.get("text")
            or action.target.get("account_id") != delivery.account_id
            or action.target.get("target_type") != delivery.target_type
            or action.target.get("target_id") != delivery.target_id
            or action.target.get("conversation_id") != delivery.conversation_id
            or not store.wechat_delivery_review_approved(delivery.id)):
        raise ValueError("wechat_delivery_candidate_mismatch")
    evidence = delivery.evidence
    if (evidence.get("standard_candidate_id") != str(review["candidate_id"])
            or evidence.get("standard_review_id") != str(review["review_id"])
            or evidence.get("standard_action_identity") != action.action_identity):
        raise ValueError("wechat_delivery_review_mismatch")
    return task, review, action, delivery


def _settle_sent_delivery(store, handler, task, review, action, delivery):
    result = handler.reconcile(action, action_key="", candidate=review)
    if result is None or result.status != "verified":
        return {
            "outcome": "failed", "task_id": task.id,
            "reason": result.provider_result.get("reason") if result else "wechat_readback_missing",
        }
    settled = store.settle_failed_wechat_task_from_delivery(
        task.id, expected_execution_generation=task.execution_generation,
        delivery_id=delivery.id, task_status="done", evidence=result.provider_result,
    )
    return {
        "outcome": "done" if settled else "failed", "task_id": task.id,
        "delivery_id": delivery.id, "evidence": result.provider_result,
    }


def reconcile_sent_wechat_tasks(store, reader, account) -> None:
    """Use native readback to close sent deliveries that outlived a failed task."""
    handler = WechatSendMessageHandler(
        store, reader_factory=lambda: reader, account_factory=lambda: account,
    )
    for task_id in store.list_failed_wechat_tasks_with_sent_delivery(account.account_id):
        try:
            task, review, action, delivery = _current_wechat_action(store, task_id)
            if delivery.status == "sent" and delivery.account_id == account.account_id:
                _settle_sent_delivery(store, handler, task, review, action, delivery)
        except ValueError:
            # A stale review or invalid readback cannot settle this task.
            continue


def _settle_principal_reply(store, task, attempt, message_id: str) -> dict[str, object]:
    review, action = _reviewed_wechat_action(store, task)
    if attempt.agent_run_id != review["audit_run_id"]:
        raise ValueError("wechat_attempt_review_mismatch")
    target = action.target
    conversation_type = "direct" if task.single_chat else "group"
    failure = {"outcome": "failed", "task_id": task.id}
    if (target.get("conversation_id") != task.conversation_id
            or target.get("target_type") != conversation_type):
        return {**failure, "reason": "wechat_readback_scope_mismatch"}
    handler = WechatSendMessageHandler(store)
    instant = handler._utc_instant
    try:
        account, reader = handler._reader_runtime()
        if account is None or not account.self_user_id or account.account_id != target.get("account_id"):
            return {**failure, "reason": "wechat_readback_account_mismatch"}
        messages = reader.read_messages(
            account, conversation_id=task.conversation_id, conversation_type=conversation_type,
            since=(instant(task.trigger_create_time) - timedelta(seconds=1)).isoformat(),
            limit=200, order="newest",
        )
    except Exception:
        return {**failure, "reason": "wechat_principal_reply_readback_unavailable"}
    if len(messages) >= 200 or any(
        message.account_id != account.account_id
        or message.conversation_id != task.conversation_id
        or message.conversation_type != conversation_type for message in messages
    ):
        return {**failure, "reason": "wechat_principal_reply_window_unverified"}

    triggers = [m for m in messages if m.message_id == task.trigger_message_id]
    replies = [m for m in messages if m.message_id == message_id]
    if len(triggers) != 1 or len(replies) != 1:
        return {**failure, "reason": "wechat_principal_reply_readback_not_unique"}
    trigger, reply = triggers[0], replies[0]
    if (trigger.direction != "inbound" or reply.direction != "outbound"
            or reply.sender_id != account.self_user_id or not reply.text
            or instant(trigger.sent_at) != instant(task.trigger_create_time)
            or instant(reply.sent_at) <= instant(trigger.sent_at)
            or any(m.direction == "outbound" and m.text == action.payload.get("text") for m in messages)):
        return {**failure, "reason": "wechat_principal_reply_readback_mismatch"}
    settled = store.settle_failed_wechat_task_from_principal_reply(
        task, review, reply,
    )
    if not settled:
        return {**failure, "reason": "wechat_principal_reply_settlement_conflict"}
    return {"outcome": "done", "task_id": task.id, "principal_reply_message_id": message_id}


def _reconcile_completed_no_action(store, task):
    """Record absence for an old delivery; never change the completed Task."""
    failure = {"outcome": "failed", "task_id": task.id}
    review = store.current_reviewed_candidate(task.id, task.execution_generation)
    if (review is None
            or parse_persisted_consumer_result(review["candidate_json"]).outcome.value != "no_action"):
        return {**failure, "reason": "wechat_completion_review_missing"}
    delivery = store.get_wechat_delivery_for_task(task.id)
    if (delivery is None or delivery.status != "failed" or not delivery.pre_action_failure
            or not delivery.action_started_at):
        return {**failure, "reason": "wechat_delivery_not_proven_pre_action"}
    result = WechatSendMessageHandler(store)._readback_delivery(
        delivery, delivery.reply_text, require_scope=True, confirm_no_effect=True)
    if result.status != "confirmed_no_effect":
        return {**failure, "reason": "wechat_no_send_readback_unproven"}
    if not store.reconcile_completed_wechat_delivery(task, review, delivery, result.provider_result):
        return {**failure, "reason": "wechat_terminal_reconciliation_conflict"}
    return {"outcome": "done", "task_id": task.id, "delivery_id": delivery.id,
            "reconciliation_status": "confirmed_no_effect"}


def review_independent_wechat_trigger(
    store, *, delivery_id: int, original_attempt_id: int, newer_attempt_id: int,
    confirmed_feedback_sha256: str = "",
) -> dict[str, object]:
    """Verify the two source messages before recording an operator's scope decision."""
    old = store.get_wechat_delivery_by_id(delivery_id)
    origin = store.get_reply_attempt(original_attempt_id)
    current = store.get_reply_attempt(newer_attempt_id)
    if (
        old is None or old.status != "send_unknown" or origin is None or current is None
        or origin.channel != "wechat" or current.channel != "wechat"
        or origin.conversation_id != old.conversation_id
        or current.conversation_id != old.conversation_id
        or origin.trigger_message_id == current.trigger_message_id
        or current.send_status != "failed"
    ):
        raise ValueError("WeChat independent trigger identity is not eligible")
    prior = store.get_reply_task(old.task_id)
    new = store.get_reply_task_by_trigger_message_id(current.trigger_message_id, channel="wechat")
    if (
        prior is None or new is None or new.status != "failed"
        or prior.trigger_message_id != origin.trigger_message_id
        or (prior.conversation_id, new.conversation_id) != (
            old.conversation_id, old.conversation_id
        )
        or store.get_wechat_delivery_for_task(new.id) is not None
    ):
        raise ValueError("WeChat independent trigger does not match current tasks")

    feedback = store.get_feedback_event(f"manual:{original_attempt_id}")
    if feedback is None or feedback.source != "workbench" or not feedback.comment.strip():
        raise ValueError("WeChat principal decision is not recorded")
    feedback_digest = sha256(feedback.comment.encode()).hexdigest()

    review, action = _reviewed_wechat_action(store, new)
    execution = store.get_candidate_execution(review["candidate_id"])
    attempts = store.list_candidate_action_attempts(execution["id"]) if execution else ()
    if (
        current.agent_run_id != review["audit_run_id"]
        or any(action.target.get(field) != getattr(old, field)
               for field in ("account_id", "conversation_id", "target_type", "target_id"))
        or len(attempts) != 1 or attempts[0]["status"] != "failed"
        or attempts[0].get("provider_receipt_id")
    ):
        raise ValueError("WeChat new trigger does not have a matching pre-delivery failure")
    failure = json.loads(attempts[0].get("result_json") or "{}")
    if (failure.get("reason"), failure.get("detail")) != (
        "wechat_delivery_not_creatable", DELIVERY_RECONCILIATION_REQUIRED,
    ):
        raise ValueError("WeChat new trigger was not blocked by the independent delivery fence")

    handler = WechatSendMessageHandler(store)
    account, reader = handler._reader_runtime()
    if account is None or account.account_id != old.account_id:
        raise ValueError("WeChat scope decision requires the original account")
    old_inbound_at, new_inbound_at = (
        handler._utc_instant(task.trigger_create_time) for task in (prior, new)
    )
    if new_inbound_at <= old_inbound_at:
        raise ValueError("WeChat independent trigger must be newer")
    for task, instant in ((prior, old_inbound_at), (new, new_inbound_at)):
        sources = reader.read_messages(
            account, conversation_id=old.conversation_id, conversation_type=old.target_type,
            since=(instant - timedelta(seconds=1)).isoformat(),
            until=(instant + timedelta(seconds=2)).isoformat(), limit=20,
        )
        matches = [message for message in sources if message.message_id == task.trigger_message_id]
        if (
            len(sources) >= 20 or len(matches) != 1
            or matches[0].direction != "inbound" or not matches[0].text.strip()
            or matches[0].account_id != old.account_id
            or matches[0].conversation_id != old.conversation_id
            or matches[0].conversation_type != old.target_type
            or handler._utc_instant(matches[0].sent_at) != instant
            or (task.trigger_text.strip() and task.trigger_text.strip() != matches[0].text.strip())
        ):
            raise ValueError("WeChat independent trigger source readback is incomplete")

    result = {
        "delivery_id": delivery_id, "new_task_id": new.id,
        "feedback_sha256": feedback_digest, "recorded": False,
    }
    if confirmed_feedback_sha256:
        if confirmed_feedback_sha256 != feedback_digest:
            raise ValueError("WeChat principal decision evidence changed")
        store.record_independent_wechat_trigger(delivery_id, {
            "old_message_id": prior.trigger_message_id,
            "new_message_id": new.trigger_message_id,
            "old_execution_generation": old.execution_generation,
            "old_confirmation_reference": f"{feedback.key}:{feedback_digest}",
            "new_task_id": new.id,
            "new_execution_generation": new.execution_generation,
        })
        result["recorded"] = True
    return result


@dataclass(frozen=True)
class WechatDeliveryRecoveryBinding:
    delivery_id: int
    version: str


def _wechat_delivery_binding(task, review, delivery) -> WechatDeliveryRecoveryBinding | None:
    if (task.status != "failed" or task.error != "external_action_failed"
            or delivery.status not in {"sent", "skipped", "superseded"}):
        return None
    version = sha256(json.dumps([
        task.execution_generation,
        review["candidate_id"],
        review["review_id"],
        delivery.model_dump(mode="json"),
    ], sort_keys=True).encode()).hexdigest()
    return WechatDeliveryRecoveryBinding(delivery.id, version)


def preview_wechat_delivery_recovery(store, attempt_id: int) -> WechatDeliveryRecoveryBinding | None:
    attempt = store.get_reply_attempt(attempt_id)
    if attempt is None or attempt.channel != "wechat":
        return None
    task = store.get_reply_task_by_trigger_message_id(attempt.trigger_message_id, channel="wechat")
    if task is None or task.status != "failed" or task.conversation_id != attempt.conversation_id:
        return None
    try:
        current, review, _, delivery = _current_wechat_action(store, task.id)
    except ValueError:
        return None
    if attempt.agent_run_id != review["audit_run_id"]:
        return None
    return _wechat_delivery_binding(current, review, delivery)


def reconcile_failed_wechat_attempt(
    store: Any, attempt_id: int, *, principal_reply_message_id: str = "",
    expected: WechatDeliveryRecoveryBinding | None = None,
) -> dict[str, object]:
    """Verify exact current WeChat effects and settle only their failed Task projection.

    A completed task with a later approved no-action candidate can record an
    earlier pre-action failed delivery as confirmed_no_effect, preserving Task
    and delivery history. This function has no Sender dependency. A sent delivery must have one exact
    native Reader match. An explicit skip, or a supersession chain ending in
    a skip, requires complete readback windows proving no delivery. A sent
    successor requires its exact presence and the obsolete body's absence.
    """
    attempt = store.get_reply_attempt(attempt_id)
    if attempt is None or attempt.channel != "wechat":
        raise ValueError("wechat_attempt_missing_or_wrong_channel")
    task = store.get_reply_task_by_trigger_message_id(
        attempt.trigger_message_id, channel="wechat"
    )
    if (task is None or task.status not in {"failed", "done"}
            or task.conversation_id != attempt.conversation_id):
        raise ValueError("wechat_task_not_current_failed")
    if expected is not None and (task.status != "failed" or principal_reply_message_id):
        raise ValueError("wechat_delivery_recovery_binding_changed")
    if task.status == "done":
        return _reconcile_completed_no_action(store, task)
    if principal_reply_message_id:
        return _settle_principal_reply(store, task, attempt, principal_reply_message_id)
    current, review, action, delivery = _current_wechat_action(store, task.id)
    if attempt.agent_run_id != review.get("audit_run_id"):
        raise ValueError("wechat_attempt_review_mismatch")
    if expected is not None and expected != _wechat_delivery_binding(current, review, delivery):
        raise ValueError("wechat_delivery_recovery_binding_changed")
    handler = WechatSendMessageHandler(store)

    if delivery.status == "sent":
        return _settle_sent_delivery(store, handler, current, review, action, delivery)

    if delivery.status == "skipped":
        return _settle_skipped_chain(store, handler, current, [delivery])

    if delivery.status != "superseded":
        return {"outcome": "failed", "task_id": task.id, "delivery_id": delivery.id,
                "reason": "wechat_delivery_not_reconcilable"}

    root_delivery = delivery
    chain = [delivery]
    for _ in range(10):
        prefix = "superseded_by_newer_wechat_trigger:"
        if not delivery.error.startswith(prefix):
            return {"outcome": "failed", "task_id": task.id,
                    "reason": "wechat_superseded_link_missing"}
        try:
            successor_task_id = int(delivery.error[len(prefix):])
        except ValueError:
            return {"outcome": "failed", "task_id": task.id,
                    "reason": "wechat_superseded_link_invalid"}
        successor = store.get_reply_task(successor_task_id)
        if successor is None or successor.channel != "wechat":
            return {"outcome": "failed", "task_id": task.id,
                    "reason": "wechat_superseded_successor_missing"}
        next_review, next_action, next_delivery = _current_wechat_action_for_task(store, successor)
        if (next_delivery.account_id != root_delivery.account_id
                or next_delivery.target_type != root_delivery.target_type
                or next_delivery.target_id != root_delivery.target_id
                or next_delivery.conversation_id != root_delivery.conversation_id):
            return {"outcome": "failed", "task_id": task.id,
                    "reason": "wechat_superseded_target_changed"}
        chain.append(next_delivery)
        if next_delivery.status == "skipped":
            return _settle_skipped_chain(store, handler, current, chain)
        if next_delivery.status == "superseded":
            delivery = next_delivery
            continue
        if next_delivery.status != "sent":
            return {"outcome": "failed", "task_id": task.id,
                    "reason": "wechat_successor_not_sent"}
        successor_result = handler.reconcile(
            next_action, action_key="", candidate=next_review,
        )
        if successor_result is None or successor_result.status != "verified":
            return {"outcome": "failed", "task_id": task.id,
                    "reason": (successor_result.provider_result.get("reason")
                               if successor_result else "wechat_successor_readback_missing")}
        root_readback = handler._readback_delivery(root_delivery, root_delivery.reply_text)
        if root_readback.status == "verified":
            settled = store.settle_failed_wechat_task_from_delivery(
                task.id, expected_execution_generation=task.execution_generation,
                delivery_id=root_delivery.id, task_status="done",
                evidence=root_readback.provider_result,
            )
            return {"outcome": "done" if settled else "failed", "task_id": task.id,
                    "delivery_id": root_delivery.id, "evidence": root_readback.provider_result}
        if (root_readback.status != "uncertain"
                or root_readback.provider_result.get("match_count") != 0
                or root_readback.provider_result.get("window_complete") is not True):
            return {"outcome": "failed", "task_id": task.id,
                    "reason": root_readback.provider_result.get("reason", "wechat_old_delivery_unresolved")}
        evidence = {
            "reason": "superseded_by_newer_wechat_delivery",
            "delivery_id": root_delivery.id,
            "successor_delivery_chain": [item.id for item in chain],
            "successor_readback": successor_result.provider_result,
            "old_delivery_readback": root_readback.provider_result,
        }
        settled = store.settle_failed_wechat_task_from_delivery(
            task.id, expected_execution_generation=task.execution_generation,
            delivery_id=root_delivery.id, task_status="skipped",
            successor_task_id=successor.id, evidence=evidence,
        )
        return {"outcome": "skipped" if settled else "failed", "task_id": task.id,
                "delivery_id": root_delivery.id, "successor_task_id": successor.id,
                "evidence": evidence}
    return {"outcome": "failed", "task_id": task.id,
            "reason": "wechat_superseded_chain_too_long"}


def _current_wechat_action_for_task(store: Any, task: Any):
    current, review, action, delivery = _current_wechat_action(store, task.id)
    return review, action, delivery

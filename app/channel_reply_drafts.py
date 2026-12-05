"""Channel-agnostic reply-draft projection over the audited run/receipt chain.

There is no draft table. A draft is projected from the one audited chain that
produced it: an Audit-approved Consumer run whose ``prepare_reply`` action left
a verified provider receipt. The task itself carries the original message and
context, and the manual-send evidence lives in ``service_state``, so the chain
plus that evidence is the single source of truth — no second store to drift.

Each chat channel supplies a :class:`ChannelDraftSpec` naming the receipt kind
it writes and where its presentation state lives; the projection, queue and
manual-send receipt below are identical for every channel, so a new channel is
a spec, not a second draft store.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json

from app.model_action_schema import selected_branch
from app.state_definitions import state_projection
from app.state_storage import insert_state

READBACK_LIMIT = 200

_STATE = state_projection("service_state")


@dataclass(frozen=True)
class ChannelDraftSpec:
    """How one chat channel's reply drafts are recognised and presented."""

    channel: str
    capability: str
    operation: str
    draft_kind: str
    receipt_prefix: str
    message_claim_prefix: str
    reminder_key: str
    # Which of the pending drafts are offered to the operator right now. The
    # default offers all of them; a channel with a single-ready-account concept
    # (WeChat) narrows them, and offers none when no account is ready.
    presentable_drafts: Callable[[object, list[dict]], list[dict]] = \
        lambda store, pending: list(pending)


def _drafts_query(spec: ChannelDraftSpec) -> str:
    return f"""
    select run.id, run.task_id, run.execution_generation, adoption.candidate_json,
           execution.selection_id, adoption.invalidated_at, review.audit_run_id,
           task.execution_generation as current_generation,
           execution.updated_at as created_at, body.provider_result_json,
           sent.value as readback_json
    from actions action
    join action_receipts observation on observation.action_id=action.id
         and observation.status='verified' and observation.action_index=0
    join runs run on run.id=observation.execution_run_id
    join tasks task on task.id=run.task_id and task.kind='reply'
    join run_execution_progress execution on execution.consumer_run_id=run.id
         and execution.status='done'
    join run_adopted_reviews review on review.audit_run_id=execution.approved_audit_run_id
         and review.consumer_run_id=run.id and review.decision='approve'
    join run_adopted_results adoption on adoption.consumer_run_id=run.id
    join action_receipts body on body.id=observation.provider_receipt_id
         and body.action_id=action.id
    left join ({_STATE}) sent on sent.key='{spec.receipt_prefix}' || run.id
    where action.record_type='action' and action.action_operation='{spec.operation}'
      and json_extract(body.provider_result_json,'$.kind')='{spec.draft_kind}'
      and json_extract(body.provider_result_json,'$.draft_id')=run.id
"""


def _instant(value: str) -> datetime:
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return instant.replace(tzinfo=instant.tzinfo or timezone.utc).astimezone(timezone.utc)


def _drafts(db, spec: ChannelDraftSpec) -> list[dict]:
    drafts = []
    rows = db.execute(_drafts_query(spec) + " order by run.id desc").fetchall()
    for row in rows:
        proposal = (
            selected_branch(db, row["selection_id"]).get("plan")
            if row["selection_id"] is not None else json.loads(row["candidate_json"]).get("proposal")
        )
        actions = proposal["actions"] if proposal else []
        if len(actions) != 1:
            continue
        action = actions[0]
        if (action.get("capability"), action.get("operation")) != (spec.capability, spec.operation):
            continue
        target = action["target"]
        receipt = json.loads(row["provider_result_json"])
        sent = json.loads(row["readback_json"]) if row["readback_json"] else {}
        drafts.append({
            "id": row["id"], "task_id": row["task_id"], "audit_run_id": row["audit_run_id"],
            "current": row["execution_generation"] == row["current_generation"]
            and not row["invalidated_at"],
            "created_at": row["created_at"],
            "account_id": target["account_id"],
            "conversation_id": target["conversation_id"],
            "conversation_type": target["target_type"],
            "conversation_title": receipt["conversation_title"],
            "trigger_at": receipt["trigger_at"], "trigger_text": receipt["trigger_text"],
            "reply_text": action["payload"]["text"],
            "message_id": sent.get("message_id", ""), "sent_at": sent.get("sent_at", ""),
        })

    conversations = {}
    for draft in drafts:
        if draft["current"]:
            conversations.setdefault(_conversation(draft), []).append(draft)
        draft["status"] = "sent" if draft["message_id"] else "superseded"
        draft["superseded_at"] = ""

    for conversation_drafts in conversations.values():
        newest, *older = sorted(conversation_drafts, key=_draft_order, reverse=True)
        if not newest["message_id"]:
            newest["status"] = "pending"
        first_successor_at = _instant(newest["created_at"])
        for draft in older:
            draft["superseded_at"] = first_successor_at.isoformat()
            first_successor_at = min(first_successor_at, _instant(draft["created_at"]))
    return drafts


def _draft_order(draft: dict) -> tuple:
    try:
        return _instant(draft["trigger_at"]), draft["id"]
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc), draft["id"]


def _conversation(draft: dict) -> tuple[str, str, str]:
    return draft["account_id"], draft["conversation_type"], draft["conversation_id"]


def public_reply_draft(draft: dict) -> dict:
    return {key: draft[key] for key in (
        "id", "task_id", "conversation_title", "conversation_type", "trigger_at",
        "trigger_text", "reply_text", "status", "message_id", "sent_at",
    )}


def drafts_for_tasks(store, spec: ChannelDraftSpec, task_ids) -> list[dict]:
    task_ids = set(task_ids)
    if not task_ids:
        return []
    with store._connect() as db:
        return [draft for draft in _drafts(db, spec) if draft["task_id"] in task_ids]


def draft_queue(store, spec: ChannelDraftSpec) -> dict:
    with store.read_snapshot():
        enabled = store.get_service_state(spec.reminder_key) == "1"
        with store._connect() as db:
            pending = [draft for draft in _drafts(db, spec) if draft["status"] == "pending"]
        presentation_ids = [draft["id"] for draft in spec.presentable_drafts(store, pending)]
    return {
        "enabled": enabled,
        "presentation_draft_id": next(iter(presentation_ids), None),
        "presentation_draft_ids": presentation_ids,
        "drafts": [public_reply_draft(draft) for draft in pending],
    }


def matching_outbound_message(draft, messages, *, self_user_id):
    """Only a complete window with one exact, scoped outbound message is evidence."""
    if not self_user_id or len(messages) >= READBACK_LIMIT:
        return None
    try:
        cutoff = _instant(draft["created_at"])
        successor = _instant(draft["superseded_at"]) if draft.get("superseded_at") else None
        matches = [
            message for message in messages
            if message.direction == "outbound"
            and message.sender_id == self_user_id
            and message.kind == "text" and message.message_id
            and ":" not in message.message_id  # Reader uses "shard:row" if the native ID is absent.
            and message.text == draft["reply_text"]
            and (message.account_id, message.conversation_type, message.conversation_id)
            == _conversation(draft)
            and _instant(message.sent_at) > cutoff
            and (successor is None or _instant(message.sent_at) < successor)
        ]
    except ValueError:
        return None
    return matches[0] if len(matches) == 1 else None


def record_manual_send(store, spec: ChannelDraftSpec, draft, message) -> bool:
    identity = sha256(json.dumps(
        (*_conversation(draft), message.message_id), ensure_ascii=False,
    ).encode()).hexdigest()
    claim_key = f"{spec.message_claim_prefix}{identity}"
    with store._immediate_write_transaction() as db:
        if db.execute(f"select 1 from ({_STATE}) where key=?", (claim_key,)).fetchone():
            return False
        current = next((row for row in _drafts(db, spec) if row["id"] == draft["id"]), None)
        if current != draft:
            return False
        insert_state(db, "service_state", {"key": claim_key, "value": str(draft["id"])})
        insert_state(db, "service_state", {
            "key": f"{spec.receipt_prefix}{draft['id']}",
            "value": json.dumps({"message_id": message.message_id, "sent_at": message.sent_at}),
        })
    return True

"""WeChat's binding to the channel-agnostic reply-draft projection.

The projection, queue and manual-send receipt live in
``app.channel_reply_drafts``; this module is only the WeChat *spec* (the receipt
kind it writes, its ``service_state`` keys, and its single ready account) plus
the manual-send reconciliation, which reads the conversation through the
WeChat Reader and so is channel-specific.
"""

from app.channel_reply_drafts import (
    READBACK_LIMIT,
    ChannelDraftSpec,
    draft_queue,
    drafts_for_tasks,
    matching_outbound_message,
    public_reply_draft,
    record_manual_send,
)
from app.channel_reply_drafts import _instant as _instant

REMINDER_KEY = "wechat_reply_drafts:idle_reminder"
RECEIPT_PREFIX = "wechat_reply_draft:sent:"


def _presentable_for_ready_account(store, pending: list[dict]) -> list[dict]:
    """WeChat offers the pending drafts of its one ready account, none if none is."""
    from app.wechat.service import ready_account_state

    state = ready_account_state(store)
    if state is None:
        return []
    return [draft for draft in pending if draft["account_id"] == state["account_id"]]


WECHAT_DRAFT_SPEC = ChannelDraftSpec(
    channel="wechat",
    capability="wechat",
    operation="prepare_reply",
    draft_kind="wechat_reply_draft",
    receipt_prefix=RECEIPT_PREFIX,
    message_claim_prefix="wechat_reply_draft:message:",
    reminder_key=REMINDER_KEY,
    presentable_drafts=_presentable_for_ready_account,
)


def reply_drafts_for_tasks(store, task_ids) -> list[dict]:
    return drafts_for_tasks(store, WECHAT_DRAFT_SPEC, task_ids)


def reply_draft_queue(store) -> dict:
    return draft_queue(store, WECHAT_DRAFT_SPEC)


def reconcile_manual_replies(store, reader, account) -> int:
    from app.channel_reply_drafts import _drafts
    from app.wechat.reader_ipc import ReaderIpcError

    with store._connect() as db:
        drafts = [row for row in _drafts(db, WECHAT_DRAFT_SPEC)
                  if row["current"] and not row["message_id"]
                  and row["account_id"] == account.account_id]
    first_reader_error = None
    count = 0
    for draft in drafts:
        since = _instant(draft["created_at"])
        until = draft["superseded_at"]
        if until and _instant(until) <= since:
            continue
        try:
            messages = reader.read_messages(
                account, conversation_id=draft["conversation_id"],
                conversation_type=draft["conversation_type"], since=since.isoformat(),
                until=until, limit=READBACK_LIMIT, order="newest",
            )
        except ReaderIpcError as exc:
            if first_reader_error is None:
                first_reader_error = exc
            continue
        message = matching_outbound_message(draft, messages, self_user_id=account.self_user_id)
        if message is not None:
            count += record_manual_send(store, WECHAT_DRAFT_SPEC, draft, message)
    if first_reader_error is not None:
        raise first_reader_error
    return count


__all__ = [
    "REMINDER_KEY",
    "RECEIPT_PREFIX",
    "READBACK_LIMIT",
    "WECHAT_DRAFT_SPEC",
    "matching_outbound_message",
    "public_reply_draft",
    "reconcile_manual_replies",
    "reply_draft_queue",
    "reply_drafts_for_tasks",
]

"""Approved reply drafts per chat channel, for a channel skill's Writer panel.

A chat channel is supplied by an external skill (WeChat: messenger-connector).
Its Writer polls ``GET /api/console/channels/{channel}/reply-drafts`` and shows
the drafts for the operator to copy and send by hand; the service never sends
on such a channel.  Each queue returns ``{"enabled", "drafts",
"presentation_draft_ids"}``, where every draft carries ``id``, ``task_id``,
``conversation_title``, ``conversation_type``, ``trigger_at``,
``trigger_text`` and ``reply_text``.
"""

from collections.abc import Callable


def _wechat_queue(store) -> dict:
    from app.wechat.reply_drafts import reply_draft_queue

    return reply_draft_queue(store)


DRAFT_QUEUES: dict[str, Callable[[object], dict]] = {"wechat": _wechat_queue}


def channel_draft_queue(store, channel: str) -> dict | None:
    """The channel's draft queue, or ``None`` for a channel with no drafts source."""
    queue = DRAFT_QUEUES.get(channel)
    return None if queue is None else queue(store)

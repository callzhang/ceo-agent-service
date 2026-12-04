"""The chat channels the service knows, each supplied by an external skill.

A channel names how to run its skill's Reader (``app/channel_reader.py``) and
where its approved reply drafts come from.  The skill's Writer polls
``GET /api/console/channels/{channel}/reply-drafts`` and shows the drafts for
the operator to copy and send by hand; the service never sends on such a
channel.  A draft queue returns ``{"enabled", "drafts",
"presentation_draft_ids"}``, where every draft carries ``id``, ``task_id``,
``conversation_title``, ``conversation_type``, ``trigger_at``,
``trigger_text`` and ``reply_text``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from app.channel_reader import SkillChannelReader


@dataclass(frozen=True)
class ChannelPlugin:
    name: str
    reader: Callable[[], SkillChannelReader]
    draft_queue: Callable[[object], dict]


def _wechat_reader() -> SkillChannelReader:
    from app import config

    return SkillChannelReader(
        [str(config.wechat_skill_reader())],
        timeout_seconds=config.wechat_reader_timeout_seconds(),
    )


def _wechat_draft_queue(store) -> dict:
    from app.wechat.reply_drafts import reply_draft_queue

    return reply_draft_queue(store)


CHANNELS: dict[str, ChannelPlugin] = {
    "wechat": ChannelPlugin("wechat", reader=_wechat_reader, draft_queue=_wechat_draft_queue),
}


def channel_draft_queue(store, channel: str) -> dict | None:
    """The channel's draft queue, or ``None`` for a channel that is not registered."""
    plugin = CHANNELS.get(channel)
    return None if plugin is None else plugin.draft_queue(store)

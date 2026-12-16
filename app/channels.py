"""The chat channels the service knows, each supplied by an external skill.

A channel names how to run its skill's Reader (``app/channel_reader.py``) and
its reply-draft spec (``app/channel_reply_drafts.py``).  The skill's Writer
polls ``GET /api/console/channels/{channel}/reply-drafts`` and shows the drafts
for the operator to copy and send by hand; the service never sends on such a
channel.  A draft queue returns ``{"enabled", "drafts", "presentation_draft_id",
"presentation_draft_ids"}``, where every draft carries ``id``, ``task_id``,
``conversation_title``, ``conversation_type``, ``trigger_at``, ``trigger_text``
and ``reply_text``.  Drafts are projected from the audited run/receipt chain,
not a channel-specific store.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from app.channel_reader import SkillChannelReader
from app.channel_reply_drafts import ChannelDraftSpec, draft_queue


@dataclass(frozen=True)
class ChannelPlugin:
    name: str
    reader: Callable[[], SkillChannelReader]
    draft_spec: ChannelDraftSpec


def _wechat_reader() -> SkillChannelReader:
    from app import config

    return SkillChannelReader(
        [str(config.wechat_skill_reader())],
        timeout_seconds=config.wechat_reader_timeout_seconds(),
    )


def _channels() -> dict[str, ChannelPlugin]:
    from app.wechat.reply_drafts import WECHAT_DRAFT_SPEC

    return {
        "wechat": ChannelPlugin("wechat", reader=_wechat_reader, draft_spec=WECHAT_DRAFT_SPEC),
    }


CHANNELS: dict[str, ChannelPlugin] = _channels()


def channel_draft_queue(store, channel: str) -> dict | None:
    """The channel's draft queue, or ``None`` for a channel that is not registered."""
    plugin = CHANNELS.get(channel)
    return None if plugin is None else draft_queue(store, plugin.draft_spec)


def channel_draft_reminder_key(channel: str) -> str | None:
    """The ``service_state`` key toggling the channel's draft reminder, or ``None``."""
    plugin = CHANNELS.get(channel)
    return None if plugin is None else plugin.draft_spec.reminder_key

"""Turn newly-read chat messages into channel-isolated reply tasks.

This is the channel-agnostic producer core. Every chat channel (WeChat today,
others later) supplies a :class:`ChannelPolicy` that states its eligibility
rule, its settle window, how it enumerates the conversations it may reply in
(its "scopes"), and how it advances each scope's read watermark. The loop,
burst-settling and idempotent enqueue below are identical for every channel, so
a new channel is a policy, not a second producer.

Eligibility is a pure function on the policy so it is trivially testable and
auditable. Enqueue is idempotent via the reply_tasks (channel, conversation_id,
trigger_message_id) uniqueness, so repeated scans never duplicate.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import Protocol

from app.skill_features import FeatureRegistry


class ReplyScope(Protocol):
    """The attributes the producer reads from a channel's reply scope."""

    account_id: str
    target_type: str
    target_id: str
    conversation_id: str
    display_name: str
    enabled: bool
    last_active_at: str


class ChannelMessageLike(Protocol):
    conversation_id: str
    conversation_type: str
    message_id: str
    sender_display_name: str
    text: str
    sent_at: str


class ChannelPolicy(Protocol):
    """Everything the producer core needs to know about one chat channel."""

    channel: str
    feature_flag: str
    settle_window: timedelta

    def enabled_scopes(self, store, account) -> Sequence[ReplyScope]:
        """The enabled conversations this account may reply in."""
        ...

    def advance_watermark(self, store, scope: ReplyScope, watermark: str) -> None:
        """Record how far this scope has been read."""
        ...

    def is_reply_candidate(self, message: ChannelMessageLike, scope: ReplyScope, *,
                           self_user_id: str) -> bool:
        """Whether this message should trigger a reply, per the channel's rule."""
        ...

    def trigger_message_json(self, message: ChannelMessageLike) -> str:
        """The persisted trigger payload for an enqueued task."""
        ...


def _local_now() -> datetime:
    return datetime.now().astimezone()


class ChannelReplyProducer:
    def __init__(self, store, reader, account, *, self_user_id: str, policy: ChannelPolicy,
                 read_limit: int = 200, feature_registry: FeatureRegistry | None = None,
                 now: Callable[[], datetime] = _local_now):
        self.store = store
        self.reader = reader
        self.account = account
        self.self_user_id = self_user_id
        self.policy = policy
        self.read_limit = read_limit
        self.feature_registry = feature_registry or FeatureRegistry()
        self._now = now

    def run_once(self) -> int:
        # The per-channel automatic-reply switch. It is deliberately independent
        # from general message triage, so disabling one channel's reply creation
        # neither disables other channels nor requires stopping the Reader.
        if not self.feature_registry.feature_enabled(self.policy.feature_flag):
            return 0
        enqueued = 0
        for scope in self.policy.enabled_scopes(self.store, self.account):
            conversation_id = scope.conversation_id or scope.target_id
            if not scope.last_active_at:
                self.policy.advance_watermark(self.store, scope, self._now().isoformat())
                continue
            messages = self.reader.read_messages(
                self.account,
                conversation_id=conversation_id,
                conversation_type=scope.target_type,
                since=scope.last_active_at,
                limit=self.read_limit,
                order="oldest",
            )
            ordered = sorted(messages, key=lambda m: m.sent_at)
            new_messages = [m for m in ordered if m.sent_at >= scope.last_active_at]
            candidates = [
                m for m in new_messages
                if self.policy.is_reply_candidate(m, scope, self_user_id=self.self_user_id)
            ]
            if scope.target_type == "direct":
                candidates, waiting_for_quiet = self._settled_direct_candidates(
                    candidates, now=self._now()
                )
            else:
                waiting_for_quiet = False
            # Oldest-first; the frontier moves only after the complete batch.
            for message in candidates:
                available_at = ""
                trigger_message_json = self.policy.trigger_message_json(message)
                if message.conversation_type == "direct":
                    available_at = (
                        datetime.fromisoformat(message.sent_at)
                        + self.policy.settle_window
                    ).isoformat()
                    if self.store.replace_pending_single_chat_reply_task_trigger(
                        conversation_id=message.conversation_id,
                        trigger_message_id=message.message_id,
                        trigger_create_time=message.sent_at,
                        trigger_sender=message.sender_display_name,
                        trigger_text=message.text,
                        trigger_message_json=trigger_message_json,
                        available_at=available_at,
                        channel=self.policy.channel,
                    ):
                        enqueued += 1
                        continue
                if self.store.enqueue_reply_task(
                    channel=self.policy.channel,
                    conversation_id=message.conversation_id,
                    conversation_title=scope.display_name,
                    single_chat=message.conversation_type == "direct",
                    trigger_message_id=message.message_id,
                    trigger_create_time=message.sent_at,
                    trigger_sender=message.sender_display_name,
                    trigger_text=message.text,
                    trigger_message_json=trigger_message_json,
                    available_at=available_at,
                ):
                    enqueued += 1
            if waiting_for_quiet and candidates:
                watermark = candidates[-1].sent_at
            elif waiting_for_quiet:
                watermark = ""
            elif new_messages:
                watermark = new_messages[-1].sent_at
            else:
                watermark = ""
            if watermark:
                self.policy.advance_watermark(self.store, scope, watermark)
        return enqueued

    def _settled_direct_candidates(self, candidates, *, now: datetime):
        """Emit one trigger per conversation burst after the settle window of quiet."""
        settled = []
        last = None
        window_seconds = self.policy.settle_window.total_seconds()
        for message in candidates:
            if (
                last is not None
                and datetime.fromisoformat(message.sent_at).timestamp()
                - datetime.fromisoformat(last.sent_at).timestamp()
                > window_seconds
            ):
                if datetime.fromisoformat(last.sent_at).timestamp() + window_seconds > now.timestamp():
                    return settled, True
                settled.append(last)
            last = message
        if last is not None:
            if datetime.fromisoformat(last.sent_at).timestamp() + window_seconds > now.timestamp():
                return settled, True
            settled.append(last)
        return settled, False

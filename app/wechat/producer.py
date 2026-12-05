"""WeChat's binding to the channel-agnostic reply producer.

The loop, burst-settling and idempotent enqueue live in
``app.channel_producer``; this module supplies the WeChat *policy*: its
eligibility rule (direct chats reply to every inbound text or voice; selected
groups only on an *exact* structured mention of the current account, never
inferred from display-name text), its settle window, how it reads its reply
scopes, and its trigger payload. ``WechatReplyProducer`` is that core wired with
this policy, so WeChat is a channel like any other.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from app.channel_producer import ChannelReplyProducer
from app.skill_features import FeatureRegistry
from app.wechat.models import WechatAccount, WechatMessage, WechatReplyScope


DIRECT_REPLY_SETTLE_WINDOW = timedelta(minutes=5)
SELF_CHAT_ID = "filehelper"
WECHAT_CHANNEL = "wechat"
WECHAT_AUTO_REPLY_FEATURE = "wechat_auto_reply"


def is_self_voice_command(message: WechatMessage) -> bool:
    """A voice the principal sends in their own 文件传输助手 chat is an instruction.

    A voice cannot carry an @-mention and nobody else is in that chat (Derek
    2026-10-28). Only voice: everything the service sends there is text, so this
    cannot answer itself. The conversation still needs an enabled reply scope.
    """
    return (
        message.kind == "voice" and message.direction == "outbound"
        and message.conversation_type == "direct"
        and message.conversation_id == SELF_CHAT_ID
    )


def is_reply_candidate(
    message: WechatMessage,
    scope: WechatReplyScope | None,
    *,
    self_user_id: str,
) -> bool:
    if scope is None or not scope.enabled:
        return False
    if is_self_voice_command(message):
        return True
    if message.direction != "inbound" or message.kind not in {"text", "voice"}:
        return False
    if message.conversation_type == "direct":
        return scope.trigger_mode == "every_inbound_text" and bool(message.text.strip())
    return (
        scope.trigger_mode == "mention_current_account"
        and message.mentions_user(self_user_id)
    )


def _wechat_now() -> datetime:
    # A module-level reference so tests can monkeypatch ``producer.datetime``.
    return datetime.now().astimezone()


class WechatChannelPolicy:
    """The WeChat channel's rules for the generic producer core."""

    channel = WECHAT_CHANNEL
    feature_flag = WECHAT_AUTO_REPLY_FEATURE
    settle_window = DIRECT_REPLY_SETTLE_WINDOW

    def enabled_scopes(self, store, account: WechatAccount):
        return store.list_wechat_reply_scopes(account.account_id, enabled_only=True)

    def advance_watermark(self, store, scope, watermark: str) -> None:
        store.advance_wechat_scope_watermark(
            scope.account_id, scope.target_type, scope.target_id, watermark,
        )

    def is_reply_candidate(self, message, scope, *, self_user_id: str) -> bool:
        return is_reply_candidate(message, scope, self_user_id=self_user_id)

    def trigger_message_json(self, message: WechatMessage) -> str:
        from app.agent_cron.commands import current_service_command_consumer_context

        context = current_service_command_consumer_context()
        return message.model_copy(
            update={"scheduled_consumer": context.to_payload() if context else {}}
        ).model_dump_json()


class WechatReplyProducer(ChannelReplyProducer):
    """The channel-agnostic producer wired with the WeChat policy."""

    def __init__(self, store, reader, account: WechatAccount, *, self_user_id: str,
                 read_limit: int = 200, feature_registry: FeatureRegistry | None = None):
        super().__init__(
            store, reader, account,
            self_user_id=self_user_id,
            policy=WechatChannelPolicy(),
            read_limit=read_limit,
            feature_registry=feature_registry,
            now=_wechat_now,
        )

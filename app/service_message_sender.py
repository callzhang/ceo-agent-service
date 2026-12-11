"""Prepare immutable service messages before handing them to channel adapters."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from app.outbound_postfix import PreparedOutboundMessage


@dataclass(frozen=True)
class SendReceipt:
    """The prepared service message and the result returned by its provider."""

    message: PreparedOutboundMessage
    provider_result: Any


class ServiceMessageSender:
    """Single facade for service-owned DingTalk and WeChat text dispatch."""

    def __init__(self, *, store, dingtalk=None, wechat=None) -> None:
        self.store = store
        self.dingtalk = dingtalk
        self.wechat = wechat

    def prepare(
        self,
        *,
        channel: str,
        delivery_key: str,
        body: str,
        original_text: str = "",
        feedback_base_url: str | None = None,
    ) -> PreparedOutboundMessage:
        return self.store.prepare_outbound_postfix(
            channel,
            delivery_key,
            body,
            original_text,
            feedback_base_url=feedback_base_url,
        )

    def prepare_meeting_alignment(
        self, *, delivery_key: str, body: str, original_text: str = "",
        target_kind: str, target_id: str, feedback_base_url: str | None = None,
    ) -> PreparedOutboundMessage:
        return self.store.prepare_meeting_alignment_message(
            delivery_key=delivery_key, body=body, original_text=original_text,
            target_kind=target_kind, target_id=target_id,
            feedback_base_url=feedback_base_url,
        )

    def send_meeting_alignment_prepared(
        self, message: PreparedOutboundMessage, *, conversation_id: str | None, **target: Any,
    ) -> SendReceipt:
        if conversation_id is not None:
            kind, target_id = "group", conversation_id
            if target.get("user_id") or target.get("open_dingtalk_id"):
                raise ValueError("meeting target is ambiguous")
        else:
            user_id = str(target.get("user_id") or "").strip()
            open_id = str(target.get("open_dingtalk_id") or "").strip()
            if bool(user_id) == bool(open_id):
                raise ValueError("meeting target is ambiguous")
            kind, target_id = ("user", user_id) if user_id else ("open_user", open_id)
        self.store.verify_meeting_alignment_target(
            message.delivery_key, target_kind=kind, target_id=target_id
        )
        return self.send_dingtalk_prepared(message, conversation_id=conversation_id, **target)

    def send_dingtalk(
        self,
        *,
        delivery_key: str,
        body: str,
        original_text: str = "",
        conversation_id: str | None,
        **target: Any,
    ) -> SendReceipt:
        message = self.prepare(
            channel="dingtalk",
            delivery_key=delivery_key,
            body=body,
            original_text=original_text,
        )
        return self.send_dingtalk_prepared(
            message,
            conversation_id=conversation_id,
            **target,
        )

    def send_dingtalk_prepared(
        self,
        message: PreparedOutboundMessage,
        *,
        conversation_id: str | None,
        **target: Any,
    ) -> SendReceipt:
        self._require_persisted_message(message, channel="dingtalk")
        if self.dingtalk is None:
            raise RuntimeError("DingTalk adapter is required")
        persisted_receipt = self.store.get_outbound_postfix_receipt(
            message.channel, message.delivery_key
        )
        if persisted_receipt is not None:
            return SendReceipt(message=message, provider_result=persisted_receipt)
        target.setdefault(
            "idempotency_uuid",
            str(uuid5(NAMESPACE_URL, f"{message.channel}:{message.delivery_key}")),
        )
        provider_result = self.dingtalk.send_message(
            conversation_id,
            message.final_body,
            **target,
        )
        if isinstance(provider_result, dict) and provider_result.get("success") is False:
            return SendReceipt(message=message, provider_result=provider_result)
        receipt = self.store.record_outbound_postfix_receipt(
            message.channel,
            message.delivery_key,
            provider_result,
            operation="send_message",
        )
        return SendReceipt(message=message, provider_result=receipt)

    def send_dingtalk_ding(
        self,
        *,
        delivery_key: str,
        body: str,
        user_id: str | None = None,
    ) -> SendReceipt:
        message = self.prepare(
            channel="dingtalk",
            delivery_key=delivery_key,
            body=body,
        )
        return self.send_dingtalk_ding_prepared(message, user_id=user_id)

    def send_dingtalk_ding_prepared(
        self,
        message: PreparedOutboundMessage,
        *,
        user_id: str | None = None,
    ) -> SendReceipt:
        """Dispatch a persisted diagnostic DING through the raw adapter."""
        self._require_persisted_message(message, channel="dingtalk")
        if self.dingtalk is None:
            raise RuntimeError("DingTalk adapter is required")
        if user_id:
            provider_result = self.dingtalk.ding_user(user_id, message.final_body)
        else:
            provider_result = self.dingtalk.ding_self(message.final_body)
        return SendReceipt(message=message, provider_result=provider_result)

    def send_dingtalk_reply_to_trigger_prepared(
        self,
        message: PreparedOutboundMessage,
        *,
        conversation: Any,
        trigger: Any,
    ) -> SendReceipt:
        """Dispatch a persisted reply through the native DingTalk reply path."""
        self._require_persisted_message(message, channel="dingtalk")
        if self.dingtalk is None:
            raise RuntimeError("DingTalk adapter is required")
        persisted_receipt = self.store.get_outbound_postfix_receipt(
            message.channel,
            message.delivery_key,
        )
        if persisted_receipt is not None:
            provider_result = persisted_receipt
        else:
            claim_id = self.store.claim_native_reply_dispatch_receipt(
                message.channel, message.delivery_key, operation="send_reply_to_trigger",
            )
            if claim_id is not None:
                from app.dws_client import DwsError
                try:
                    provider_result = self.dingtalk.send_reply_to_trigger(
                        conversation, trigger, message.final_body,
                    )
                except DwsError as exc:
                    if exc.pre_action_failure or exc.message_preflight_failure:
                        self.store.record_native_reply_preflight_failure(
                            message.channel, message.delivery_key, receipt_id=claim_id,
                            operation="send_reply_to_trigger",
                        )
                    raise
            else:
                provider_result = self.dingtalk.reconcile_reply_to_trigger(
                    conversation, trigger, message.final_body,
                )
                if provider_result is None:
                    raise RuntimeError("dingtalk_reply_reconciliation_inconclusive")
        # Preserve the accepted provider task even while its delivery is unknown.
        # Recovery rechecks this exact receipt instead of dispatching again.
        if isinstance(provider_result, dict) and provider_result.get("success") is not False:
            provider_result = self.store.record_outbound_postfix_receipt(
                message.channel, message.delivery_key, provider_result,
                operation="send_reply_to_trigger",
            )
        verification = self._verify_native_reply_result(provider_result)
        if verification != "sent":
            raise RuntimeError(f"native DingTalk reply send is {verification}")
        return SendReceipt(message=message, provider_result=provider_result)

    def _verify_native_reply_result(self, provider_result: Any) -> str:
        if not isinstance(provider_result, dict):
            return "ambiguous"
        return self.dingtalk.verify_message_send_result(provider_result)["state"]

    def send_wechat(
        self,
        *,
        delivery_key: str,
        body: str,
        original_text: str = "",
        target_label: str,
        search_query: str | None = None,
        expected_recent_text: str | None = None,
    ) -> SendReceipt:
        message = self.prepare(
            channel="wechat",
            delivery_key=delivery_key,
            body=body,
            original_text=original_text,
        )
        return self.send_wechat_prepared(
            message,
            target_label=target_label,
            search_query=search_query,
            expected_recent_text=expected_recent_text,
        )

    def send_wechat_prepared(
        self,
        message: PreparedOutboundMessage,
        *,
        target_label: str,
        search_query: str | None = None,
        expected_recent_text: str | None = None,
        skip_idle_wait: bool = False,
    ) -> SendReceipt:
        """Dispatch a prepared WeChat message through the IPC/accessibility runner."""
        self._require_persisted_message(message, channel="wechat")
        if self.wechat is None:
            raise RuntimeError("WeChat adapter is required")
        send_kwargs = {
            "search_query": search_query,
            "expected_recent_text": expected_recent_text,
        }
        if skip_idle_wait:
            provider_result = self.wechat.send(
                target_label, message.final_body, skip_idle_wait=True, **send_kwargs,
            )
        else:
            provider_result = self.wechat.send(
                target_label, message.final_body, **send_kwargs,
            )
        return SendReceipt(message=message, provider_result=provider_result)

    def _require_persisted_message(
        self,
        message: PreparedOutboundMessage,
        *,
        channel: str,
    ) -> None:
        if not isinstance(message, PreparedOutboundMessage) or message.channel != channel:
            raise ValueError(f"prepared message channel must be {channel}")
        persisted = self.store.get_outbound_postfix(
            message.channel,
            message.delivery_key,
        )
        if persisted != message:
            raise ValueError("persisted prepared message is required for dispatch")


def agent_message_delivery_key(
    *,
    business_object_key: str,
    action_identity: str,
    execution_generation: str,
    proposal_revision: int,
) -> str:
    """Return the immutable prepared-message identity for one proposal revision."""
    object_key = business_object_key.strip()
    identity = action_identity.strip()
    generation = execution_generation.strip()
    if not object_key or not identity or not generation:
        raise ValueError(
            "business object, action identity, and execution generation are required"
        )
    if proposal_revision < 0:
        raise ValueError("proposal revision must not be negative")
    digest = hashlib.sha256(
        f"{object_key}\0{identity}\0{generation}\0{proposal_revision}".encode("utf-8")
    ).hexdigest()
    return f"agent-message:{digest}"

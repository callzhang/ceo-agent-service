"""Read-only recovery for orphaned WeChat delivery rows.

There is no automatic sender; ``reconcile_incomplete_deliveries`` is this
module's only live entry point. It settles a delivery stuck in ``sending``
(e.g. after a crash) by inspecting outbound local messages, never by acting.
"""
from __future__ import annotations

import logging


LOGGER = logging.getLogger(__name__)


def reconcile_incomplete_deliveries(store, reader, *, account=None) -> list:
    """Reconcile uncertain sends from read-only message history."""
    updated = []
    uncertain = (
        store.list_wechat_deliveries_by_status("sending")
        + store.list_wechat_deliveries_by_status("send_unknown")
    )
    for delivery in uncertain:
        resolved_account = account or getattr(reader, "account", None)
        if reader is None or resolved_account is None:
            store.set_wechat_delivery_status(
                delivery.id,
                "send_unknown",
                error=delivery.error or "read_only_reconciliation_unavailable",
            )
            refreshed = store.get_wechat_delivery_for_task(delivery.task_id)
            updated.append(refreshed if refreshed is not None else delivery)
            continue
        try:
            confirmed = _outbound_exists(reader, delivery, account=resolved_account)
        except Exception:
            store.set_wechat_delivery_status(
                delivery.id,
                "send_unknown",
                error=delivery.error or "read_only_reconciliation_failed",
            )
            refreshed = store.get_wechat_delivery_for_task(delivery.task_id)
            updated.append(refreshed if refreshed is not None else delivery)
            continue
        status = "sent" if confirmed else "send_unknown"
        error = "" if confirmed else "read_only_reconciliation_inconclusive"
        store.set_wechat_delivery_status(
            delivery.id,
            status,
            error=error,
        )
        refreshed = store.get_wechat_delivery_for_task(delivery.task_id)
        updated.append(refreshed if refreshed is not None else delivery)
    return updated


def _outbound_exists(reader, delivery, *, account=None) -> bool:
    account = account or reader.account
    messages = reader.read_messages(
        account, conversation_id=delivery.conversation_id,
        conversation_type=delivery.target_type,
        since=delivery.action_started_at,
        limit=200,
    )
    text = (delivery.reply_text or "").strip()
    return any(
        m.direction == "outbound" and (m.text or "").strip() == text for m in messages
    )

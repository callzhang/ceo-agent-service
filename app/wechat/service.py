"""Compose the personal WeChat channel's Reader, draft queue and reconciliation.

The scheduled producer uses a single ready account with a resolved self ID.
There is no automatic sender: a reviewed reply ends as a verified draft
(``app.system_action_handlers.WechatPrepareReplyHandler``); the principal
sends it from WeChat itself.
"""
from __future__ import annotations

from app.wechat.models import WechatAccount

def account_from_state(state: dict) -> WechatAccount:
    return WechatAccount(
        account_id=state["account_id"],
        display_name=state.get("account_id", ""),
        self_user_id=state.get("self_user_id", ""),
        account_dir=state["account_dir"],
        db_dir=state["db_dir"],
        app_version=state["app_version"],
    )


def capability_ready_account_state(store) -> dict | None:
    ready = [s for s in store.list_wechat_read_states() if s["capability_status"] == "ready"]
    return ready[0] if len(ready) == 1 else None


def ready_account_state(store) -> dict | None:
    state = capability_ready_account_state(store)
    if state is None or not state.get("self_user_id", "").strip():
        return None
    return state


def build_reader():
    """Build the reader used for all WeChat reads: the messenger-connector skill."""
    from app.channels import CHANNELS
    from app.wechat.skill_reader import WechatSkillReader

    return WechatSkillReader(CHANNELS["wechat"].reader())


def build_setup_service(store):
    """Construct WeChat setup checks without foregrounding the desktop client."""
    from app.wechat.setup import WechatSetupService

    return WechatSetupService(store, build_reader())


def run_produce_once(store, reader, account, *, self_user_id: str) -> int:
    from app.wechat.producer import WechatReplyProducer
    from app.wechat.reply_drafts import reconcile_manual_replies
    from app.wechat_reconciliation import reconcile_sent_wechat_tasks

    queued = WechatReplyProducer(
        store, reader, account, self_user_id=self_user_id
    ).run_once()
    reconcile_manual_replies(store, reader, account)
    reconcile_sent_wechat_tasks(store, reader, account)
    return queued

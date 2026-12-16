"""Compose the personal WeChat channel's Reader, draft queue and reconciliation.

The scheduled producer uses a single ready account with a resolved self ID.
"""
from __future__ import annotations

import hashlib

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


def build_sender(*, socket_path=None):
    """Build the IPC facade for the stable, Accessibility-trusted Sender app."""
    from app import config
    from app.wechat.sender_ipc import WechatSenderClient

    return WechatSenderClient(
        socket_path or config.wechat_sender_socket(),
        timeout_seconds=config.wechat_sender_timeout_seconds(),
    )


def build_setup_service(store):
    """Construct WeChat setup checks without foregrounding the desktop client."""
    from app.wechat.setup import WechatSetupService

    reader = build_reader()
    sender = build_sender()

    def _check_readiness() -> str:
        try:
            return sender.check_readiness()
        except Exception:
            return "unknown"

    return WechatSetupService(
        store,
        reader,
        _check_readiness,
        accounts_provider=reader.discover_accounts,
    )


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


def _refresh_direct_binding_evidence(delivery, reader, account):
    """Return a transient delivery carrying the current sidebar text evidence.

    Direct-chat replies may wait for minutes before sending. The original trigger
    is therefore not necessarily the text WeChat currently renders in its session
    row. Read the exact conversation again immediately before any UI action and
    bind navigation to its newest message. No suitable current text means the
    delivery must remain pending rather than falling back to a display name.
    """
    if delivery.target_type != "direct" or reader is None or account is None:
        return delivery
    messages = reader.read_messages(
        account,
        conversation_id=delivery.conversation_id,
        conversation_type=delivery.target_type,
        limit=10,
        order="newest",
    )
    if not messages:
        return None
    current_text = next(
        ((message.text or "").strip() for message in messages
         if (message.text or "").strip()),
        "",
    )
    if not current_text:
        return None
    evidence = dict(delivery.evidence)
    evidence["trigger_text"] = current_text
    return delivery.model_copy(update={"evidence": evidence})


def verify_wechat_binding(
    store, scope, *, runner, is_unique: bool, expected_recent_text: str = "",
) -> str:
    """Real (non-asserted) binding verification. Sets binding_status to:
      - ``verified`` iff the display name maps to EXACTLY this conversation in the
        DB (is_unique) AND opening it in WeChat shows that same name (UI title);
      - ``conflict`` if the name is not DB-unique (can't disambiguate by name);
      - ``unverified`` if the UI could not be corroborated.
    Stores a fingerprint + redacted evidence; never a raw identity. Returns the
    new status."""
    from app.wechat.accessibility import target_fingerprint

    navigation_query = scope.display_name if scope.target_type == "group" else ""
    ui_title = ""
    try:
        ui_title = (
            runner.open_and_identify(
                scope.display_name,
                search_query=navigation_query or None,
                expected_recent_text=expected_recent_text or None,
            )
            if runner is not None else ""
        )
    except Exception:
        ui_title = ""
    ui_match = bool(ui_title) and ui_title == scope.display_name

    if scope.target_type == "direct" and not expected_recent_text.strip():
        status = "unverified"
    elif scope.target_type == "group" and not is_unique:
        status = "conflict"
    elif ui_match:
        status = "verified"
    else:
        status = "unverified"

    fingerprint = target_fingerprint(scope.account_id, scope.target_type, scope.target_id, ui_title)
    evidence = {
        "basis": (
            "sidebar_recent_text+ui_title_match"
            if scope.target_type == "direct"
            else "db_unique_name+ui_title_match"
        ),
        "db_unique": str(is_unique),
        "ui_title_match": str(ui_match),
        "fingerprint": fingerprint,
        "navigation_query": navigation_query,
        "recent_text_sha256": (
            hashlib.sha256(expected_recent_text.encode("utf-8")).hexdigest()
            if expected_recent_text else ""
        ),
    }
    scopes = store.list_wechat_reply_scopes(scope.account_id)
    updated = [
        s.model_copy(update={"binding_status": status, "binding_evidence": evidence})
        if (s.target_type == scope.target_type and s.target_id == scope.target_id) else s
        for s in scopes
    ]
    store.replace_wechat_reply_scopes(scope.account_id, updated)
    return status

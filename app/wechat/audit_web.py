"""Narrow local Tutorial routes for WeChat target selection.

Duplicate display names stay separable by stable target_id. The direct/group
trigger rule is enforced at request validation, so an invalid combination is a
422 rather than business-logic drift. No raw message previews, DB paths, keys, or
binding evidence are exposed.
"""
from __future__ import annotations

from typing import Callable, Literal

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, model_validator

from app.wechat.models import WechatReplyScope


class WechatScopeTarget(BaseModel):
    target_type: Literal["direct", "group"]
    target_id: str
    display_name: str
    trigger_mode: str
    conversation_id: str = ""

    @model_validator(mode="after")
    def _trigger_matches_type(self):
        expected = (
            "every_inbound_text" if self.target_type == "direct"
            else "mention_current_account"
        )
        if self.trigger_mode != expected:
            raise ValueError(f"{self.target_type} requires trigger_mode={expected}")
        return self


class WechatReplyScopeRequest(BaseModel):
    account_id: str
    targets: list[WechatScopeTarget]


def register_wechat_review_routes(app: FastAPI, *, store_factory: Callable[[], object]) -> None:
    """Keep historical delivery data available without desktop actions."""
    from fastapi.responses import RedirectResponse

    @app.get("/wechat/review")
    def wechat_review():
        return RedirectResponse("/#wechat-reply-drafts")

    @app.get("/wechat/deliveries")
    def wechat_deliveries_json():
        store = store_factory()

        def items(status):
            return [{"id": row.id, "target_type": row.target_type, "target_id": row.target_id,
                     "reply_text": row.reply_text, "status": row.status, "error": row.error}
                    for row in store.list_wechat_deliveries_by_status(status)]

        return {"pending": items("ready_to_send"), "sending": items("sending"),
                "recent": (items("sent") + items("send_unknown") + items("failed"))[-10:]}

    @app.post("/wechat/deliveries/{delivery_id}/approve")
    @app.post("/wechat/deliveries/{delivery_id}/reject")
    def retired_wechat_delivery(delivery_id: int):
        raise HTTPException(status_code=410, detail="请在微信中本人发送。")


def register_wechat_tutorial_routes(app: FastAPI, *, setup_factory: Callable[[], object]) -> None:
    @app.get("/config/wechat/conversations")
    @app.get("/tutorial/wechat/conversations")
    def list_targets(query: str = "", kind: str = "all", limit: int = 50, offset: int = 0):
        if kind not in {"all", "direct", "group"} or not 1 <= limit <= 100 or offset < 0:
            raise HTTPException(status_code=422, detail="invalid target query")
        service = setup_factory()
        if kind == "all":
            fetch_limit = limit + offset
            items = [
                item
                for target_type in ("direct", "group")
                for item in service.list_targets(
                    query=query,
                    kind=target_type,
                    limit=fetch_limit,
                    offset=0,
                )
            ]
            items.sort(
                key=lambda item: (
                    str(item.get("display_name", "")).casefold(),
                    str(item.get("target_type", "")),
                    str(item.get("target_id", "")),
                )
            )
            items = items[offset:offset + limit]
        else:
            items = service.list_targets(
                query=query,
                kind=kind,
                limit=limit,
                offset=offset,
            )
        return {"items": items}

    @app.post("/config/wechat/reply-scope")
    @app.post("/tutorial/wechat/reply-scope")
    def save_scope(payload: WechatReplyScopeRequest):
        service = setup_factory()
        scopes = [
            WechatReplyScope(
                account_id=payload.account_id, target_type=t.target_type,
                target_id=t.target_id, conversation_id=t.conversation_id or t.target_id,
                display_name=t.display_name, trigger_mode=t.trigger_mode,
            )
            for t in payload.targets
        ]
        service.store.replace_wechat_reply_scopes(payload.account_id, scopes)
        return {"saved": len(scopes)}

"""The channel-neutral draft endpoint a channel skill's Writer polls."""

import os
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.audit_web import create_audit_app
from app.store import AutoReplyStore
from app.wechat import reply_drafts

# The fields the messenger-connector Writer reads from every draft.
WRITER_DRAFT_FIELDS = {
    "id", "task_id", "conversation_title", "conversation_type",
    "trigger_at", "trigger_text", "reply_text",
}


def _get(tmp_path: Path, path: str):
    assets = tmp_path / "assets"
    assets.mkdir(exist_ok=True)
    (assets / "index.html").write_bytes(b"")
    with patch.dict(os.environ), TestClient(
        create_audit_app(tmp_path / "worker.sqlite3", workbench_asset_dir=assets,
                         workbench_workspace=tmp_path),
        client=("127.0.0.1", 50000), headers={"Host": "127.0.0.1:8765"},
    ) as client:
        return client.get(path)


def test_wechat_channel_serves_the_approved_drafts_in_the_writer_shape(tmp_path, monkeypatch):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    store.upsert_wechat_read_state(
        account_id="active", account_dir="/active", db_dir="/active/db", app_version="4",
        self_user_id="self", capability_status="ready", capability_reason="",
    )
    store.set_service_state(reply_drafts.REMINDER_KEY, "1")
    draft = dict(
        id=7, task_id=70, account_id="active", conversation_title="Example",
        conversation_type="group", trigger_at="2026-12-03T10:00:00Z", trigger_text="@me ?",
        reply_text="Draft", message_id="", sent_at="", status="pending",
    )
    from app import channel_reply_drafts

    monkeypatch.setattr(channel_reply_drafts, "_drafts", lambda db, spec: [draft])

    response = _get(tmp_path, "/api/console/channels/wechat/reply-drafts")

    assert response.status_code == 200
    item = response.json()["item"]
    assert item["enabled"] is True
    assert item["presentation_draft_ids"] == [7]
    served, = item["drafts"]
    assert WRITER_DRAFT_FIELDS <= set(served)
    assert (served["id"], served["conversation_type"], served["reply_text"]) == (7, "group", "Draft")


def test_wechat_channel_without_drafts_is_an_empty_disabled_queue(tmp_path):
    item = _get(tmp_path, "/api/console/channels/wechat/reply-drafts").json()["item"]
    assert (item["enabled"], item["drafts"], item["presentation_draft_ids"]) == (False, [], [])


def test_unknown_channel_is_not_found(tmp_path):
    response = _get(tmp_path, "/api/console/channels/telegram/reply-drafts")
    assert response.status_code == 404

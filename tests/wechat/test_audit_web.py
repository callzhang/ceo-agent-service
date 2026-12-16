import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.store import AutoReplyStore
from app.wechat.audit_web import register_wechat_tutorial_routes
from tests.wechat.support import create_wechat_delivery


class FakeSetup:
    def __init__(self, store, targets):
        self.store = store
        self._targets = targets

    def list_targets(self, *, query, kind, limit, offset):
        items = [t for t in self._targets if t["target_type"] == kind]
        if query:
            items = [t for t in items if query.lower() in t["display_name"].lower()]
        return items[offset:offset + limit]


@pytest.fixture
def client(tmp_path):
    store = AutoReplyStore(tmp_path / "w.sqlite3")
    targets = [
        {"target_type": "direct", "target_id": "u-1", "display_name": "Alex"},
        {"target_type": "direct", "target_id": "u-2", "display_name": "Alex"},
        {"target_type": "group", "target_id": "g-1", "display_name": "Alex Team"},
    ]
    app = FastAPI()
    register_wechat_tutorial_routes(app, setup_factory=lambda: FakeSetup(store, targets))
    tc = TestClient(app)
    tc.store = store
    return tc


def test_wechat_picker_separates_duplicate_names_by_stable_id(client):
    response = client.get("/config/wechat/conversations?kind=direct&query=Alex")
    assert response.status_code == 200
    assert [row["target_id"] for row in response.json()["items"]] == ["u-1", "u-2"]


def test_wechat_picker_searches_direct_and_group_targets_together(client):
    response = client.get("/config/wechat/conversations?kind=all&query=Alex")

    assert response.status_code == 200
    assert [
        (row["target_type"], row["target_id"])
        for row in response.json()["items"]
    ] == [("direct", "u-1"), ("direct", "u-2"), ("group", "g-1")]


def test_invalid_kind_is_422(client):
    assert client.get("/config/wechat/conversations?kind=bogus").status_code == 422


def test_scope_api_forces_group_mention_trigger(client):
    response = client.post("/config/wechat/reply-scope", json={
        "account_id": "acct-1",
        "targets": [{
            "target_type": "group", "target_id": "g-1",
            "display_name": "CEO", "trigger_mode": "every_inbound_text",
        }],
    })
    assert response.status_code == 422


def test_scope_api_saves_valid_targets(client):
    response = client.post("/config/wechat/reply-scope", json={
        "account_id": "acct-1",
        "targets": [{
            "target_type": "group", "target_id": "g-1",
            "display_name": "CEO", "trigger_mode": "mention_current_account",
        }],
    })
    assert response.status_code == 200
    assert response.json()["saved"] == 1
    assert len(client.store.list_wechat_reply_scopes("acct-1")) == 1


def _seed_delivery(store):
    from app.wechat.models import WechatReplyScope
    store.replace_wechat_reply_scopes("acct-1", [WechatReplyScope(
        account_id="acct-1", target_type="group", target_id="g@chatroom",
        conversation_id="g@chatroom", display_name="G",
        trigger_mode="mention_current_account", binding_status="verified")])
    store.enqueue_reply_task(
        channel="wechat", conversation_id="g@chatroom", conversation_title="G",
        single_chat=False, trigger_message_id="m1", trigger_create_time="2026-07-18T10:00:00",
        trigger_sender="X", trigger_text="hi")
    create_wechat_delivery(store,
        reply_task_id=1, account_id="acct-1", target_type="group", target_id="g@chatroom",
        conversation_id="g@chatroom", reply_text="草稿回复")
    return store.get_wechat_delivery_for_task(1)


@pytest.fixture
def review_client(tmp_path):
    from app.wechat.audit_web import register_wechat_review_routes
    store = AutoReplyStore(tmp_path / "w.sqlite3")
    app = FastAPI()
    register_wechat_review_routes(app, store_factory=lambda: store)
    tc = TestClient(app)
    tc.store = store
    return tc


def test_legacy_review_redirects_to_new_workbench(review_client):
    response = review_client.get("/wechat/review", follow_redirects=False)
    assert response.headers["location"] == "/#wechat-reply-drafts"


def test_deliveries_json_lists_pending(review_client):
    _seed_delivery(review_client.store)
    data = review_client.get("/wechat/deliveries").json()
    assert [d["id"] for d in data["pending"]] == [1]


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_legacy_review_keeps_historical_deliveries_read_only(review_client, action):
    _seed_delivery(review_client.store)
    response = review_client.post(f"/wechat/deliveries/1/{action}")
    assert response.status_code == 410
    assert review_client.store.get_wechat_delivery_for_task(1).status == "ready_to_send"


def test_retired_confirmation_posts_leave_delivery_unchanged(review_client):
    _seed_delivery(review_client.store)
    before = review_client.store.get_wechat_delivery_for_task(1)
    for action, query in [("approve", "?next=/"), ("reject", "?next=//evil.example")]:
        response = review_client.post(f"/wechat/deliveries/1/{action}{query}", follow_redirects=False)
        assert response.status_code == 410
        assert "location" not in response.headers
    assert review_client.store.get_wechat_delivery_for_task(1) == before

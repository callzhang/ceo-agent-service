import pytest

from app.store import AutoReplyStore
from app.wechat import service
from app.wechat.models import WechatAccount, WechatReplyScope
from app.wechat.reader_ipc import ReaderIpcError
from app.wechat.setup import WechatSetupService


READY_STATE = dict(
    account_id="acct-1", account_dir="/acct-1", db_dir="/acct-1/db_storage",
    app_version="4.1.10", self_user_id="self-1", capability_status="ready",
)


class FakeReader:
    def __init__(self, *, sync_error=None, ready_state=READY_STATE, targets=None,
                 conversations=None, messages=None, read_error=None, health_status="ready"):
        self.sync_error = sync_error
        self.ready_state = ready_state
        self.targets = ([{
            "target_type": "direct", "target_id": "u1", "conversation_id": "c1",
        }] if targets is None else targets)
        self.conversations = self.targets if conversations is None else conversations
        self.messages = ([{"message_id": "m1"}] if messages is None else messages)
        self.read_error = read_error
        self.health_status = health_status
        self.sync_calls = 0
        self.health_calls = 0
        self.target_calls = []
        self.read_calls = []

    def sync_account_state(self, store):
        self.sync_calls += 1
        if self.sync_error is not None:
            raise self.sync_error
        if self.ready_state is not None:
            store.upsert_wechat_read_state(**self.ready_state)

    def list_targets(self, account, *, kind, query, limit, offset):
        self.target_calls.append({
            "account": account, "kind": kind, "query": query,
            "limit": limit, "offset": offset,
        })
        return [t for t in self.targets if t["target_type"] == kind][offset:offset + limit]

    def list_conversations(self, account, *, kind, limit):
        self.target_calls.append({"account": account, "kind": kind, "limit": limit})
        return [t for t in self.conversations if t["target_type"] == kind][:limit]

    def read_messages(self, account, *, conversation_id, conversation_type, limit):
        self.read_calls.append({
            "account": account, "conversation_id": conversation_id,
            "conversation_type": conversation_type, "limit": limit,
        })
        if self.read_error is not None:
            raise self.read_error
        if isinstance(self.messages, dict):
            return self.messages.get(conversation_id, [])[:limit]
        return self.messages[:limit]

    def health(self):
        self.health_calls += 1
        if self.health_status == "offline":
            raise RuntimeError("offline")
        return {"status": self.health_status}


def _account(aid="acct-1"):
    return WechatAccount(account_id=aid, display_name=aid, self_user_id="self-1",
                         account_dir=f"/{aid}", db_dir=f"/{aid}/db_storage", app_version="4.1.10")


@pytest.fixture
def store(tmp_path):
    return AutoReplyStore(tmp_path / "w.sqlite3")


def test_connect_fails_when_sync_leaves_no_ready_account(store):
    svc = WechatSetupService(store, FakeReader(ready_state=None))
    result = svc.connect()
    assert result.status == "failed"
    assert service.capability_ready_account_state(store) is None


def test_connect_persists_capability_and_reports_status(store):
    reader = FakeReader()
    svc = WechatSetupService(store, reader)
    result = svc.connect()
    assert result.status == "done"
    assert result.next_step_status == "done"
    assert result.evidence["database_status"] == "ready"
    assert result.evidence["message_read_verified"] is True
    assert store.get_wechat_read_state("acct-1")["capability_status"] == "ready"


def test_connect_requires_bounded_real_message_read(store):
    reader = FakeReader()
    svc = WechatSetupService(store, reader)

    result = svc.connect()

    assert result.next_step_status == "done"
    assert reader.target_calls == [{
        "account": _account(),
        "kind": "direct",
        "limit": 10,
    }]
    assert reader.read_calls == [{
        "account": _account(),
        "conversation_id": "c1",
        "conversation_type": "direct",
        "limit": 1,
    }]


def test_connect_blocks_when_no_message_target_exists(store):
    reader = FakeReader(targets=[])
    svc = WechatSetupService(store, reader)

    result = svc.connect()

    assert result.status == "done"
    assert result.next_step_status == "blocked"
    assert result.evidence["database_status"] == "message_read_unverified"
    assert result.evidence["message_read_verified"] is False
    assert [call["kind"] for call in reader.target_calls] == ["direct", "group"]
    assert reader.read_calls == []
    assert store.get_wechat_read_state("acct-1")["capability_status"] == "blocked"
    assert service.ready_account_state(store) is None


def test_connect_blocks_when_candidate_has_no_messages(store):
    reader = FakeReader(messages=[])
    svc = WechatSetupService(store, reader)

    result = svc.connect()

    assert result.next_step_status == "blocked"
    assert result.evidence["database_status"] == "message_read_unverified"
    state = store.get_wechat_read_state("acct-1")
    assert state["capability_status"] == "blocked"
    assert "No readable WeChat message" in state["capability_reason"]
    assert service.ready_account_state(store) is None


def test_connect_checks_bounded_candidates_until_a_message_is_found(store):
    reader = FakeReader(
        targets=[
            {"target_type": "direct", "target_id": "u1", "conversation_id": "c1"},
            {"target_type": "direct", "target_id": "u2", "conversation_id": "c2"},
        ],
        messages={"c1": [], "c2": [{"message_id": "m2"}]},
    )
    svc = WechatSetupService(store, reader)

    result = svc.connect()

    assert result.next_step_status == "done"
    assert result.evidence["message_read_verified"] is True
    assert [(call["kind"], call["limit"]) for call in reader.target_calls] == [
        ("direct", 10),
    ]
    assert [call["conversation_id"] for call in reader.read_calls] == ["c1", "c2"]
    assert all(call["limit"] == 1 for call in reader.read_calls)


def test_connect_ignores_never_messaged_address_book_contacts(store):
    # list_targets (the picker) would surface these never-messaged contacts
    # first; verification must read from actual conversations instead.
    reader = FakeReader(
        targets=[
            {"target_type": "direct", "target_id": f"u{i}", "conversation_id": f"c{i}"}
            for i in range(10)
        ],
        conversations=[{"target_type": "direct", "target_id": "real", "conversation_id": "real-c"}],
        messages={"real-c": [{"message_id": "m1"}]},
    )
    svc = WechatSetupService(store, reader)

    result = svc.connect()

    assert result.next_step_status == "done"
    assert result.evidence["message_read_verified"] is True
    assert reader.read_calls == [{
        "account": _account(), "conversation_id": "real-c",
        "conversation_type": "direct", "limit": 1,
    }]


def test_connect_reports_reader_permission_error_without_retry(store):
    reader = FakeReader(read_error=ReaderIpcError(
        "Full Disk Access required", code="permission_required",
    ))
    svc = WechatSetupService(store, reader)

    result = svc.connect()

    assert result.status == "done"
    assert result.next_step_status == "blocked"
    assert result.evidence["database_status"] == "permission_required"
    assert result.evidence["message_read_verified"] is False
    assert len(reader.read_calls) == 1
    state = store.get_wechat_read_state("acct-1")
    assert state["capability_status"] == "blocked"
    assert svc.check().status == "needs_action"
    assert svc.verify().next_step_status == "blocked"


def test_connect_demotes_a_previously_verified_account_once_unreadable(store):
    reader = FakeReader()
    svc = WechatSetupService(store, reader)
    assert svc.connect().next_step_status == "done"
    assert store.get_wechat_read_state("acct-1")["capability_status"] == "ready"

    reader.messages = []
    result = svc.connect()

    assert result.next_step_status == "blocked"
    assert store.get_wechat_read_state("acct-1")["capability_status"] == "blocked"


def test_verify_requires_scope(store):
    svc = WechatSetupService(store, FakeReader())
    svc.connect()
    assert svc.verify().next_step_status == "blocked"  # no scopes yet
    store.replace_wechat_reply_scopes("acct-1", [
        WechatReplyScope(account_id="acct-1", target_type="direct", target_id="u1",
                         display_name="A", trigger_mode="every_inbound_text"),
    ])
    assert svc.verify().next_step_status == "done"


def test_verify_reuses_the_passive_readiness_check(store):
    store.upsert_wechat_read_state(**READY_STATE)
    store.replace_wechat_reply_scopes("acct-1", [
        WechatReplyScope(account_id="acct-1", target_type="direct", target_id="u1",
                         display_name="A", trigger_mode="every_inbound_text"),
    ])
    reader = FakeReader()
    svc = WechatSetupService(store, reader)

    assert svc.verify().next_step_status == "done"
    assert reader.health_calls == 1


def test_check_requires_running_dedicated_reader(store):
    svc = WechatSetupService(store, FakeReader(health_status="offline"))
    assert svc.check().status == "needs_action"
    assert "Reader app" in svc.check().summary

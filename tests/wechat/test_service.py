from app.store import AutoReplyStore
from app import config
from app.wechat.service import account_from_state, build_reader, ready_account_state


def test_ready_account_requires_exactly_one(tmp_path):
    store = AutoReplyStore(tmp_path / "w.sqlite3")
    assert ready_account_state(store) is None
    store.upsert_wechat_read_state(
        account_id="a1", account_dir="/a1", db_dir="/a1/db_storage",
        app_version="4.1.10", self_user_id="self-1", capability_status="ready",
    )
    store.upsert_wechat_read_state(
        account_id="a2", account_dir="/a2", db_dir="/a2/db_storage",
        app_version="4.1.10", self_user_id="self-2", capability_status="blocked",
    )
    state = ready_account_state(store)
    assert state is not None and state["account_id"] == "a1"
    account = account_from_state(state)
    assert account.db_dir == "/a1/db_storage"


def test_ready_account_requires_self_user_id(tmp_path):
    store = AutoReplyStore(tmp_path / "w.sqlite3")
    store.upsert_wechat_read_state(
        account_id="a1", account_dir="/a1", db_dir="/a1/db_storage",
        app_version="4.1.10", self_user_id="", capability_status="ready",
    )

    assert ready_account_state(store) is None


def test_build_reader_is_the_skill_reader():
    from app.wechat.skill_reader import WechatSkillReader

    reader = build_reader()

    assert isinstance(reader, WechatSkillReader)
    assert not hasattr(reader, "backend")
    assert not hasattr(reader, "key_provider")


def test_reader_timeout_allows_serialized_mirror_refresh(monkeypatch):
    monkeypatch.delenv("CEO_WECHAT_READER_TIMEOUT_SECONDS", raising=False)

    assert config.wechat_reader_timeout_seconds() == 120.0

"""WeChat read through the messenger-connector skill Reader."""

from datetime import datetime, timedelta, timezone

import pytest

from app.channel_reader import (
    MAX_READ_LIMIT, ChannelAccount, ChannelContact, ChannelConversation, ChannelMember,
    ChannelMessage, ChannelReaderError,
)
from app.store import AutoReplyStore
from app.wechat.models import WechatAccount
from app.wechat.reader_ipc import ReaderIpcError, VoiceUnavailable
from app.wechat.skill_reader import VOICE_WITHOUT_TRANSCRIPT, WechatSkillReader

ACCOUNT = WechatAccount(account_id="acct", display_name="acct", self_user_id="me",
                        account_dir="", db_dir="", app_version="messenger-connector 0.3.0")
START = datetime(2026, 12, 4, 1, 0, tzinfo=timezone.utc)


def _message(index, **change):
    values = dict(
        id=f"m{index}", conversation_id="c1", conversation_type="direct", sender_id="friend",
        sender_display_name="朋友", timestamp=START + timedelta(minutes=index), direction="inbound",
        kind="text", text=f"消息{index}", mentioned_user_ids=frozenset(),
    )
    values.update(change)
    return ChannelMessage(**values)


class FakeChannel:
    def __init__(self, messages=(), conversations=(), contacts=(), members=None,
                 account=None, error=None, contacts_error=None):
        self.messages, self.conversations = list(messages), list(conversations)
        self.contacts = list(contacts)
        self.members = dict(members or {})
        self.contacts_error = contacts_error
        self._account = account or ChannelAccount("acct", "me", "0.3.0")
        self.error = error
        self.reads = []

    def account(self):
        if self.error:
            raise self.error
        return self._account

    def list_conversations(self):
        return self.conversations

    def list_contacts(self):
        if self.contacts_error:
            raise self.contacts_error
        return self.contacts

    def list_members(self, conversation_id):
        if self.contacts_error:
            raise self.contacts_error
        return self.members.get(conversation_id, [])

    def read_recent(self, conversation_id, conversation_type, limit):
        if self.error:
            raise self.error
        self.reads.append((conversation_id, conversation_type, limit))
        return [m for m in self.messages if m.conversation_id == conversation_id][-limit:]


def _iso(minutes):
    return (START + timedelta(minutes=minutes)).isoformat()


def test_oldest_window_matches_the_earlier_reader():
    reader = WechatSkillReader(FakeChannel([_message(i) for i in range(10)]))
    messages = reader.read_messages(ACCOUNT, conversation_id="c1", since=_iso(3), limit=4, order="oldest")
    # the message at the watermark is repeated, then up to ``limit`` newer ones
    assert [m.message_id for m in messages] == ["m3", "m4", "m5", "m6", "m7"]
    assert messages[0].account_id == "acct" and messages[0].source_version == ACCOUNT.app_version


def test_newest_window_honours_since_and_until():
    reader = WechatSkillReader(FakeChannel([_message(i) for i in range(10)]))
    messages = reader.read_messages(ACCOUNT, conversation_id="c1", since=_iso(2), until=_iso(6), limit=200)
    assert [m.message_id for m in messages] == ["m6", "m5", "m4", "m3", "m2"]


def test_sent_at_is_local_time_to_the_second():
    reader = WechatSkillReader(FakeChannel([_message(0, timestamp=START.replace(microsecond=123))]))
    message, = reader.read_messages(ACCOUNT, conversation_id="c1")
    assert message.sent_at == START.astimezone().isoformat(timespec="seconds")


def test_window_beyond_the_reader_reach_is_truncated_not_silently_short():
    full = [_message(i) for i in range(MAX_READ_LIMIT + 5)]
    reader = WechatSkillReader(FakeChannel(full))
    with pytest.raises(ReaderIpcError) as error:
        reader.read_messages(ACCOUNT, conversation_id="c1", since=_iso(0), limit=200, order="oldest")
    assert error.value.code == "window_truncated"
    with pytest.raises(ReaderIpcError):
        reader.read_messages(ACCOUNT, conversation_id="c1", since=_iso(0), limit=MAX_READ_LIMIT + 1)
    newest = reader.read_messages(ACCOUNT, conversation_id="c1", since=_iso(0), limit=200)
    assert len(newest) == 200 and newest[0].message_id == f"m{MAX_READ_LIMIT + 4}"


def test_direction_follows_the_account_and_voice_without_transcript_is_marked():
    reader = WechatSkillReader(FakeChannel([
        _message(0, sender_id="me", direction="inbound"),
        _message(1, kind="voice", text=""),
        _message(2, conversation_type="group", mentioned_user_ids=frozenset({"me"})),
    ]))
    mine, voice, mention = reader.read_messages(ACCOUNT, conversation_id="c1", order="oldest")
    assert mine.direction == "outbound"
    assert (voice.kind, voice.text) == ("voice", VOICE_WITHOUT_TRANSCRIPT)
    assert mention.mentions_user("me")


def test_targets_come_from_the_reader_conversations():
    reader = WechatSkillReader(FakeChannel(conversations=[
        ChannelConversation("g2", "项目群", "group"), ChannelConversation("u1", "张三", "direct"),
        ChannelConversation("g1", "家庭群", "group"),
    ]))
    groups = reader.list_targets(ACCOUNT, kind="group", query="")
    assert sorted(item["target_id"] for item in groups) == ["g1", "g2"]
    assert [item["display_name"] for item in groups] == sorted(item["display_name"] for item in groups)
    assert reader.list_targets(ACCOUNT, kind="group", query="项目") == [
        {"target_type": "group", "target_id": "g2", "conversation_id": "g2", "display_name": "项目群"}]


def test_targets_prefer_the_full_contact_book_over_conversations():
    # A friend with no recent conversation is still a selectable direct target.
    reader = WechatSkillReader(FakeChannel(
        conversations=[ChannelConversation("u1", "张三", "direct")],
        contacts=[
            ChannelContact("u1", "张三", "friend"), ChannelContact("u2", "李四", "friend"),
            ChannelContact("g1", "项目群", "group"),
        ],
    ))
    directs = reader.list_targets(ACCOUNT, kind="direct", query="")
    assert sorted(item["target_id"] for item in directs) == ["u1", "u2"]
    # A group contact (type "group") answers a group-kind picker.
    assert reader.list_targets(ACCOUNT, kind="group", query="") == [
        {"target_type": "group", "target_id": "g1", "conversation_id": "g1", "display_name": "项目群"}]


def test_list_conversations_excludes_never_messaged_contacts():
    # Unlike list_targets, the full address book must not leak in here.
    reader = WechatSkillReader(FakeChannel(
        conversations=[ChannelConversation("u1", "张三", "direct")],
        contacts=[
            ChannelContact("u1", "张三", "friend"), ChannelContact("u2", "李四", "friend"),
        ],
    ))
    assert reader.list_conversations(ACCOUNT, kind="direct") == [
        {"target_type": "direct", "target_id": "u1", "conversation_id": "u1", "display_name": "张三"}]


def test_targets_fall_back_to_conversations_when_contacts_are_unavailable():
    # A schema-2 Reader raises on list-contacts; conversations still answer.
    reader = WechatSkillReader(FakeChannel(
        conversations=[ChannelConversation("u1", "张三", "direct")],
        contacts_error=ChannelReaderError("no contacts", code="reader_error"),
    ))
    assert reader.list_targets(ACCOUNT, kind="direct", query="") == [
        {"target_type": "direct", "target_id": "u1", "conversation_id": "u1", "display_name": "张三"}]


def test_blank_sender_name_is_resolved_from_group_members():
    reader = WechatSkillReader(FakeChannel(
        messages=[_message(0, conversation_type="group", sender_id="u2", sender_display_name="")],
        members={"c1": [ChannelMember("u2", "李四", "四弟")]},
    ))
    message, = reader.read_messages(ACCOUNT, conversation_id="c1", conversation_type="group")
    assert message.sender_display_name == "李四"


def test_reader_errors_and_voice_audio_surface_as_reader_errors():
    reader = WechatSkillReader(FakeChannel(error=ChannelReaderError("no backend", code="source_not_configured")))
    with pytest.raises(ReaderIpcError) as error:
        reader.read_messages(ACCOUNT, conversation_id="c1")
    assert error.value.code == "source_not_configured"
    with pytest.raises(VoiceUnavailable):
        reader.read_voice(ACCOUNT, conversation_id="c1", message_id="m1")


def test_account_sync_makes_the_skill_account_the_one_ready_account(tmp_path):
    from app.wechat.service import ready_account_state

    store = AutoReplyStore(tmp_path / "skill.sqlite3")
    store.upsert_wechat_read_state(
        account_id="old", account_dir="/old", db_dir="/old/db", app_version="4.1",
        self_user_id="me", capability_status="ready",
    )
    WechatSkillReader(FakeChannel()).sync_account_state(store)
    state = ready_account_state(store)
    assert (state["account_id"], state["self_user_id"], state["app_version"]) == (
        "acct", "me", "messenger-connector 0.3.0")
    old = next(s for s in store.list_wechat_read_states() if s["account_id"] == "old")
    assert old["capability_status"] == "blocked"


def test_build_reader_returns_the_skill_reader():
    from app.wechat import service

    assert isinstance(service.build_reader(), WechatSkillReader)

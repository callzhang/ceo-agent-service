"""A channel skill's one-shot Reader CLI, run as a real subprocess."""

import json
import stat
import sys
from datetime import timezone

import pytest

from app.channel_reader import ChannelReaderError, SkillChannelReader

STATUS = {"version": "0.4.0", "schema_version": 3, "source": "fake", "ready": True,
          "account_id": "acct", "self_user_id": "me", "conversation_count": 1}
MESSAGES = [
    {"id": "m1", "timestamp": "2026-12-04T09:00:00+08:00", "direction": "inbound", "kind": "text",
     "text": "@我 几点？", "sender_id": "u1", "sender_display_name": "同事", "mentioned_user_ids": ["me"]},
]
CONTACTS = [
    {"id": "u1", "display_name": "张三", "type": "friend"},
    {"id": "g1", "title": "ignored", "display_name": "项目群", "type": "group"},
]
MEMBERS = [
    {"id": "u1", "display_name": "张三", "group_nickname": "三哥"},
    {"id": "u2", "display_name": "李四", "group_nickname": ""},
]


def _reader(tmp_path, *, status=STATUS, conversations=None, messages=MESSAGES,
            contacts=None, members=None, exit_code=0, stderr=""):
    script = tmp_path / "reader"
    payload = {"status": status, "list-conversations": conversations or [
        {"id": "g1", "title": "项目群", "type": "group"}], "read-recent": messages,
        "list-contacts": CONTACTS if contacts is None else contacts,
        "list-members": MEMBERS if members is None else members}
    script.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        f"payload = json.loads({json.dumps(json.dumps(payload))})\n"
        f"if {exit_code}:\n    sys.stderr.write({stderr!r}); sys.exit({exit_code})\n"
        "sys.stderr.write(' '.join(sys.argv[1:]))\n"
        "print(json.dumps(payload[sys.argv[1]], ensure_ascii=False))\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return SkillChannelReader([str(script)], timeout_seconds=30)


def test_reads_account_conversations_and_messages(tmp_path):
    reader = _reader(tmp_path)
    account = reader.account()
    assert (account.account_id, account.self_user_id, account.reader_version) == ("acct", "me", "0.4.0")
    assert account.schema_version == 3
    conversation, = reader.list_conversations()
    assert (conversation.id, conversation.title, conversation.type) == ("g1", "项目群", "group")
    message, = reader.read_recent("g1", "group", 50)
    assert (message.id, message.conversation_id, message.conversation_type) == ("m1", "g1", "group")
    assert message.timestamp.astimezone(timezone.utc).hour == 1
    assert message.mentioned_user_ids == frozenset({"me"})


def test_reader_that_is_not_ready_reports_its_reason(tmp_path):
    reader = _reader(tmp_path, status={**STATUS, "ready": False, "error_code": "source_not_configured"})
    with pytest.raises(ChannelReaderError) as error:
        reader.account()
    assert error.value.code == "source_not_configured"


def test_schema_two_reader_is_still_accepted(tmp_path):
    account = _reader(tmp_path, status={**STATUS, "schema_version": 2}).account()
    assert account.schema_version == 2


def test_reader_on_another_schema_is_refused(tmp_path):
    with pytest.raises(ChannelReaderError) as error:
        _reader(tmp_path, status={**STATUS, "schema_version": 1}).account()
    assert error.value.code == "reader_schema_mismatch"


def test_reads_contacts_and_group_members(tmp_path):
    reader = _reader(tmp_path)
    friend, group = reader.list_contacts()
    assert (friend.id, friend.display_name, friend.type) == ("u1", "张三", "friend")
    assert (group.id, group.display_name, group.type) == ("g1", "项目群", "group")
    first, second = reader.list_members("g1")
    assert (first.id, first.display_name, first.group_nickname) == ("u1", "张三", "三哥")
    assert second.group_nickname == ""


def test_contact_with_an_unknown_type_is_refused(tmp_path):
    reader = _reader(tmp_path, contacts=[{"id": "u1", "display_name": "张三", "type": "stranger"}])
    with pytest.raises(ChannelReaderError) as error:
        reader.list_contacts()
    assert error.value.code == "invalid_reader_output"


def test_failed_command_keeps_the_reader_error_code(tmp_path):
    reader = _reader(tmp_path, exit_code=1, stderr="Reader (backend_unavailable): passphrase missing")
    with pytest.raises(ChannelReaderError) as error:
        reader.read_recent("g1", "group", 5)
    assert error.value.code == "backend_unavailable"
    assert "passphrase missing" in str(error.value)


def test_message_outside_the_contract_is_refused(tmp_path):
    reader = _reader(tmp_path, messages=[{**MESSAGES[0], "kind": "sticker"}])
    with pytest.raises(ChannelReaderError) as error:
        reader.read_recent("g1", "group", 5)
    assert error.value.code == "invalid_reader_output"


def test_missing_reader_is_not_installed(tmp_path):
    with pytest.raises(ChannelReaderError) as error:
        SkillChannelReader([str(tmp_path / "absent")]).account()
    assert error.value.code == "reader_not_installed"

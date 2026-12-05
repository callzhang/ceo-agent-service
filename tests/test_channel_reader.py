"""A channel skill's one-shot Reader CLI, run as a real subprocess."""

import json
import stat
import sys
from datetime import timezone

import pytest

from app.channel_reader import ChannelReaderError, SkillChannelReader

STATUS = {"version": "0.3.0", "schema_version": 2, "source": "fake", "ready": True,
          "account_id": "acct", "self_user_id": "me", "conversation_count": 1}
MESSAGES = [
    {"id": "m1", "timestamp": "2026-12-04T09:00:00+08:00", "direction": "inbound", "kind": "text",
     "text": "@我 几点？", "sender_id": "u1", "sender_display_name": "同事", "mentioned_user_ids": ["me"]},
]


def _reader(tmp_path, *, status=STATUS, conversations=None, messages=MESSAGES, exit_code=0, stderr=""):
    script = tmp_path / "reader"
    payload = {"status": status, "list-conversations": conversations or [
        {"id": "g1", "title": "项目群", "type": "group"}], "read-recent": messages}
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
    assert (account.account_id, account.self_user_id, account.reader_version) == ("acct", "me", "0.3.0")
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


def test_reader_on_another_schema_is_refused(tmp_path):
    with pytest.raises(ChannelReaderError) as error:
        _reader(tmp_path, status={**STATUS, "schema_version": 1}).account()
    assert error.value.code == "reader_schema_mismatch"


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

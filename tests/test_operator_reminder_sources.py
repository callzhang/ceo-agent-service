from datetime import datetime
from types import SimpleNamespace

import pytest

from app.operator_reminder_sources import CompletionDecision, check_linked_operator_reminder, read_mail_completion
from app.operator_reminders import reminder_events
from test_attention_attempt_links import _approved_principal_handoff


MINUTES_KEY = "76327569643537343931343930335f39303931353836375f39"


class MailReader:
    dws_bin = "dws"

    def __init__(self, *, newer_request=False, sent=True, count=2):
        self.count = count
        self.sent = sent
        self.messages = {
            "original": {"id": "original", "conversationId": "thread", "subject": "合同续签",
                         "receivedDateTime": "2026-10-03T22:00:00Z", "from": {"email": "other@test"}},
            "decision": {"id": "decision", "conversationId": "thread",
                         "receivedDateTime": "2026-10-04T03:00:00Z", "from": {"email": "me@test"},
                         "bodyHasMore": False, "markdownBody": "同意续签，请继续签署。\n>原始申请"},
        }
        if newer_request:
            self.count += 1
            self.messages["follow-up"] = {
                "id": "follow-up", "conversationId": "thread",
                "receivedDateTime": "2026-10-04T04:00:00Z", "from": {"email": "other@test"},
            }

    def run_json(self, command):
        name = command[2]
        if name in {"+message", "+thread"}:
            identity = command[command.index("--id") + 1]
            value = self.messages[identity] if name == "+message" else {
                "id": "thread", "messageCount": self.count, "lastModifiedDateTime": "revision",
                "subject": "合同续签",
            }
            data = {"value": value}
        else:
            assert name == "+search-mail"
            query = command[command.index("--query") + 1]
            identities = (["decision"] if self.sent else []) if "folderId:1" in query else self.messages
            data = {"messages": [{"messageId": identity} for identity in identities]}
        return {"ok": True, "data": data}


@pytest.mark.parametrize(("options", "expected"), [
    ({}, True), ({"newer_request": True}, False), ({"sent": False}, False), ({"count": 3}, False),
])
def test_mail_evidence_requires_complete_thread_and_latest_sent_reply(options, expected):
    dws = MailReader(**options)
    since = datetime.fromisoformat("2026-10-04T00:00:00Z")
    source = read_mail_completion(dws, "me@test", "original", since)
    assert (source is not None) is expected
    if source:
        assert source.text == "同意续签，请继续签署。"
        assert source.unchanged()
        dws.count += 1
        assert not source.unchanged()


@pytest.mark.parametrize(("quote", "changed", "expected"), [
    ("这个事项已经完成。", False, True), ("编造的办结依据", False, False),
    ("这个事项已经完成。", True, False),
])
def test_minutes_evidence_checks_quote_and_provider_version_before_closure(tmp_path, quote, changed, expected):
    class MinutesReader:
        def __init__(self):
            self.reads = 0

        def read_exact_message_by_id(self, key):
            assert key == "minutes-request"
            return SimpleNamespace(open_conversation_id="conversation", content="请确认这个事项完成后关闭。")

        def get_minutes_info(self, key):
            assert key == MINUTES_KEY
            return {"success": True, "result": {"taskUuid": key, "startTime": "2026-10-04T03:30:00Z"}}

        def get_minutes_summary(self, key):
            self.reads += 1
            text = "另一个版本" if changed and self.reads > 1 else "这个事项已经完成。"
            return {"success": True, "result": {"fullSummary": text}}

    store, task, attempt = _approved_principal_handoff(tmp_path, "minutes-request", "")
    row = next(row for row in store.list_current_operator_handoffs() if row["id"] == attempt)
    assert check_linked_operator_reminder(
        store, MinutesReader(), row, minutes_id=MINUTES_KEY,
        assess=lambda *_: CompletionDecision(completed=True, quote=quote),
    ) is expected
    record = store.get_reply_attempt(attempt)
    assert bool(record.resolved_at) is expected
    assert store.get_reply_task(task.id).status == "done"
    if expected:
        event = reminder_events(record.resolution)[0]
        assert event["source"] == "钉钉会议纪要" and event["url"].endswith(MINUTES_KEY)

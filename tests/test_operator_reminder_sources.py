import json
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


@pytest.mark.parametrize(("paragraph", "completed", "changed", "expected"), [
    (2, True, False, True), (3, True, False, False), (0, True, False, False),
    (2, True, True, False), (2, False, False, False),
])
def test_minutes_evidence_stores_selected_source_and_checks_provider_version(
    tmp_path, paragraph, completed, changed, expected,
):
    completion_text = "这个事项已经完成。\n负责方已确认。"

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
            text = "另一个版本" if changed and self.reads > 1 else f"原事项与背景。\r\n  \r\n{completion_text}"
            return {"success": True, "result": {"fullSummary": text}}

    store, task, attempt = _approved_principal_handoff(tmp_path, "minutes-request", "")
    row = next(row for row in store.list_current_operator_handoffs() if row["id"] == attempt)
    def assess(prompt):
        assert json.loads(prompt)["observed_paragraphs"] == [
            {"paragraph": 1, "text": "原事项与背景。"},
            {"paragraph": 2, "text": completion_text},
        ]
        return CompletionDecision(completed=completed, paragraph=paragraph)

    assert check_linked_operator_reminder(
        store, MinutesReader(), row, minutes_id=MINUTES_KEY,
        assess=assess,
    ) is expected
    record = store.get_reply_attempt(attempt)
    assert bool(record.resolved_at) is expected
    assert store.get_reply_task(task.id).status == "done"
    if expected:
        event = reminder_events(record.resolution)[0]
        assert event["source"] == "钉钉会议纪要" and event["url"].endswith(MINUTES_KEY)
        assert event["message"] == completion_text


def test_reconcile_recalled_operator_reminder_closes_only_exact_recalled_source(tmp_path):
    from app.operator_reminder_sources import reconcile_recalled_operator_reminder

    store, _, recalled_id = _approved_principal_handoff(tmp_path, "recalled-message", "")
    _, _, live_id = _approved_principal_handoff(tmp_path, "live-message", "")

    class Reader:
        def read_exact_message_by_id(self, message_id, **_kwargs):
            return SimpleNamespace(
                open_conversation_id="conversation",
                open_message_id=message_id,
                is_recalled=lambda: message_id == "recalled-message",
            )

    assert reconcile_recalled_operator_reminder(store, Reader()) == [recalled_id]
    assert store.get_reply_attempt(recalled_id).resolved_at
    assert not store.get_reply_attempt(live_id).resolved_at


def test_reconcile_recalled_operator_reminder_leaves_unreadable_source_open(tmp_path):
    from app.operator_reminder_sources import reconcile_recalled_operator_reminder

    store, _, attempt_id = _approved_principal_handoff(tmp_path, "unreadable-message", "")

    class Reader:
        def read_exact_message_by_id(self, *_args, **_kwargs):
            raise RuntimeError("provider unavailable")

    assert reconcile_recalled_operator_reminder(store, Reader()) == []
    assert not store.get_reply_attempt(attempt_id).resolved_at


def test_reconcile_recalled_operator_reminder_is_bound_to_the_same_conversation(tmp_path):
    from app.operator_reminder_sources import reconcile_recalled_operator_reminder

    store, _, attempt_id = _approved_principal_handoff(tmp_path, "wrong-conversation", "")

    class Reader:
        def read_exact_message_by_id(self, *_args, **_kwargs):
            return SimpleNamespace(
                open_conversation_id="another-conversation",
                is_recalled=lambda: True,
            )

    assert reconcile_recalled_operator_reminder(store, Reader()) == []
    assert not store.get_reply_attempt(attempt_id).resolved_at

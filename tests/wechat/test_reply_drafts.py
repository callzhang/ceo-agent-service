from types import SimpleNamespace
from datetime import timedelta

import pytest

from app.channel_reply_drafts import draft_queue
from app.wechat.reply_drafts import WECHAT_DRAFT_SPEC, matching_outbound_message


def _queue(store):
    return draft_queue(store, WECHAT_DRAFT_SPEC)


def _draft():
    return {
        "account_id": "account", "conversation_id": "contact",
        "conversation_type": "direct", "reply_text": "收到（by 分身）",
        "created_at": "2026-11-30 10:00:00",
    }


def _message(**change):
    return SimpleNamespace(**{
        "account_id": "account", "conversation_id": "contact",
        "conversation_type": "direct", "direction": "outbound",
        "sender_id": "self", "kind": "text", "text": "收到（by 分身）", "message_id": "outbound-1",
        "sent_at": "2026-11-30T10:00:01Z", **change,
    })


def test_manual_send_readback_returns_the_exact_outbound_message():
    message = _message()
    assert matching_outbound_message(_draft(), [message], self_user_id="self") is message


@pytest.mark.parametrize("messages", [
    [], [_message(text="用户改过正文")], [_message(sender_id="someone-else")],
    [_message(kind="link")], [_message(message_id="message_0.db:8")],
    [_message(conversation_id="other")], [_message(sent_at="2026-11-30T09:59:00Z")],
    [_message(), _message(message_id="outbound-2")],
    [_message(), *[_message(text="unrelated")] * 199],
])
def test_uncertain_readback_does_not_settle_the_draft(messages):
    assert matching_outbound_message(_draft(), messages, self_user_id="self") is None


def test_audited_draft_is_local_until_reader_verifies_manual_send(tmp_path):
    from app.consumer_agent import _prepare_outgoing_wechat_messages
    from app.system_executor import SystemExecutor
    from app.wechat.reply_drafts import (
        _instant, reconcile_manual_replies, reply_drafts_for_tasks,
    )
    from tests.wechat.test_standard_pipeline_adapter import _context, _proposal, _reviewed

    store, task, context = _context(tmp_path)
    prepared = _prepare_outgoing_wechat_messages(
        _proposal(context), store=store, task=task, context=context, proposal_revision=0,
    )
    candidate, review = _reviewed(store, task, prepared)
    assert _queue(store)["drafts"] == []
    result = SystemExecutor(store, dws=object()).execute(task, candidate["id"], review["id"])
    assert result.outcome == "executed"
    queue = _queue(store)
    assert not queue["enabled"] and queue["presentation_draft_id"] is None
    assert queue["presentation_draft_ids"] == []
    draft, = queue["drafts"]
    assert draft["id"] == candidate["id"] and draft["status"] == "pending"
    assert draft["reply_text"] == prepared.proposal.actions[0].payload["text"]
    assert store.get_wechat_delivery_for_task(task.id) is None
    with store._connect() as db:
        prepared_at = db.execute(
            "select updated_at from run_execution_progress where consumer_run_id=?",
            (candidate["id"],),
        ).fetchone()[0]
    message = _message(
        account_id="acct-1", conversation_id="u9", text=draft["reply_text"],
        sent_at=(_instant(prepared_at) + timedelta(seconds=1)).isoformat(),
    )
    account = SimpleNamespace(account_id="acct-1", self_user_id="self")
    reader = SimpleNamespace(read_messages=lambda *_a, **_kw: [message])
    assert reconcile_manual_replies(store, reader, account) == 1
    assert reconcile_manual_replies(store, reader, account) == 0
    assert _queue(store)["drafts"] == []
    sent, = reply_drafts_for_tasks(store, [task.id])
    assert (sent["status"], sent["message_id"]) == ("sent", message.message_id)


def test_new_draft_replaces_the_older_one_and_preserves_historical_readback(tmp_path):
    from app.action_storage import update_action
    from app.consumer_agent import _prepare_outgoing_wechat_messages
    from app.system_executor import SystemExecutor
    from app.web_api.history_tasks import build_task_history
    from app.wechat.reply_drafts import reconcile_manual_replies
    from tests.wechat.test_standard_pipeline_adapter import (
        ACCOUNT, Reader, _context, _proposal, _reviewed, _task, build_wechat_task_context,
    )

    store, task, context = _context(tmp_path)

    def approve(current_task, current_context, text, finalized_at):
        prepared = _prepare_outgoing_wechat_messages(
            _proposal(current_context, text=text), store=store, task=current_task,
            context=current_context, proposal_revision=0,
        )
        candidate, review = _reviewed(store, current_task, prepared)
        result = SystemExecutor(store, dws=object()).execute(current_task, candidate["id"], review["id"])
        assert result.outcome == "executed"
        with store._connect() as db:
            db.execute("update run_execution_progress set updated_at=? where consumer_run_id=?",
                       (finalized_at, candidate["id"]))
        return prepared.proposal.actions[0].payload["text"], review

    older_text, older_review = approve(task, context, "第一条", "2026-11-30 10:00:00")
    attempt_id = store.record_reply_attempt(
        conversation_id=task.conversation_id, conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id, trigger_sender=task.trigger_sender,
        trigger_text=task.trigger_text, channel="wechat", action="send_reply",
        sensitivity_kind="normal", send_status="done",
    )
    with store._connect() as db:
        update_action(db, "reply_attempts", attempt_id, {"agent_run_id": older_review["audit_run_id"]})
    newer = _task(store, trigger="m2")
    newer_context = build_wechat_task_context(newer, reader=Reader(), account=ACCOUNT)
    declined = _prepare_outgoing_wechat_messages(
        _proposal(newer_context, text="需要修改"), store=store, task=newer,
        context=newer_context, proposal_revision=0,
    )
    _reviewed(store, newer, declined, decision="return")
    assert [item["task_id"] for item in _queue(store)["drafts"]] == [task.id]

    # A different trigger in the same conversation is approved while the earlier
    # reply is still waiting to be observed by Reader.
    newer = _task(store, trigger="m3")
    newer_context = build_wechat_task_context(newer, reader=Reader(), account=ACCOUNT)
    newer_text, _ = approve(newer, newer_context, "第二条", "2026-11-30 10:01:00")
    draft, = _queue(store)["drafts"]
    assert (draft["task_id"], draft["reply_text"]) == (newer.id, newer_text)
    account = SimpleNamespace(account_id="acct-1", self_user_id="self")
    sent_before_replacement = _message(
        account_id="acct-1", conversation_id="u9", text=older_text,
        sent_at="2026-11-30T10:00:30Z",
    )
    sent_after_replacement = _message(
        account_id="acct-1", conversation_id="u9", text=older_text,
        message_id="outbound-late", sent_at="2026-11-30T10:01:30Z",
    )
    reader = SimpleNamespace(read_messages=lambda *_a, **_kw: [sent_before_replacement, sent_after_replacement])
    assert reconcile_manual_replies(store, reader, account) == 1
    older_history = build_task_history(store, task.id)
    historical_attempt = next(entry for entry in older_history["attempts"] if entry["id"] == attempt_id)
    assert historical_attempt["manual_wechat_reply"]["status"] == "sent"
    assert _queue(store)["drafts"] == [draft]


def test_desktop_queue_exposes_all_pending_drafts_for_the_ready_account(tmp_path, monkeypatch):
    from app.store import AutoReplyStore
    from app.wechat import reply_drafts

    store = AutoReplyStore(tmp_path / "queue.sqlite3")
    store.upsert_wechat_read_state(
        account_id="active", account_dir="/active", db_dir="/active/db", app_version="4",
        self_user_id="self", capability_status="ready", capability_reason="",
    )
    template = dict(
        task_id=1, conversation_title="Example", conversation_type="direct",
        trigger_at="", trigger_text="", reply_text="Draft", message_id="", sent_at="", status="pending",
    )
    records = [
        dict(template, id=5, account_id="active"),
        dict(template, id=4, account_id="other"),
        dict(template, id=3, account_id="active"),
        dict(template, id=2, account_id="active", status="superseded"),
    ]
    from app import channel_reply_drafts

    monkeypatch.setattr(channel_reply_drafts, "_drafts", lambda db, spec: records)
    store.set_service_state(reply_drafts.REMINDER_KEY, "1")
    queue = draft_queue(store, reply_drafts.WECHAT_DRAFT_SPEC)
    assert queue["enabled"]
    assert queue["presentation_draft_ids"] == [5, 3]
    assert [item["id"] for item in queue["drafts"]] == [5, 4, 3]

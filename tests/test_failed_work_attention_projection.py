"""A failed OKR review shows in Attention with its own category and error."""

from app.audit_web import _queue_attention_rows
from app.store import AutoReplyStore


def _okr_request(store, message="m"):
    task_id = store.create_okr_review_request(
        conversation_id="c", conversation_title="OKR 群", trigger_message_id=message,
        trigger_sender="Derek", trigger_sender_user_id="u1", trigger_text="审查 OKR",
        period_label="2026 Q4", period_start="2026-10-01", period_end="2026-12-31",
        okr_source_json='{"processed":{"objectives":[],"okrRows":[]}}',
    )
    store.claim_okr_review_requests(1)
    return task_id


def _okr_rows(store):
    return [row for row in _queue_attention_rows(store) if row["category"] == "OKR"]


def test_failed_okr_review_is_in_attention_and_leaves_after_reopen(tmp_path):
    store = AutoReplyStore(tmp_path / "okr.db")
    task_id = _okr_request(store)
    store.mark_okr_review_request_failed(task_id, "okr_source_unreadable: sheet missing")

    rows = _okr_rows(store)
    assert [(row["id"], row["status"]) for row in rows] == [(str(task_id), "failed")]
    assert "okr_source_unreadable" in rows[0]["error"]

    store.create_okr_review_request(
        conversation_id="c", conversation_title="OKR 群", trigger_message_id="m",
        trigger_sender="Derek", trigger_sender_user_id="u1", trigger_text="审查 OKR",
        period_label="2026 Q4", period_start="2026-10-01", period_end="2026-12-31",
        okr_source_json='{"processed":{"objectives":[],"okrRows":[]}}',
    )
    assert _okr_rows(store) == []


def test_done_okr_review_is_not_in_attention(tmp_path):
    store = AutoReplyStore(tmp_path / "okr-done.db")
    task_id = _okr_request(store)
    store.mark_okr_review_request_done(task_id, codex_session_id="s")

    assert _okr_rows(store) == []

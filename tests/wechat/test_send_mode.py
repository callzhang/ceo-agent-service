import pytest

from app.external_retry import MAX_AUTOMATIC_RETRIES
from app.store import AgentRunLeaseLostError, AutoReplyStore
from app.wechat import service
from app.wechat.models import WechatReplyScope
from tests.wechat.support import approve_delivery, create_wechat_delivery


def _seed(store, *, binding="verified", task_id=1):
    store.replace_wechat_reply_scopes("acct-1", [WechatReplyScope(
        account_id="acct-1", target_type="direct", target_id="u9",
        conversation_id="u9", display_name="Alex",
        trigger_mode="every_inbound_text", binding_status=binding)])
    store.enqueue_reply_task(
        channel="wechat", conversation_id="u9", conversation_title="Alex",
        single_chat=True, trigger_message_id=f"m{task_id}",
        trigger_create_time="2026-07-18T10:00:00", trigger_sender="Alex", trigger_text="hi")
    delivery_id = create_wechat_delivery(
        store, reply_task_id=task_id, account_id="acct-1", target_type="direct",
        target_id="u9", conversation_id="u9", reply_text="收到",
        evidence={"trigger_text": "hi"})
    delivery = store.get_wechat_delivery_for_task(task_id)
    prepared = store.prepare_outbound_postfix(
        "wechat",
        f"wechat:{delivery_id}",
        "收到",
        "hi",
    )
    assert delivery is not None
    assert delivery.reply_text == prepared.final_body
    approve_delivery(store, delivery.id)
    return delivery


def _seed_with_attempt(store, *, task_id=1):
    delivery = _seed(store, task_id=task_id)
    attempt_id = store.record_reply_attempt(
        conversation_id="u9",
        conversation_title="Alex",
        trigger_message_id=f"m{task_id}",
        trigger_sender="Alex",
        trigger_text="hi",
        action="send_reply",
        sensitivity_kind="normal",
        send_status="pending",
        channel="wechat",
    )
    return delivery, attempt_id


def _scope(binding="unverified"):
    return WechatReplyScope(
        account_id="a", target_type="group", target_id="g@chatroom",
        conversation_id="g@chatroom", display_name="G",
        trigger_mode="mention_current_account", binding_status=binding)


def test_delivery_status_updates_history_attempt(tmp_path):
    store = AutoReplyStore(tmp_path / "w.sqlite3")
    d, attempt_id = _seed_with_attempt(store)

    store.mark_wechat_delivery_sending(d.id)
    store.set_wechat_delivery_status(d.id, "sent")

    attempt = store.get_reply_attempt(attempt_id)
    assert attempt is not None
    assert attempt.send_status == "sent"


def test_unknown_delivery_status_fails_history_attempt(tmp_path):
    store = AutoReplyStore(tmp_path / "w.sqlite3")
    d, attempt_id = _seed_with_attempt(store)

    store.mark_wechat_delivery_sending(d.id)
    store.set_wechat_delivery_status(d.id, "send_unknown", error="no_visible_confirmation")

    attempt = store.get_reply_attempt(attempt_id)
    assert attempt is not None
    assert attempt.send_status == "failed"
    assert attempt.send_error == "no_visible_confirmation"


def test_unperformed_wechat_delivery_waits_five_minutes_before_retry(tmp_path):
    store = AutoReplyStore(tmp_path / "w.sqlite3")
    delivery, _attempt_id = _seed_with_attempt(store)
    store.mark_wechat_delivery_sending(delivery.id)
    store.set_wechat_delivery_status(
        delivery.id,
        "failed",
        error="target_open_failed",
        pre_action_failure=True,
    )

    assert store.requeue_unperformed_wechat_deliveries() == 0
    assert store.get_wechat_delivery_for_task(1).status == "failed"


def _fail_before_action(store, delivery_id, error="action_not_performed"):
    store.mark_wechat_delivery_sending(delivery_id)
    store.set_wechat_delivery_status(
        delivery_id, "failed", error=error, pre_action_failure=True,
    )


def _exhaust_pre_action_retries(store, delivery_id, error="action_not_performed"):
    """Fail before the action until the shared automatic-retry limit is used up."""
    for _ in range(MAX_AUTOMATIC_RETRIES):
        _fail_before_action(store, delivery_id, error)
        assert store.requeue_unperformed_wechat_deliveries(retry_delay_seconds=0) == 1
    _fail_before_action(store, delivery_id, error)
    assert store.requeue_unperformed_wechat_deliveries(retry_delay_seconds=0) == 0


def test_unperformed_wechat_delivery_is_requeued_at_most_the_shared_retry_limit(tmp_path):
    store = AutoReplyStore(tmp_path / "w.sqlite3")
    d, attempt_id = _seed_with_attempt(store)

    for retry in range(1, MAX_AUTOMATIC_RETRIES + 1):
        _fail_before_action(store, d.id)
        assert store.requeue_unperformed_wechat_deliveries(retry_delay_seconds=0) == 1
        assert store.get_reply_attempt(attempt_id).retry_count == retry

    _fail_before_action(store, d.id)
    assert store.requeue_unperformed_wechat_deliveries(retry_delay_seconds=0) == 0
    assert store.get_wechat_delivery_for_task(1).status == "failed"
    assert store.get_reply_attempt(attempt_id).retry_count == MAX_AUTOMATIC_RETRIES


def test_readback_absent_retry_rejects_other_unknown_errors(tmp_path):
    store = AutoReplyStore(tmp_path / "w.sqlite3")
    delivery, _attempt_id = _seed_with_attempt(store)
    store.mark_wechat_delivery_sending(delivery.id)
    store.set_wechat_delivery_status(
        delivery.id,
        "send_unknown",
        error="sender_process_interrupted",
    )

    with pytest.raises(
        AgentRunLeaseLostError,
        match="not a current readback-absent retry",
    ):
        store.requeue_readback_absent_wechat_delivery_for_user(delivery.id)


def test_accessibility_permission_recovery_restores_exhausted_pre_action_delivery(tmp_path):
    store = AutoReplyStore(tmp_path / "w.sqlite3")
    delivery, attempt_id = _seed_with_attempt(store)

    _exhaust_pre_action_retries(store, delivery.id, "accessibility_not_trusted")

    assert store.get_wechat_delivery_by_id(delivery.id).status == "failed"
    assert store.get_reply_attempt(attempt_id).retry_count == MAX_AUTOMATIC_RETRIES

    assert store.requeue_wechat_deliveries_after_accessibility_recovery() == 1
    restored = store.get_wechat_delivery_by_id(delivery.id)
    assert restored.status == "ready_to_send"
    assert restored.error == ""
    assert store.get_reply_attempt(attempt_id).retry_count == MAX_AUTOMATIC_RETRIES


def test_only_waiting_errors_can_be_requeued_outside_the_retry_budget(tmp_path):
    store = AutoReplyStore(tmp_path / "w.sqlite3")
    delivery, _ = _seed_with_attempt(store)
    _exhaust_pre_action_retries(store, delivery.id, "target_open_failed")

    assert store.requeue_wechat_deliveries_blocked_by_user_activity() == 0
    assert store.get_wechat_delivery_by_id(delivery.id).status == "failed"
    with pytest.raises(ValueError):
        store._requeue_wechat_deliveries_waiting_on("target_open_failed")


def test_pre_action_failure_requeues_using_persisted_state_not_error_text(tmp_path):
    store = AutoReplyStore(tmp_path / "w.sqlite3")
    delivery, _attempt_id = _seed_with_attempt(store)
    store.mark_wechat_delivery_sending(delivery.id)
    store.set_wechat_delivery_status(
        delivery.id,
        "failed",
        error="composer_input_unconfirmed",
        pre_action_failure=True,
    )

    assert store.requeue_unperformed_wechat_deliveries(retry_delay_seconds=0) == 1
    refreshed = store.get_wechat_delivery_for_task(1)
    assert refreshed is not None
    assert refreshed.status == "ready_to_send"
    assert refreshed.pre_action_failure is False
    assert refreshed.error == ""


def test_unperformed_delivery_without_attempt_is_requeued_at_most_the_shared_retry_limit(tmp_path):
    store = AutoReplyStore(tmp_path / "w.sqlite3")
    delivery = _seed(store)

    _fail_before_action(store, delivery.id)
    assert store.requeue_unperformed_wechat_deliveries(retry_delay_seconds=0) == 1
    assert store.get_wechat_delivery_for_task(1).status == "ready_to_send"
    attempt = store.get_latest_reply_attempt_for_trigger("u9", "m1")
    assert attempt is not None
    assert attempt.channel == "wechat"
    assert attempt.retry_count == 1

    for _ in range(MAX_AUTOMATIC_RETRIES - 1):
        _fail_before_action(store, delivery.id)
        assert store.requeue_unperformed_wechat_deliveries(retry_delay_seconds=0) == 1
    _fail_before_action(store, delivery.id)
    assert store.requeue_unperformed_wechat_deliveries(retry_delay_seconds=0) == 0


class _IdRunner:
    def __init__(self, title):
        self.title = title
        self.calls = []

    def open_and_identify(
        self, label, *, search_query=None, expected_recent_text=None,
    ):
        self.calls.append((label, search_query, expected_recent_text))
        return self.title


def test_verify_binding_verified_when_unique_and_ui_matches(tmp_path):
    store = AutoReplyStore(tmp_path / "w.sqlite3")
    store.replace_wechat_reply_scopes("a", [_scope()])
    st = service.verify_wechat_binding(store, _scope(), runner=_IdRunner("G"), is_unique=True)
    assert st == "verified"
    assert store.get_wechat_reply_scope("a", "group", "g@chatroom").binding_status == "verified"


def test_verify_binding_conflict_when_not_unique(tmp_path):
    store = AutoReplyStore(tmp_path / "w.sqlite3")
    store.replace_wechat_reply_scopes("a", [_scope()])
    st = service.verify_wechat_binding(store, _scope(), runner=_IdRunner("G"), is_unique=False)
    assert st == "conflict"


def test_verify_binding_unverified_when_ui_mismatch(tmp_path):
    store = AutoReplyStore(tmp_path / "w.sqlite3")
    store.replace_wechat_reply_scopes("a", [_scope()])
    st = service.verify_wechat_binding(store, _scope(), runner=_IdRunner("OTHER GROUP"), is_unique=True)
    assert st == "unverified"


def test_verify_duplicate_direct_name_by_unique_target_id(tmp_path):
    store = AutoReplyStore(tmp_path / "w.sqlite3")
    scope = WechatReplyScope(
        account_id="a", target_type="direct", target_id="melody115",
        conversation_id="melody115", display_name="Morgan",
        trigger_mode="every_inbound_text",
    )
    store.replace_wechat_reply_scopes("a", [scope])
    runner = _IdRunner("Morgan")

    status = service.verify_wechat_binding(
        store, scope, runner=runner, is_unique=False,
        expected_recent_text="latest inbound",
    )

    assert status == "verified"
    assert runner.calls == [("Morgan", None, "latest inbound")]
    persisted = store.get_wechat_reply_scope("a", "direct", "melody115")
    assert persisted.binding_evidence["recent_text_sha256"]
    assert "latest inbound" not in str(persisted.binding_evidence)

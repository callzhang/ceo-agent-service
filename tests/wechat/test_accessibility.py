from types import SimpleNamespace

import pytest

from app.store import AutoReplyStore
from app.wechat.accessibility import reconcile_incomplete_deliveries
from tests.wechat.support import approve_delivery
from tests.wechat.support import create_wechat_delivery


def _seed_delivery(store):
    store.enqueue_reply_task(
        channel="wechat", conversation_id="u9", conversation_title="Alex",
        single_chat=True, trigger_message_id="m1",
        trigger_create_time="2026-07-17T10:00:00", trigger_sender="Alex", trigger_text="hi",
    )
    delivery_id = create_wechat_delivery(store,
        reply_task_id=1, account_id="acct-1", target_type="direct",
        target_id="u9", conversation_id="u9", reply_text="收到",
        evidence={"trigger_text": "hi"},
    )
    prepared = store.prepare_outbound_postfix(
        "wechat",
        f"wechat:{delivery_id}",
        "收到",
        "hi",
    )
    from app.action_storage import task_delivery_set_parts

    assignments, set_args = task_delivery_set_parts(
        "wechat_deliveries", {"reply_text": prepared.final_body},
    )
    with store._connect() as db:
        db.execute(
            f"update actions set {assignments} where record_type='wechat_deliveries' "
            "and cast(legacy_key as integer)=?",
            (*set_args, delivery_id),
        )
    approve_delivery(store, delivery_id)
    return store.get_wechat_delivery_for_task(1)


@pytest.fixture
def store(tmp_path):
    return AutoReplyStore(tmp_path / "w.sqlite3")


def test_recovery_keeps_sending_unknown_without_reader(store):
    delivery = _seed_delivery(store)
    store.mark_wechat_delivery_sending(delivery.id)
    recovered = reconcile_incomplete_deliveries(store, reader=None)
    assert recovered[0].status == "send_unknown"
    assert recovered[0].error == "read_only_reconciliation_unavailable"


def test_recovery_keeps_unknown_without_read_only_confirmation(
    store,
):
    delivery = _seed_delivery(store)
    store.mark_wechat_delivery_sending(delivery.id)
    store.set_wechat_delivery_status(
        delivery.id,
        "send_unknown",
        error="sender_execution_interrupted",
    )

    class Reader:
        account = object()

        def read_messages(self, *_args, **_kwargs):
            return []

    recovered = reconcile_incomplete_deliveries(store, Reader())

    assert recovered[0].status == "send_unknown"
    assert recovered[0].error == "read_only_reconciliation_inconclusive"


def test_recovery_records_inconclusive_after_a_reader_scan(store):
    delivery = _seed_delivery(store)
    store.mark_wechat_delivery_sending(delivery.id)
    store.set_wechat_delivery_status(
        delivery.id,
        "send_unknown",
        error="read_only_reconciliation_unavailable",
    )

    class Reader:
        account = object()

        def read_messages(self, *_args, **_kwargs):
            return []

    recovered = reconcile_incomplete_deliveries(store, Reader())

    assert recovered[0].status == "send_unknown"
    assert recovered[0].error == "read_only_reconciliation_inconclusive"


def test_recovery_uses_explicit_account_with_ipc_style_reader(store):
    delivery = _seed_delivery(store)
    store.mark_wechat_delivery_sending(delivery.id)
    store.set_wechat_delivery_status(
        delivery.id,
        "send_unknown",
        error="sender_execution_interrupted",
    )
    account = object()

    class Reader:
        @staticmethod
        def read_messages(requested_account, *_args, **_kwargs):
            assert requested_account is account
            return [
                SimpleNamespace(direction="outbound", text=delivery.reply_text)
            ]

    recovered = reconcile_incomplete_deliveries(store, Reader(), account=account)

    assert recovered[0].status == "sent"


def test_recovery_scans_extended_read_only_history_for_unknown_delivery(store):
    delivery = _seed_delivery(store)
    store.mark_wechat_delivery_sending(delivery.id)
    store.set_wechat_delivery_status(
        delivery.id,
        "send_unknown",
        error="sender_execution_interrupted",
    )

    class Reader:
        account = object()
        requested_limit = None

        def read_messages(self, *_args, **kwargs):
            self.requested_limit = kwargs["limit"]
            return [
                SimpleNamespace(direction="outbound", text=delivery.reply_text)
            ]

    reader = Reader()
    recovered = reconcile_incomplete_deliveries(store, reader)

    assert recovered[0].status == "sent"
    assert reader.requested_limit == 200


def test_recovery_scans_from_the_persisted_action_start(store):
    delivery = _seed_delivery(store)
    store.mark_wechat_delivery_sending(delivery.id, now="2026-07-17T10:05:00+08:00")
    store.set_wechat_delivery_status(
        delivery.id, "send_unknown", error="sender_execution_interrupted",
    )

    class Reader:
        account = object()
        requested_since = None

        def read_messages(self, *_args, **kwargs):
            self.requested_since = kwargs["since"]
            return [
                SimpleNamespace(direction="outbound", text=delivery.reply_text)
            ]

    reader = Reader()
    recovered = reconcile_incomplete_deliveries(store, reader)

    assert recovered[0].status == "sent"
    assert reader.requested_since == "2026-07-17T10:05:00+08:00"

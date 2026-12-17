"""Pre-send-failure recovery settles only after a complete no-send readback.

There is no automatic sender anymore (the dispatch that used to attempt one
is retired), so ``FixtureDispatcher`` is a test-only stand-in that writes the
same "failed before action" delivery/attempt bookkeeping the old dispatch
used to, purely to build a realistic fixture for the still-live
``WechatSendMessageHandler.reconcile`` to settle.
"""
import pytest

from app.service_message_sender import agent_message_delivery_key
from app.system_executor import SystemExecutor
from app.system_action_handlers import WechatSendMessageHandler
from tests.support.native_task_fields import set_native_task_fields
from tests.wechat.support import FixtureDispatcher, reviewed_wechat_delivery_fixture, wechat_account
from tests.wechat.test_standard_review_gate import IDENTITY, _result, _reviewed


def _failed_action_and_new_review(tmp_path):
    store, task, row, action, _prepared = reviewed_wechat_delivery_fixture(tmp_path)
    executor = SystemExecutor(store, {("wechat", "send_message"): FixtureDispatcher(store)}, owner="sender")
    assert executor.execute(task, row["candidate_id"], row["review_id"]).outcome == "failed"
    delivery = store.get_wechat_delivery_for_task(task.id)
    assert delivery.pre_action_failure and delivery.status == "failed"
    with store._connect() as db:
        set_native_task_fields(db, "reply_tasks", task.id, {"execution_generation": "next"})
    task = task.model_copy(update={"execution_generation": "next"})
    key = agent_message_delivery_key(business_object_key=task.business_object_key,
        action_identity=IDENTITY, execution_generation="next", proposal_revision=0)
    prepared = store.prepare_outbound_postfix("wechat", key, "新的已审核回复。", "hi")
    candidate, review = _reviewed(store, task, _result(text=prepared.final_body))
    row = store.current_reviewed_candidate(task.id, "next")
    action = _result(text=prepared.final_body).proposal.actions[0]
    prior = store.get_prior_candidate_action_attempt(
        store.list_candidate_action_attempts(int(delivery.evidence["standard_candidate_id"]))[0]["external_action_key"],
        row["candidate_id"],
    )
    handler = WechatSendMessageHandler(store, account_factory=wechat_account)
    return store, task, row, action, handler, delivery, prior


@pytest.mark.parametrize("invalid", ["sent", "incomplete", "scope", "account", "no_proof", "identity"])
def test_prior_failure_recovery_refuses_missing_or_conflicting_evidence(tmp_path, invalid):
    from types import SimpleNamespace

    store, task, row, action, handler, old, prior = _failed_action_and_new_review(tmp_path)
    message = SimpleNamespace(account_id=old.account_id, conversation_id=old.conversation_id,
        conversation_type=old.target_type, direction="outbound", text=old.reply_text,
        sent_at=old.action_started_at, message_id="existing-send")
    messages = []
    if invalid == "sent":
        messages = [message]
    elif invalid == "incomplete":
        messages = [SimpleNamespace(**{**vars(message), "direction": "inbound"})] * 200
    elif invalid == "scope":
        messages = [SimpleNamespace(**{**vars(message), "conversation_id": "another"})]
    elif invalid == "account":
        handler._account_factory = lambda: SimpleNamespace(account_id="another")
    elif invalid == "identity":
        action = action.model_copy(update={"target": {**action.target, "target_id": "another"}})
    elif invalid == "no_proof":
        from tests.support.action_fixtures import update_delivery_fixture
        with store._connect() as db:
            update_delivery_fixture(db, "wechat_deliveries", old.id, {"pre_action_failure": 0})
    handler._reader_factory = lambda: SimpleNamespace(read_messages=lambda *_a, **_k: messages)

    outcome = handler.reconcile(action, action_key=prior["external_action_key"],
        candidate={**row, "action_attempt": prior})

    assert outcome is not None and outcome.status == "uncertain"


@pytest.mark.parametrize("invalid", ["window_complete", "match_count", "text_sha256", "account_id", "since"])
def test_action_ledger_rejects_unbound_no_send_proof(tmp_path, invalid):
    store, task, row, action, handler, old, prior = _failed_action_and_new_review(tmp_path)
    handler._reader_factory = lambda: type("Reader", (), {"read_messages": staticmethod(lambda *_a, **_k: [])})()
    outcome = handler.reconcile(action, action_key=prior["external_action_key"],
        candidate={**row, "action_attempt": prior})
    assert outcome.status == "confirmed_no_effect"
    outcome.provider_result["readback"][invalid] = "incorrect"
    claim = store.claim_candidate_execution(row["candidate_id"], row["review_id"], "recovery", 60)

    with pytest.raises(ValueError, match="exact no-send readback"):
        store.record_prior_candidate_action_reconciliation(
            claim["id"], "recovery", 0, prior["external_action_key"],
            "confirmed_no_effect", outcome.provider_result)

    assert store.list_candidate_action_attempts(prior["execution_id"])[0]["status"] == "failed"

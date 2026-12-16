"""A WeChat task runs on the standard Consumer -> Audit flow.

The context binds the original conversation, Audit reviews the prepared body,
and SystemExecutor records a verified local draft receipt.
"""

from datetime import datetime, timedelta, timezone
import json

import pytest

from app.agent_contracts import ConsumerAgentResult
from app.agent_context import AgentTaskContext
from app.agent_wire_contracts import ConsumerAgentWireResult
from app.consumer_agent import ResultParseError, _prepare_outgoing_wechat_messages
from app.store import AutoReplyStore
from app.wechat.models import WechatAccount, WechatMessage
from app.wechat.standard_context import build_wechat_task_context
from tests.wechat.test_standard_review_gate import IDENTITY, _reviewed, _task

ACCOUNT = WechatAccount(account_id="acct-1", display_name="Derek", self_user_id="self-1",
                        account_dir="/a", db_dir="/a/db_storage", app_version="4.1.10")


class Reader:
    def __init__(self, *, fail=False):
        self.fail = fail
        self.calls = []

    def read_messages(self, account, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("reader unavailable")
        return [WechatMessage(
            account_id="acct-1", source_version="4.1.10", message_id=f"m{i}",
            conversation_id="u9", conversation_type="direct", sender_id="u9",
            sender_display_name="Alex", direction="inbound", kind="text",
            text=f"message {i}", sent_at=f"2026-10-24T10:0{i}:00+08:00") for i in range(3)]


def _context(tmp_path, reader=None):
    store = AutoReplyStore(tmp_path / "adapter.sqlite3")
    task = _task(store)
    return store, task, build_wechat_task_context(task, reader=reader or Reader(), account=ACCOUNT)


def _proposal(task_context, *, text="收到，稍后回复你。", **change):
    action = {
        "description": "Reply on WeChat", "action_identity": IDENTITY,
        "capability": "wechat", "operation": "prepare_reply", "effect": "none",
        "target": dict(task_context.required_proposal_action["target"]),
        "payload": {"text": text},
    }
    action.update(change)
    return ConsumerAgentResult.model_validate({
        "outcome": "proposal", "summary": "Reply",
        "proposal": {"objective": "Reply", "actions": [action], "sourced_facts": [],
                     "authored_judgment": "Short acknowledgement"},
        "error": {"code": "", "retryable": False, "authorization_required": False},
        "risk": "low", "confidence": 1.0, "rule_coverage": 1.0, "information_completeness": 1.0,
    })


def test_the_context_carries_the_trigger_recent_messages_and_the_only_allowed_target(tmp_path):
    _, task, context = _context(tmp_path)
    assert context.channel == "wechat" and context.trigger_message_id == task.trigger_message_id
    assert [message.text for message in context.messages] == ["message 0", "message 1", "message 2"]
    assert context.required_proposal_action["target"] == {
        "account_id": "acct-1", "target_type": "direct", "target_id": "u9", "conversation_id": "u9"}
    assert "wechat" in context.render_business_context()


def test_an_unreadable_conversation_still_gives_a_context_with_the_trigger(tmp_path):
    _, task, context = _context(tmp_path, Reader(fail=True))
    assert context.messages == () and context.trigger_text == task.trigger_text


def test_a_correct_reply_gets_its_final_prepared_body(tmp_path):
    store, task, context = _context(tmp_path)
    prepared = _prepare_outgoing_wechat_messages(
        _proposal(context), store=store, task=task, context=context, proposal_revision=0)
    from app.codex_decision import append_signature

    text = prepared.proposal.actions[0].payload["text"]
    assert text == append_signature("收到，稍后回复你。")
    assert set(prepared.proposal.actions[0].payload) == {"text"}


@pytest.mark.parametrize("change", [
    {"operation": "send_message"},
    {"target": {"account_id": "acct-1", "target_type": "direct", "target_id": "someone-else", "conversation_id": "u9"}},
    {"target": {"account_id": "acct-2", "target_type": "direct", "target_id": "u9", "conversation_id": "u9"}},
    {"capability": "dingtalk-chat", "operation": "reply_to_message",
     "target": {"conversation_id": "c", "message_id": "m"}, "payload": {"content": "hi"}},
])
def test_only_the_triggering_conversation_and_wechat_draft_are_accepted(tmp_path, change):
    store, task, context = _context(tmp_path)
    with pytest.raises(ResultParseError):
        _prepare_outgoing_wechat_messages(
            _proposal(context, **change), store=store, task=task, context=context, proposal_revision=0)


def test_the_draft_capability_and_channel_come_from_the_task_contract(tmp_path):
    """The binding reads the capability from the task's declared reply contract
    and keeps the draft target equal to the triggering conversation. A proposal
    whose capability differs from the declared contract is refused, so a draft can
    never bind under a capability or conversation the task did not declare."""
    store, task, context = _context(tmp_path)
    assert context.required_proposal_action["capability"] == "wechat"
    prepared = _prepare_outgoing_wechat_messages(
        _proposal(context), store=store, task=task, context=context, proposal_revision=0)
    action = prepared.proposal.actions[0]
    assert action.action_identity.startswith(f"wechat-reply-draft:{task.execution_generation}:0:")
    assert dict(action.target) == context.required_proposal_action["target"]
    with pytest.raises(ResultParseError):
        _prepare_outgoing_wechat_messages(
            _proposal(context, capability="other-channel"),
            store=store, task=task, context=context, proposal_revision=0)


def test_a_reply_may_not_carry_a_second_action(tmp_path):
    store, task, context = _context(tmp_path)
    result = _proposal(context)
    extra = result.proposal.actions[0].model_copy(update={"action_identity": "second"})
    result = result.model_copy(update={"proposal": result.proposal.model_copy(
        update={"actions": (result.proposal.actions[0], extra)})})
    with pytest.raises(ResultParseError):
        _prepare_outgoing_wechat_messages(result, store=store, task=task, context=context, proposal_revision=0)


def test_a_hand_typed_feedback_link_is_refused(tmp_path):
    store, task, context = _context(tmp_path)
    text = ("收到\n\n反馈：[👍 有帮助](https://x.example/api/dingtalk-feedback-spike?feedback_token=t1&rating=up)｜"
            "[👎 需改进](https://x.example/api/dingtalk-feedback-spike?feedback_token=t1&rating=down)")
    with pytest.raises(ResultParseError):
        _prepare_outgoing_wechat_messages(
            _proposal(context, text=text), store=store, task=task, context=context, proposal_revision=0)


def test_other_channels_are_left_alone(tmp_path):
    store, task, context = _context(tmp_path)
    other = AgentTaskContext(**{**context.__dict__, "channel": "dingtalk"})
    result = _proposal(context, capability="dingtalk-chat", operation="x", target={"a": "b"})
    assert _prepare_outgoing_wechat_messages(
        result, store=store, task=task, context=other, proposal_revision=0) is result


def _parse_plan(payload):
    return ConsumerAgentWireResult.model_validate({
        "action": "plan", "reason": "Verify the recipient", "target": {},
        "evidence_refs": [], "payload": payload, "summary": "Reply",
        "risk": "low", "confidence": 1.0, "rule_coverage": 1.0,
        "information_completeness": 1.0,
    }).to_result()


def test_a_wire_plan_keeps_the_final_wechat_body_in_the_reviewed_proposal(tmp_path):
    store, task, context = _context(tmp_path)
    raw = _parse_plan(_proposal(context).proposal.model_dump(mode="json"))
    prepared = _prepare_outgoing_wechat_messages(
        raw, store=store, task=task, context=context, proposal_revision=0,
    )
    sent = prepared.proposal.actions[0].payload["text"]
    assert sent.startswith("收到，稍后回复你。") and sent != "收到，稍后回复你。"
    assert "payload" not in prepared.purpose_output


def test_a_nonidentical_raw_plan_is_preserved(tmp_path):
    store, task, context = _context(tmp_path)
    payload = _proposal(context).proposal.model_dump(mode="json")
    del payload["actions"][0]["effect"]
    raw = _parse_plan(payload)
    prepared = _prepare_outgoing_wechat_messages(
        raw, store=store, task=task, context=context, proposal_revision=0,
    )
    assert prepared.proposal.actions[0].effect == "none"
    assert prepared.purpose_output["payload"] == payload


def test_the_worker_runs_a_claimed_wechat_task_through_the_shared_orchestrator(tmp_path):
    from app.worker import DingTalkAutoReplyWorker
    from tests.test_agent_runtime_worker import NoActionOrchestrator, ReadyGate

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    task = _task(store)
    orchestrator = NoActionOrchestrator(store)
    worker = DingTalkAutoReplyWorker(
        store=store, dws=object(), codex=object(), agent_orchestrator=orchestrator,
        channel_gates={"dingtalk": ReadyGate("dingtalk"), "wechat": ReadyGate("wechat")},
        now_provider=lambda: datetime(2026, 10, 24, 10, 0, tzinfo=timezone.utc))
    worker.process_claimed_wechat_task(task, reader=Reader(), account=ACCOUNT)
    [(seen_task, context)] = orchestrator.calls
    assert seen_task.id == task.id and context.channel == "wechat"
    assert context.required_proposal_action["operation"] == "prepare_reply"
    with pytest.raises(ValueError):
        worker.process_claimed_wechat_task(
            task.model_copy(update={"channel": "dingtalk"}), reader=Reader(), account=ACCOUNT)


def test_a_claimed_wechat_rerun_passes_saved_feedback_to_consumer_and_audit(tmp_path):
    from app.agent_context import AuditTurnContext
    from app.reviewed_candidates import candidate_digest
    from app.worker import DingTalkAutoReplyWorker
    from tests.test_agent_runtime_worker import NoActionOrchestrator, ReadyGate

    store = AutoReplyStore(tmp_path / "rerun.sqlite3")
    original = _task(store)
    attempt_id = store.record_reply_attempt(
        conversation_id=original.conversation_id,
        conversation_title=original.conversation_title,
        trigger_message_id=original.trigger_message_id,
        trigger_sender=original.trigger_sender,
        trigger_text=original.trigger_text,
        action="send_reply",
        sensitivity_kind="normal",
        send_status="failed",
        channel="wechat",
    )
    feedback = "这件事已经解决，不再需要回复。"
    assert store.record_reply_feedback(attempt_id, feedback=feedback)
    store.enqueue_manual_rerun_reply_task(
        conversation_id=original.conversation_id,
        conversation_title=original.conversation_title,
        single_chat=original.single_chat,
        trigger_message_id=original.trigger_message_id,
        trigger_create_time=original.trigger_create_time,
        trigger_sender=original.trigger_sender,
        trigger_text=original.trigger_text,
        trigger_message_json=original.trigger_message_json,
        attempt_id=attempt_id,
        channel="wechat",
        expected_execution_generation=original.execution_generation,
    )
    [rerun] = store.claim_reply_tasks(1, channel="wechat")
    orchestrator = NoActionOrchestrator(store)
    worker = DingTalkAutoReplyWorker(
        store=store, dws=object(), codex=object(), agent_orchestrator=orchestrator,
        channel_gates={"dingtalk": ReadyGate("dingtalk"), "wechat": ReadyGate("wechat")},
    )

    worker.process_claimed_wechat_task(rerun, reader=Reader(), account=ACCOUNT)

    [(_, context)] = orchestrator.calls
    assert context.manual_rerun is not None
    assert context.manual_rerun.source_attempt_id == attempt_id
    assert context.manual_rerun.reviewer_feedback == feedback
    assert feedback in context.render()
    candidate = _proposal(context)
    audit = AuditTurnContext(
        task=context,
        proposal_revision=0,
        operation_id="test-audit",
        candidate=candidate,
        candidate_digest=candidate_digest(candidate),
        audit_rules="Review the proposal against the task and saved feedback.",
    )
    assert feedback in audit.render()


def test_wechat_rerun_includes_action_attempt_from_an_older_generation(tmp_path):
    from app.external_action_identity import expected_external_action
    from app.manual_rerun import build_manual_rerun_instruction
    from app.wechat.standard_review import DELIVERY_RECONCILIATION_REQUIRED
    store, task, context = _context(tmp_path)
    proposal = _proposal(context, operation="send_message", effect="external")
    candidate, review = _reviewed(store, task, proposal)
    execution = store.claim_candidate_execution(candidate["id"], review["id"], "system", 60)
    action_key = expected_external_action(
        proposal.proposal.actions[0], business_object_key=task.business_object_key,
    )["external_action_key"]
    receipt = store.begin_candidate_action(execution["id"], "system", 0, action_key)
    store.record_candidate_action_outcome(execution["id"], "system", 0, "failed", {
        "reason": "wechat_delivery_not_creatable", "detail": DELIVERY_RECONCILIATION_REQUIRED,
    })
    store.finish_candidate_execution(execution["id"], "system", "failed", {})

    for _ in range(2):
        store.fail_reply_task(task.id, "external_action_failed",
                              expected_execution_generation=task.execution_generation)
        attempt_id = store.record_reply_attempt(
            conversation_id=task.conversation_id, conversation_title=task.conversation_title,
            trigger_message_id=task.trigger_message_id, trigger_sender=task.trigger_sender,
            trigger_text=task.trigger_text, action="send_reply", sensitivity_kind="normal",
            send_status="failed", channel="wechat",
        )
        store.enqueue_manual_rerun_reply_task(
            conversation_id=task.conversation_id, conversation_title=task.conversation_title,
            single_chat=task.single_chat, trigger_message_id=task.trigger_message_id,
            trigger_create_time=task.trigger_create_time, trigger_sender=task.trigger_sender,
            trigger_text=task.trigger_text, trigger_message_json=task.trigger_message_json,
            attempt_id=attempt_id, channel="wechat",
            expected_execution_generation=task.execution_generation,
        )
        [task] = store.claim_reply_tasks(1, channel="wechat")

    instruction = build_manual_rerun_instruction(store, task)
    rerun_context = build_wechat_task_context(
        task, reader=Reader(), account=ACCOUNT, manual_rerun=instruction,
    )
    rendered = rerun_context.render()
    assert '"reason":"wechat_delivery_not_creatable"' in rendered
    assert f'"action_attempt_id":{receipt["id"]}' in rendered
    assert '"delivery_id":null' in rendered
    assert '"provider_receipt_id":null' in rendered


@pytest.mark.parametrize("interrupted", [False, True])
def test_verified_reply_draft_uses_the_approved_action_receipt(tmp_path, monkeypatch, interrupted):
    from app import reviewed_candidate_store
    from app.external_action_identity import expected_external_action
    from app.system_executor import SystemExecutor
    from app.wechat import service

    def forbidden(*args, **kwargs):
        pytest.fail("a draft must never construct WeChat Sender")

    monkeypatch.setattr(service, "build_sender", forbidden)
    store, task, context = _context(tmp_path)
    drafted = _prepare_outgoing_wechat_messages(
        _proposal(context), store=store, task=task, context=context, proposal_revision=0,
    )
    action, = drafted.proposal.actions
    key = expected_external_action(action, business_object_key=task.business_object_key)["external_action_key"]
    executor = SystemExecutor(store, dws=object(), owner="new-executor")
    assert ("wechat", "send_message") not in executor.handlers
    assert executor.execute(task, 1, 1).error.code == "approved_candidate_missing"
    assert store.get_candidate_external_action(key) is None

    candidate, review = _reviewed(store, task, drafted)
    if interrupted:
        old_owner = "interrupted-executor"
        execution = store.claim_candidate_execution(candidate["id"], review["id"], old_owner, 5)
        attempt = store.begin_candidate_action(execution["id"], old_owner, 0, key)
        assert attempt["status"] == "dispatched"
        after_expiry = datetime.now(timezone.utc) + timedelta(seconds=6)
        monkeypatch.setattr(reviewed_candidate_store, "_utc", lambda: after_expiry)
        assert store.get_candidate_external_action(key) is None

    result = executor.execute(task, candidate["id"], review["id"])
    assert result.outcome == "executed"
    receipt = store.get_candidate_external_action(key)
    assert json.loads(receipt["provider_result_json"]) == {
        "kind": "wechat_reply_draft",
        "draft_id": candidate["id"],
        "conversation_title": task.conversation_title,
        "trigger_message_id": task.trigger_message_id,
        "trigger_at": task.trigger_create_time,
        "trigger_text": task.trigger_text,
    }
    assert json.loads(receipt["target_identifiers_json"]) == action.target
    assert store.get_wechat_delivery_for_task(task.id) is None
    assert executor.execute(task, candidate["id"], review["id"]) == result
    assert store.get_candidate_external_action(key) == receipt


def test_wechat_draft_action_keys_are_scoped_to_generation_and_proposal_revision(tmp_path):
    from app.external_action_identity import expected_external_action

    store, task, context = _context(tmp_path)
    keys = []
    for generation, revision in (("initial", 0), ("initial", 1), ("new-generation", 0)):
        draft = _prepare_outgoing_wechat_messages(
            _proposal(context),
            store=store,
            task=task.model_copy(update={"execution_generation": generation}),
            context=context,
            proposal_revision=revision,
        )
        keys.append(expected_external_action(
            draft.proposal.actions[0], business_object_key=task.business_object_key,
        )["external_action_key"])
    assert len(set(keys)) == 3


def test_wechat_draft_retains_original_account_and_conversation_after_account_switch(tmp_path):
    _, task, _ = _context(tmp_path)
    trigger = WechatMessage(
        account_id="original", source_version="4.1.10", message_id=task.trigger_message_id,
        conversation_id=task.conversation_id, conversation_type="direct", sender_id="u9",
        sender_display_name="Alex", direction="inbound", kind="text", text=task.trigger_text,
        sent_at=task.trigger_create_time,
    )
    reader = Reader()
    stored = task.model_copy(update={"trigger_message_json": trigger.model_dump_json()})

    context = build_wechat_task_context(stored, reader=reader, account=ACCOUNT)

    assert context.required_proposal_action["target"] == {
        "account_id": "original", "conversation_id": "u9", "target_id": "u9", "target_type": "direct",
    }
    assert reader.calls == []


def test_an_audited_draft_with_unprepared_text_has_no_verified_receipt(tmp_path):
    from app.external_action_identity import expected_external_action
    from app.system_executor import SystemExecutor

    store, task, context = _context(tmp_path)
    drafted = _prepare_outgoing_wechat_messages(
        _proposal(context), store=store, task=task, context=context, proposal_revision=0,
    )
    action = drafted.proposal.actions[0].model_copy(update={"payload": {"text": "changed"}})
    candidate, review = _reviewed(store, task, drafted.model_copy(update={
        "proposal": drafted.proposal.model_copy(update={"actions": (action,)}),
    }))

    result = SystemExecutor(store, dws=object()).execute(task, candidate["id"], review["id"])

    assert result.error.code == "external_action_failed"
    assert "reviewed_message_preparation_mismatch" in result.summary
    key = expected_external_action(action, business_object_key=task.business_object_key)["external_action_key"]
    assert store.get_candidate_external_action(key) is None


def test_same_revision_can_prepare_fresh_text_after_interrupted_consumer_turn(tmp_path):
    from app.codex_decision import append_signature

    store, task, context = _context(tmp_path)

    def prepare(text):
        return _prepare_outgoing_wechat_messages(
            _proposal(context, text=text), store=store, task=task, context=context, proposal_revision=0,
        ).proposal.actions[0]

    first = prepare("第一版")
    regenerated = prepare("重新生成的正文")

    assert first.payload["text"] == append_signature("第一版")
    assert regenerated.payload["text"] == append_signature("重新生成的正文")
    assert regenerated.action_identity != first.action_identity
    assert prepare("重新生成的正文") == regenerated

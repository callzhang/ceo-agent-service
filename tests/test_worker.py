from tests.support.native_run_rows import find_run_for_turn
from tests.support.reply_action_snapshot import reply_action_snapshot
from tests.support.native_task_fields import set_native_task_fields
import errno
from datetime import datetime, timezone
from datetime import timedelta
from dataclasses import dataclass
from enum import StrEnum
import hashlib
import importlib
import json
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

import pytest
from pydantic import BaseModel, Field

from app.agent_context import AgentTaskContext
from app.agent_cron.commands import (
    SERVICE_COMMAND_OPTIONS,
    ServiceCommandConsumerContext,
    ServiceCommandRegistry,
)
from tests.scheduled_command_results import unknown_service_result
from app.agent_contracts import AuditAgentResult, ConsumerAgentResult
from app.agent_orchestrator import OrchestrationResult
from app.agent_envelope import AgentEnvelope
from app.agent_result import (
    AgentError,
)
from app.agent_effects import LEASE_SECONDS
import app.worker as worker_module
from app.channel_gate import (
    ChannelGateResult,
    ChannelGateState,
    DwsChannelGate,
    LarkChannelGate,
    default_channel_gates,
)
from app.corpus import CorpusRecord
from app.dingtalk_models import (
    CodexAction,
    CodexDecision,
    DingTalkConversation,
    DingTalkMessage,
    SensitivityKind,
)
from app.dws_client import (
    DwsCalendarEvent,
    DwsClient,
    DwsDocumentSearchResult,
    DwsError,
    DwsMinutesPermissionRequest,
    DwsOaApprovalCandidate,
    DwsUserProfile,
)
from app.outbound_postfix import compose_outbound_postfix
from app.action_storage import update_action
from app.store import AgentRole, AutoReplyStore, REPLY_TASK_SQL
from app.skill_features import FeatureRegistry
from app.runtime_environment import central_python
from app.worker import (
    DWS_AUTH_LOGIN_STATE_KEY,
    ORG_CACHE_REFRESHED_DATE_STATE_KEY,
    HANDOFF_NOTIFICATION_PREFIX,
    PROCESSING_ACK,
    DingTalkAutoReplyWorker,
    _inject_oa_applicant_identity,
)
from app.agent_orchestrator import _enrich_oa_applicant_target
from app.agent_contracts import ConsumerProposal, ProposedAction
from tests.support.image_bytes import TINY_PNG


CONTEXT_HEADER = "上下文消息（自上次回复后的新信息，最多 20 条）:"


def _update_reply_task(db, task_id, *, values=None, update_sql=None):
    """Mutate one current reply task through its Task8 payload projection."""
    if values:
        set_native_task_fields(db, "reply_tasks", task_id, values)
    for column, expression in (update_sql or {}).items():
        db.execute(f"update tasks set {column}={expression} where id=?", (task_id,))


def test_oa_group_trigger_uses_cached_applicant_open_id(tmp_path):
    class FakeDws:
        def read_oa_process_instance_openapi(self, process_instance_id):
            assert process_instance_id == "proc-1"
            return {"result": {"originatorUserid": "applicant-user-1"}}

    store = AutoReplyStore(tmp_path / "task.sqlite3")
    store.upsert_org_user_profile(
        user_id="applicant-user-1",
        name="张三",
        open_dingtalk_id="open-applicant-1",
        manager_user_id=None,
        department_ids=set(),
    )
    trigger = DingTalkMessage(
        open_conversation_id="group-1",
        open_message_id="message-1",
        conversation_title="审批群",
        single_chat=False,
        sender_name="OA审批",
        create_time="2026-08-28 15:00:00",
        content=(
            "请处理审批 "
            "https://aflow.dingtalk.com/detail?procInstId=proc-1&taskId=task-1"
        ),
    )

    enriched = _inject_oa_applicant_identity(
        store=store,
        dws=FakeDws(),
        trigger=trigger,
        raw_payload={},
    )

    assert enriched["originatorUserid"] == "applicant-user-1"
    assert enriched["originatorOpenDingTalkId"] == "open-applicant-1"


def test_audit_proposal_receives_cached_oa_open_id():
    proposal = ConsumerProposal(
        objective="notify applicant",
            actions=(ProposedAction(
                description="notify",
                action_identity="notify-applicant",
            capability="dingtalk-chat",
            operation="send_direct_message",
            target={"user_id": "applicant-user-1", "name": "张三"},
            payload={"content": "请补充材料"},
        ),),
        sourced_facts=[],
        authored_judgment="use the cached target",
    )
    context = AgentTaskContext(
        task_id=1, channel="dingtalk", conversation_id="c", conversation_title="t",
        single_chat=False, trigger_message_id="m", trigger_sender="s", trigger_text="t",
        messages=(), materials=(), prior_receipts=(),
        trigger_create_time="2026-08-28 15:00:00", trigger_raw_payload={
            "originatorUserid": "applicant-user-1",
            "originatorOpenDingTalkId": "open-applicant-1",
        },
    )
    enriched = _enrich_oa_applicant_target(proposal, context)
    assert enriched.actions[0].target["open_dingtalk_id"] == "open-applicant-1"


class ScriptOutcome(StrEnum):
    COMPLETED = "completed"
    NO_ACTION = "no_action"
    NEEDS_HUMAN = "needs_human"
    FAILED = "failed"


class ScriptResult(BaseModel):
    outcome: ScriptOutcome
    summary: str
    error: AgentError = Field(default_factory=AgentError)
    typed_decision: bool = True
    risk: str = "high"
    confidence: float = 0.2
    rule_coverage: float = 1.0
    information_completeness: float = 1.0


def _get_audit_run(store, task_id: int, execution_generation: str):
    return find_run_for_turn(store,
        task_id,
        execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=0,
        turn_attempt=0,
    )


def _claim_audit_run(
    store,
    task_id: int,
    execution_generation: str,
    *,
    owner: str,
    **kwargs,
):
    turn_attempt = kwargs.pop(
        "turn_attempt",
        store.next_agent_run_turn_attempt(
            task_id,
            execution_generation,
            role=AgentRole.AUDIT,
            proposal_revision=0,
        ),
    )
    parent_agent_run_id = kwargs.pop("parent_agent_run_id", None)
    return store.claim_agent_run(
        task_id,
        execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=0,
        turn_attempt=turn_attempt,
        parent_agent_run_id=parent_agent_run_id,
        operation_id=f"audit-agent:{task_id}:{execution_generation}",
        owner=owner,
        **kwargs,
    )


class FakeAuthLoginProcess:
    def __init__(self, pid: int = 1234, returncode: int | None = None):
        self.pid = pid
        self.returncode = returncode

    def poll(self) -> int | None:
        return self.returncode


class FixedGate:
    def __init__(self, channel: str, state: ChannelGateState):
        self.channel_name = channel
        self.state = state
        self.calls = 0

    def check(self) -> ChannelGateResult:
        self.calls += 1
        return ChannelGateResult(
            channel=self.channel_name,
            state=self.state,
            reason_code=self.state.value,
        )


@dataclass(frozen=True)
class ScriptedRunResult:
    run_id: int
    result: ScriptResult
    transcript_start_line: int
    transcript_end_line: int
    events: tuple[dict[str, object], ...]


class FakeAgentResultRunner:
    """Persist explicit result scripts behind the orchestrator test seam."""

    def __init__(
        self,
        store: AutoReplyStore,
        scripts: list[
            tuple[
                ScriptResult,
                tuple[dict[str, object], ...],
                str,
                tuple[tuple[str, str, str], ...],
            ]
            | tuple[ScriptResult, tuple[dict[str, object], ...], str]
        ]
        | None = None,
    ) -> None:
        self.store = store
        self.scripts = list(scripts or [])
        self.calls: list[tuple[int, str, AgentTaskContext, str]] = []
        self.owner = "worker-result-agent"

    def run(self, task, context, **kwargs) -> ScriptedRunResult:
        claim = _claim_audit_run(
            self.store,
            task.id,
            task.execution_generation,
            owner=self.owner,
            parent_agent_run_id=kwargs.get("parent_agent_run_id"),
        )
        assert claim.claimed
        run = claim.run
        if self.scripts:
            script = self.scripts.pop(0)
            result, events, session_id = script[:3]
        else:
            raise AssertionError(
                "Agent invocation was not explicitly scripted: "
                f"task={task.id} generation={task.execution_generation}"
            )
        self.calls.append(
            (task.id, task.execution_generation, context, run.codex_session_id)
        )
        if not run.codex_session_id:
            run = self.store.set_agent_run_session(
                run.id,
                session_id,
                owner=self.owner,
            )
        for event in events:
            run = self.store.append_agent_run_event(
                run.id,
                event,
                owner=self.owner,
            )
        if result.outcome is ScriptOutcome.FAILED:
            run = self.store.fail_agent_run(
                run.id,
                result.error.model_dump(mode="json"),
                owner=self.owner,
                transcript_end_line=len(events),
            )
        else:
            run = self.store.complete_agent_run(
                run.id,
                kwargs.get("final_result", result.model_dump(mode="json")),
                owner=self.owner,
                transcript_end_line=len(events),
            )
        return ScriptedRunResult(
            run_id=run.id,
            result=result,
            transcript_start_line=run.transcript_start_line,
            transcript_end_line=run.transcript_end_line,
            events=events,
        )


class FailingTaskRunner:
    def __init__(self, error: str) -> None:
        self.error = error
        self.calls = 0

    def run(self, _task, _context, **_kwargs):
        self.calls += 1
        raise RuntimeError(self.error)


class FakeAgentOrchestrator:
    """Adapt existing explicit runner fixtures to the new worker seam."""

    def __init__(self, worker: "DingTalkAutoReplyWorker") -> None:
        self.worker = worker

    def persisted_terminal_result(self, task) -> OrchestrationResult | None:
        return None

    def process(self, task, context, *, refresh_context) -> OrchestrationResult:
        runner = self.worker._test_agent_runner
        assert runner is not None
        scripted = (runner.scripts[0][0]
                    if isinstance(runner, FakeAgentResultRunner) and runner.scripts
                    else None)
        candidate = review = consumer_result = audit_result = None
        runner_options = {}
        if (scripted is not None and scripted.outcome is ScriptOutcome.NEEDS_HUMAN and scripted.typed_decision
            and not scripted.error.code):
            consumer_result = ConsumerAgentResult.model_validate({
                "outcome": "needs_human", "summary": scripted.summary, "proposal": None,
                "requested_input": None, "decision_options": [
                    {
                        "key": "manual_handling",
                        "label": "Handle this task class manually",
                        "instruction": "For future tasks in this class, handle each one manually.",
                        "consequence": "No automated action will be taken for this task class.",
                        "applies_to": "task_class", "plan": None,
                        "terminal_outcome": "skipped",
                        "reason": "The reusable handling rule for this task class is unresolved.",
                    },
                    {
                        "key": "no_action",
                        "label": "Take no action for this task class",
                        "instruction": "For future tasks in this class, take no action.",
                        "consequence": "Tasks in this class will be skipped without external action.",
                        "applies_to": "task_class", "plan": None,
                        "terminal_outcome": "skipped",
                        "reason": "The reusable handling rule for this task class is unresolved.",
                    },
                ],
                "needs_human_reason": scripted.summary,
                "decision_basis": {
                    "verified_facts": [{"assertion": "The current trigger requires a reusable task-class handling rule", "references": ["record:current"]}],
                    "rule_evidence": [{"assertion": scripted.summary, "references": ["policy:current"]}],
                    "quality_explanation": "The reusable handling rule for this task class is unresolved.",
                    "no_external_action_evidence": [{"assertion": "No action was performed", "references": ["receipt:none"]}],
                    "conclusion": scripted.summary,
                },
                "risk": "low", "confidence": 1.0, "rule_coverage": 0.0,
                "information_completeness": 1.0,
                "error": {"code": "", "retryable": False, "authorization_required": False},
            })
            consumer_run = self.worker.store.claim_agent_run(
                task.id, task.execution_generation, role=AgentRole.CONSUMER,
                proposal_revision=0, turn_attempt=0, parent_agent_run_id=None,
                operation_id="", owner=runner.owner,
            ).run
            self.worker.store.complete_agent_run(
                consumer_run.id, consumer_result.model_dump(mode="json"), owner=runner.owner,
            )
            candidate = self.worker.store.persist_review_candidate(
                task, consumer_run, consumer_result.model_dump(mode="json"),
            )
            audit_result = AuditAgentResult.model_validate({
                "outcome": "approve", "summary": scripted.summary,
                "proposal_revision": 0, "candidate_digest": candidate["candidate_digest"],
                "feedback": None, "evidence_refs": ["record:current", "policy:current"],
                "risk": "low", "confidence": 1.0, "rule_coverage": 1.0,
                "information_completeness": 1.0,
                "error": {"code": "", "retryable": False, "authorization_required": False},
            })
            runner_options = {"parent_agent_run_id": consumer_run.id,
                              "final_result": audit_result.model_dump(mode="json")}
        run_result = runner.run(task, context, **runner_options)
        result = run_result.result
        if result.outcome is ScriptOutcome.COMPLETED:
            status = "executed"
        elif result.outcome is ScriptOutcome.NO_ACTION:
            status = "no_action"
        elif result.outcome is ScriptOutcome.NEEDS_HUMAN:
            status = "needs_human"
        else:
            status = "failed_retryable" if result.error.retryable else "failed_terminal"

        if candidate is not None and audit_result is not None:
            review = self.worker.store.record_candidate_review(
                candidate["id"], run_result.run_id, audit_result.model_dump(mode="json"),
            )
        return OrchestrationResult(
            status=status,
            final_run_id=run_result.run_id,
            final_role=AgentRole.AUDIT,
            summary=result.summary,
            error=result.error,
            feedback_cycles=0,
            consumer_result=consumer_result,
            audit_result=audit_result,
            candidate_id=candidate["id"] if candidate else 0,
            review_id=review["id"] if review else 0,
        )


class ScriptedAgentOrchestrator:
    def __init__(self, *results: OrchestrationResult) -> None:
        self.results = list(results)
        self.calls = []

    def persisted_terminal_result(self, task) -> OrchestrationResult | None:
        return None

    def process(self, task, context, *, refresh_context) -> OrchestrationResult:
        self.calls.append((task, context))
        return self.results.pop(0)


def _record_send_receipt(store, run_id: int, receipt: str, *, owner: str) -> None:
    """Record the provider answer that makes a completed run's send real."""
    store.append_agent_run_event(
        run_id,
        {
            "type": "item.completed",
            "item": {
                "type": "command_execution",
                "id": f"call-{receipt}",
                "exit_code": 0,
                "output": json.dumps({"result": {"openTaskId": receipt}}),
            },
        },
        owner=owner,
    )


def _persist_approved_worker_candidate(
    store: AutoReplyStore, *, action: dict[str, object], summary: str = "reviewed",
    task=None,
):
    """Create the current persisted Consumer → Audit binding used by worker projections."""
    if task is None:
        store.enqueue_reply_task(
            conversation_id="cid-1", conversation_title="Group", single_chat=False,
            trigger_message_id="trigger-1", trigger_create_time="2026-10-04 01:00:00",
            trigger_sender="Derek", trigger_text="Please act",
        )
        task = store.claim_reply_tasks(limit=1)[0]
    consumer = ConsumerAgentResult.model_validate({
        "outcome": "proposal", "summary": summary,
        "proposal": {"objective": summary, "actions": [action],
                     "sourced_facts": [], "authored_judgment": "Current verified facts"},
        "risk": "low", "confidence": 1.0, "rule_coverage": 1.0,
        "information_completeness": 1.0,
        "error": {"code": "", "retryable": False, "authorization_required": False},
    })
    consumer_run = store.claim_agent_run(
        task.id, task.execution_generation, role=AgentRole.CONSUMER,
        proposal_revision=0, turn_attempt=0, parent_agent_run_id=None,
        operation_id="", owner="consumer",
    ).run
    store.complete_agent_run(consumer_run.id, consumer.model_dump(mode="json"), owner="consumer")
    candidate = store.persist_review_candidate(task, consumer_run, consumer.model_dump(mode="json"))
    audit = AuditAgentResult.model_validate({
        "outcome": "approve", "summary": summary, "proposal_revision": 0,
        "candidate_digest": candidate["candidate_digest"], "feedback": None,
        "risk": "low", "confidence": 1.0, "rule_coverage": 1.0,
        "information_completeness": 1.0,
        "error": {"code": "", "retryable": False, "authorization_required": False},
    })
    audit_run = store.claim_agent_run(
        task.id, task.execution_generation, role=AgentRole.AUDIT,
        proposal_revision=0, turn_attempt=0, parent_agent_run_id=consumer_run.id,
        operation_id="review-1", owner="audit",
    ).run
    store.complete_agent_run(audit_run.id, audit.model_dump(mode="json"), owner="audit")
    review = store.record_candidate_review(candidate["id"], audit_run.id, audit.model_dump(mode="json"))
    return task, candidate, review, consumer, audit, audit_run


@pytest.mark.parametrize(
    ("operation", "target", "payload", "provider_result", "expected_body"),
    [
        ("send_group_message", {"conversation_id": "cid-1"},
         {"content": "来自 proposal 的回复"}, {"openConversationId": "cid-1", "openMessageId": "msg-2"},
         "来自 proposal 的回复"),
        ("send_group_message", {"conversation_id": "cid-1"},
         {"content": "来自 proposal 的群回复"}, {"message_id": "msg-2", "conversation_id": "cid-1"},
         "来自 proposal 的群回复"),
        ("reply_to_message", {"conversation_id": "cid-1", "message_id": "trigger-1"},
         {"reply_text": "引用回复正文"}, {"sent_message_id": "sent-message"}, "引用回复正文"),
        ("reply_to_message", {"conversation_id": "cid-1", "message_id": "trigger-1"},
         {"reply_text": "另一条引用回复"}, {"message_id": "sent-message"}, "另一条引用回复"),
    ],
)
def test_canonical_reviewed_delivery_projects_exact_message_body(
    tmp_path, operation, target, payload, provider_result, expected_body,
):
    from app.system_executor import ActionOutcome, SystemExecutor

    store = AutoReplyStore(tmp_path / "canonical-delivery.sqlite3")
    action = {"description": "Send exact message", "action_identity": "send-result",
              "capability": "dingtalk-chat", "operation": operation,
              "target": target, "payload": payload}
    task, candidate, review, _consumer, _audit, _audit_run = _persist_approved_worker_candidate(
        store, action=action,
    )

    class VerifiedSend:
        def dispatch(self, reviewed_action, *, action_key, candidate):
            return ActionOutcome("verified", provider_result)

        def reconcile(self, reviewed_action, *, action_key, candidate):
            raise AssertionError("fresh action must dispatch once")

    execution = SystemExecutor(store, {("dingtalk-chat", operation): VerifiedSend()},
                               owner="test-executor").execute(task, candidate["id"], review["id"])
    assert execution.outcome == "executed"
    sent = store.get_sent_reply("cid-1", "trigger-1")
    assert sent is not None
    assert sent.reply_text == expected_body
    ledger = store.get_candidate_external_action(sent.external_action_key)
    assert ledger["action_identity"] == "send-result"
    assert json.loads(ledger["provider_result_json"]) == provider_result
    assert store.count_sent_replies() == 1


def explicit_agent_result(
    outcome: ScriptOutcome,
    summary: str,
    *,
    code: str = "",
    retryable: bool = False,
    authorization_required: bool = False,
    typed_decision: bool = True,
) -> ScriptResult:
    return ScriptResult(
        outcome=outcome,
        summary=summary,
        error=AgentError(
            code=code,
            retryable=retryable,
            authorization_required=authorization_required,
        ),
        typed_decision=typed_decision,
    )


def effect_events(
    call_id: str,
    result: dict[str, object],
) -> tuple[dict[str, object], dict[str, object]]:
    started = {
        "type": "item.started",
        "item": {
            "id": call_id,
            "type": "mcp_tool_call",
            "metadata": {"effect": "effectful"},
        },
    }
    return started, {**started, "type": "item.completed", "result": result}


def _native_script_events(tmp_path, monkeypatch, session_id, events):
    from app import native_trajectory

    path = tmp_path / "scripted-native.jsonl"
    records = []
    for event in events:
        item = dict(event["item"])
        if item["type"] == "mcp_tool_call":
            item.update(type="McpToolCall", server="fixture", tool="scripted_effect", arguments={})
        else:
            assert item["type"] == "command_execution"
            item["type"] = "CommandExecution"
        if "result" in event:
            item["result"] = event["result"]
        records.append({"type": "event_msg", "payload": {
            "type": event["type"].replace(".", "_"), "item": item,
        }})
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    monkeypatch.setattr(native_trajectory, "find_codex_session_path",
                        lambda selected, **_kwargs: path if selected == session_id else None)


def agent_runner(worker: DingTalkAutoReplyWorker) -> FakeAgentResultRunner:
    runner = worker._test_agent_runner
    assert isinstance(runner, FakeAgentResultRunner)
    return runner


def agent_prompt(worker: DingTalkAutoReplyWorker) -> str:
    return agent_runner(worker).calls[0][2].render()


def _prompt_json_section(prompt: str, title: str):
    section = prompt.split(f"\n{title}\n", 1)[1]
    return json.JSONDecoder().raw_decode(section)[0]


def script_no_action(worker: DingTalkAutoReplyWorker, *, count: int = 1) -> None:
    runner = agent_runner(worker)
    for index in range(count):
        runner.scripts.append(
            (
                explicit_agent_result(
                    ScriptOutcome.NO_ACTION,
                    "测试明确指定无需外部动作。",
                ),
                (),
                f"worker-test-session-{len(runner.scripts) + index + 1}",
            )
        )


def assert_calendar_agent_contract(
    worker: DingTalkAutoReplyWorker,
    dws: "FakeDws",
) -> str:
    context = agent_runner(worker).calls[0][2]
    calendar_materials = [
        material
        for material in context.materials
        if material.kind == "dingtalk_calendar"
    ]
    assert calendar_materials
    assert all(material.read_commands for material in calendar_materials)
    assert all(
        command.startswith("dws calendar event ")
        for material in calendar_materials
        for command in material.read_commands
    )
    assert dws.calendar_event_detail_calls == []
    assert dws.calendar_responses == []
    return context.render()


def script_agent_result(
    worker: DingTalkAutoReplyWorker,
    result: ScriptResult,
    *,
    events: tuple[dict[str, object], ...] = (),
    receipts: tuple[tuple[str, str, str], ...] = (),
    session_id: str = "worker-test-session-explicit",
) -> FakeAgentResultRunner:
    runner = FakeAgentResultRunner(
        worker.store,
        [(result, events, session_id, receipts)],
    )
    worker._test_agent_runner = runner
    return runner


def execution_receipt(
    operation_id: str = "worker-write",
    command_path: str = "chat message send",
    command_digest: str = "a" * 64,
) -> tuple[str, str, str]:
    return (
        operation_id,
        command_path,
        command_digest,
    )


def script_completed_result(
    worker: DingTalkAutoReplyWorker,
    summary: str = "Agent completed and verified the requested action.",
    *,
    operation_id: str = "worker-write",
) -> FakeAgentResultRunner:
    del operation_id
    return script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.COMPLETED,
            summary,
        ),
    )


def script_calendar_result(
    worker: DingTalkAutoReplyWorker,
    outcome: ScriptOutcome,
    scenario: str,
) -> FakeAgentResultRunner:
    if outcome is ScriptOutcome.COMPLETED:
        return script_completed_result(
            worker,
            summary=scenario,
            operation_id="calendar-action",
        )
    # A needs_human result is a typed decision and must not carry an error
    # code (only authorization_required may); an error code makes it invalid
    # and the task ends failed. A technical calendar failure is scripted as
    # ScriptOutcome.FAILED by the test itself.
    return script_agent_result(
        worker,
        explicit_agent_result(outcome, scenario),
    )


def fixed_channel_gates(
    dingtalk: ChannelGateState = ChannelGateState.READY,
    lark: ChannelGateState = ChannelGateState.READY,
) -> dict[str, FixedGate]:
    return {
        "dingtalk": FixedGate("dingtalk", dingtalk),
        "lark": FixedGate("lark", lark),
    }


def fixed_worker_now() -> datetime:
    return datetime(2026, 5, 13, 10, 0, 0, tzinfo=ZoneInfo("America/Los_Angeles"))


def test_worker_recovery_runtime_config_reads_environment(monkeypatch):
    monkeypatch.setenv("FAST_PATH_UNREAD_BACKOFF", "2m")
    monkeypatch.setenv("SINGLE_CHAT_READ_RECOVERY_WINDOW", "6h")
    monkeypatch.setenv("SINGLE_CHAT_READ_RECOVERY_LIMIT", "11")

    importlib.reload(worker_module)

    # Both the interval setting and the state key it drove are gone: the
    # hourly recovery is a scheduled service command whose run history is
    # the record of when it last ran.
    assert not hasattr(worker_module, "MESSAGE_RECOVERY_INTERVAL")
    assert not hasattr(worker_module, "MESSAGE_RECOVERY_CHECKED_AT_STATE_KEY")
    assert worker_module.FAST_PATH_UNREAD_BACKOFF == timedelta(minutes=2)
    assert worker_module.SINGLE_CHAT_READ_RECOVERY_WINDOW == timedelta(hours=6)
    assert worker_module.SINGLE_CHAT_READ_RECOVERY_LIMIT == 11
    for name in (
        "FAST_PATH_UNREAD_BACKOFF",
        "SINGLE_CHAT_READ_RECOVERY_WINDOW",
        "SINGLE_CHAT_READ_RECOVERY_LIMIT",
    ):
        monkeypatch.delenv(name)
    monkeypatch.setenv("FAST_PATH_UNREAD_BACKOFF", "0s")
    importlib.reload(worker_module)


class FakeDws:
    def __init__(
        self,
        conversations: list[DingTalkConversation],
        messages: dict[str, list[DingTalkMessage]],
        unread_messages: dict[str, list[DingTalkMessage]] | None = None,
        read_errors: dict[str, Exception] | None = None,
        unread_errors: dict[str, Exception] | None = None,
        list_error: Exception | None = None,
        mentioned_error: Exception | None = None,
        send_error: Exception | None = None,
        ding_error: Exception | None = None,
        current_user_error: Exception | None = None,
        send_result: dict | None = None,
        client_cids: dict[str, str] | None = None,
    ):
        self.conversations = conversations
        self.messages = self._messages_by_conversation(messages)
        self.unread_messages = self._messages_by_conversation(
            unread_messages or messages
        )
        self.read_errors = read_errors or {}
        self.unread_errors = unread_errors or {}
        self.list_error = list_error
        self.mentioned_error = mentioned_error
        self.send_error = send_error
        self.ding_error = ding_error
        self.text_emotion_error: Exception | None = None
        self.current_user_error = current_user_error
        self.send_result = send_result
        self.docs: dict[str, dict] = {}
        self.doc_infos: dict[str, dict] = {}
        self.aitable_bases: dict[str, dict] = {}
        self.aitable_tables: dict[tuple[str, tuple[str, ...]], dict] = {}
        self.aitable_records: dict[tuple[str, str], dict] = {}
        self.document_search_results: dict[str, list[DwsDocumentSearchResult]] = {}
        self.download_docs: dict[str, dict | Exception] = {}
        self.drive_file_downloads: dict[str, bytes | Exception] = {}
        self.resource_download_urls: dict[
            tuple[str, str, str, str],
            dict | Exception,
        ] = {}
        self.robot_message_file_downloads: dict[str, dict | Exception] = {}
        self.doc_info_calls: list[str] = []
        self.read_doc_calls: list[str] = []
        self.get_aitable_base_calls: list[str] = []
        self.get_aitable_tables_calls: list[tuple[str, tuple[str, ...] | None]] = []
        self.query_aitable_record_calls: list[tuple[str, str, int]] = []
        self.search_document_calls: list[tuple[str, int]] = []
        self.download_doc_calls: list[str] = []
        self.drive_file_download_calls: list[tuple[str, str, str]] = []
        self.resource_download_url_calls: list[tuple[str, str, str, str]] = []
        self.robot_message_file_download_calls: list[str] = []
        self.sent: list[tuple[str, str]] = []
        self.reply_messages: list[tuple[str, str, str, str]] = []
        self.mail_replies: list[tuple[str, str, str, str]] = []
        self.mail_reply_error: Exception | None = None
        self.created_markdown_docs: list[tuple[str, str]] = []
        self.doc_editor_permissions: list[tuple[str, list[str]]] = []
        self.doc_editor_permission_error: Exception | None = None
        self.send_visible = True
        self.reply_visible = True
        self.message_emojis: list[tuple[str, str, str]] = []
        self.message_text_emotions: list[tuple[str, str, str, str, str, str]] = []
        self.created_text_emotions: list[tuple[str, str, str]] = []
        self.sent_at_users: list[list[str]] = []
        self.direct_user_ids: list[str | None] = []
        self.direct_open_dingtalk_ids: list[str | None] = []
        self.send_attempt_count = 0
        self.dings: list[str] = []
        self.mentioned_messages: dict[str, list[DingTalkMessage]] = {
            conversation_id: [
                message
                for message in messages
                if "@Alex Chen" in message.content
                or "@所有人" in message.content
                or "@All" in message.content
            ]
            for conversation_id, messages in self.unread_messages.items()
        }
        self.broadcast_messages: dict[str, list[DingTalkMessage]] = {
            conversation_id: [
                message
                for message in messages
                if "@所有人" in message.content or "@All" in message.content
            ]
            for conversation_id, messages in self.unread_messages.items()
        }
        self.robot_direct_messages: dict[str, list[DingTalkMessage]] = {}
        self.robot_direct_message_reads = 0
        self.bot_direct_messages: list[tuple[str, str]] = []
        self.user_departments: dict[str, set[str]] = {}
        self.user_profiles: dict[str, DwsUserProfile] = {}
        self.user_profile_calls: list[str] = []
        self.recent_message_reads: list[str] = []
        self.unread_message_reads: list[str] = []
        self.messages_by_id_reads: list[list[str]] = []
        self.hr_users: set[str] = set()
        self.hr_user_calls: list[str] = []
        self.manager_chains: dict[str, list[str]] = {}
        self.manager_chain_calls: list[tuple[str, str]] = []
        self.user_department_calls: list[str] = []
        self.resolved_senders: dict[str, str] = {}
        self.current_user_id = "principal-user-1"
        self.current_user_checks: list[str] = []
        self.calendar_invites: dict[str, DwsCalendarEvent | None] = {}
        self.calendar_events: dict[str, list[DwsCalendarEvent]] = {}
        self.calendar_event_details: dict[str, DwsCalendarEvent | None] = {}
        self.calendar_event_detail_calls: list[str] = []
        self.calendar_responses: list[tuple[str, str]] = []
        self.calendar_response_error: Exception | None = None
        self.calendar_response_updates_details = True
        self.minutes_permission_requests: dict[
            str, DwsMinutesPermissionRequest | None
        ] = {}
        self.added_minutes_permissions: list[DwsMinutesPermissionRequest] = []
        self.minutes_infos: dict[str, dict | Exception] = {}
        self.minutes_summaries: dict[str, dict] = {}
        self.minutes_todos: dict[str, dict] = {}
        self.minutes_transcriptions: dict[str, dict] = {}
        self.minutes_info_calls: list[str] = []
        self.minutes_summary_calls: list[str] = []
        self.minutes_todo_calls: list[str] = []
        self.minutes_transcription_calls: list[tuple[str, str]] = []
        self.doc_comments: list[tuple[str, str]] = []
        self.doc_comment_result: dict = {"result": {"commentKey": "comment-1"}}
        self.doc_comment_error: Exception | None = None
        self.oa_approval_actions: list[tuple[str, str, str, str]] = []
        self.oa_approval_action_result: dict = {"errcode": 0, "errmsg": "ok"}
        self.oa_approval_action_error: Exception | None = None
        self.oa_approval_comments: list[tuple[str, str]] = []
        self.oa_approval_comment_result: dict = {"errcode": 0, "errmsg": "ok"}
        self.oa_approval_comment_error: Exception | None = None
        self.pending_oa_approvals: list[DwsOaApprovalCandidate] = []
        self.oa_approval_details: dict[str, dict | Exception] = {}
        self.oa_approval_records: dict[str, dict | Exception] = {}
        self.oa_approval_tasks: dict[str, dict | Exception] = {
            "proc-1": {
                "result": {
                    "tasks": [
                        {
                            "taskId": "task-1",
                            "status": "RUNNING",
                            "userId": "principal-user-1",
                        }
                    ]
                }
            }
        }
        self.openapi_oa_details: dict[str, dict | Exception] = {
            "proc-1": {
                "process_instance": {
                    "originator_userid": "applicant-user-1",
                    "tasks": [
                        {
                            "taskid": "task-1",
                            "task_status": "RUNNING",
                            "userid": "principal-user-1",
                        }
                    ],
                }
            }
        }
        self.oa_attachment_downloads: dict[tuple[str, str], bytes | Exception] = {}
        self.download_oa_attachment_calls: list[tuple[str, str]] = []
        self.upgrade_check_response: dict = {"needs_upgrade": False}
        self.upgrade_error: Exception | None = None
        self.upgrade_check_error: Exception | None = None
        self.upgrade_install_error: Exception | None = None
        self.upgrade_check_calls = 0
        self.upgrade_calls = 0
        self.list_unread_calls = 0
        self.auth_status_response: dict = {
            "authenticated": True,
            "token_valid": True,
            "refresh_token_valid": True,
        }
        self.auth_status_error: Exception | None = None
        self.auth_status_calls = 0
        self.auth_login_processes: list[FakeAuthLoginProcess] = [FakeAuthLoginProcess()]
        self.auth_login_starts = 0
        self.pat_authorization_processes: list[FakeAuthLoginProcess] = [
            FakeAuthLoginProcess(pid=2234)
        ]
        self.pat_authorization_scopes: list[list[str]] = []
        self.client_cids = client_cids or {}
        self.client_cid_calls: list[str] = []

    @staticmethod
    def _messages_by_conversation(
        messages: dict[str, list[DingTalkMessage]],
    ) -> dict[str, list[DingTalkMessage]]:
        return {
            conversation_id: [
                message.model_copy(update={"open_conversation_id": conversation_id})
                for message in conversation_messages
            ]
            for conversation_id, conversation_messages in messages.items()
        }

    def list_unread_conversations(self, count: int) -> list[DingTalkConversation]:
        self.list_unread_calls += 1
        assert count == 50
        if self.list_error:
            raise self.list_error
        return self.conversations

    def auth_status(self) -> dict:
        self.auth_status_calls += 1
        if self.auth_status_error:
            raise self.auth_status_error
        return self.auth_status_response

    def check_upgrade(self) -> dict:
        self.upgrade_check_calls += 1
        error = self.upgrade_check_error or self.upgrade_error
        if error:
            raise error
        return self.upgrade_check_response

    def upgrade(self) -> str:
        self.upgrade_calls += 1
        error = self.upgrade_install_error or self.upgrade_error
        if error:
            raise error
        return "upgraded"

    def start_auth_login(self) -> FakeAuthLoginProcess:
        self.auth_login_starts += 1
        return self.auth_login_processes.pop(0)

    def start_pat_authorization(self, scopes: list[str]) -> FakeAuthLoginProcess:
        self.pat_authorization_scopes.append(list(scopes))
        return self.pat_authorization_processes.pop(0)

    def get_current_user_id(self) -> str:
        return self.current_user_id

    def search_department_ids(self, query: str) -> set[str]:
        del query
        return {"hr-dept"}

    def client_conversation_id(self, open_conversation_id: str) -> str:
        self.client_cid_calls.append(open_conversation_id)
        return self.client_cids.get(open_conversation_id, "")

    def list_department_member_profiles(
        self, department_ids: list[str]
    ) -> list[DwsUserProfile]:
        del department_ids
        return [
            profile
            for profile in self.user_profiles.values()
            if "hr-dept" in profile.department_ids
        ]

    def get_user_profiles(self, user_ids: list[str]) -> list[DwsUserProfile]:
        return [
            self.user_profiles.get(
                user_id,
                DwsUserProfile(
                    user_id=user_id,
                    name=user_id,
                    department_ids={"dept-1"},
                ),
            )
            for user_id in user_ids
        ]

    def read_recent_messages(
        self, conversation: DingTalkConversation
    ) -> list[DingTalkMessage]:
        self.recent_message_reads.append(conversation.open_conversation_id)
        if conversation.open_conversation_id in self.read_errors:
            raise self.read_errors[conversation.open_conversation_id]
        return self.messages.get(conversation.open_conversation_id, [])

    def read_unread_messages(
        self, conversation: DingTalkConversation
    ) -> list[DingTalkMessage]:
        self.unread_message_reads.append(conversation.open_conversation_id)
        if conversation.open_conversation_id in self.unread_errors:
            raise self.unread_errors[conversation.open_conversation_id]
        return self.unread_messages.get(conversation.open_conversation_id, [])

    def list_messages_by_ids(self, message_ids: list[str]) -> list[DingTalkMessage]:
        self.messages_by_id_reads.append(list(message_ids))
        wanted = set(message_ids)
        seen: set[str] = set()
        result: list[DingTalkMessage] = []
        sources = (
            self.messages,
            self.unread_messages,
            self.mentioned_messages,
            self.broadcast_messages,
            self.robot_direct_messages,
        )
        for source in sources:
            for messages in source.values():
                for message in messages:
                    if (
                        message.open_message_id in wanted
                        and message.open_message_id not in seen
                    ):
                        result.append(message)
                        seen.add(message.open_message_id)
        return [
            message
            for message_id in message_ids
            for message in result
            if message.open_message_id == message_id
        ]

    def read_mentioned_messages(
        self,
        conversation: DingTalkConversation | None = None,
        limit: int = 50,
        cursor: str = "0",
        lookback_hours: int = 24,
    ) -> list[DingTalkMessage]:
        if self.mentioned_error:
            raise self.mentioned_error
        if conversation is None:
            return [
                message
                for messages in self.mentioned_messages.values()
                for message in messages
            ]
        return self.mentioned_messages.get(conversation.open_conversation_id, [])

    def read_broadcast_messages(
        self,
        aliases: tuple[str, ...],
        limit: int = 100,
        lookback_hours: int = 24,
    ) -> list[DingTalkMessage]:
        del aliases, limit, lookback_hours
        return [
            message
            for messages in self.broadcast_messages.values()
            for message in messages
        ]

    def read_robot_direct_messages(
        self,
        *,
        lookback_minutes: int = 30,
        limit: int = 100,
    ) -> list[DingTalkMessage]:
        del lookback_minutes, limit
        self.robot_direct_message_reads += 1
        return [
            message
            for messages in self.robot_direct_messages.values()
            for message in messages
        ]

    def read_doc(self, node: str) -> dict:
        self.read_doc_calls.append(node)
        if node not in self.docs:
            raise DwsError(f"doc not found: {node}")
        return self.docs[node]

    def doc_info(self, node: str) -> dict:
        self.doc_info_calls.append(node)
        if node in self.doc_infos:
            result = self.doc_infos[node]
            if isinstance(result, DwsError):
                raise result
            return result
        if node in self.docs:
            return {
                "contentType": "ALIDOC",
                "extension": "adoc",
                "name": self.docs[node].get("title", "钉钉文档"),
                "nodeId": node.rsplit("/", 1)[-1],
            }
        raise DwsError(f"doc info not found: {node}")

    def get_aitable_base(self, base_id: str) -> dict:
        self.get_aitable_base_calls.append(base_id)
        if base_id not in self.aitable_bases:
            raise DwsError(f"aitable base not found: {base_id}")
        return self.aitable_bases[base_id]

    def get_aitable_tables(
        self, base_id: str, table_ids: list[str] | None = None
    ) -> dict:
        key = (base_id, tuple(table_ids or ()))
        self.get_aitable_tables_calls.append(
            (base_id, tuple(table_ids) if table_ids else None)
        )
        if key not in self.aitable_tables:
            raise DwsError(f"aitable table not found: {base_id}")
        return self.aitable_tables[key]

    def query_aitable_records(
        self, base_id: str, table_id: str, limit: int = 10
    ) -> dict:
        self.query_aitable_record_calls.append((base_id, table_id, limit))
        return self.aitable_records.get((base_id, table_id), {"data": {"records": []}})

    def search_documents(
        self, query: str, page_size: int = 5
    ) -> list[DwsDocumentSearchResult]:
        self.search_document_calls.append((query, page_size))
        return self.document_search_results.get(query, [])

    def download_doc(self, node: str) -> dict:
        self.download_doc_calls.append(node)
        result = self.download_docs.get(node)
        if isinstance(result, Exception):
            raise result
        return result or {}

    def download_drive_file(
        self,
        node: str,
        *,
        file_name: str = "download",
        space_id: str = "",
    ) -> bytes:
        self.drive_file_download_calls.append((node, file_name, space_id))
        result = self.drive_file_downloads.get(node)
        if isinstance(result, Exception):
            raise result
        return result or b""

    def get_resource_download_url(
        self,
        open_conversation_id: str,
        open_message_id: str,
        resource_id: str,
        resource_type: str,
    ) -> dict:
        key = (
            open_conversation_id,
            open_message_id,
            resource_id,
            resource_type,
        )
        self.resource_download_url_calls.append(key)
        result = self.resource_download_urls.get(key)
        if isinstance(result, Exception):
            raise result
        return result or {}

    def download_robot_message_file(self, download_code: str) -> dict:
        self.robot_message_file_download_calls.append(download_code)
        result = self.robot_message_file_downloads.get(download_code)
        if isinstance(result, Exception):
            raise result
        return result or {}

    def send_message(
        self,
        conversation_id: str | None,
        text: str,
        at_users: list[str] | None = None,
        at_open_dingtalk_ids: list[str] | None = None,
        at_open_dingtalk_names: list[str] | None = None,
        user_id: str | None = None,
        open_dingtalk_id: str | None = None,
    ) -> None:
        del at_open_dingtalk_names
        self.send_attempt_count += 1
        if self.send_error:
            raise self.send_error
        self.sent.append((conversation_id or "", text))
        self.sent_at_users.append(at_users or [])
        self.direct_user_ids.append(user_id)
        self.direct_open_dingtalk_ids.append(open_dingtalk_id)
        if conversation_id and self.send_visible:
            self._append_visible_message(conversation_id, text)
        return self.send_result

    def reply_message(
        self,
        conversation_id: str,
        ref_message_id: str,
        ref_sender_open_dingtalk_id: str,
        text: str,
        at_users: list[str] | None = None,
        at_open_dingtalk_ids: list[str] | None = None,
        at_open_dingtalk_names: list[str] | None = None,
    ) -> None:
        del at_open_dingtalk_names
        self.send_attempt_count += 1
        if self.send_error:
            raise self.send_error
        self.reply_messages.append(
            (conversation_id, ref_message_id, ref_sender_open_dingtalk_id, text)
        )
        self.sent.append((conversation_id, text))
        self.sent_at_users.append(at_users or [])
        self.direct_user_ids.append(None)
        self.direct_open_dingtalk_ids.append(None)
        if self.reply_visible:
            self._append_visible_message(conversation_id, text)
        return self.send_result

    def create_markdown_doc(self, name: str, content: str) -> dict:
        self.created_markdown_docs.append((name, content))
        index = len(self.created_markdown_docs)
        return {
            "result": {
                "nodeId": f"doc-{index}",
                "url": f"https://alidocs.dingtalk.com/i/nodes/doc-{index}",
                "name": name,
            }
        }

    def reply_mail(
        self, mailbox: str, message_id: str, subject: str, content: str
    ) -> dict:
        if self.mail_reply_error:
            raise self.mail_reply_error
        self.mail_replies.append((mailbox, message_id, subject, content))
        return {"success": True, "messageId": "reply-mail-1"}

    def build_mail_reply_command(
        self, *, mailbox: str, message_id: str, subject: str, content: str
    ) -> list[str]:
        return [
            "dws",
            "mail",
            "message",
            "reply",
            "--from",
            mailbox,
            "--id",
            message_id,
            "--subject",
            subject,
            "--content",
            content,
            "--format",
            "json",
            "--yes",
        ]

    def add_doc_editor_permission(self, node: str, user_ids: list[str]) -> dict:
        if self.doc_editor_permission_error:
            raise self.doc_editor_permission_error
        self.doc_editor_permissions.append((node, user_ids))
        return {"success": True, "nodeId": node, "userIds": user_ids}

    def _append_visible_message(self, conversation_id: str, text: str) -> None:
        visible = DingTalkMessage(
            open_conversation_id=conversation_id,
            open_message_id=f"sent-{len(self.sent)}",
            conversation_title="CEO-2 管理群",
            single_chat=False,
            sender_name="磊哥",
            sender_open_dingtalk_id="principal-open-1",
            create_time="2026-05-13 18:00:00",
            content=text,
        )
        self.messages.setdefault(conversation_id, []).insert(0, visible)

    def send_reply_to_trigger(
        self,
        conversation,
        trigger,
        text: str,
        at_users: list[str] | None = None,
        at_open_dingtalk_ids: list[str] | None = None,
        at_open_dingtalk_names: list[str] | None = None,
    ) -> None:
        return self.reply_message(
            conversation.open_conversation_id,
            trigger.open_message_id,
            trigger.sender_open_dingtalk_id,
            text,
            at_users=at_users,
            at_open_dingtalk_ids=at_open_dingtalk_ids,
            at_open_dingtalk_names=at_open_dingtalk_names,
        )

    def send_direct_message_by_bot(self, user_id: str, text: str) -> dict:
        self.send_attempt_count += 1
        if self.send_error:
            raise self.send_error
        self.bot_direct_messages.append((user_id, text))
        self.sent.append(("", text))
        self.sent_at_users.append([])
        self.direct_user_ids.append(user_id)
        self.direct_open_dingtalk_ids.append(None)
        return self.send_result or {"success": True}

    def add_message_emoji(
        self,
        conversation_id: str,
        message_id: str,
        emoji: str,
    ) -> dict:
        self.message_emojis.append((conversation_id, message_id, emoji))
        return {"success": True}

    def add_message_text_emotion(
        self,
        conversation_id: str,
        message_id: str,
        *,
        text: str,
        emotion_id: str,
        emotion_name: str,
        background_id: str,
    ) -> dict:
        if self.text_emotion_error:
            raise self.text_emotion_error
        self.message_text_emotions.append(
            (conversation_id, message_id, text, emotion_id, emotion_name, background_id)
        )
        return {"success": True}

    def create_message_text_emotion(
        self,
        *,
        text: str,
        emotion_name: str,
        background_id: str = "",
    ) -> dict:
        if self.text_emotion_error:
            raise self.text_emotion_error
        self.created_text_emotions.append((text, emotion_name, background_id))
        return {
            "success": True,
            "result": {
                "emotionId": f"created-{len(self.created_text_emotions)}",
                "backgroundId": "created-bg",
            },
        }

    def remove_message_text_emotion(self, conversation_id, message_id, **template):
        if self.text_emotion_error:
            raise self.text_emotion_error
        self.message_text_emotions.remove((conversation_id, message_id,
            template["text"], template["emotion_id"], template["emotion_name"],
            template["background_id"]))
        return {"success": True}

    def ding_self(self, text: str) -> None:
        if self.ding_error:
            raise self.ding_error
        self.dings.append(text)

    def resolve_message_sender(self, message: DingTalkMessage) -> str:
        if message.sender_user_id:
            return message.sender_user_id
        if message.sender_open_dingtalk_id in self.resolved_senders:
            return self.resolved_senders[message.sender_open_dingtalk_id]
        raise RuntimeError("sender not resolved")

    def get_user_profile(self, user_id: str) -> DwsUserProfile:
        self.user_profile_calls.append(user_id)
        if user_id not in self.user_profiles:
            raise DwsError(f"user profile not found: {user_id}")
        return self.user_profiles[user_id]

    def is_hr_user(self, user_id: str) -> bool:
        self.hr_user_calls.append(user_id)
        return user_id in self.hr_users

    def user_in_manager_chain(self, manager_user_id: str, subject_user_id: str) -> bool:
        self.manager_chain_calls.append((manager_user_id, subject_user_id))
        return manager_user_id in self.manager_chains.get(subject_user_id, [])

    def get_user_department_ids(self, user_id: str) -> set[str]:
        self.user_department_calls.append(user_id)
        if user_id not in self.user_departments:
            raise RuntimeError("department not resolved")
        return self.user_departments[user_id]

    def is_current_user_message(self, message: DingTalkMessage) -> bool:
        self.current_user_checks.append(message.sender_name)
        if self.current_user_error:
            raise self.current_user_error
        return message.sender_user_id == self.current_user_id

    def calendar_invite_from_message(
        self, message: DingTalkMessage
    ) -> DwsCalendarEvent | None:
        if message.raw_payload:
            event = DwsClient._find_calendar_event_in_payload(message.raw_payload)
            if event is not None:
                return event
        return self.calendar_invites.get(message.open_message_id)

    def list_calendar_events(self, start: str, end: str) -> list[DwsCalendarEvent]:
        return self.calendar_events.get(f"{start}|{end}", [])

    def get_calendar_event(self, event_id: str) -> DwsCalendarEvent | None:
        self.calendar_event_detail_calls.append(event_id)
        return self.calendar_event_details.get(event_id)

    def respond_calendar_event(self, event_id: str, response_status: str) -> dict:
        self.calendar_responses.append((event_id, response_status))
        if self.calendar_response_error:
            raise self.calendar_response_error
        if self.calendar_response_updates_details:
            existing = self.calendar_event_details.get(event_id)
            if existing is not None:
                self.calendar_event_details[event_id] = existing.model_copy(
                    update={"self_response_status": response_status}
                )
        return {"success": True}

    def minutes_permission_request_from_message(
        self, message: DingTalkMessage
    ) -> DwsMinutesPermissionRequest | None:
        return self.minutes_permission_requests.get(message.open_message_id)

    def add_minutes_member_permission(
        self, request: DwsMinutesPermissionRequest
    ) -> dict:
        self.added_minutes_permissions.append(request)
        return {"success": True}

    def get_minutes_info(self, task_uuid: str) -> dict:
        self.minutes_info_calls.append(task_uuid)
        result = self.minutes_infos.get(task_uuid)
        if isinstance(result, Exception):
            raise result
        if result is not None:
            return result
        return self.minutes_infos.get(
            task_uuid,
            {"result": {"taskUuid": task_uuid, "title": "静默会"}},
        )

    def get_minutes_summary(self, task_uuid: str) -> dict:
        self.minutes_summary_calls.append(task_uuid)
        return self.minutes_summaries.get(task_uuid, {"result": {}})

    def get_minutes_todos(self, task_uuid: str) -> dict:
        self.minutes_todo_calls.append(task_uuid)
        return self.minutes_todos.get(task_uuid, {"result": {}})

    def get_minutes_transcription(
        self,
        task_uuid: str,
        *,
        next_token: str = "",
    ) -> dict:
        self.minutes_transcription_calls.append((task_uuid, next_token))
        return self.minutes_transcriptions.get(task_uuid, {"result": {}})

    def create_doc_comment(self, node_id: str, content: str) -> dict:
        self.doc_comments.append((node_id, content))
        if self.doc_comment_error:
            raise self.doc_comment_error
        return self.doc_comment_result

    def execute_oa_approval_action(
        self,
        process_instance_id: str,
        task_id: str,
        action: str,
        remark: str,
    ) -> dict:
        self.oa_approval_actions.append((process_instance_id, task_id, action, remark))
        if self.oa_approval_action_error:
            raise self.oa_approval_action_error
        return self.oa_approval_action_result

    def comment_oa_approval(
        self,
        process_instance_id: str,
        text: str,
    ) -> dict:
        self.oa_approval_comments.append((process_instance_id, text))
        if self.oa_approval_comment_error:
            raise self.oa_approval_comment_error
        return self.oa_approval_comment_result

    def list_pending_oa_approvals(
        self, page: int = 1, size: int = 30
    ) -> list[DwsOaApprovalCandidate]:
        del page, size
        return self.pending_oa_approvals

    def read_oa_approval_detail(self, process_instance_id: str) -> dict:
        payload = self.oa_approval_details.get(
            process_instance_id,
            {"result": {"formValueVOS": [{"details": []}]}},
        )
        if isinstance(payload, Exception):
            raise payload
        return payload

    def read_oa_approval_records(self, process_instance_id: str) -> dict:
        payload = self.oa_approval_records.get(process_instance_id, {})
        if isinstance(payload, Exception):
            raise payload
        return payload

    def read_oa_approval_tasks(self, process_instance_id: str) -> dict:
        payload = self.oa_approval_tasks.get(process_instance_id, {})
        if isinstance(payload, Exception):
            raise payload
        return payload

    def read_oa_process_instance_openapi(self, process_instance_id: str) -> dict:
        payload = self.openapi_oa_details.get(process_instance_id, {})
        if isinstance(payload, Exception):
            raise payload
        return payload

    def download_oa_process_attachment(
        self,
        process_instance_id: str,
        file_id: str,
    ) -> bytes:
        self.download_oa_attachment_calls.append((process_instance_id, file_id))
        payload = self.oa_attachment_downloads.get((process_instance_id, file_id), b"")
        if isinstance(payload, Exception):
            raise payload
        return payload


class FakeCodex:
    def __init__(
        self,
        decision: CodexDecision,
        last_session_id: str | None = None,
        next_session_id: str | None = None,
        audit_tool_events: list[dict[str, str]] | None = None,
        transcript_start_line: int = 0,
        transcript_end_line: int = 0,
        before_decide=None,
    ):
        self.decision = decision
        self.last_session_id = last_session_id
        self.next_session_id = next_session_id
        self.last_audit_tool_events = audit_tool_events or []
        self.last_transcript_start_line = transcript_start_line
        self.last_transcript_end_line = transcript_end_line
        self.before_decide = before_decide
        self.calls: list[tuple[str, str | None, list[Path]]] = []
        self.image_bytes_calls: list[list[bytes]] = []

    def decide(
        self,
        prompt: str,
        session_id: str | None,
        image_paths: list[Path] | None = None,
    ) -> CodexDecision:
        if self.before_decide is not None:
            self.before_decide(prompt, session_id)
        paths = image_paths or []
        self.image_bytes_calls.append([path.read_bytes() for path in paths])
        self.calls.append((prompt, session_id, paths))
        if self.next_session_id is not None:
            self.last_session_id = self.next_session_id
        return self.decision


class FakeEnvelopeCodex:
    def __init__(self, envelope):
        self.envelope = envelope
        self.calls: list[tuple[str, str | None, list[Path]]] = []
        self.last_session_id = "session-envelope"
        self.last_audit_tool_events: list[dict[str, str]] = []
        self.last_transcript_start_line = 0
        self.last_transcript_end_line = 0

    def decide(
        self,
        prompt: str,
        session_id: str | None,
        image_paths: list[Path] | None = None,
    ):
        self.calls.append((prompt, session_id, image_paths or []))
        return self.envelope


class SequencedFakeCodex:
    def __init__(self, decisions: list[CodexDecision]):
        self.decisions = decisions
        self.calls: list[tuple[str, str | None, list[Path]]] = []
        self.last_session_id: str | None = None
        self.last_audit_tool_events: list[dict[str, str]] = []
        self.last_transcript_start_line = 0
        self.last_transcript_end_line = 0

    def decide(
        self,
        prompt: str,
        session_id: str | None,
        image_paths: list[Path] | None = None,
    ) -> CodexDecision:
        self.calls.append((prompt, session_id, image_paths or []))
        self.last_session_id = session_id or self.last_session_id or "session-1"
        return self.decisions[len(self.calls) - 1]


def final_sent(dws: FakeDws) -> list[tuple[str, str]]:
    return [sent for sent in dws.sent if sent[1] != PROCESSING_ACK]


def final_sent_at_users(dws: FakeDws) -> list[list[str]]:
    return [
        at_users
        for sent, at_users in zip(dws.sent, dws.sent_at_users)
        if sent[1] != PROCESSING_ACK
    ]


def final_direct_user_ids(dws: FakeDws) -> list[str | None]:
    return [
        user_id
        for sent, user_id in zip(dws.sent, dws.direct_user_ids)
        if sent[1] != PROCESSING_ACK
    ]


def final_direct_open_dingtalk_ids(dws: FakeDws) -> list[str | None]:
    return [
        open_dingtalk_id
        for sent, open_dingtalk_id in zip(dws.sent, dws.direct_open_dingtalk_ids)
        if sent[1] != PROCESSING_ACK
    ]


def conversation(single_chat: bool = False) -> DingTalkConversation:
    return DingTalkConversation(
        open_conversation_id="cid-1",
        title="Friday",
        single_chat=single_chat,
        unread_point=1,
    )


def message(
    content: str,
    message_id: str = "msg-1",
    single_chat: bool = False,
    quoted_content: str | None = None,
    sender_user_id: str | None = "sender-user-1",
    message_type: str | None = None,
) -> DingTalkMessage:
    return DingTalkMessage(
        open_conversation_id="cid-1",
        open_message_id=message_id,
        conversation_title="Friday",
        single_chat=single_chat,
        sender_name="孙伟",
        sender_open_dingtalk_id="sender-1",
        sender_user_id=sender_user_id,
        message_type=message_type,
        create_time="2026-05-13 18:00:00",
        content=content,
        quoted_message_id="quoted-1" if quoted_content else None,
        quoted_content=quoted_content,
    )


def principal_message(
    content: str,
    message_id: str = "principal-msg-1",
    create_time: str = "2026-05-13 18:00:01",
) -> DingTalkMessage:
    msg = message(
        content=content,
        message_id=message_id,
        sender_user_id="principal-user-1",
    )
    msg.create_time = create_time
    return msg


def make_worker(
    tmp_path: Path,
    dws: FakeDws,
    codex: FakeCodex,
    monkeypatch,
    style_profile: str = "",
    style_records: list[CorpusRecord] | None = None,
    dry_run: bool = False,
    max_task_attempts: int = 3,
    fast_path_unread_backoff: timedelta = timedelta(0),
    channel_gates=None,
    agent_orchestrator=None,
    scripted_runner=None,
) -> DingTalkAutoReplyWorker:
    monkeypatch.setattr("app.worker.send_macos_notification", lambda **_: None)
    monkeypatch.setattr(
        "app.worker.FAST_PATH_UNREAD_BACKOFF",
        fast_path_unread_backoff,
    )
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    store.set_current_user_id("principal-user-1")
    scripted_runner = scripted_runner or FakeAgentResultRunner(store)
    worker = DingTalkAutoReplyWorker(
        store=store,
        dws=dws,
        codex=codex,
        dry_run=dry_run,
        style_profile=style_profile,
        style_records=style_records,
        now_provider=fixed_worker_now,
        max_task_attempts=max_task_attempts,
        channel_gates=channel_gates or fixed_channel_gates(),
        agent_orchestrator=agent_orchestrator,
    )
    worker._test_agent_runner = scripted_runner
    if agent_orchestrator is None:
        worker.agent_orchestrator = FakeAgentOrchestrator(worker)
    return worker


def test_disabled_message_triage_skips_new_dingtalk_task(tmp_path, monkeypatch):
    dws = FakeDws([], {})
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    registry = FeatureRegistry(state_path=tmp_path / "skill-state.json")
    registry.set_enabled("message_triage", False)
    worker.feature_registry = registry

    assert worker._enqueue_reply_task(conversation(), message("请跟进")) is False
    assert worker.store.count_reply_tasks(channel="dingtalk") == 0


def test_automatic_dingtalk_intake_uses_the_native_message_identities(tmp_path, monkeypatch):
    worker = make_worker(tmp_path, FakeDws([], {}), FakeCodex([]), monkeypatch)
    native = conversation(single_chat=True)
    alias = native.model_copy(update={"open_conversation_id": "contact-alias"})
    trigger = message("请核对邮件", single_chat=True)

    assert worker._enqueue_reply_task(native, trigger, replace_pending_single_chat=False)
    assert not worker._enqueue_reply_task(alias, trigger, replace_pending_single_chat=False)
    assert worker.store.count_reply_tasks(channel="dingtalk") == 1
    assert worker.store.get_reply_task_for_message("cid-1", "msg-1") is not None


def test_scheduled_service_trigger_persists_consumer_context_on_new_reply_task(
    tmp_path, monkeypatch
):
    dws = FakeDws([], {})
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    context = ServiceCommandConsumerContext(
        scheduled_task_id=7,
        scheduled_task_run_id=11,
        prompt="使用 $ceo-message-triage 处理真实消息。",
        skill_names=("ceo-message-triage",),
        skill_protocol="TARGETED SKILL PROTOCOL",
    )
    def produce():
        return (
            "queued=1"
            if worker._enqueue_reply_task(conversation(), message("请跟进"))
            else "queued=0"
        )
    # The registry must bind exactly the catalogued commands, so take the
    # names from the catalog instead of a hand-kept copy that drifts (it lost
    # `request-minutes-access`).
    registry = ServiceCommandRegistry(
        {
            option.name: (
                (lambda: unknown_service_result(produce()))
                if option.name == "produce-once"
                else lambda: unknown_service_result("unused")
            )
            for option in SERVICE_COMMAND_OPTIONS
        }
    )

    registry.run("produce-once", consumer_context=context)

    [task] = worker.store.list_reply_tasks(channel="dingtalk")
    payload = json.loads(task.trigger_message_json)
    assert payload["raw_payload"]["scheduled_consumer"] == context.to_payload()


@pytest.mark.parametrize("frozen", [False, True])
def test_worker_restores_finance_oa_scheduled_consumer_snapshot(
    tmp_path, monkeypatch, frozen
):
    from app.agent_cron.commands import ServiceCommandSkillMaterial

    worker = make_worker(tmp_path, FakeDws([], {}), FakeCodex([]), monkeypatch)
    scheduled_consumer = ServiceCommandConsumerContext(
        scheduled_task_id=7,
        scheduled_task_run_id=11,
        prompt=(
            "使用 $dingtalk-oa-approval 与 $stardust-oa-finance-review "
            "审阅真实 DingTalk OA。"
        ),
        skill_names=("dingtalk-oa-approval", "stardust-oa-finance-review"),
        skill_protocol="Read agent_cli.read_task_skill for selected Skills." if frozen else "# Stardust finance OA review",
        skill_protocol_source=(
            "generated_discovery" if frozen else "explicit_custom"
        ),
        skill_materials=tuple(
            ServiceCommandSkillMaterial(name=name, content="FROZEN RULE BODY")
            for name in ("dingtalk-oa-approval", "stardust-oa-finance-review")
        ) if frozen else (),
    )
    trigger = message("请处理财务 OA", message_id="oa-message-1")
    trigger.raw_payload["scheduled_consumer"] = scheduled_consumer.to_payload()
    assert worker.store.enqueue_reply_task(
        conversation_id=trigger.open_conversation_id,
        conversation_title=trigger.conversation_title,
        single_chat=trigger.single_chat,
        trigger_message_id=trigger.open_message_id,
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
        channel="dingtalk",
    )

    [task] = worker.store.peek_reply_tasks(limit=1, channel="dingtalk")
    context = worker._build_agent_task_context(
        conversation=conversation(),
        task=task,
        trigger=trigger,
        context_messages=[trigger],
    )

    assert context.consumer_prompt == scheduled_consumer.role_prompt()
    assert "FROZEN RULE BODY" not in context.consumer_prompt
    if frozen:
        assert "agent_cli.read_task_skill" in context.consumer_prompt
    assert context.skill_protocol_override == scheduled_consumer.skill_protocol
    assert context.skill_protocol_source == scheduled_consumer.skill_protocol_source
    assert context.skill_names == scheduled_consumer.skill_names
    assert "scheduled_consumer" not in context.trigger_raw_payload


@pytest.mark.parametrize("quote_conversation", ["cid-1", "different-conversation", "direct-alias"])
def test_dingtalk_direct_attachment_keeps_native_conversation_identity(
    tmp_path, monkeypatch, quote_conversation,
):
    from app.message_resource_source import message_source_facts

    worker = make_worker(tmp_path, FakeDws([], {}), FakeCodex([]), monkeypatch)
    trigger = message("Review the quoted attachment", single_chat=True, quoted_content="Attachment")
    trigger.raw_payload.update({
        "openConversationId": trigger.open_conversation_id,
        "openMessageId": trigger.open_message_id,
        "quotedMessage": {
            "openConversationId": quote_conversation,
            "openMessageId": trigger.quoted_message_id,
            "resources": [{"resourceId": "attachment", "resourceIdType": "fileId", "resourceType": "file"}],
        },
    })
    assert worker.store.enqueue_reply_task(
        conversation_id="direct-alias", conversation_title=trigger.conversation_title,
        single_chat=True, trigger_message_id=trigger.open_message_id,
        trigger_create_time=trigger.create_time, trigger_sender=trigger.sender_name,
        trigger_text=trigger.content, trigger_message_json=trigger.model_dump_json(),
        channel="dingtalk",
    )
    [task] = worker.store.peek_reply_tasks(limit=1, channel="dingtalk")
    direct = conversation(single_chat=True).model_copy(update={"open_conversation_id": "direct-alias"})
    context = worker._build_agent_task_context(
        conversation=direct, task=task, trigger=trigger, context_messages=[trigger],
    )
    assert context.conversation_id == "direct-alias"
    if quote_conversation != trigger.open_conversation_id:
        with pytest.raises(ValueError, match="message resource identity unavailable"):
            message_source_facts(context)
        return
    _, [attachment] = message_source_facts(context)
    assert attachment.conversation_id == trigger.open_conversation_id
    assert attachment.message_id == trigger.quoted_message_id


def test_dingtalk_file_attachment_keeps_its_native_filename(tmp_path, monkeypatch):
    from app.message_resource_source import message_source_facts

    worker = make_worker(tmp_path, FakeDws([], {}), FakeCodex([]), monkeypatch)
    trigger = message("Review the attached file", single_chat=True)
    trigger.raw_payload.update({
        "openConversationId": trigger.open_conversation_id,
        "openMessageId": trigger.open_message_id,
        "resources": [{
            "resourceId": "attachment", "resourceIdType": "fileId", "resourceType": "file",
            "fileName": "VISION - ZORTEX (SEED)(1).pdf",
        }],
    })
    assert worker.store.enqueue_reply_task(
        conversation_id=trigger.open_conversation_id, conversation_title=trigger.conversation_title,
        single_chat=True, trigger_message_id=trigger.open_message_id,
        trigger_create_time=trigger.create_time, trigger_sender=trigger.sender_name,
        trigger_text=trigger.content, trigger_message_json=trigger.model_dump_json(),
        channel="dingtalk",
    )
    [task] = worker.store.peek_reply_tasks(limit=1, channel="dingtalk")
    context = worker._build_agent_task_context(
        conversation=conversation(single_chat=True), task=task, trigger=trigger, context_messages=[trigger],
    )
    raw, [reference] = message_source_facts(context)
    assert reference.resource_id == "attachment"
    assert raw["resources"] == [{
        "resourceId": "attachment", "resourceIdType": "fileId", "resourceType": "file",
        "fileName": "VISION - ZORTEX (SEED)(1).pdf",
    }]


def test_worker_marks_quote_of_verified_agent_message_as_recovery_context(
    tmp_path, monkeypatch,
):
    from tests.sent_fixtures import historical_sent_delivery

    worker = make_worker(tmp_path, FakeDws([], {}), FakeCodex([]), monkeypatch)
    trigger = message("这是回复", message_id="incoming", quoted_content="Agent 原消息")
    trigger.quoted_message_id = "agent-output-id"
    worker.store.enqueue_reply_task(
        conversation_id=trigger.open_conversation_id,
        conversation_title=trigger.conversation_title,
        single_chat=trigger.single_chat,
        trigger_message_id="earlier-input",
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text="earlier input",
    )
    sent_task = worker.store.claim_reply_tasks(limit=1)[0]
    sent_run = _claim_audit_run(
        worker.store, sent_task.id, sent_task.execution_generation,
        owner="verified-send",
    ).run
    historical_sent_delivery(
        worker.store,
        agent_run_id=sent_run.id,
        external_action_key="verified-agent-message:agent-output-id",
        conversation_id=trigger.open_conversation_id,
        trigger_message_id="earlier-input",
        reply_text="Agent 原消息",
        provider_result={
            "verification": {
                "state": "sent",
                "status_result": {"result": {
                    "openMessageId": "agent-output-id",
                    "sendStatus": "SUCCESS",
                }},
            },
        },
    )
    assert worker.store.enqueue_reply_task(
        conversation_id=trigger.open_conversation_id,
        conversation_title=trigger.conversation_title,
        single_chat=trigger.single_chat,
        trigger_message_id=trigger.open_message_id,
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
        channel="dingtalk",
    )
    [task] = worker.store.peek_reply_tasks(limit=1, channel="dingtalk")

    context = worker._build_agent_task_context(
        conversation=conversation(), task=task, trigger=trigger,
        context_messages=[trigger],
    )

    assert context.trigger_quotes_agent_message is True


def test_disabled_calendar_invite_leaves_new_calendar_task_uncreated(tmp_path, monkeypatch):
    dws = FakeDws([], {})
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    registry = FeatureRegistry(state_path=tmp_path / "skill-state.json")
    registry.set_enabled("calendar_invite", False)
    worker.feature_registry = registry

    assert (
        worker._enqueue_reply_task(
            conversation(), message("[日程] 请确认", message_type="calendar")
        )
        is False
    )
    assert worker.store.count_reply_tasks(channel="dingtalk") == 0


def test_disabled_message_triage_does_not_create_manual_rerun_task(tmp_path, monkeypatch):
    trigger = message("请跟进")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    registry = FeatureRegistry(state_path=tmp_path / "skill-state.json")
    registry.set_enabled("message_triage", False)
    worker.feature_registry = registry
    monkeypatch.setattr(
        worker,
        "_process_queued_task",
        lambda *_args: pytest.fail("disabled rerun must not process a new task"),
    )

    assert worker.rerun_message(conversation(), trigger.open_message_id, force_new_decision=True) == trigger.open_message_id
    assert worker.store.count_reply_tasks(channel="dingtalk") == 0


def test_worker_defaults_to_real_channel_gates(tmp_path, monkeypatch):
    monkeypatch.setattr("app.worker.send_macos_notification", lambda **_: None)
    monkeypatch.setattr(worker_module, "default_channel_gates", default_channel_gates)
    worker = worker_module.DingTalkAutoReplyWorker(
        store=AutoReplyStore(tmp_path / "worker.sqlite3"),
        dws=FakeDws([], {}),
        codex=FakeCodex([]),
    )

    assert isinstance(worker.channel_gates["dingtalk"], DwsChannelGate)
    assert isinstance(worker.channel_gates["lark"], LarkChannelGate)
    assert set(worker.channel_gates) == {"dingtalk", "lark"}


def test_notification_url_includes_attempt_id(tmp_path, monkeypatch):
    dws = FakeDws(
        conversations=[conversation(single_chat=True)],
        messages={},
    )
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)

    url = worker._notification_url(conversation(single_chat=True), attempt_id=123)

    assert url == (
        "http://127.0.0.1:8765/open-attempt?attempt_id=123"
    )


def test_run_once_with_zero_batches_is_noop(tmp_path, monkeypatch):
    dws = FakeDws(
        conversations=[conversation(single_chat=True)],
        messages={},
    )
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)

    worker.run_once(max_batches=0)

    assert dws.upgrade_check_calls == 0
    assert dws.recent_message_reads == []
    assert dws.unread_message_reads == []
    assert worker.store.list_errors() == []


def write_profile_for_consumer_test(tmp_path: Path, monkeypatch) -> str:
    profile = tmp_path / "profiles" / "work_profile.md"
    content = """# Alex Work Profile

## 核心心智模型

### 模型1: 结果闭环高于动作勤奋

**一句话**：不要基于一句话拍板，先看材料是否完整、结果是否可验证。

## 决策启发式

1. **材料不完整时先追问，不拍板**：审批、候选人、客户、方案、PPT、预算缺正文或附件时，不给最终判断。
   - 应用场景：审批、招聘、客户材料、文档 review、最终版确认。
   - 案例：需要本人确认最终版或审批时，分身只 handoff，不代替承诺。

## 表达DNA

- 节奏：先给结论，再给原因和下一步；材料不足时直接收敛到一个追问。

## 诚实边界

- 不替 Alex 做最终人事、审批、财务、法律或客户关键承诺。
- 不声称 Alex 已经做了现实动作。
- 材料不足时不编造结论。
"""
    profile.parent.mkdir(parents=True)
    profile.write_text(content, encoding="utf-8")
    monkeypatch.setenv("CEO_WORK_PROFILE_PATH", str(profile))
    return content


def test_consumer_codex_command_injects_work_profile_content(
    tmp_path: Path, monkeypatch
):
    profile_content = write_profile_for_consumer_test(tmp_path, monkeypatch)

    dws = FakeDws(
        [conversation()],
        {"cid-1": [message("@Alex Chen(明哥) 这个候选人可以推进吗？")]},
    )
    dws.user_departments["sender-user-1"] = {"dept-candidate"}
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    runner = script_agent_result(
        worker,
        # Missing material is an information gap, not a rule decision, so it
        # cannot be a needs_human result carrying an error code; it ends
        # failed (typed result contract, 2026-09-22).
        explicit_agent_result(
            ScriptOutcome.FAILED,
            "缺少岗位要求和候选人简历，需补充材料。",
            code="candidate_material_missing",
        ),
    )

    worker.run_once()

    assert codex.calls == []
    assert len(runner.calls) == 1
    context = runner.calls[0][2]
    assert "这个候选人可以推进吗" in context.trigger_text
    assert profile_content not in context.render()
    assert final_sent(dws) == []
    attempt = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert attempt is not None and attempt.send_status == "failed"


def test_consumer_uses_profile_to_ask_for_missing_candidate_materials(
    tmp_path: Path, monkeypatch
):
    write_profile_for_consumer_test(tmp_path, monkeypatch)


    dws = FakeDws(
        [conversation()],
        {"cid-1": [message("@Alex Chen(明哥) 这个候选人可以推进吗？")]},
    )
    dws.user_departments["sender-user-1"] = {"dept-candidate"}
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    runner = script_agent_result(
        worker,
        # Missing material is an information gap, not a rule decision, so it
        # cannot be a needs_human result carrying an error code; it ends
        # failed (typed result contract, 2026-09-22).
        explicit_agent_result(
            ScriptOutcome.FAILED,
            "缺少岗位要求和候选人简历，需补充材料。",
            code="candidate_material_missing",
        ),
    )

    worker.run_once()

    assert codex.calls == []
    assert len(runner.calls) == 1
    assert "这个候选人可以推进吗" in runner.calls[0][2].trigger_text
    assert final_sent(dws) == []
    attempt = worker.store.get_latest_reply_attempt_for_trigger(
        "cid-1",
        "msg-1",
    )
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "failed"
    assert attempt.send_error == "candidate_material_missing"


def test_group_without_principal_mention_does_not_call_codex_or_send(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws([conversation()], {"cid-1": [message("同步一下进展")]})
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    worker.run_once()

    assert codex.calls == []
    assert final_sent(dws) == []


def test_producer_does_not_call_dws_when_gate_is_not_ready(tmp_path, monkeypatch):
    dws = FakeDws([], {})
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex([]),
        monkeypatch,
        channel_gates={
            "dingtalk": FixedGate("dingtalk", ChannelGateState.NEEDS_LOGIN),
            "lark": FixedGate("lark", ChannelGateState.READY),
        },
    )

    assert worker.produce_once() is None
    assert dws.list_unread_calls == 0
    assert dws.upgrade_check_calls == 0
    assert dws.auth_login_starts == 1


def test_required_channels_for_task_detects_referenced_channel_capabilities(
    tmp_path, monkeypatch
):
    worker = make_worker(tmp_path, FakeDws([], {}), FakeCodex([]), monkeypatch)
    worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=False,
        trigger_message_id="msg-1",
        trigger_create_time="2026-05-13 18:00:00",
        trigger_sender="Derek",
        trigger_text="read the referenced docs",
        trigger_message_json=json.dumps(
            {
                "content": "https://example.feishu.cn/docx/abc",
                "quoted_content": "https://alidocs.dingtalk.com/i/nodes/xyz",
            }
        ),
        channel="custom",
    )
    task = worker.store.peek_reply_tasks(limit=1, channel="custom")[0]

    assert worker.required_channels_for_task(task) == {
        "custom",
        "dingtalk",
        "lark",
    }


def test_required_channels_ignore_channel_urls_in_injected_skill_text(
    tmp_path, monkeypatch
):
    worker = make_worker(tmp_path, FakeDws([], {}), FakeCodex([]), monkeypatch)
    worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Avery",
        single_chat=True,
        trigger_message_id="msg-1",
        trigger_create_time="2026-09-20 19:08:08",
        trigger_sender="Avery",
        trigger_text="先发个实习offer吧",
        trigger_message_json=json.dumps(
            {
                "content": "先发个实习offer吧",
                "scheduled_consumer": {
                    "prompt": "Load dingtalk-chat; examples: https://larkoffice.com/docx/example",
                    "skill_protocol": "Use https://feishu.cn only when the real material requires it.",
                },
            }
        ),
        channel="dingtalk",
    )
    task = worker.store.peek_reply_tasks(limit=1, channel="dingtalk")[0]

    assert worker.required_channels_for_task(task) == {"dingtalk"}


def test_consume_once_waits_for_codex_gate_before_starting_agent_run(
    tmp_path, monkeypatch
):
    dws = FakeDws([], {})
    codex = FakeCodex([])
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        channel_gates={
            "dingtalk": FixedGate("dingtalk", ChannelGateState.READY),
            "lark": FixedGate("lark", ChannelGateState.READY),
            "codex": FixedGate("codex", ChannelGateState.NEEDS_LOGIN),
        },
    )
    trigger = message("请处理审批")
    assert worker.store.enqueue_reply_task(
        conversation_id=trigger.open_conversation_id,
        conversation_title="审批待办",
        single_chat=True,
        trigger_message_id=trigger.open_message_id,
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
        channel="dingtalk",
    )

    assert worker.consume_once(max_tasks=1) == 0
    assert codex.calls == []
    assert worker.store.count_reply_tasks(status="pending") == 1


def test_consume_once_does_not_reclaim_task_claimed_by_peer_before_agent_run(
    tmp_path, monkeypatch
):
    dws = FakeDws([], {})
    codex = FakeCodex([])
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    trigger = message("请处理审批")
    worker.store.enqueue_reply_task(
        conversation_id=trigger.open_conversation_id,
        conversation_title="审批待办",
        single_chat=True,
        trigger_message_id=trigger.open_message_id,
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
        channel="dingtalk",
    )
    [claimed] = worker.store.claim_reply_tasks(limit=1, channel="dingtalk")

    assert worker.consume_once(max_tasks=1) == 0

    current = worker.store.get_reply_task(claimed.id)
    assert current is not None
    assert current.status == "processing"
    assert current.execution_generation == claimed.execution_generation
    assert worker.store.list_agent_runs_for_task_generation(
        claimed.id,
        claimed.execution_generation,
    ) == []


def test_produce_once_records_list_unread_failure_without_crashing(
    tmp_path: Path, monkeypatch
):
    notifications = []
    dws = FakeDws([], {}, list_error=DwsError("not authenticated", code="2"))
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )
    queued = worker.produce_once()

    assert queued is None
    assert worker.store.count_errors() == 0
    assert notifications == []
    assert codex.calls == []


def test_produce_once_suppresses_transient_list_unread_notification(
    tmp_path: Path, monkeypatch
):
    notifications = []
    dws = FakeDws([], {}, list_error=DwsError("transient discovery timeout", code="6"))
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    assert worker.produce_once() is None
    assert worker.produce_once() is None
    assert notifications == []
    assert worker.store.count_errors() == 0

    assert worker.produce_once() is None

    assert notifications == []
    assert worker.store.count_errors() == 0
    state = json.loads(
        worker.store.get_service_state(
            "dws_transient_error_count:list_unread_conversations"
        )
        or "{}"
    )
    assert state["count"] == 3


def test_produce_once_clears_transient_list_unread_error_after_success(
    tmp_path: Path, monkeypatch
):
    notifications = []
    dws = FakeDws([], {}, list_error=DwsError("transient discovery timeout", code="6"))
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    assert worker.produce_once() is None
    dws.list_error = None
    assert worker.produce_once() == 0

    assert notifications == []
    assert worker.store.count_errors() == 0
    state = json.loads(
        worker.store.get_service_state(
            "dws_transient_error_count:list_unread_conversations"
        )
        or "{}"
    )
    assert state["count"] == 0
    assert state["last_error"] == ""


def test_read_conversation_messages_suppresses_transient_errors(
    tmp_path: Path, monkeypatch
):
    transient_error = DwsError("transient discovery timeout", code="6")
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": []},
        read_errors={"cid-1": transient_error},
    )
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    conv = conversation(single_chat=True)

    for _ in range(2):
        assert (
            worker._read_conversation_messages(
                "read_recent_messages",
                conv,
                lambda: dws.read_recent_messages(conv),
                default=[],
            )
            == []
        )

    assert worker.store.count_errors() == 0

    assert (
        worker._read_conversation_messages(
            "read_recent_messages",
            conv,
            lambda: dws.read_recent_messages(conv),
            default=[],
        )
        == []
    )

    assert worker.store.count_errors() == 0
    state = json.loads(
        worker.store.get_service_state("dws_transient_error_count:read_recent_messages")
        or "{}"
    )
    assert state["count"] == 3


def test_read_conversation_messages_suppresses_token_verified_errors_until_threshold(
    tmp_path: Path, monkeypatch
):
    token_error = DwsError("token verified failed", code="TOKEN_VERIFIED_FAILED")
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": []},
        read_errors={"cid-1": token_error},
    )
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    conv = conversation(single_chat=True)

    for _ in range(2):
        assert (
            worker._read_conversation_messages(
                "read_recent_messages",
                conv,
                lambda: dws.read_recent_messages(conv),
                default=[],
            )
            == []
        )

    assert worker.store.count_errors() == 0

    assert (
        worker._read_conversation_messages(
            "read_recent_messages",
            conv,
            lambda: dws.read_recent_messages(conv),
            default=[],
        )
        == []
    )

    assert worker.store.count_errors() == 0
    state = json.loads(
        worker.store.get_service_state("dws_transient_error_count:read_recent_messages")
        or "{}"
    )
    assert state["count"] == 3


def test_call_dws_suppresses_message_read_system_errors(tmp_path: Path, monkeypatch):
    notifications = []
    system_error = DwsError(
        "dws command failed with exit code 1; "
        "command=dws contact user search --query 于郑涛 --format json; "
        'stderr={"error":{"actions":["Check network, proxy, and DNS settings"],'
        '"cause":"net/http: TLS handshake timeout"}}',
        code="1",
    )
    dws = FakeDws([], {})
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    def fail_read():
        raise system_error

    for _ in range(2):
        assert (
            worker._call_dws(
                "read_mentioned_messages",
                fail_read,
                notify_title="CEO read mentioned messages failed",
                default=[],
            )
            == []
        )

    assert notifications == []
    assert worker.store.count_errors() == 0

    assert (
        worker._call_dws(
            "read_mentioned_messages",
            fail_read,
            notify_title="CEO read mentioned messages failed",
            default=[],
        )
        == []
    )

    assert notifications == []
    assert worker.store.count_errors() == 0
    state = json.loads(
        worker.store.get_service_state(
            "dws_transient_error_count:read_mentioned_messages"
        )
        or "{}"
    )
    assert state["count"] == 3


def test_call_dws_suppresses_exhausted_retryable_message_read(tmp_path: Path, monkeypatch):
    notifications = []
    exhausted_retryable_read = DwsError(
        "dws command failed with exit code 1; command=dws chat message list-mentions",
        retryable_external_dependency=True,
    )
    dws = FakeDws([], {})
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    def fail_read():
        raise exhausted_retryable_read

    assert (
        worker._call_dws(
            "read_mentioned_messages",
            fail_read,
            notify_title="CEO read mentioned messages failed",
            default=[],
        )
        == []
    )

    assert notifications == []
    assert worker.store.count_errors() == 0
    state = json.loads(
        worker.store.get_service_state(
            "dws_transient_error_count:read_mentioned_messages"
        )
        or "{}"
    )
    assert state["count"] == 1


def test_call_dws_projects_persistent_global_sqlite_lock_to_service_health(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws([], {})
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    def fail_read():
        raise sqlite3.OperationalError("database is locked")

    for _ in range(2):
        assert worker._call_dws("read_recent_messages", fail_read, default=[]) == []
    assert worker.store.count_errors() == 0

    assert worker._call_dws("read_recent_messages", fail_read, default=[]) == []
    component = next(
        item
        for item in worker.store.list_service_health_components()
        if item["component"] == "dws.read_recent_messages"
    )
    assert component["component"] == "dws.read_recent_messages"
    assert component["state"] == "degraded"
    assert worker.store.count_errors() == 0


def test_call_dws_resets_sqlite_lock_count_after_success(tmp_path: Path, monkeypatch):
    dws = FakeDws([], {})
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    def fail_read():
        raise sqlite3.OperationalError("database is locked")

    for _ in range(2):
        worker._call_dws("read_recent_messages", fail_read, default=[])
    assert worker._call_dws("read_recent_messages", lambda: ["ok"], default=[]) == ["ok"]
    assert worker.store.list_service_health_components()[0]["state"] == "healthy"
    for _ in range(2):
        worker._call_dws("read_recent_messages", fail_read, default=[])

    assert worker.store.count_errors() == 0


@pytest.mark.parametrize(
    "kind",
    [
        "read_robot_direct_messages",
        # Seen live: the agent-name mention scan was not registered as a
        # read, so one transient PARAM_ERROR stayed in Attention for good.
        "read_agent_name_mentions",
    ],
)
def test_call_dws_projects_service_level_read_recovery_to_component_health(
    tmp_path: Path, monkeypatch, kind
):
    dws = FakeDws([], {})
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    failure = DwsError("DWS cursor rejected", code="PARAM_ERROR")

    assert worker._call_dws(
        kind,
        lambda: (_ for _ in ()).throw(failure),
        default=[],
    ) == []

    [component] = worker.store.list_service_health_components()
    assert component["state"] == "degraded"
    assert component["detail"] == "DWS read failed with code PARAM_ERROR."
    assert worker.store.count_errors() == 0

    assert (
        worker._call_dws(
            kind,
            lambda: [],
            default=[],
        )
        == []
    )

    assert worker.store.list_service_health_components()[0]["state"] == "healthy"


def test_call_dws_closes_recovered_message_read_error_for_same_conversation(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws([], {})
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    worker.store.record_error(
        "cid-recovered", "", "read_unread_messages", "provider parameter error"
    )
    worker.store.record_error(
        "cid-other", "", "read_unread_messages", "provider parameter error"
    )
    worker.store.record_error(
        "cid-recovered", "", "read_recent_messages", "still failing"
    )

    assert (
        worker._call_dws(
            "read_unread_messages",
            lambda: [],
            conversation_id="cid-recovered",
            default=[],
        )
        == []
    )

    errors = {error.id: error for error in worker.store.list_errors()}
    recovered = next(
        error
        for error in errors.values()
        if error.conversation_id == "cid-recovered"
        and error.kind == "read_unread_messages"
    )
    assert recovered.resolved_at
    assert recovered.resolution == "recovered by a later successful DWS message read"
    assert any(
        not error.resolved_at
        for error in errors.values()
        if error.conversation_id == "cid-other"
        and error.kind == "read_unread_messages"
    )
    assert any(
        not error.resolved_at
        for error in errors.values()
        if error.conversation_id == "cid-recovered"
        and error.kind == "read_recent_messages"
    )


def test_call_dws_suppresses_prepare_call_tool_error_for_mentioned_messages(
    tmp_path: Path, monkeypatch
):
    notifications = []
    transient_error = DwsError(
        "dws command failed before the mention query could run",
        code="PREPARE_CALL_TOOL_ERROR",
    )
    dws = FakeDws([], {})
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    def fail_read():
        raise transient_error

    assert (
        worker._call_dws(
            "read_mentioned_messages",
            fail_read,
            notify_title="CEO read mentioned messages failed",
            default=[],
        )
        == []
    )
    assert worker.store.count_errors() == 0
    assert notifications == []

    state = json.loads(
        worker.store.get_service_state(
            "dws_transient_error_count:read_mentioned_messages"
        )
        or "{}"
    )
    assert state["count"] == 1

    assert (
        worker._call_dws(
            "read_mentioned_messages",
            lambda: [],
            notify_title="CEO read mentioned messages failed",
            default=[],
        )
        == []
    )
    state = json.loads(
        worker.store.get_service_state(
            "dws_transient_error_count:read_mentioned_messages"
        )
        or "{}"
    )
    assert state["count"] == 0
    assert state["last_error"] == ""


def test_read_recent_messages_missing_direct_chat_target_is_empty_context(
    tmp_path: Path, monkeypatch
):
    missing_target_error = DwsError(
        "expected one direct chat user for '张静', got 0",
        code=DwsError.DIRECT_CHAT_TARGET_NOT_FOUND_CODE,
    )
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": []},
        read_errors={"cid-1": missing_target_error},
    )
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    worker.store.set_service_state(
        "dws_transient_error_count:read_recent_messages",
        json.dumps({"count": 2, "last_error": "previous", "updated_at": "old"}),
    )
    conv = conversation(single_chat=True)

    assert (
        worker._read_conversation_messages(
            "read_recent_messages",
            conv,
            lambda: dws.read_recent_messages(conv),
            default=[],
        )
        == []
    )

    assert worker.store.count_errors() == 0
    state = json.loads(
        worker.store.get_service_state("dws_transient_error_count:read_recent_messages")
        or "{}"
    )
    assert state["count"] == 0
    assert state["last_error"] == ""


def test_queued_single_chat_context_missing_direct_target_is_not_an_error(
    tmp_path: Path, monkeypatch
):
    missing_target_error = DwsError(
        "expected one direct chat user for '张静', got 0",
        code=DwsError.DIRECT_CHAT_TARGET_NOT_FOUND_CODE,
    )
    trigger = message("请确认一下")
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": []},
        read_errors={"cid-1": missing_target_error},
        unread_errors={"cid-1": missing_target_error},
    )
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="unused")),
        monkeypatch,
    )

    context, prompt_context = worker._queued_task_prompt_context_messages(
        conversation(single_chat=True),
        trigger,
    )

    assert context == []
    assert prompt_context == []
    assert worker.store.count_errors() == 0


def test_strict_single_chat_context_missing_direct_target_returns_empty_context(
    tmp_path: Path, monkeypatch
):
    missing_target_error = DwsError(
        "expected one direct chat user for '张静', got 0",
        code=DwsError.DIRECT_CHAT_TARGET_NOT_FOUND_CODE,
    )
    trigger = message("请确认一下")
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": []},
        read_errors={"cid-1": missing_target_error},
        unread_errors={"cid-1": missing_target_error},
    )
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="unused")),
        monkeypatch,
    )

    context, prompt_context = worker._queued_task_prompt_context_messages(
        conversation(single_chat=True),
        trigger,
        strict=True,
    )

    assert context == []
    assert prompt_context == []
    assert worker.store.count_errors() == 0


def test_queued_task_starts_pat_authorization_when_context_read_needs_authorization(
    tmp_path: Path, monkeypatch
):
    notifications = []
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    auth_error = DwsError(
        "dws command failed with exit code 4; code=PAT_MEDIUM_RISK_NO_PERMISSION",
        code="PAT_MEDIUM_RISK_NO_PERMISSION",
        required_scopes=["chat.message:list"],
    )
    dws = FakeDws(
        [conversation()],
        {"cid-1": [trigger]},
        read_errors={"cid-1": auth_error},
        unread_errors={"cid-1": auth_error},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.NO_REPLY, reason="broadcast only")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )
    worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=False,
        trigger_message_id=trigger.open_message_id,
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
    )

    assert worker.consume_once(max_tasks=1) == 0

    assert codex.calls == []
    assert dws.pat_authorization_scopes == [["chat.message:list"]]
    assert worker.store.count_reply_tasks(status="done") == 0
    assert worker.store.count_reply_tasks(status="pending") == 1
    pat_state = json.loads(
        worker.store.get_service_state("dws_pat_authorization") or "{}"
    )
    assert pat_state["status"] == "requested"
    assert pat_state["pid"] == 2234
    assert pat_state["scopes"] == ["chat.message:list"]
    assert any(
        notification["title"] == "CEO DWS PAT authorization required"
        for notification in notifications
    )


def test_consume_manual_rerun_task_forces_new_decision(tmp_path: Path, monkeypatch):
    trigger = message("@Alex Chen 重新判断一下")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="unused")),
        monkeypatch,
    )
    attempt_id = worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id=trigger.open_message_id,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        action="send_reply",
        sensitivity_kind="general",
        send_status="failed",
    )
    rerun = worker.store.enqueue_manual_rerun_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=False,
        trigger_message_id=trigger.open_message_id,
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
        attempt_id=attempt_id,
    )
    script_no_action(worker)
    assert worker.consume_once(max_tasks=1) == 1
    assert rerun.execution_generation
    assert worker._test_agent_runner.calls[0][0:2] == (
        rerun.id,
        rerun.execution_generation,
    )


def test_produce_once_starts_dws_auth_login_once_for_non_ready_gate(
    tmp_path: Path, monkeypatch
):
    notifications = []
    dws = FakeDws([], {}, list_error=DwsError("not authenticated", code="2"))
    dws.auth_status_response = {
        "authenticated": False,
        "token_valid": False,
        "refresh_token_valid": False,
    }
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        channel_gates=fixed_channel_gates(ChannelGateState.NEEDS_LOGIN),
    )
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    assert worker.produce_once() is None
    assert worker.produce_once() is None

    assert dws.auth_login_starts == 1
    state = json.loads(worker.store.get_service_state(DWS_AUTH_LOGIN_STATE_KEY))
    assert state["status"] == "running"
    assert state["pid"] == 1234
    auth_notifications = [
        notification
        for notification in notifications
        if notification["title"] == "CEO DWS auth login required"
    ]
    assert auth_notifications == []
    assert codex.calls == []


def test_produce_once_uses_non_ready_gate_for_unclassified_dws_failure(
    tmp_path: Path, monkeypatch
):
    notifications = []
    dws = FakeDws(
        [],
        {},
        list_error=DwsError(
            "dws command failed while resolving the access token",
            code="5",
        ),
    )
    dws.auth_status_response = {
        "authenticated": False,
        "token_valid": False,
        "refresh_token_valid": False,
    }
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex([]),
        monkeypatch,
        channel_gates=fixed_channel_gates(ChannelGateState.NEEDS_LOGIN),
    )
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    assert worker.produce_once() is None
    assert worker.produce_once() is None

    assert dws.auth_status_calls == 0
    assert dws.auth_login_starts == 1
    assert worker.store.count_errors() == 0
    assert notifications == []


def test_produce_once_restarts_stale_persisted_dws_auth_login(
    tmp_path: Path, monkeypatch
):
    notifications = []
    dws = FakeDws([], {}, list_error=DwsError("not authenticated", code="2"))
    dws.auth_status_response = {
        "authenticated": False,
        "token_valid": False,
        "refresh_token_valid": False,
    }
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到")),
        monkeypatch,
        channel_gates=fixed_channel_gates(ChannelGateState.NEEDS_LOGIN),
    )
    worker.store.set_service_state(
        DWS_AUTH_LOGIN_STATE_KEY,
        json.dumps({"status": "running", "pid": 99999999}),
    )
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    assert worker.produce_once() is None

    assert dws.auth_login_starts == 1
    state = json.loads(worker.store.get_service_state(DWS_AUTH_LOGIN_STATE_KEY))
    assert state["status"] == "running"
    assert state["pid"] == 1234
    assert notifications == []


def test_produce_once_does_not_start_second_dws_auth_login_for_recent_request(
    tmp_path: Path, monkeypatch
):
    notifications = []
    dws = FakeDws([], {}, list_error=DwsError("not authenticated", code="2"))
    dws.auth_status_response = {
        "authenticated": False,
        "token_valid": False,
        "refresh_token_valid": False,
    }
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到")),
        monkeypatch,
        channel_gates=fixed_channel_gates(ChannelGateState.NEEDS_LOGIN),
    )
    worker.store.set_service_state(
        DWS_AUTH_LOGIN_STATE_KEY,
        json.dumps(
            {
                "status": "running",
                "pid": 99999999,
                "started_at": "2026-05-13T16:45:00+00:00",
            }
        ),
    )
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    assert worker.produce_once() is None

    assert dws.auth_login_starts == 0
    state = json.loads(worker.store.get_service_state(DWS_AUTH_LOGIN_STATE_KEY))
    assert state["status"] == "running"
    assert state["pid"] == 99999999
    assert notifications == []


@pytest.mark.parametrize("previous_status", ["completed", "failed", "authenticated"])
def test_produce_once_restarts_dws_auth_login_after_previous_terminal_state(
    tmp_path: Path, monkeypatch, previous_status: str
):
    notifications = []
    dws = FakeDws([], {}, list_error=DwsError("not authenticated", code="2"))
    dws.auth_status_response = {
        "authenticated": False,
        "token_valid": False,
        "refresh_token_valid": False,
    }
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到")),
        monkeypatch,
        channel_gates=fixed_channel_gates(ChannelGateState.NEEDS_LOGIN),
    )
    worker.store.set_service_state(
        DWS_AUTH_LOGIN_STATE_KEY,
        json.dumps({"status": previous_status, "pid": 1234}),
    )
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    assert worker.produce_once() is None

    assert dws.auth_login_starts == 1
    state = json.loads(worker.store.get_service_state(DWS_AUTH_LOGIN_STATE_KEY))
    assert state["status"] == "running"
    assert state["pid"] == 1234
    assert notifications == []


def test_produce_once_marks_dws_auth_healthy_after_success(tmp_path: Path, monkeypatch):
    dws = FakeDws([], {})
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    worker.store.set_service_state(
        DWS_AUTH_LOGIN_STATE_KEY,
        json.dumps({"status": "completed", "pid": 1234}),
    )

    assert worker.produce_once() == 0

    state = json.loads(worker.store.get_service_state(DWS_AUTH_LOGIN_STATE_KEY))
    assert state["status"] == "healthy"


def test_mark_dws_auth_healthy_records_safe_coordinator_state(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws([], {})
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    worker.store.set_service_state(
        DWS_AUTH_LOGIN_STATE_KEY,
        json.dumps(
            {
                "status": "running",
                "pid": 1234,
                "started_at": "2026-05-13T16:00:00+00:00",
            }
        ),
    )
    monkeypatch.setattr("app.worker.send_macos_notification", lambda **kwargs: None)

    worker._mark_dws_auth_healthy()

    state = json.loads(worker.store.get_service_state(DWS_AUTH_LOGIN_STATE_KEY))
    assert state["status"] == "healthy"
    assert state["started_at"] == "2026-05-13T16:00:00+00:00"


def test_produce_once_continues_when_mention_recovery_fails(
    tmp_path: Path, monkeypatch
):
    notifications = []
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws(
        [conversation()],
        {"cid-1": [trigger]},
        mentioned_error=DwsError("list mentions failed"),
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    queued = worker.produce_once()

    assert queued == 1
    component = next(
        item
        for item in worker.store.list_service_health_components()
        if item["component"] == "dws.read_mentioned_messages"
    )
    assert component["component"] == "dws.read_mentioned_messages"
    assert component["state"] == "degraded"
    assert worker.store.count_errors() == 0
    assert worker.store.count_reply_tasks(status="pending") == 1
    assert dws.unread_message_reads[0] == "cid-1"
    assert notifications == []
    assert codex.calls == []


def test_produce_once_enqueues_message_with_url_label_in_markdown(tmp_path: Path, monkeypatch):
    trigger = message("[https://example.com](https://example.com)", single_chat=True)
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    assert worker.produce_once() == 1
    assert worker.store.count_reply_tasks(status="pending") == 1
    assert codex.calls == []


def test_produce_once_enqueues_candidate_without_calling_codex(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.mentioned_messages = {"cid-1": [trigger]}
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    queued = worker.produce_once()

    assert queued == 1
    assert codex.calls == []
    assert final_sent(dws) == []
    assert worker.store.count_reply_tasks(status="pending") == 1


def test_produce_once_does_not_send_processing_ack_for_new_reply_task(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    queued = worker.produce_once()

    assert queued == 1
    assert codex.calls == []
    assert dws.sent == []


def test_produce_once_fast_path_reads_only_unread_messages_without_recent_context(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？", message_id="msg-unread")
    dws = FakeDws(
        [conversation()],
        {"cid-1": [message("历史上下文", message_id="msg-context")]},
    )
    dws.unread_messages = {"cid-1": [trigger]}
    dws.mentioned_messages = {"cid-1": [trigger]}
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    queued = worker.produce_once()

    assert queued == 1
    assert "cid-1" in dws.unread_message_reads
    assert dws.recent_message_reads == []
    assert worker.store.count_reply_tasks(status="pending") == 1


def test_produce_once_fast_path_enqueues_pending_before_backoff(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？", message_id="msg-unread")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.mentioned_messages = {"cid-1": [trigger]}
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        fast_path_unread_backoff=timedelta(minutes=5),
    )

    queued = worker.produce_once()

    tasks = worker.store.list_reply_tasks(statuses=("pending",), limit=10)
    assert queued == 1
    assert "cid-1" in dws.unread_message_reads
    assert len(tasks) == 1
    assert tasks[0].trigger_message_id == "msg-unread"
    assert tasks[0].available_at == "2026-05-13 17:05:00"
    assert tasks[0].error == "waiting_fast_path_unread_backoff"
    assert worker.consume_once() == 0
    assert worker.store.count_reply_tasks(status="pending") == 1


def test_produce_once_fast_path_skips_bare_minutes_link_before_backoff(
    tmp_path: Path, monkeypatch, caplog
):
    caplog.set_level("INFO", logger="app.worker")
    minutes_id = "76327569643331373139373932355f313131333531383337385f30"
    trigger = message(
        "[dingtalk://dingtalkclient/page/flash_minutes_detail?"
        f"minutesId={minutes_id}&from=8&creator=1113518378]"
        "(dingtalk://dingtalkclient/page/flash_minutes_detail?"
        f"minutesId={minutes_id}&from=8&creator=1113518378)\n"
        "[dingtalk://dingtalkclient/page/flash_minutes_detail?"
        f"minutesId={minutes_id}&from=8]"
        "(dingtalk://dingtalkclient/page/flash_minutes_detail?"
        f"minutesId={minutes_id}&from=8)",
        message_id="msg-minutes-only",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.unread_messages = {"cid-1": [trigger]}
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        fast_path_unread_backoff=timedelta(minutes=5),
    )

    queued = worker.produce_once()

    attempts = reply_action_snapshot(worker.store)[:10]
    assert queued == 0
    assert worker.store.count_reply_tasks() == 0
    assert attempts == []
    assert worker.store.has_seen("msg-minutes-only") is True
    assert "producer skipped message" in caplog.text
    assert "system_or_notification_message" in caplog.text
    assert codex.calls == []


@pytest.mark.parametrize(
    ("message_type", "content", "include_quote", "should_enqueue"),
    [
        ("reply", "我问的是项目 SDK", True, True),
        ("reply", "我问的是项目 SDK", False, True),
        ("reply", "  ", True, False),
        ("file", "[文件]", False, False),
    ],
)
def test_produce_once_routes_dingtalk_quoted_reply_text(
    tmp_path: Path, monkeypatch, message_type, content, include_quote, should_enqueue,
):
    direct = conversation(single_chat=True)
    row = {
        "conversationId": direct.open_conversation_id,
        "messageId": "incoming",
        "messageType": message_type,
        "sender": "孙伟",
        "senderUserId": "sender-user-1",
        "createTime": "2026-05-13 18:00:00",
        "text": content,
    }
    if include_quote:
        row["quotedMessage"] = {
            "conversationId": direct.open_conversation_id,
            "messageId": "original",
            "sender": "Alex",
            "createTime": "2026-05-13 17:58:00",
            "text": "你说的是哪个 SDK？",
        }
    [trigger] = DwsClient.parse_messages(
        {"contractVersion": "im.message-list.v1", "messages": [row]},
        conversation_title=direct.title,
        single_chat=True,
    )
    dws = FakeDws([direct], {direct.open_conversation_id: [trigger]})
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)

    assert worker.produce_once() == int(should_enqueue)
    tasks = worker.store.peek_reply_tasks(limit=2, channel="dingtalk")
    if not should_enqueue:
        assert tasks == []
        return
    [task] = tasks
    saved = DingTalkMessage.model_validate_json(task.trigger_message_json)
    assert saved.open_message_id == "incoming"
    assert saved.content == content
    assert saved.quoted_message_id == ("original" if include_quote else None)
    assert saved.quoted_content == ("你说的是哪个 SDK？" if include_quote else None)
    earlier = message(
        "能介绍一下 SDK 吗？", message_id="earlier", single_chat=True,
    )
    context = worker._build_agent_task_context(
        conversation=direct, task=task, trigger=saved, context_messages=[earlier],
    )
    prompt = context.render()
    original = _prompt_json_section(prompt, "Original trigger")
    assert original["message_id"] == "incoming"
    assert original["conversation_id"] == direct.open_conversation_id
    assert original["text"] == content
    assert original.get("quoted_message") == row.get("quotedMessage")
    assert "quotedMessage" not in original["raw_payload"]
    assert [entry["message_id"] for entry in _prompt_json_section(
        prompt, "Recent conversation context",
    )] == ["earlier"]
    assert _prompt_json_section(prompt, "Task trigger authority")[
        "reply_target_message_id"
    ] == "incoming"
    assert worker.produce_once() == 0


def test_produce_once_fast_path_task_is_claimable_after_backoff(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？", message_id="msg-unread")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.mentioned_messages = {"cid-1": [trigger]}
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        fast_path_unread_backoff=timedelta(minutes=5),
    )
    assert worker.produce_once() == 1

    claimed_before_backoff = worker.store.claim_reply_tasks(
        limit=1,
        now="2026-05-13 17:04:59",
    )
    claimed_after_backoff = worker.store.claim_reply_tasks(
        limit=1,
        now="2026-05-13 17:05:00",
    )

    assert claimed_before_backoff == []
    assert len(claimed_after_backoff) == 1
    assert claimed_after_backoff[0].status == "processing"
    assert claimed_after_backoff[0].error == "waiting_fast_path_unread_backoff"
    assert claimed_after_backoff[0].available_at == ""


def test_calendar_card_task_is_enriched_with_matching_pending_invite(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "[日程]",
        message_id="msg-calendar-card",
        single_chat=True,
        message_type="calendar",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="标题和组织者足以判断需要参加。",
            calendar_response_status="accepted",
            audit_summary="已读取待响应日程。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="Vivian Memorial Park",
        start_time="2026-05-13T15:00:00-07:00",
        end_time="2026-05-13T16:00:00-07:00",
        description="",
        organizer=trigger.sender_name,
        self_response_status="needsAction",
        attendees=["Alex Chen(明哥)", trigger.sender_name],
        status="confirmed",
    )
    search_start, search_end = worker._calendar_pending_invite_search_window(trigger)
    dws.calendar_events[f"{search_start}|{search_end}"] = [invite]

    queued = worker.produce_once(calendar_only=True)

    tasks = worker.store.list_reply_tasks(statuses=("pending",), limit=10)
    assert queued == 1
    assert [task.trigger_message_id for task in tasks] == ["msg-calendar-card"]
    assert tasks[0].trigger_text == "[日程]"
    merged = DingTalkMessage.model_validate_json(tasks[0].trigger_message_json)
    assert merged.sender_open_dingtalk_id == "sender-1"
    assert merged.raw_payload == {}


def test_calendar_invitation_trigger_isolated_from_general_message_producer(
    tmp_path: Path, monkeypatch
):
    ordinary = message(
        "请看一下这个客户问题",
        message_id="msg-ordinary",
        single_chat=True,
    )
    invitation = message(
        "[日程] 客户方案评审",
        message_id="msg-calendar-invite",
        single_chat=True,
        message_type="calendar",
    )
    source_conversation = conversation(single_chat=True).model_copy(
        update={
            "last_message_create_at": int(
                (fixed_worker_now() - timedelta(seconds=30)).timestamp() * 1000
            )
        }
    )
    dws = FakeDws(
        [source_conversation],
        {"cid-1": [ordinary, invitation]},
        unread_messages={"cid-1": [ordinary, invitation]},
    )
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)

    assert worker.produce_once(calendar_only=False) == 1
    [ordinary_task] = worker.store.list_reply_tasks(statuses=("pending",), limit=10)
    assert ordinary_task.trigger_message_id == "msg-ordinary"

    assert worker.produce_once(calendar_only=True) == 1
    task_ids = {
        task.trigger_message_id
        for task in worker.store.list_reply_tasks(statuses=("pending",), limit=10)
    }
    assert task_ids == {"msg-ordinary", "msg-calendar-invite"}


def test_general_message_trigger_does_not_replace_pending_calendar_invitation(
    tmp_path: Path, monkeypatch
):
    ordinary = message(
        "请看一下这个客户问题",
        message_id="msg-ordinary",
        single_chat=True,
    )
    invitation = message(
        "[日程] 客户方案评审",
        message_id="msg-calendar-invite",
        single_chat=True,
        message_type="calendar",
    )
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [ordinary, invitation]},
        unread_messages={"cid-1": [ordinary, invitation]},
    )
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)

    assert worker.produce_once(calendar_only=True) == 1
    assert worker.produce_once(calendar_only=False) == 1

    task_ids = {
        task.trigger_message_id
        for task in worker.store.list_reply_tasks(statuses=("pending",), limit=10)
    }
    assert task_ids == {"msg-ordinary", "msg-calendar-invite"}


def test_producer_enriches_bare_calendar_card_task_with_invite_details(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "[日程]",
        message_id="msg-calendar-card",
        single_chat=True,
        message_type="calendar",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="测试开发岗位人选画像圆桌",
        start_time="2026-05-16T09:00:00+08:00",
        end_time="2026-05-16T10:00:00+08:00",
        description="讨论测试开发岗位画像和候选人结论。",
        organizer=trigger.sender_name,
        self_response_status="accepted",
        attendees=["Alex Chen(明哥)", trigger.sender_name],
        comments=["Alan: 请先看第一位弱不推荐候选人的材料。"],
        status="confirmed",
    )
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        invite
    ]
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [invite]

    assert worker.produce_once(calendar_only=True) == 1

    tasks = worker.store.list_reply_tasks(statuses=("pending",), limit=10)
    assert [task.trigger_message_id for task in tasks] == ["msg-calendar-card"]
    assert tasks[0].trigger_text == "[日程]"
    merged = DingTalkMessage.model_validate_json(tasks[0].trigger_message_json)
    assert merged.raw_payload == {}


def test_single_chat_calendar_reply_is_not_suppressed_by_approximate_topic_match(
    tmp_path: Path,
    monkeypatch,
):
    second = message(
        "[日程] 【线上】CTO面试 - 邢继风",
        message_id="msg-calendar-second",
        single_chat=True,
        message_type="calendar",
    )
    worker = make_worker(
        tmp_path,
        FakeDws([conversation(single_chat=True)], {"cid-1": [second]}),
        FakeCodex([]),
        monkeypatch,
    )
    attempt_id = worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id="msg-calendar-first",
        trigger_sender="孙伟",
        trigger_text="[日程] 【线下】CTO面试 - 张振庭",
        action="send_reply",
        sensitivity_kind="calendar",
        send_status="sent",
    )
    with sqlite3.connect(worker.store.path) as db:
        update_action(db, "reply_attempts", attempt_id, {
            "created_at": "2026-05-13 09:59:00", "updated_at": "2026-05-13 09:59:00",
        })

    queued = worker._enqueue_reply_task(
        conversation(single_chat=True),
        second,
    )

    attempts = reply_action_snapshot(worker.store)[:10]
    assert queued is True
    assert worker.store.count_reply_tasks(status="pending") == 1
    assert all(
        attempt.trigger_message_id != "msg-calendar-second" for attempt in attempts
    )
    assert worker.store.has_seen("msg-calendar-second") is False


def test_group_calendar_card_without_explicit_mention_is_ignored(
    tmp_path: Path, monkeypatch
):
    intro = message(
        "静默会，请大家先认真阅读会议描述，谢谢",
        message_id="msg-calendar-intro",
        single_chat=False,
    )
    trigger = message(
        "[日程]",
        message_id="msg-calendar-card",
        single_chat=False,
        message_type="calendar",
    )
    intro.sender_name = "Casey"
    trigger.sender_name = "Casey"
    dws = FakeDws([conversation(single_chat=False)], {"cid-1": [intro, trigger]})
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="官网反馈静默会",
        start_time="2026-05-16T09:00:00+08:00",
        end_time="2026-05-16T10:00:00+08:00",
        description="请阅读官网反馈材料并给出修改建议。",
        organizer="Casey",
        self_response_status="needsAction",
        status="confirmed",
    )
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        invite
    ]
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [invite]

    assert worker.produce_once() == 0

    tasks = worker.store.list_reply_tasks(statuses=("pending",), limit=10)
    assert tasks == []
    assert worker.store.has_seen("msg-calendar-intro") is False


def test_group_calendar_card_without_explicit_mention_does_not_use_context(
    tmp_path: Path, monkeypatch
):
    older_noise = message(
        "官网 review 需要关注客户表达、产品定位、agent 体验和上线风险。",
        message_id="msg-older-noise",
        single_chat=False,
    )
    older_noise.create_time = "2026-05-13 17:30:00"
    intro = message(
        "欢迎有兴趣的同学参与周二 09:00-10:00 的领先性讨论周会，"
        "下周二议题是产品部和售前团队分享。",
        message_id="msg-calendar-intro",
        single_chat=False,
    )
    intro.create_time = "2026-05-13 17:59:33"
    trigger = message(
        "[日程]",
        message_id="msg-calendar-card",
        single_chat=False,
        message_type="calendar",
    )
    intro.sender_name = "Robin"
    trigger.sender_name = "Robin"
    dws = FakeDws(
        [conversation(single_chat=False)],
        {"cid-1": [older_noise, intro, trigger]},
        unread_messages={"cid-1": [trigger]},
    )
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    worker.store.mark_seen("msg-older-noise", "cid-1")
    worker.store.mark_seen("msg-calendar-intro", "cid-1")
    unrelated = DwsCalendarEvent(
        event_id="invite-unrelated",
        title="官网 review",
        start_time="2026-05-14T12:00:00+08:00",
        end_time="2026-05-14T12:30:00+08:00",
        description="客户表达、产品定位、agent 体验和上线风险。",
        organizer="Casey",
        self_response_status="accepted",
        status="confirmed",
    )
    similar_accepted = DwsCalendarEvent(
        event_id="invite-similar-accepted",
        title="产品前瞻性和领先性讨论",
        start_time="2026-05-19T09:00:00+08:00",
        end_time="2026-05-19T10:00:00+08:00",
        description="产品领先性讨论。",
        organizer="Principal",
        self_response_status="accepted",
        status="confirmed",
    )
    sender_owned_unrelated = DwsCalendarEvent(
        event_id="invite-sender-unrelated",
        title="Friday memory MCP 安装",
        start_time="2026-05-15T18:00:00+08:00",
        end_time="2026-05-15T19:00:00+08:00",
        description="讨论 MCP 安装路径。",
        organizer="Robin",
        self_response_status="accepted",
        status="confirmed",
    )
    invite = DwsCalendarEvent(
        event_id="invite-context",
        title="领先性讨论周会（每周一收集、每周二讨论）",
        start_time="2026-05-19T09:00:00+08:00",
        end_time="2026-05-19T10:00:00+08:00",
        description="产品部和售前团队分享新的市场、客户需求和技术落地路径。",
        organizer="Alex Chen",
        self_response_status="tentative",
        status="confirmed",
    )
    later_recurrence = invite.model_copy(
        update={
            "event_id": "invite-context-next",
            "start_time": "2026-05-23T09:00:00+08:00",
            "end_time": "2026-05-23T10:00:00+08:00",
        }
    )
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        unrelated,
        similar_accepted,
        sender_owned_unrelated,
        invite,
        later_recurrence,
    ]
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [invite]

    assert worker.produce_once() == 0

    tasks = worker.store.list_reply_tasks(statuses=("pending",), limit=10)
    assert tasks == []
    assert dws.recent_message_reads == []


def test_group_calendar_card_without_explicit_mention_does_not_refresh_pending_task(
    tmp_path: Path, monkeypatch
):
    intro = message(
        "欢迎参与周二 09:00-10:00 的领先性讨论周会，下周二议题是产品部分享。",
        message_id="msg-calendar-intro",
        single_chat=False,
    )
    intro.create_time = "2026-05-13 17:59:33"
    trigger = message(
        "[日程]",
        message_id="msg-calendar-card",
        single_chat=False,
        message_type="calendar",
    )
    dws = FakeDws(
        [conversation(single_chat=False)],
        {"cid-1": [intro, trigger]},
        unread_messages={"cid-1": [trigger]},
    )
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=False,
        trigger_message_id="msg-calendar-card",
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text="[日程]",
        trigger_message_json=trigger.model_dump_json(),
    )
    invite = DwsCalendarEvent(
        event_id="invite-context",
        title="领先性讨论周会（每周一收集、每周二讨论）",
        start_time="2026-05-19T09:00:00+08:00",
        end_time="2026-05-19T10:00:00+08:00",
        description="产品部分享新的市场和技术落地路径。",
        organizer="Alex Chen",
        self_response_status="tentative",
        status="confirmed",
    )
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        invite
    ]
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [invite]

    assert worker.produce_once() == 0

    tasks = worker.store.list_reply_tasks(statuses=("pending",), limit=10)
    assert len(tasks) == 1
    assert tasks[0].trigger_text == "[日程]"
    merged = DingTalkMessage.model_validate_json(tasks[0].trigger_message_json)
    assert merged.raw_payload == {}


def test_fast_path_backoff_processes_trigger_when_unread_clears_without_user_reply(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？", message_id="msg-unread")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.mentioned_messages = {"cid-1": [trigger]}
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="可以，先推进")
    )
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        fast_path_unread_backoff=timedelta(minutes=5),
    )
    runner = script_completed_result(worker, operation_id="fast-path-reply")

    assert worker.produce_once() == 1
    dws.conversations = []
    worker.now_provider = lambda: fixed_worker_now() + timedelta(minutes=6)
    assert worker.run_once() is None

    attempts = reply_action_snapshot(worker.store)[:10]
    assert "cid-1" in dws.unread_message_reads
    assert worker.store.count_reply_tasks(status="done") == 1
    assert len(attempts) == 1
    assert attempts[0].action == "agent_run"
    assert attempts[0].send_status == "completed"
    assert len(runner.calls) == 1
    assert "msg-unread" == runner.calls[0][2].trigger_message_id
    assert codex.calls == []
    assert final_sent(dws) == []
    assert dws.reply_messages == []


def test_reply_agent_envelope_send_reply_is_delivered(tmp_path: Path, monkeypatch):
    trigger = message("@Alex Chen(明哥) 帮我看下", single_chat=True)
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    envelope = AgentEnvelope.model_validate(
        {
            "kind": "reply",
            "user_response": {
                "mode": "send_reply",
                "text": "可以，我看一下。",
                "sensitivity_kind": "general",
            },
            "system_actions": [
                {"type": "send_dingtalk_reply", "reply_text_ref": "user_response.text"}
            ],
            "domain_payload": {},
            "audit": {"summary": "普通回复。", "documents": [], "confidence": 0.8},
        }
    )
    codex = FakeEnvelopeCodex(envelope)
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=False)
    runner = script_completed_result(worker, operation_id="reply-envelope-send")

    worker.run_once()

    assert len(runner.calls) == 1
    assert "帮我看下" in agent_prompt(worker)
    assert codex.calls == []
    assert final_sent(dws) == []


def test_robot_direct_message_triggers_bot_reply(tmp_path: Path, monkeypatch):
    trigger = message(
        "hi",
        message_id="msg-robot-direct",
        single_chat=True,
        sender_user_id=None,
    ).model_copy(
        update={
            "open_conversation_id": "cid-bot",
            "conversation_title": "磊哥",
            "sender_name": "磊哥",
            "sender_open_dingtalk_id": "user-open-1",
            "raw_payload": {"ceo_agent_source": "robot_direct"},
        }
    )
    dws = FakeDws([], {"cid-bot": [trigger]})
    dws.robot_direct_messages = {"cid-bot": [trigger]}
    dws.resolved_senders["user-open-1"] = "principal-user-1"
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="你好，我在。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=False)
    runner = script_completed_result(worker, operation_id="robot-direct-reply")

    worker.run_once()

    assert dws.robot_direct_message_reads == 1
    assert len(runner.calls) == 1
    assert runner.calls[0][2].trigger_message_id == "msg-robot-direct"
    assert dws.bot_direct_messages == []
    assert final_sent(dws) == []
    task_rows = worker.store.list_reply_tasks(statuses=("done",), limit=10)
    assert task_rows[0].conversation_title == "磊哥"


def test_robot_direct_message_is_prioritized_when_task_limit_is_small(
    tmp_path: Path, monkeypatch
):
    group_trigger = message("@Alex Chen(明哥) 帮看一下", message_id="msg-group")
    robot_trigger = message(
        "hi",
        message_id="msg-robot-direct",
        single_chat=True,
    ).model_copy(
        update={
            "open_conversation_id": "cid-bot",
            "conversation_title": "磊哥",
            "raw_payload": {"ceo_agent_source": "robot_direct"},
        }
    )
    dws = FakeDws([conversation()], {"cid-1": [group_trigger]})
    dws.robot_direct_messages = {"cid-bot": [robot_trigger]}
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    assert worker.produce_once(max_tasks=1) == 1

    pending_tasks = worker.store.list_reply_tasks(statuses=("pending",), limit=10)
    assert len(pending_tasks) == 1
    assert pending_tasks[0].trigger_message_id == "msg-robot-direct"


def test_robot_direct_message_still_queues_when_unread_listing_fails(
    tmp_path: Path, monkeypatch
):
    robot_trigger = message(
        "hi",
        message_id="msg-robot-direct",
        single_chat=True,
    ).model_copy(
        update={
            "open_conversation_id": "cid-bot",
            "conversation_title": "磊哥",
            "raw_payload": {"ceo_agent_source": "robot_direct"},
        }
    )
    dws = FakeDws(
        [],
        {},
        list_error=DwsError("transient discovery timeout", code="6"),
    )
    dws.robot_direct_messages = {"cid-bot": [robot_trigger]}
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    assert worker.produce_once(max_tasks=1) == 1

    pending_tasks = worker.store.list_reply_tasks(statuses=("pending",), limit=10)
    assert len(pending_tasks) == 1
    assert pending_tasks[0].trigger_message_id == "msg-robot-direct"
    assert dws.robot_direct_message_reads == 1


def test_recent_single_chat_recovery_uses_persisted_sender_identity(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws([], {})
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
        dry_run=True,
    )
    worker.store.upsert_conversation(conversation_id="cid-mina", title="Avery", single_chat=True)
    worker.store.enqueue_reply_task(
        conversation_id="cid-mina",
        conversation_title="Avery",
        single_chat=True,
        trigger_message_id="msg-previous",
        trigger_create_time="2026-09-07 17:02:04",
        trigger_sender="Avery",
        trigger_text="上一条消息",
        trigger_message_json=json.dumps(
            {
                "sender_open_dingtalk_id": "mina-open-id",
            },
            ensure_ascii=False,
        ),
    )
    worker.store.mark_seen("msg-previous", "cid-mina")

    recovered = worker._conversations_with_recent_single_chat_recovery([])

    assert len(recovered) == 1
    assert recovered[0].title == "Avery"
    assert recovered[0].direct_open_dingtalk_id == "mina-open-id"


def test_robot_direct_current_user_message_still_triggers_reply(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "hi",
        message_id="msg-robot-direct",
        single_chat=True,
        sender_user_id=None,
    ).model_copy(
        update={
            "open_conversation_id": "cid-bot",
            "conversation_title": "磊哥",
            "sender_open_dingtalk_id": "current-open-id",
            "raw_payload": {"ceo_agent_source": "robot_direct"},
        }
    )
    dws = FakeDws([], {"cid-bot": [trigger]})
    dws.robot_direct_messages = {"cid-bot": [trigger]}
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)
    worker.store.set_current_user_id("principal-user-1")
    worker.store.upsert_org_user_profile(
        user_id="principal-user-1",
        name="Derek",
        open_dingtalk_id="current-open-id",
        manager_user_id=None,
        department_ids=set(),
    )

    assert worker.produce_once(max_tasks=1) == 1

    pending_tasks = worker.store.list_reply_tasks(statuses=("pending",), limit=10)
    assert len(pending_tasks) == 1
    assert pending_tasks[0].trigger_message_id == "msg-robot-direct"


def test_robot_direct_message_the_service_sent_itself_is_not_a_trigger(
    tmp_path: Path, monkeypatch
):
    """A delivery DWS made under the user's identity must not open a new run.

    The meeting follow-up the service sends into the robot chat comes back from
    DingTalk with the user as its sender, so only the record of what we sent
    keeps the service from answering itself.
    """
    delivery = dict(
        channel="dingtalk",
        delivery_key="meeting-alignment:1",
        body="【会议跟进】销售周会\n\n本次会议未形成统一规则。",
        original_text="销售周会纪要",
        feedback_base_url="",
    )
    # DingTalk hands a sent message back with its blank line rewritten as a
    # markdown hard break.
    echo = message(
        compose_outbound_postfix(**delivery).final_body.replace("\n\n", "  \n"),
        message_id="msg-service-echo",
        single_chat=True,
        sender_user_id=None,
    ).model_copy(
        update={
            "open_conversation_id": "cid-bot",
            "conversation_title": "磊哥",
            "sender_name": "磊哥",
            "sender_open_dingtalk_id": "current-open-id",
            "raw_payload": {"ceo_agent_source": "robot_direct"},
        }
    )
    dws = FakeDws([], {"cid-bot": [echo]})
    dws.robot_direct_messages = {"cid-bot": [echo]}
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)
    worker.store.prepare_outbound_postfix(**delivery)
    worker.store.set_current_user_id("principal-user-1")
    worker.store.upsert_org_user_profile(
        user_id="principal-user-1",
        name="Derek",
        open_dingtalk_id="current-open-id",
        manager_user_id=None,
        department_ids=set(),
    )

    assert worker.produce_once(max_tasks=1) == 0
    assert worker.store.list_reply_tasks(statuses=("pending",), limit=10) == []


def _pin_principal_identity(worker) -> None:
    """Cache the principal's identity the way a live service already has it.

    `produce_once` refreshes the org cache when it has not run for a week, and
    the fake DWS has no directory to refresh from, so an unpinned test loses
    the very profile that says which open id is the principal.
    """
    worker.store.set_service_state(
        ORG_CACHE_REFRESHED_DATE_STATE_KEY,
        worker._now().date().isoformat(),
    )
    worker.store.set_current_user_id("principal-user-1")
    worker.store.upsert_org_user_profile(
        user_id="principal-user-1",
        name="Derek",
        open_dingtalk_id="current-open-id",
        manager_user_id=None,
        department_ids=set(),
    )


def test_renumbered_service_delivery_read_back_is_not_a_trigger(
    tmp_path: Path, monkeypatch
):
    """Our own delivery stays ours even when DingTalk rewrites its list.

    A numbered list we send comes back renumbered -- `2.` returns as `1.` --
    so the record of the body we sent misses by one character and the service
    opens a run on its own meeting follow-up. The provider's AI-send marker
    plus the signed-in user's identity is what still holds.
    """
    delivery = dict(
        channel="dingtalk",
        delivery_key="meeting-alignment:2",
        body="【会议跟进】招聘站会\n\n1. 候选人安排未定。\n\n2. 团队人员安排未定。",
        original_text="招聘站会纪要",
        feedback_base_url="",
    )
    renumbered = (
        compose_outbound_postfix(**delivery)
        .final_body.replace("\n\n", "  \n")
        .replace("2. 团队人员安排未定。", "1. 团队人员安排未定。")
    )
    echo = message(
        renumbered,
        message_id="msg-renumbered-echo",
        single_chat=True,
        sender_user_id=None,
    ).model_copy(
        update={
            "open_conversation_id": "cid-bot",
            "conversation_title": "磊哥",
            "sender_name": "磊哥",
            "sender_open_dingtalk_id": "current-open-id",
            "raw_payload": {
                "ceo_agent_source": "robot_direct",
                "messageAiSendFlag": "DWS",
            },
        }
    )
    dws = FakeDws([], {"cid-bot": [echo]})
    dws.robot_direct_messages = {"cid-bot": [echo]}
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)
    worker.store.prepare_outbound_postfix(**delivery)
    _pin_principal_identity(worker)

    assert worker.produce_once(max_tasks=1) == 0
    assert worker.store.list_reply_tasks(statuses=("pending",), limit=10) == []


def test_another_persons_agent_message_still_triggers_reply(
    tmp_path: Path, monkeypatch
):
    """The same marker under someone else's identity is still someone asking.

    Colleagues answer through their own agents, and those messages carry the
    provider's AI-send marker too. They are not this service's output, so they
    keep opening a run exactly as a typed message does.
    """
    trigger = message(
        "@磊哥 需要先确认下需求：水杯用途、数量、预算分别是什么？",
        message_id="msg-colleague-agent",
    ).model_copy(
        update={
            "sender_name": "Avery",
            "sender_user_id": "colleague-user-1",
            "sender_open_dingtalk_id": "colleague-open-id",
            "raw_payload": {"messageAiSendFlag": "DWS"},
        }
    )
    monkeypatch.setenv("CEO_AGENT_NAMES", "磊哥")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)
    _pin_principal_identity(worker)

    assert worker.produce_once(max_tasks=1) == 1

    pending_tasks = worker.store.list_reply_tasks(statuses=("pending",), limit=10)
    assert len(pending_tasks) == 1
    assert pending_tasks[0].trigger_message_id == "msg-colleague-agent"


def test_principal_message_naming_the_agent_triggers_reply(
    tmp_path: Path, monkeypatch
):
    """`@磊哥` from the principal is an instruction, not conversation history.

    In a group the principal's own messages are read as history and close what
    was pending. Naming the agent is the exception: there is nobody else in the
    room it could be addressed to.
    """
    monkeypatch.setenv("CEO_AGENT_NAMES", "磊哥")
    trigger = message(
        "@磊哥 你最近在忙什么",
        message_id="msg-principal-instruction",
    ).model_copy(
        update={
            "sender_name": "磊哥",
            "sender_user_id": None,
            "sender_open_dingtalk_id": "current-open-id",
        }
    )
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)
    _pin_principal_identity(worker)

    assert worker.produce_once(max_tasks=1) == 1

    pending_tasks = worker.store.list_reply_tasks(statuses=("pending",), limit=10)
    assert len(pending_tasks) == 1
    assert pending_tasks[0].trigger_message_id == "msg-principal-instruction"


def _principal_voice(title: str = "磊哥", single_chat: bool = True, text: str | None = None):
    spoken = message(
        text or "你帮我看看行不行\n[语音消息](mediaId=@abc)",
        message_id="msg-principal-voice",
        single_chat=single_chat,
    ).model_copy(
        update={
            "sender_name": "磊哥",
            "sender_user_id": None,
            "sender_open_dingtalk_id": "current-open-id",
            "conversation_title": title,
        }
    )
    chat = conversation(single_chat=single_chat).model_copy(update={"title": title})
    return chat, spoken


def test_principal_voice_in_the_agent_chat_triggers_reply(tmp_path: Path, monkeypatch):
    """A voice cannot carry `@磊哥`; in the agent's own chat it is the instruction."""
    monkeypatch.setenv("CEO_AGENT_NAMES", "磊哥")
    chat, spoken = _principal_voice()
    dws = FakeDws([chat], {"cid-1": [spoken]})
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)
    _pin_principal_identity(worker)

    assert worker.produce_once(max_tasks=1) == 1

    pending_tasks = worker.store.list_reply_tasks(statuses=("pending",), limit=10)
    assert [task.trigger_message_id for task in pending_tasks] == ["msg-principal-voice"]


@pytest.mark.parametrize("title,single_chat,text", [
    ("Casey", True, None),                      # the principal's voice to a colleague
    ("磊哥", False, None),                      # a group is not the agent's own chat
    ("磊哥", True, "不带语音的一句话"),          # text in the agent chat stays history
])
def test_other_principal_messages_stay_history(
    tmp_path: Path, monkeypatch, title, single_chat, text,
):
    monkeypatch.setenv("CEO_AGENT_NAMES", "磊哥")
    chat, spoken = _principal_voice(title, single_chat, text)
    dws = FakeDws([chat], {"cid-1": [spoken]})
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)
    _pin_principal_identity(worker)

    assert worker.produce_once(max_tasks=1) == 0
    assert worker.store.list_reply_tasks(statuses=("pending",), limit=10) == []


def test_principal_group_message_without_the_agent_name_is_not_a_trigger(
    tmp_path: Path, monkeypatch
):
    """Everything else the principal says in a room stays history."""
    monkeypatch.setenv("CEO_AGENT_NAMES", "磊哥")
    spoken = message(
        "@Casey Huang(Casey) 参考一下",
        message_id="msg-principal-spoken",
    ).model_copy(
        update={
            "sender_name": "磊哥",
            "sender_user_id": None,
            "sender_open_dingtalk_id": "current-open-id",
        }
    )
    dws = FakeDws([conversation()], {"cid-1": [spoken]})
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)
    _pin_principal_identity(worker)

    assert worker.produce_once(max_tasks=1) == 0
    assert worker.store.list_reply_tasks(statuses=("pending",), limit=10) == []


def test_our_own_group_delivery_naming_the_agent_is_not_a_trigger(
    tmp_path: Path, monkeypatch
):
    """Our own replies name the agent too, and must not answer themselves."""
    monkeypatch.setenv("CEO_AGENT_NAMES", "磊哥")
    delivery = message(
        "@磊哥 已按你的口径收口。（by磊哥分身）",
        message_id="msg-own-group-delivery",
    ).model_copy(
        update={
            "sender_name": "磊哥",
            "sender_user_id": None,
            "sender_open_dingtalk_id": "current-open-id",
            "raw_payload": {"messageAiSendFlag": "DWS"},
        }
    )
    dws = FakeDws([conversation()], {"cid-1": [delivery]})
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)
    _pin_principal_identity(worker)

    assert worker.produce_once(max_tasks=1) == 0
    assert worker.store.list_reply_tasks(statuses=("pending",), limit=10) == []


def test_no_reply_agent_envelope_reaction_adds_emoji_without_text_reply(
    tmp_path: Path,
    monkeypatch,
):
    trigger = message(
        "[群公告]群公告@所有人 咱们大问题都改的差不多了，日清并重新打包。",
    )
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    envelope = AgentEnvelope.model_validate(
        {
            "kind": "no_action",
            "user_response": {
                "mode": "no_reply",
                "text": "",
                "sensitivity_kind": "general",
            },
            "system_actions": [
                {
                    "type": "dws_message_reaction",
                    "reaction_type": "emoji",
                    "emoji": "👍",
                }
            ],
            "domain_payload": {},
            "audit": {
                "summary": "群公告无需正式回复，但适合用表情表示支持。",
                "documents": [],
                "confidence": 0.9,
            },
        }
    )
    codex = FakeEnvelopeCodex(envelope)
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=False)
    script_completed_result(worker, operation_id="reaction-add")

    worker.run_once()

    attempt = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"
    assert dws.message_emojis == []
    assert codex.calls == []
    assert final_sent(dws) == []


def test_no_reply_agent_envelope_reaction_strips_square_brackets(
    tmp_path: Path,
    monkeypatch,
):
    trigger = message(
        "[群公告]群公告@所有人 咱们大问题都改的差不多了，日清并重新打包。",
    )
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    envelope = AgentEnvelope.model_validate(
        {
            "kind": "no_action",
            "user_response": {
                "mode": "no_reply",
                "text": "",
                "sensitivity_kind": "general",
            },
            "system_actions": [
                {
                    "type": "dws_message_reaction",
                    "reaction_type": "emoji",
                    "emoji": "[👍]",
                }
            ],
            "domain_payload": {},
            "audit": {
                "summary": "群公告无需正式回复，但适合用表情表示支持。",
                "documents": [],
                "confidence": 0.9,
            },
        }
    )
    codex = FakeEnvelopeCodex(envelope)
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=False)
    script_completed_result(worker, operation_id="reaction-normalize")

    worker.run_once()

    assert dws.message_emojis == []
    assert codex.calls == []
    assert final_sent(dws) == []


def test_no_reply_agent_envelope_text_emotion_creates_and_adds_reaction(
    tmp_path: Path,
    monkeypatch,
):
    trigger = message(
        "@Alex Chen(明哥) Hello磊哥，有后端开发工程师面试，我们线上等您哈"
    )
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    envelope = AgentEnvelope.model_validate(
        {
            "kind": "no_action",
            "user_response": {
                "mode": "no_reply",
                "text": "",
                "sensitivity_kind": "general",
            },
            "system_actions": [
                {
                    "type": "dws_message_reaction",
                    "reaction_type": "text_emotion",
                    "text": "我去摇人",
                }
            ],
            "domain_payload": {},
            "audit": {
                "summary": "只是呼叫本人进入会议，用文字表情轻量承接。",
                "documents": [],
                "confidence": 0.9,
            },
        }
    )
    codex = FakeEnvelopeCodex(envelope)
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=False)
    script_completed_result(worker, operation_id="reaction-create")

    worker.run_once()

    attempt = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"
    assert attempt.send_error == ""
    assert dws.created_text_emotions == [("处理中", "处理中", "")]
    assert dws.message_text_emotions == []
    assert final_sent(dws) == []


def test_worker_creates_markdown_doc_for_long_reply_before_sending(
    tmp_path: Path,
    monkeypatch,
):
    trigger = message("@Alex Chen(明哥) 帮我看下")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="A" * 6000,
            sensitivity_kind=SensitivityKind.GENERAL,
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=False)
    script_completed_result(worker, operation_id="long-reply")

    worker.run_once()

    sent = final_sent(dws)
    sent_at_users = final_sent_at_users(dws)
    assert dws.created_markdown_docs == []
    assert dws.doc_editor_permissions == []
    assert sent == []
    assert sent_at_users == []
    assert "帮我看下" in agent_prompt(worker)


def test_worker_falls_back_to_chunked_reply_when_automatic_long_reply_doc_fails(
    tmp_path: Path,
    monkeypatch,
):
    trigger = message("@Alex Chen(明哥) 帮我看下")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    monkeypatch.setattr(
        dws,
        "create_markdown_doc",
        lambda name, content: {"result": {"name": name}},
    )
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="A" * 6000,
            sensitivity_kind=SensitivityKind.GENERAL,
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=False)
    script_completed_result(worker, operation_id="long-reply-no-service-fallback")

    worker.run_once()

    sent = final_sent(dws)
    assert sent == []
    assert dws.created_markdown_docs == []
    attempt = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert attempt is not None
    assert attempt.send_status == "completed"
    assert attempt.send_error == ""


def test_worker_creates_markdown_doc_when_decision_requests_document_reply(
    tmp_path: Path,
    monkeypatch,
):
    trigger = message("@Alex Chen(明哥) 写一版方案")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="# 方案\n\n先按 A 路径推进。",
            sensitivity_kind=SensitivityKind.GENERAL,
            system_actions=[
                {"type": "send_dingtalk_reply", "reply_text_ref": "user_response.text"},
                {
                    "type": "dws_markdown_document_reply",
                    "reply_text_ref": "user_response.text",
                    "title": "方案建议",
                },
            ],
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=False)
    script_completed_result(worker, operation_id="document-reply")

    worker.run_once()

    sent = final_sent(dws)
    assert dws.created_markdown_docs == []
    assert dws.doc_editor_permissions == []
    assert sent == []
    assert "写一版方案" in agent_prompt(worker)


def test_worker_falls_back_when_explicit_document_create_has_no_url(
    tmp_path: Path,
    monkeypatch,
):
    trigger = message("@Alex Chen(明哥) 写一版方案")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})

    def create_doc_without_url(name: str, content: str) -> dict:
        dws.created_markdown_docs.append((name, content))
        return {"result": {"name": name}}

    monkeypatch.setattr(dws, "create_markdown_doc", create_doc_without_url)
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="# 方案\n\n先按 A 路径推进。",
            sensitivity_kind=SensitivityKind.GENERAL,
            system_actions=[
                {"type": "send_dingtalk_reply", "reply_text_ref": "user_response.text"},
                {
                    "type": "dws_markdown_document_reply",
                    "reply_text_ref": "user_response.text",
                    "title": "方案建议",
                },
            ],
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=False)
    script_agent_result(
        worker,
        # A document that came back without a URL is a technical failure. Only
        # a typed rule decision may end needs_human (typed result contract,
        # 2026-09-22), so this ends failed.
        explicit_agent_result(
            ScriptOutcome.FAILED,
            "document creation returned no URL",
            code="document_creation_no_url",
        ),
    )

    worker.run_once()

    assert final_sent(dws) == []
    attempt = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "failed"
    assert attempt.send_error == "document_creation_no_url"
    assert dws.created_markdown_docs == []


def test_worker_falls_back_to_chunked_reply_when_automatic_doc_permission_fails(
    tmp_path: Path,
    monkeypatch,
):
    trigger = message("@Alex Chen(明哥) 写一版方案")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.doc_editor_permission_error = DwsError("doc permission add failed")
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="A" * 6000,
            sensitivity_kind=SensitivityKind.GENERAL,
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=False)
    script_completed_result(worker, operation_id="long-reply-permission")

    worker.run_once()

    attempts = reply_action_snapshot(worker.store)[:10]
    assert dws.created_markdown_docs == []
    assert dws.doc_editor_permissions == []
    sent = final_sent(dws)
    assert sent == []
    assert attempts[-1].send_status == "completed"
    assert attempts[-1].send_error == ""


def test_worker_keeps_explicit_document_reply_failed_when_permission_fails(
    tmp_path: Path,
    monkeypatch,
):
    trigger = message("@Alex Chen(明哥) 写一版方案")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.doc_editor_permission_error = DwsError("doc permission add failed")
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="# 方案\n\n先按 A 路径推进。",
            sensitivity_kind=SensitivityKind.GENERAL,
            system_actions=[
                {"type": "send_dingtalk_reply", "reply_text_ref": "user_response.text"},
                {
                    "type": "dws_markdown_document_reply",
                    "reply_text_ref": "user_response.text",
                    "title": "方案建议",
                },
            ],
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=False)
    script_agent_result(
        worker,
        # A permission API error is a technical failure, not a rule decision:
        # it ends failed (typed result contract, 2026-09-22).
        explicit_agent_result(
            ScriptOutcome.FAILED,
            "doc permission add failed",
            code="doc_permission_failed",
        ),
    )

    worker.run_once()

    assert final_sent(dws) == []
    attempt = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert attempt is not None
    assert attempt.send_status == "failed"
    assert attempt.send_error == "doc_permission_failed"
    assert dws.doc_editor_permissions == []


def test_worker_does_not_fallback_group_send_when_native_reply_visibility_unconfirmed(
    tmp_path: Path,
    monkeypatch,
):
    monkeypatch.setenv("CEO_REPLY_VISIBILITY_RECHECK_SECONDS", "0")
    trigger = message("@Alex Chen(明哥) 帮我看下")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.reply_visible = False
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="A" * 6000,
            sensitivity_kind=SensitivityKind.GENERAL,
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=False)
    script_completed_result(worker, operation_id="native-visible-reply")

    worker.run_once()

    assert dws.created_markdown_docs == []
    assert dws.reply_messages == []
    sent = final_sent(dws)
    assert sent == []
    assert final_sent_at_users(dws) == []
    attempt = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert attempt is not None
    assert attempt.send_status == "completed"
    sent_reply = worker.store.get_sent_reply("cid-1", "msg-1")
    assert sent_reply is None


def test_queued_task_falls_back_to_trigger_when_context_read_fails(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "@Alex Chen(明哥) 这是新的工作流，效率可以提升很多",
        message_id="msg-context-error",
    )
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.mentioned_messages = {"cid-1": [trigger]}
    dws.read_errors["cid-1"] = DwsError("forbidden request", code="1001")
    dws.unread_errors["cid-1"] = DwsError("forbidden request", code="1001")
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="这个方向可以")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    runner = script_completed_result(worker, operation_id="context-read-failed")
    worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="MKT core",
        single_chat=False,
        trigger_message_id=trigger.open_message_id,
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
    )

    assert worker.consume_once() == 1

    assert len(runner.calls) == 1
    assert "这是新的工作流" in runner.calls[0][2].trigger_text
    assert codex.calls == []
    assert final_sent(dws) == []
    attempt = worker.store.get_latest_reply_attempt_for_trigger(
        "cid-1",
        "msg-context-error",
    )
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"
    errors = worker.store.list_errors(limit=10)
    assert errors == []
    assert dws.recent_message_reads[0] == "cid-1"
    assert dws.recent_message_reads.count("cid-1") == 1
    assert dws.unread_message_reads == []


def test_fast_path_backoff_skips_when_current_user_replied_after_trigger(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？", message_id="msg-unread")
    manual_reply = principal_message(
        "我已经处理了",
        message_id="msg-principal-after",
        create_time="2026-05-13 18:01:00",
    )
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.mentioned_messages = {"cid-1": [trigger]}
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            audit_summary="本人已经处理，无需再次回复。",
        )
    )
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        fast_path_unread_backoff=timedelta(minutes=5),
    )

    assert worker.produce_once() == 1
    dws.conversations = []
    dws.messages = {"cid-1": [trigger, manual_reply]}
    dws.unread_messages = {"cid-1": []}
    worker.now_provider = lambda: fixed_worker_now() + timedelta(minutes=6)
    script_no_action(worker)
    assert worker.run_once() is None

    assert worker.store.count_reply_tasks(status="done") == 1
    attempts = reply_action_snapshot(worker.store)[:10]
    assert len(attempts) == 1
    assert attempts[0].action == "agent_run"
    assert attempts[0].send_status == "skipped"
    assert len(agent_runner(worker).calls) == 1
    assert "我已经处理了" in agent_prompt(worker)
    assert codex.calls == []
    assert final_sent(dws) == []


def test_fast_path_backoff_skips_when_trigger_was_recalled_after_wait(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？", message_id="msg-unread")
    recalled_trigger = trigger.model_copy(
        update={"raw_payload": {"messageStatus": "recalled"}}
    )
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.mentioned_messages = {"cid-1": [trigger]}
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY, audit_summary="消息已撤回，无需回复。"
        )
    )
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        fast_path_unread_backoff=timedelta(minutes=5),
    )

    assert worker.produce_once() == 1
    dws.conversations = []
    dws.messages = {"cid-1": [recalled_trigger]}
    dws.unread_messages = {"cid-1": []}
    worker.now_provider = lambda: fixed_worker_now() + timedelta(minutes=6)
    script_no_action(worker)
    assert worker.run_once() is None

    assert dws.messages_by_id_reads == []
    assert worker.store.count_reply_tasks(status="done") == 1
    attempts = reply_action_snapshot(worker.store)[:10]
    assert len(attempts) == 1
    assert attempts[0].action == "agent_run"
    assert attempts[0].send_status == "skipped"
    assert len(agent_runner(worker).calls) == 1
    assert agent_runner(worker).calls[0][2].trigger_message_id == "msg-unread"
    assert codex.calls == []
    assert final_sent(dws) == []


def test_produce_once_fast_path_skips_unread_conversations_unchanged_since_last_check(
    tmp_path: Path, monkeypatch
):
    old_conversation = DingTalkConversation(
        open_conversation_id="cid-old",
        title="旧未读",
        single_chat=False,
        unread_point=2,
        last_message_create_at=1778662800000,
    )
    new_conversation = DingTalkConversation(
        open_conversation_id="cid-new",
        title="新未读",
        single_chat=False,
        unread_point=1,
        last_message_create_at=1778666400000,
    )
    new_trigger = message(
        "@Alex Chen(明哥) 新问题",
        message_id="msg-new",
    )
    new_trigger.open_conversation_id = "cid-new"
    dws = FakeDws(
        [old_conversation, new_conversation],
        {
            "cid-old": [message("@Alex Chen(明哥) 旧问题", message_id="msg-old")],
            "cid-new": [new_trigger],
        },
        unread_messages={"cid-new": [new_trigger]},
    )
    dws.mentioned_messages = {"cid-new": [new_trigger]}
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    worker.store.set_service_state(
        "message_fast_path_checked_at",
        "2026-05-13T09:30:00+00:00",
    )

    queued = worker.produce_once()

    assert queued == 1
    assert dws.unread_message_reads == ["cid-new"]
    assert dws.recent_message_reads == []


def _recoverable_single_chat_worker(tmp_path: Path, monkeypatch):
    old_message = message("之前处理过", message_id="msg-seen", single_chat=True)
    new_message = message("补充一下", message_id="msg-new", single_chat=True)
    new_message.create_time = "2026-05-13 18:05:00"
    dws = FakeDws([], {"cid-recovered": [old_message, new_message]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    worker.store.upsert_conversation(conversation_id="cid-recovered", title="最近处理过的单聊", single_chat=True)
    worker.store.mark_seen("msg-seen", "cid-recovered")
    return worker, dws


def test_produce_once_never_recovers_recent_conversations_without_the_flag(
    tmp_path: Path, monkeypatch
):
    worker, dws = _recoverable_single_chat_worker(tmp_path, monkeypatch)

    queued = worker.produce_once()

    assert queued == 0
    assert dws.recent_message_reads == []
    assert dws.unread_message_reads == []
    assert worker.store.count_reply_tasks(status="pending") == 0


def test_produce_once_recovery_flag_widens_the_read(
    tmp_path: Path, monkeypatch
):
    worker, dws = _recoverable_single_chat_worker(tmp_path, monkeypatch)

    queued = worker.produce_once(recovery=True)

    assert queued == 1
    assert dws.recent_message_reads == ["cid-recovered"]
    assert dws.unread_message_reads == []
    assert worker.store.count_reply_tasks(status="pending") == 1


def test_produce_once_recovery_does_not_recover_recent_group_conversations(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws([], {"cid-group": [message("群里补充一下")]})
    dws.read_errors["cid-group"] = DwsError("forbidden request", code="1001")
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    worker.store.upsert_conversation(conversation_id="cid-group", title="最近处理过的群聊", single_chat=False)
    worker.store.mark_seen("msg-seen-group", "cid-group")

    queued = worker.produce_once(recovery=True)

    assert queued == 0
    assert dws.recent_message_reads == []
    assert dws.unread_message_reads == []
    assert worker.store.list_errors() == []
    assert worker.store.count_reply_tasks(status="pending") == 0


def test_current_user_candidate_filter_uses_only_local_identity_cache(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws([], {}, current_user_error=RuntimeError("remote lookup"))
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    current_user_message = message(
        "我自己发的",
        sender_user_id="principal-user-1",
    )
    unknown_sender_message = message(
        "未知 sender",
        sender_user_id=None,
    )

    assert worker._is_current_user_message_for_candidate_filter(current_user_message)
    assert (
        worker._is_current_user_message_for_candidate_filter(unknown_sender_message)
        is False
    )
    assert dws.current_user_checks == []


def test_produce_once_checks_dws_upgrade_once_per_local_day(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws([], {})
    dws.upgrade_check_response = {
        "current_version": "v1.0.26",
        "latest_version": "v1.0.32",
        "needs_upgrade": True,
    }
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    assert worker.produce_once() == 0
    assert worker.produce_once() == 0

    assert dws.upgrade_check_calls == 1
    assert dws.upgrade_calls == 1
    assert worker.store.get_service_state("dws_upgrade_checked_date") == "2026-05-13"


def test_produce_once_records_dws_upgrade_check_failure_in_service_state(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.upgrade_check_error = RuntimeError("upgrade service unavailable")
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    assert worker.produce_once() == 1
    assert worker.produce_once() == 0

    assert dws.upgrade_check_calls == 1
    assert worker.store.count_reply_tasks(status="pending") == 1
    errors = worker.store.list_errors()
    assert errors == []
    state = json.loads(worker.store.get_service_state("dws_upgrade_check_result"))
    assert state["status"] == "check_failed"
    assert "upgrade service unavailable" in state["detail"]
    assert worker.store.get_service_state("dws_upgrade_checked_date") == "2026-05-13"


def test_produce_once_records_dws_upgrade_install_failure_without_blocking_messages(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.upgrade_check_response = {
        "current_version": "v1.0.26",
        "latest_version": "v1.0.32",
        "needs_upgrade": True,
    }
    dws.upgrade_install_error = RuntimeError("upgrade install unavailable")
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    assert worker.produce_once() == 1
    assert worker.produce_once() == 0

    assert dws.upgrade_check_calls == 1
    assert dws.upgrade_calls == 1
    assert worker.store.count_reply_tasks(status="pending") == 1
    errors = worker.store.list_errors()
    assert len(errors) == 1
    assert errors[0].kind == "dws_upgrade"
    assert "upgrade install unavailable" in errors[0].detail
    assert worker.store.get_service_state("dws_upgrade_checked_date") == "2026-05-13"


def test_produce_once_refreshes_org_cache_once_per_seven_days(
    tmp_path: Path, monkeypatch
):
    calls = []

    def fake_refresh_org_cache(store, dws):
        calls.append((store, dws))
        return 3

    monkeypatch.setattr(worker_module, "refresh_org_cache", fake_refresh_org_cache)
    dws = FakeDws([], {})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    assert worker.produce_once() == 0
    assert worker.produce_once() == 0

    assert len(calls) == 1
    assert calls[0][1] is dws
    assert worker.store.get_service_state("org_cache_refreshed_date") == "2026-05-13"


def test_produce_once_refreshes_org_cache_after_seven_days(tmp_path: Path, monkeypatch):
    calls = []

    def fake_refresh_org_cache(store, dws):
        calls.append((store, dws))
        return 3

    monkeypatch.setattr(worker_module, "refresh_org_cache", fake_refresh_org_cache)
    dws = FakeDws([], {})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    worker.store.set_service_state("org_cache_refreshed_date", "2026-05-06")

    assert worker.produce_once() == 0

    assert len(calls) == 1
    assert worker.store.get_service_state("org_cache_refreshed_date") == "2026-05-13"


def test_produce_once_refreshes_org_cache_when_refresh_date_is_invalid(
    tmp_path: Path, monkeypatch
):
    calls = []

    def fake_refresh_org_cache(store, dws):
        calls.append((store, dws))
        return 3

    monkeypatch.setattr(worker_module, "refresh_org_cache", fake_refresh_org_cache)
    dws = FakeDws([], {})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    worker.store.set_service_state("org_cache_refreshed_date", "invalid")

    assert worker.produce_once() == 0

    assert len(calls) == 1
    assert worker.store.get_service_state("org_cache_refreshed_date") == "2026-05-13"


def test_produce_once_records_org_cache_refresh_failure_without_blocking_messages(
    tmp_path: Path, monkeypatch
):
    def fake_refresh_org_cache(store, dws):
        raise RuntimeError("contact service unavailable")

    monkeypatch.setattr(worker_module, "refresh_org_cache", fake_refresh_org_cache)
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    assert worker.produce_once() == 1
    assert worker.produce_once() == 0

    assert worker.store.count_reply_tasks(status="pending") == 1
    errors = worker.store.list_errors()
    assert len(errors) == 1
    assert errors[0].kind == "org_cache_refresh"
    assert "contact service unavailable" in errors[0].detail
    assert worker.store.get_service_state("org_cache_refreshed_date") == "2026-05-13"


def test_produce_once_skips_messages_older_than_local_24_hour_window(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个旧消息不用处理？")
    trigger.create_time = "2026-05-13 00:59:59"
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    queued = worker.produce_once()

    assert queued == 0
    assert codex.calls == []
    assert worker.store.count_reply_tasks(status="pending") == 0
    assert worker.store.count_reply_tasks(status="done") == 0
    assert worker.store.has_seen("msg-1") is True


def test_produce_once_uses_beijing_message_time_against_local_24_hour_window(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个消息还在24小时内？")
    trigger.create_time = "2026-05-13 01:00:00"
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    queued = worker.produce_once()

    assert queued == 1
    assert worker.store.count_reply_tasks(status="pending") == 1


def test_repeated_produce_once_does_not_send_processing_ack(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    assert worker.produce_once() == 1
    assert worker.produce_once() == 0

    assert dws.sent == []


def test_consume_once_does_not_send_processing_ack(tmp_path: Path, monkeypatch):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})

    def before_decide(prompt, _session_id):
        assert PROCESSING_ACK not in prompt
        assert dws.sent == []

    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="先按A方案走"),
        before_decide=before_decide,
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    runner = script_completed_result(worker, operation_id="processing-ack-reply")
    worker.produce_once()

    processed = worker.consume_once(max_tasks=1)

    assert processed == 1
    assert len(runner.calls) == 1
    assert PROCESSING_ACK not in runner.calls[0][2].render()
    assert dws.sent == []


def test_repeated_produce_once_does_not_duplicate_pending_task(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    assert worker.produce_once() == 1
    assert worker.produce_once() == 0

    assert worker.store.count_reply_tasks(status="pending") == 1
    assert codex.calls == []


def test_produce_once_treats_configured_agent_name_mention_like_principal_mention(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("CEO_AGENT_NAMES", "磊哥")
    trigger = message("@磊哥 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.mentioned_messages = {"cid-1": [trigger]}
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    assert worker.produce_once() == 1
    task = worker.store.list_reply_tasks(statuses=("pending",), limit=1)[0]
    assert task.trigger_message_id == "msg-1"
    assert task.trigger_text == "@磊哥 这个怎么处理？"
    assert codex.calls == []


def test_produce_once_uses_recent_context_when_unread_read_fails_for_group_mention(
    tmp_path: Path, monkeypatch
):
    notifications = []
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws(
        [conversation()],
        {"cid-1": [trigger]},
        unread_messages={"cid-1": []},
        unread_errors={
            "cid-1": DwsError(
                "business error: SECURITY_CHECK_INVOKE_FAILED",
                code="SECURITY_CHECK_INVOKE_FAILED",
            )
        },
    )
    dws.mentioned_messages = {"cid-1": [trigger]}
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    queued = worker.produce_once()

    assert queued == 1
    assert worker.store.count_reply_tasks(status="pending") == 1
    assert worker.store.count_errors() == 0
    transient_state = json.loads(
        worker.store.get_service_state("dws_transient_error_count:read_unread_messages")
        or "{}"
    )
    assert transient_state["count"] == 1
    assert notifications == []
    assert codex.calls == []


def test_produce_once_falls_back_to_recent_messages_when_unread_shape_is_invalid(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation()],
        {"cid-1": [message("@Alex Chen(明哥) 请确认这条消息。")]},
        unread_messages={"cid-1": []},
        unread_errors={
            "cid-1": DwsError("unread messages response has no ordered message rows")
        },
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    assert worker.produce_once() == 0
    assert dws.unread_message_reads == ["cid-1"]
    assert dws.recent_message_reads == ["cid-1"]
    assert worker.store.count_errors() == 1
    assert worker.store.list_errors()[0].kind == "read_unread_messages"


def test_produce_once_suppresses_repeated_forbidden_unread_reads(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation()],
        {"cid-1": []},
        unread_errors={"cid-1": DwsError("forbidden request", code="1001")},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    assert worker.produce_once() == 0
    assert dws.unread_message_reads == ["cid-1"]
    assert worker.store.count_errors() == 0
    assert worker.store.get_service_state("dws_forbidden_conversations")

    assert worker.produce_once() == 0
    assert dws.unread_message_reads == ["cid-1"]
    assert worker.store.count_errors() == 0
    assert worker.store.count_reply_tasks(status="pending") == 0


def test_produce_once_suppresses_repeated_permission_denied_unread_reads(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation()],
        {"cid-1": []},
        unread_errors={
            "cid-1": DwsError(
                "[AUTH_PERMISSION_DENIED] Permission denied "
                "(operation: chat/list_conversation_message_v2)",
                code="1001",
            )
        },
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    assert worker.produce_once() == 0
    assert dws.unread_message_reads == ["cid-1"]
    assert worker.store.count_errors() == 0
    assert worker.store.get_service_state("dws_forbidden_conversations")

    assert worker.produce_once() == 0
    assert dws.unread_message_reads == ["cid-1"]
    assert worker.store.count_errors() == 0
    assert worker.store.count_reply_tasks(status="pending") == 0


def test_produce_once_does_not_cache_authorization_errors_as_forbidden_reads(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation()],
        {"cid-1": []},
        unread_errors={
            "cid-1": DwsError(
                "dws command failed with exit code 4; code=AGENT_CODE_NOT_EXISTS",
                code="AGENT_CODE_NOT_EXISTS",
            )
        },
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    assert worker.produce_once() == 0
    assert dws.unread_message_reads == ["cid-1"]
    assert worker.store.count_errors() == 1
    assert not worker.store.get_service_state("dws_forbidden_conversations")

    assert worker.produce_once() == 0
    assert dws.unread_message_reads == ["cid-1", "cid-1"]
    assert worker.store.count_errors() == 2
    assert worker.store.count_reply_tasks(status="pending") == 0


def test_produce_once_starts_pat_authorization_without_forbidden_read_cache(
    tmp_path: Path, monkeypatch
):
    notifications = []
    pat_error = DwsError(
        "dws command failed with exit code 4; code=PAT_MEDIUM_RISK_NO_PERMISSION",
        code="PAT_MEDIUM_RISK_NO_PERMISSION",
        required_scopes=["chat.message:list"],
    )
    dws = FakeDws(
        [conversation()],
        {"cid-1": []},
        unread_errors={"cid-1": pat_error},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    assert worker.produce_once() == 0
    assert dws.unread_message_reads == ["cid-1"]
    assert dws.pat_authorization_scopes == [["chat.message:list"]]
    assert worker.store.count_errors() == 0
    assert not worker.store.get_service_state("dws_forbidden_conversations")
    assert any(
        notification["title"] == "CEO DWS PAT authorization required"
        for notification in notifications
    )

    assert worker.produce_once() == 0
    assert dws.unread_message_reads == ["cid-1", "cid-1"]
    assert dws.pat_authorization_scopes == [["chat.message:list"]]
    assert worker.store.count_errors() == 0
    assert worker.store.count_reply_tasks(status="pending") == 0


def test_forbidden_read_cache_only_suppresses_during_short_cooldown(
    tmp_path: Path, monkeypatch
):
    trigger = message("窗口打开时也要能恢复", single_chat=True)
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="test")),
        monkeypatch,
    )
    forbidden_until = (
        fixed_worker_now().astimezone(ZoneInfo("UTC"))
        + worker_module.DWS_FORBIDDEN_CONVERSATION_COOLDOWN
        - timedelta(seconds=1)
    ).isoformat()
    worker.store.set_service_state(
        "dws_forbidden_conversations",
        json.dumps({"cid-1": forbidden_until}),
    )

    messages = worker._read_conversation_messages(
        "read_recent_messages",
        conversation(single_chat=True),
        lambda: dws.read_recent_messages(conversation(single_chat=True)),
        default=[],
    )

    assert messages == []
    assert dws.recent_message_reads == []


def test_stale_forbidden_read_cache_does_not_block_recovered_single_chat(
    tmp_path: Path, monkeypatch
):
    trigger = message("窗口打开时也要能恢复", single_chat=True)
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="test")),
        monkeypatch,
    )
    forbidden_until = (
        fixed_worker_now().astimezone(ZoneInfo("UTC"))
        + worker_module.DWS_FORBIDDEN_CONVERSATION_COOLDOWN
        + timedelta(hours=1)
    ).isoformat()
    worker.store.set_service_state(
        "dws_forbidden_conversations",
        json.dumps({"cid-1": forbidden_until}),
    )

    messages = worker._read_conversation_messages(
        "read_recent_messages",
        conversation(single_chat=True),
        lambda: dws.read_recent_messages(conversation(single_chat=True)),
        default=[],
    )

    assert [item.open_message_id for item in messages] == [trigger.open_message_id]
    assert dws.recent_message_reads == ["cid-1"]
    assert (
        json.loads(
            worker.store.get_service_state("dws_forbidden_conversations") or "{}"
        )
        == {}
    )


def test_produce_once_does_not_notify_when_only_recent_context_read_fails(
    tmp_path: Path, monkeypatch
):
    notifications = []
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws(
        [conversation()],
        {"cid-1": []},
        unread_messages={"cid-1": [trigger]},
        read_errors={"cid-1": DwsError("temporary SYSTEM_ERROR", code="SYSTEM_ERROR")},
    )
    dws.mentioned_messages = {"cid-1": [trigger]}
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    queued = worker.produce_once()

    assert queued == 1
    assert worker.store.count_reply_tasks(status="pending") == 1
    assert worker.store.count_errors() == 0
    assert notifications == []
    assert codex.calls == []


def test_consume_once_processes_queued_task(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("CEO_FEEDBACK_SPIKE_VERCEL_BASE_URL", raising=False)
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="先按A方案走")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    runner = script_completed_result(worker, operation_id="queued-task-reply")
    worker.produce_once()

    processed = worker.consume_once(max_tasks=1)

    assert processed == 1
    assert worker.store.count_reply_tasks(status="done") == 1
    assert len(runner.calls) == 1
    assert runner.calls[0][2].trigger_message_id == trigger.open_message_id
    assert final_sent(dws) == []


def test_consume_once_processes_ordinary_pending_queue_in_order(
    tmp_path: Path, monkeypatch
):
    first = message("@Alex Chen(明哥) 先处理这条")
    second = message("@Alex Chen(明哥) 先对账这条")
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [first, second]}),
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="unused")),
        monkeypatch,
    )
    worker.store.enqueue_reply_task(
        conversation_id=first.open_conversation_id,
        conversation_title=first.conversation_title,
        single_chat=first.single_chat,
        trigger_message_id=first.open_message_id,
        trigger_create_time=first.create_time,
        trigger_sender=first.sender_name,
        trigger_text=first.content,
        trigger_message_json=first.model_dump_json(),
    )
    worker.store.enqueue_reply_task(
        conversation_id=second.open_conversation_id,
        conversation_title=second.conversation_title,
        single_chat=second.single_chat,
        trigger_message_id=second.open_message_id,
        trigger_create_time=second.create_time,
        trigger_sender=second.sender_name,
        trigger_text=second.content,
        trigger_message_json=second.model_dump_json(),
    )
    priority = worker.store.peek_reply_tasks(limit=10)[0]
    claimed_task_ids: list[int] = []
    monkeypatch.setattr(
        worker,
        "_process_queued_task",
        lambda _conversation, task: claimed_task_ids.append(task.id) or True,
    )

    assert worker.consume_once(max_tasks=1) == 1

    assert claimed_task_ids == [priority.id]


def test_consumer_does_not_claim_task_when_required_gate_is_not_ready(
    tmp_path, monkeypatch
):
    worker = make_worker(
        tmp_path,
        FakeDws([], {}),
        FakeCodex([]),
        monkeypatch,
        channel_gates={
            "dingtalk": FixedGate("dingtalk", ChannelGateState.UNAVAILABLE),
            "lark": FixedGate("lark", ChannelGateState.READY),
        },
    )
    trigger = message("@Alex Chen 看一下")
    worker.store.enqueue_reply_task(
        conversation_id=trigger.open_conversation_id,
        conversation_title=trigger.conversation_title,
        single_chat=trigger.single_chat,
        trigger_message_id=trigger.open_message_id,
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
    )
    task_id = worker.store.peek_reply_tasks(limit=1)[0].id

    assert worker.consume_once() == 0

    task = worker.store.get_reply_task(task_id)
    assert task is not None
    assert task.status == "pending"
    assert task.attempts == 0


def test_channel_gate_preserves_last_success_when_later_check_fails(
    tmp_path, monkeypatch
):
    gate = FixedGate("dingtalk", ChannelGateState.READY)
    worker = make_worker(
        tmp_path,
        FakeDws([], {}),
        FakeCodex([]),
        monkeypatch,
        channel_gates={"dingtalk": gate},
    )

    worker._channel_result("dingtalk")
    last_success = worker.store.get_service_state("channel_gate_last_success:dingtalk")

    gate.state = ChannelGateState.UNAVAILABLE
    worker._pass_channel_results.clear()
    worker._channel_result("dingtalk")

    assert last_success == "2026-05-13T17:00:00+00:00"
    assert (
        worker.store.get_service_state("channel_gate_last_success:dingtalk")
        == last_success
    )
    gate_state = json.loads(worker.store.get_service_state("channel_gate:dingtalk"))
    assert gate_state["status"] == "unavailable"


def test_lark_non_ready_keeps_referencing_task_pending_and_checks_each_gate_once(
    tmp_path, monkeypatch
):
    trigger = message("https://example.feishu.cn/docx/abc 这份文档怎么处理？")
    dingtalk_gate = FixedGate("dingtalk", ChannelGateState.READY)
    lark_gate = FixedGate("lark", ChannelGateState.UNAVAILABLE)
    worker = make_worker(
        tmp_path,
        FakeDws([], {}),
        FakeCodex([]),
        monkeypatch,
        channel_gates={"dingtalk": dingtalk_gate, "lark": lark_gate},
    )
    worker.store.enqueue_reply_task(
        conversation_id=trigger.open_conversation_id,
        conversation_title=trigger.conversation_title,
        single_chat=trigger.single_chat,
        trigger_message_id=trigger.open_message_id,
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
    )
    task_id = worker.store.peek_reply_tasks(limit=1)[0].id

    assert worker.consume_once(max_tasks=1) == 0

    task = worker.store.get_reply_task(task_id)
    assert task is not None
    assert task.status == "pending"
    assert task.attempts == 0
    assert dingtalk_gate.calls == 1
    assert lark_gate.calls == 1


def test_lark_blocked_task_does_not_block_later_dingtalk_task(tmp_path, monkeypatch):
    dingtalk_gate = FixedGate("dingtalk", ChannelGateState.READY)
    lark_gate = FixedGate("lark", ChannelGateState.UNAVAILABLE)
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    runner = FakeAgentResultRunner(store)
    worker = worker_module.DingTalkAutoReplyWorker(
        store=store,
        dws=FakeDws([], {}),
        codex=FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        now_provider=fixed_worker_now,
        channel_gates={"dingtalk": dingtalk_gate, "lark": lark_gate},
    )
    worker._test_agent_runner = runner
    worker.agent_orchestrator = FakeAgentOrchestrator(worker)
    lark_triggers = [
        message(
            f"https://example.feishu.cn/docx/{index} 这份文档怎么处理？",
            message_id=f"msg-lark-{index}",
        )
        for index in range(201)
    ]
    dingtalk_trigger = message(
        "系统通知",
        message_id="msg-dingtalk",
        message_type="system",
    )
    for trigger in (*lark_triggers, dingtalk_trigger):
        store.enqueue_reply_task(
            conversation_id=trigger.open_conversation_id,
            conversation_title=trigger.conversation_title,
            single_chat=trigger.single_chat,
            trigger_message_id=trigger.open_message_id,
            trigger_create_time=trigger.create_time,
            trigger_sender=trigger.sender_name,
            trigger_text=trigger.content,
            trigger_message_json=trigger.model_dump_json(),
        )
    all_tasks = store.peek_reply_tasks(limit=202)
    blocked_ids = [task.id for task in all_tasks[:-1]]
    processable_id = all_tasks[-1].id

    script_no_action(worker)
    assert worker.consume_once(max_tasks=1) == 1

    processable = store.get_reply_task(processable_id)
    blocked = [store.get_reply_task(task_id) for task_id in blocked_ids]
    assert all(task is not None for task in blocked)
    assert all(task.status == "pending" for task in blocked if task is not None)
    assert all(task.attempts == 0 for task in blocked if task is not None)
    assert processable is not None
    assert processable.status == "done"
    assert processable.attempts == 1
    assert dingtalk_gate.calls == 1
    assert lark_gate.calls == 1


def test_consume_once_does_not_scan_tasks_inserted_after_pass_snapshot(
    tmp_path, monkeypatch
):
    dingtalk_gate = FixedGate("dingtalk", ChannelGateState.READY)
    lark_gate = FixedGate("lark", ChannelGateState.UNAVAILABLE)
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    worker = worker_module.DingTalkAutoReplyWorker(
        store=store,
        dws=FakeDws([], {}),
        codex=FakeCodex([]),
        now_provider=fixed_worker_now,
        channel_gates={"dingtalk": dingtalk_gate, "lark": lark_gate},
    )
    initial = message(
        "https://example.feishu.cn/docx/initial",
        message_id="msg-initial",
    )
    store.enqueue_reply_task(
        conversation_id=initial.open_conversation_id,
        conversation_title=initial.conversation_title,
        single_chat=initial.single_chat,
        trigger_message_id=initial.open_message_id,
        trigger_create_time=initial.create_time,
        trigger_sender=initial.sender_name,
        trigger_text=initial.content,
        trigger_message_json=initial.model_dump_json(),
    )
    original_peek = store.peek_reply_tasks
    peek_calls = 0

    def peek_and_insert(*args, **kwargs):
        nonlocal peek_calls
        peek_calls += 1
        if peek_calls > 2:
            raise AssertionError(
                "consume pass followed tasks inserted after its snapshot"
            )
        page = original_peek(*args, **kwargs)
        inserted = message(
            f"https://example.feishu.cn/docx/inserted-{peek_calls}",
            message_id=f"msg-inserted-{peek_calls}",
        )
        store.enqueue_reply_task(
            conversation_id=inserted.open_conversation_id,
            conversation_title=inserted.conversation_title,
            single_chat=inserted.single_chat,
            trigger_message_id=inserted.open_message_id,
            trigger_create_time=inserted.create_time,
            trigger_sender=inserted.sender_name,
            trigger_text=inserted.content,
            trigger_message_json=inserted.model_dump_json(),
        )
        return page

    monkeypatch.setattr(store, "peek_reply_tasks", peek_and_insert)

    assert worker.consume_once(max_tasks=1) == 0
    assert peek_calls == 2
    assert store.count_reply_tasks(status="pending") == 3


def test_lark_non_ready_is_not_checked_for_dingtalk_only_task(tmp_path, monkeypatch):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dingtalk_gate = FixedGate("dingtalk", ChannelGateState.READY)
    lark_gate = FixedGate("lark", ChannelGateState.UNAVAILABLE)
    worker = make_worker(
        tmp_path,
        FakeDws([], {}),
        FakeCodex([]),
        monkeypatch,
        channel_gates={"dingtalk": dingtalk_gate, "lark": lark_gate},
    )
    worker.store.enqueue_reply_task(
        conversation_id=trigger.open_conversation_id,
        conversation_title=trigger.conversation_title,
        single_chat=trigger.single_chat,
        trigger_message_id=trigger.open_message_id,
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
    )
    task_id = worker.store.peek_reply_tasks(limit=1)[0].id

    worker.consume_once(max_tasks=1)

    task = worker.store.get_reply_task(task_id)
    assert task is not None
    assert task.attempts == 1
    assert dingtalk_gate.calls == 1
    assert lark_gate.calls == 0


def test_consume_once_claims_one_reply_task_at_a_time(tmp_path: Path, monkeypatch):
    class WorkerInterrupted(BaseException):
        pass

    class InterruptingRunner:
        def run(self, _task, _context, **_kwargs):
            raise WorkerInterrupted()

    first = message(
        "@Alex Chen(明哥) 第一条怎么处理？",
        message_id="msg-1",
    )
    second = message(
        "@Alex Chen(明哥) 第二条怎么处理？",
        message_id="msg-2",
    )
    dws = FakeDws(
        [conversation()],
        {"cid-1": [second, first]},
    )

    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex([]),
        monkeypatch,
        scripted_runner=InterruptingRunner(),
    )
    worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=False,
        trigger_message_id=first.open_message_id,
        trigger_create_time=first.create_time,
        trigger_sender=first.sender_name,
        trigger_text=first.content,
        trigger_message_json=first.model_dump_json(),
    )
    worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=False,
        trigger_message_id=second.open_message_id,
        trigger_create_time=second.create_time,
        trigger_sender=second.sender_name,
        trigger_text=second.content,
        trigger_message_json=second.model_dump_json(),
    )

    with pytest.raises(WorkerInterrupted):
        worker.consume_once(max_tasks=2)

    tasks = {
        task.trigger_message_id: task
        for task in worker.store.list_reply_tasks(statuses=("pending", "processing"))
    }
    assert tasks["msg-1"].status == "processing"
    assert tasks["msg-2"].status == "pending"


def test_consume_once_appends_feedback_links_when_configured(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv(
        "CEO_FEEDBACK_SPIKE_VERCEL_BASE_URL",
        "https://feedback.example.com",
    )
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="先按A方案走")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    runner = script_completed_result(worker, operation_id="feedback-configured-reply")
    worker.produce_once()

    processed = worker.consume_once(max_tasks=1)

    assert processed == 1
    assert len(runner.calls) == 1
    assert "feedback.example.com" not in runner.calls[0][2].render()
    assert final_sent(dws) == []
    assert worker.store.get_sent_reply("cid-1", "msg-1") is None
    attempt = reply_action_snapshot(worker.store)[:1][0]
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"


def test_consume_once_uses_required_feedback_prefix_after_unanswered_week(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv(
        "CEO_FEEDBACK_SPIKE_VERCEL_BASE_URL",
        "https://feedback.example.com",
    )
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="先按A方案走")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    runner = script_completed_result(worker, operation_id="feedback-week-reply")
    worker.store.record_sent_reply(
        "cid-1",
        "old-msg-1",
        "旧回复",
        feedback_token="token-old",
    )
    old_reply = worker.store.get_sent_reply("cid-1", "old-msg-1")
    assert old_reply is not None
    with sqlite3.connect(worker.store.path) as db:
        update_action(db, "sent_replies", old_reply.id, {"sent_at": "2026-05-05 18:00:00"})
    worker.produce_once()

    processed = worker.consume_once(max_tasks=1)

    assert processed == 1
    assert len(runner.calls) == 1
    assert "【反馈】" not in runner.calls[0][2].render()
    assert final_sent(dws) == []
    assert worker.store.get_sent_reply("cid-1", "msg-1") is None


def test_consume_once_keeps_reply_after_unanswered_feedback_deadline(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv(
        "CEO_FEEDBACK_SPIKE_VERCEL_BASE_URL",
        "https://feedback.example.com",
    )
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="先按A方案走")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    runner = script_completed_result(worker, operation_id="feedback-deadline-reply")
    worker.store.record_sent_reply(
        "cid-1",
        "old-msg-1",
        "旧回复",
        feedback_token="token-old",
    )
    old_reply = worker.store.get_sent_reply("cid-1", "old-msg-1")
    assert old_reply is not None
    with sqlite3.connect(worker.store.path) as db:
        update_action(db, "sent_replies", old_reply.id, {"sent_at": "2026-05-02 18:00:00"})
    worker.produce_once()

    processed = worker.consume_once(max_tasks=1)

    assert processed == 1
    assert len(runner.calls) == 1
    prompt = runner.calls[0][2].render()
    assert "【反馈】" not in prompt
    assert "请对我提供反馈后再提问" not in prompt
    assert "/api/dingtalk-feedback-spike" not in prompt
    assert final_sent(dws) == []
    assert worker.store.get_sent_reply("cid-1", "msg-1") is None


def test_consume_once_stops_retryable_orchestration_at_limit(
    tmp_path: Path, monkeypatch
):
    notifications = []
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex([])
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        max_task_attempts=2,
    )
    retry_result = explicit_agent_result(
        ScriptOutcome.FAILED,
        "temporary agent failure",
        code="temporary_agent_failure",
        retryable=True,
    )
    runner = FakeAgentResultRunner(
        worker.store,
        [
            (retry_result, (), "retry-session"),
            (retry_result, (), "unused-session"),
        ],
    )
    worker._test_agent_runner = runner
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )
    worker.produce_once()

    assert worker.consume_once(max_tasks=1) == 0
    assert worker.store.count_reply_tasks(status="pending") == 1
    pending = worker.store.list_reply_tasks(limit=1, statuses=["pending"])[0]
    generation = pending.execution_generation
    prior_run = max(
        worker.store.list_agent_runs_for_task_generation(pending.id, generation),
        key=lambda run: run.id,
    )
    assert json.loads(prior_run.structured_error_json)["session_continuable"] is False
    assert prior_run.codex_session_id == "retry-session"
    with worker.store._connect() as db:
        _update_reply_task(db, pending.id, update_sql={"available_at": "''"})
    assert worker.consume_once(max_tasks=1) == 0
    retried = worker.store.list_reply_tasks(limit=1, statuses=["failed"])[0]
    assert retried.execution_generation == generation
    assert len(runner.calls) == 2
    assert runner.calls[1][3] == ""
    assert worker.store.get_agent_run(prior_run.id).codex_session_id == "retry-session"
    attempt = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert attempt is not None
    assert attempt.send_status == "failed"
    assert attempt.send_error == "temporary_agent_failure"
    # A failed task now raises the same generic local notification as a
    # needs_human one (8de3aa91, docs/runtime-mechanism.md 失败与人工决策通知);
    # the macOS fallback is used because no browser bridge is reachable here.
    assert len(notifications) == 1
    assert notifications[0]["title"].startswith("CEO 待处理：")
    assert notifications[0]["url"] == (
        "http://127.0.0.1:8765/open-attempt?attempt_id=1"
    )


def test_orchestration_finalize_is_atomic_after_generation_switch(
    tmp_path: Path,
    monkeypatch,
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    result = explicit_agent_result(ScriptOutcome.COMPLETED, "处理完成")

    class TerminalThenRotateRunner(FakeAgentResultRunner):
        def run(self, task, context, **kwargs):
            run_result = super().run(task, context, **kwargs)
            self.new_generation = self.store.rotate_reply_task_execution_generation(
                task.id
            )
            return run_result

    runner = TerminalThenRotateRunner(
        worker.store,
        [(result, (), "old-session")],
    )
    worker._test_agent_runner = runner
    worker.produce_once()

    assert worker.consume_once(max_tasks=1) == 0

    task = worker.store.get_reply_task(1)
    assert task is not None
    assert task.execution_generation == runner.new_generation
    assert task.status == "pending"
    assert task.error == "execution_generation_rotated"
    assert worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1") is None




def test_consume_once_retries_execution_generation_mismatch(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws(
        [conversation()],
        {"cid-1": [trigger]},
    )
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    worker.produce_once()

    def raise_execution_generation_mismatch(*_args, **_kwargs):
        raise ValueError("execution generation mismatch")

    monkeypatch.setattr(
        worker,
        "_process_queued_task",
        raise_execution_generation_mismatch,
    )

    assert worker.consume_once(max_tasks=1) == 0

    task = worker.store.list_reply_tasks(statuses=["pending"])[0]
    assert task.attempts == 1
    assert task.error == "execution generation mismatch"
    assert task.force_new_decision is False
    assert task.execution_generation == "initial"
    assert "reply_task_retry" in [
        error.kind for error in worker.store.list_errors(limit=10)
    ]


def test_consume_once_defers_pre_agent_resource_deadlock_without_terminal_failure(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [trigger]}),
        FakeCodex([]),
        monkeypatch,
        max_task_attempts=1,
    )
    worker.produce_once()

    def fail_before_agent_run(*_args, **_kwargs):
        raise OSError(errno.EDEADLK, "Resource deadlock avoided")

    monkeypatch.setattr(worker, "_process_queued_task", fail_before_agent_run)

    assert worker.consume_once(max_tasks=1) == 0

    task = worker.store.get_reply_task(1)
    assert task is not None
    assert task.status == "pending"
    assert task.attempts == 0
    assert task.error == worker_module.RESOURCE_DEADLOCK_WAIT_ERROR
    assert task.available_at == "2026-05-13 17:01:00"
    assert worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1") is None
    assert "reply_task_resource_deadlock_wait" in [
        error.kind for error in worker.store.list_errors(limit=10)
    ]


def test_pre_run_exception_does_not_link_an_older_failed_agent_run(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [trigger]}),
        FakeCodex([]),
        monkeypatch,
    )
    worker.produce_once()
    task = worker.store.claim_reply_task(1)
    assert task is not None
    old_run = _claim_audit_run(
        worker.store,
        task.id,
        task.execution_generation,
        owner="old-failed-run",
    ).run
    worker.store.fail_agent_run(
        old_run.id,
        {"code": "old_failure", "retryable": True},
        owner="old-failed-run",
    )
    worker.store.requeue_reply_task(
        task.id,
        "old_failure",
        expected_execution_generation=task.execution_generation,
    )

    def fail_before_agent_run(*_args, **_kwargs):
        raise RuntimeError("context_build_failed")

    monkeypatch.setattr(worker, "_process_queued_task", fail_before_agent_run)

    assert worker.consume_once(max_tasks=1) == 0

    attempt = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert attempt is not None
    assert attempt.agent_run_id is None
    assert attempt.audit_summary == "context_build_failed"
    assert attempt.send_error == "context_build_failed"


@pytest.mark.parametrize("authorization", [False, True])
def test_old_worker_cannot_write_context_or_authorization_failure_after_rotation(
    tmp_path: Path, monkeypatch, authorization: bool
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [trigger]}),
        FakeCodex([]),
        monkeypatch,
    )
    worker.produce_once()

    class AuthorizationFailure(RuntimeError):
        needs_authorization = True

    def rotate_then_fail(_conversation, task):
        new_generation = worker.store.rotate_reply_task_execution_generation(task.id)
        worker._test_new_generation = new_generation
        error_type = AuthorizationFailure if authorization else RuntimeError
        raise error_type(
            "authorization required" if authorization else "context failed"
        )

    monkeypatch.setattr(worker, "_process_queued_task", rotate_then_fail)

    assert worker.consume_once(max_tasks=1) == 0
    task = worker.store.get_reply_task(1)
    assert task is not None
    assert task.execution_generation == worker._test_new_generation
    assert task.status == "pending"
    assert task.error == "execution_generation_rotated"
    assert worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1") is None


def test_queued_task_fails_when_authorization_has_no_actionable_scopes(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 请处理这个文档")
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [trigger]}),
        FakeCodex([]),
        monkeypatch,
    )
    worker.produce_once()

    class AuthorizationFailure(RuntimeError):
        needs_authorization = True

    def fail_for_missing_scope(_conversation, _task):
        raise AuthorizationFailure("dws_forbidden_accessDenied")

    monkeypatch.setattr(worker, "_process_queued_task", fail_for_missing_scope)

    assert worker.consume_once(max_tasks=1) == 0
    task = worker.store.get_reply_task(1)
    assert task is not None
    assert task.status == "failed"
    assert task.attempts == 1
    assert "authorization request has no actionable scopes" in task.error
    attempt = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert attempt is not None
    assert attempt.send_status == "failed"
    assert "authorization request has no actionable scopes" in attempt.send_error


@pytest.mark.parametrize("authorization_required", [False, True])
def test_terminal_pre_run_failure_preserves_cause_without_retry(
    tmp_path: Path, monkeypatch, authorization_required: bool
):
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [message("@Alex Chen(明哥) 请处理这个文档")]}),
        FakeCodex([]),
        monkeypatch,
    )
    worker.produce_once()
    task = worker.store.claim_reply_tasks(limit=1)[0]
    result = OrchestrationResult(
        status="failed_terminal",
        final_run_id=0,
        final_role=AgentRole.CONSUMER,
        summary="context provider rejected authentication before the Agent started",
        error=AgentError(
            code="agent_context_refresh_failed",
            retryable=False,
            authorization_required=authorization_required,
        ),
        feedback_cycles=0,
    )

    assert worker._apply_orchestration_result(task, result) is False
    persisted = worker.store.get_reply_task(task.id)
    assert persisted.status == "failed"
    assert persisted.error == "agent_context_refresh_failed"
    assert persisted.available_at == ""
    attempt = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert attempt.send_status == "failed"
    assert attempt.send_error == "agent_context_refresh_failed"
    assert worker.store.get_agent_run(result.final_run_id) is None


def test_missing_nonzero_final_run_remains_an_integrity_failure(tmp_path: Path, monkeypatch):
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [message("@Alex Chen(明哥) 请处理这个文档")]}),
        FakeCodex([]),
        monkeypatch,
    )
    worker.produce_once()
    task = worker.store.claim_reply_tasks(limit=1)[0]
    result = OrchestrationResult(
        status="failed_terminal",
        final_run_id=99999,
        final_role=AgentRole.CONSUMER,
        summary="missing persisted run",
        error=AgentError(code="agent_context_refresh_failed", retryable=False),
        feedback_cycles=0,
    )
    with pytest.raises(RuntimeError, match="orchestration final run was not persisted"):
        worker._apply_orchestration_result(task, result)
    assert worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1") is None


def test_active_run_defer_cannot_overwrite_rotated_generation(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [trigger]}),
        FakeCodex([]),
        monkeypatch,
    )
    worker.produce_once()
    pending = worker.store.get_reply_task(1)
    assert pending is not None
    worker.agent_orchestrator = ScriptedAgentOrchestrator(
        OrchestrationResult(
            status="failed_retryable",
            final_run_id=0,
            final_role=AgentRole.CONSUMER,
            summary="agent_run_active",
            error=AgentError(code="agent_run_active", retryable=True),
            feedback_cycles=0,
        )
    )
    original_defer = worker.store.defer_reply_task

    def rotate_then_defer(task_id, error, **kwargs):
        worker._test_new_generation = (
            worker.store.rotate_reply_task_execution_generation(task_id)
        )
        return original_defer(task_id, error, **kwargs)

    monkeypatch.setattr(worker.store, "defer_reply_task", rotate_then_defer)

    assert worker.consume_once(max_tasks=1) == 0
    task = worker.store.get_reply_task(1)
    assert task is not None
    assert task.execution_generation == worker._test_new_generation
    assert task.status == "pending"
    assert task.error == "execution_generation_rotated"


def test_active_audit_lease_is_deferred_after_retry_budget(tmp_path: Path, monkeypatch):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [trigger]}),
        FakeCodex([]),
        monkeypatch,
    )
    worker.produce_once()
    task = worker.store.claim_reply_tasks(limit=1)[0]
    worker.max_task_attempts = task.attempts

    completed = worker._apply_orchestration_result(
        task,
        OrchestrationResult(
            status="failed_retryable",
            final_run_id=0,
            final_role=AgentRole.AUDIT,
            summary="agent_run_unavailable",
            error=AgentError(code="agent_run_unavailable", retryable=True),
            feedback_cycles=0,
        ),
    )

    persisted = worker.store.get_reply_task(task.id)
    assert not completed
    assert persisted is not None and persisted.status == "pending"
    assert persisted.error == "agent_run_unavailable"
    available_at = datetime.strptime(persisted.available_at, "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=timezone.utc
    )
    assert available_at - datetime.now(timezone.utc) < timedelta(seconds=10)


def test_worker_does_not_turn_an_oa_read_change_into_a_retry_state(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "请按 OA 审批技能处理\n"
        "https://aflow.dingtalk.com/detail?procInstId=proc-1&taskId=task-1",
        single_chat=True,
    )
    worker = make_worker(
        tmp_path,
        FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]}),
        FakeCodex([]),
        monkeypatch,
    )
    assert worker.produce_once() == 1
    task = worker.store.claim_reply_tasks(limit=1)[0]

    completed = worker._apply_orchestration_result(
        task,
        OrchestrationResult(
            status="failed_retryable",
            final_run_id=0,
            final_role=AgentRole.AUDIT,
            summary="technical OA read mismatch",
            error=AgentError(
                code="live_evidence_conflict",
                retryable=True,
            ),
            feedback_cycles=0,
        ),
    )

    persisted = worker.store.get_reply_task(task.id)
    assert completed is False
    assert persisted is not None
    # The worker must preserve the model's technical retry code. It must not
    # rewrite a normal OA update into a second synthetic conflict state.
    assert persisted.status == "pending"
    assert persisted.error == "live_evidence_conflict"
    assert len(reply_action_snapshot(worker.store)) == 0


def test_runtime_provider_unreachable_is_deferred_after_retry_budget(
    tmp_path: Path,
    monkeypatch,
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [trigger]}),
        FakeCodex([]),
        monkeypatch,
    )
    worker.produce_once()
    task = worker.store.claim_reply_tasks(limit=1)[0]
    worker.max_task_attempts = task.attempts
    errors_before = worker.store.count_errors()

    completed = worker._apply_orchestration_result(
        task,
        OrchestrationResult(
            status="failed_retryable",
            final_run_id=0,
            final_role=AgentRole.CONSUMER,
            summary="no eligible route until the next health probe",
            error=AgentError(code="runtime_provider_unreachable", retryable=True),
            feedback_cycles=0,
        ),
    )

    persisted = worker.store.get_reply_task(task.id)
    assert not completed
    assert persisted is not None and persisted.status == "pending"
    assert persisted.error == "runtime_provider_unreachable"
    assert persisted.available_at
    # The outage is not one of the task's attempts: the claim's increment is
    # handed back so the budget is untouched, and the route pause is the only
    # signal (no per-task Service error).
    assert persisted.attempts == task.attempts - 1
    assert worker.store.count_errors() == errors_before


def test_runtime_provider_unreachable_run_is_deferred_after_retry_budget(
    tmp_path: Path,
    monkeypatch,
):
    browser_notifications = []
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [trigger]}),
        FakeCodex([]),
        monkeypatch,
    )
    monkeypatch.setattr(
        "app.worker.send_browser_notification",
        lambda **kwargs: browser_notifications.append(kwargs) or True,
    )
    worker.produce_once()
    task = worker.store.claim_reply_tasks(limit=1)[0]
    worker.max_task_attempts = task.attempts
    errors_before = worker.store.count_errors()
    run = _claim_audit_run(
        worker.store,
        task.id,
        task.execution_generation,
        owner="outage-run",
    ).run
    worker.store.fail_agent_run(
        run.id,
        {"code": "runtime_provider_unreachable", "retryable": True},
        owner="outage-run",
    )

    completed = worker._apply_orchestration_result(
        task,
        OrchestrationResult(
            status="failed_retryable",
            final_run_id=run.id,
            final_role=AgentRole.AUDIT,
            summary="no eligible route until the next health probe",
            error=AgentError(code="runtime_provider_unreachable", retryable=True),
            feedback_cycles=0,
        ),
    )

    persisted = worker.store.get_reply_task(task.id)
    assert not completed
    assert persisted is not None and persisted.status == "pending"
    assert persisted.error == "runtime_provider_unreachable"
    assert persisted.available_at
    assert persisted.attempts == task.attempts - 1
    assert worker.store.count_errors() == errors_before
    assert browser_notifications == []


def test_permission_retry_run_is_deferred_after_normal_attempt_budget(
    tmp_path: Path,
    monkeypatch,
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [trigger]}),
        FakeCodex([]),
        monkeypatch,
    )
    worker.produce_once()
    task = worker.store.claim_reply_tasks(limit=1)[0]
    worker.max_task_attempts = task.attempts
    run = _claim_audit_run(
        worker.store,
        task.id,
        task.execution_generation,
        owner="dependency-read-run",
    ).run
    worker.store.fail_agent_run(
        run.id,
        {
            "code": "consumer_purpose_retry_requested",
            "retryable": True,
            "source": "agent",
            "source_code": "audience_membership_evidence_unavailable",
        },
        owner="dependency-read-run",
    )

    completed = worker._apply_orchestration_result(
        task,
        OrchestrationResult(
            status="failed_retryable",
            final_run_id=run.id,
            final_role=AgentRole.AUDIT,
            summary="the DWS dependency could not provide current group membership",
            error=AgentError(
                code="consumer_purpose_retry_requested",
                retryable=True,
                source="agent",
                source_code="audience_membership_evidence_unavailable",
            ),
            feedback_cycles=0,
            retry_after_seconds=300,
        ),
    )

    persisted = worker.store.get_reply_task(task.id)
    assert not completed
    assert persisted is not None and persisted.status == "pending"
    assert persisted.error == "consumer_purpose_retry_requested"
    expected_retry_at = fixed_worker_now().astimezone(timezone.utc) + timedelta(
        seconds=300
    )
    assert persisted.available_at == expected_retry_at.strftime("%Y-%m-%d %H:%M:%S")
    assert persisted.attempts == task.attempts - 1


@pytest.mark.parametrize(
    "error_code", ["consumer_purpose_retry_requested", "agent_context_refresh_failed"]
)
def test_external_dependency_wait_without_run_preserves_retry_budget(
    tmp_path: Path,
    monkeypatch,
    error_code: str,
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [trigger]}),
        FakeCodex([]),
        monkeypatch,
    )
    worker.produce_once()
    task = worker.store.claim_reply_tasks(limit=1)[0]
    worker.max_task_attempts = task.attempts

    completed = worker._apply_orchestration_result(
        task,
        OrchestrationResult(
            status="failed_retryable",
            final_run_id=0,
            final_role=AgentRole.CONSUMER,
            summary="the required external source is temporarily unavailable",
            error=AgentError(code=error_code, retryable=True),
            feedback_cycles=0,
        ),
    )

    persisted = worker.store.get_reply_task(task.id)
    assert not completed
    assert persisted is not None and persisted.status == "pending"
    assert persisted.error == error_code
    assert persisted.available_at
    assert persisted.attempts == task.attempts - 1


def test_invalid_result_run_stays_bounded_after_retry_budget(
    tmp_path: Path,
    monkeypatch,
):
    browser_notifications = []
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [trigger]}),
        FakeCodex([]),
        monkeypatch,
    )
    monkeypatch.setattr(
        "app.worker.send_browser_notification",
        lambda **kwargs: browser_notifications.append(kwargs) or True,
    )
    worker.produce_once()
    task = worker.store.claim_reply_tasks(limit=1)[0]
    worker.max_task_attempts = task.attempts
    run = _claim_audit_run(
        worker.store,
        task.id,
        task.execution_generation,
        owner="invalid-run",
    ).run
    worker.store.fail_agent_run(
        run.id,
        {"code": "codex_result_invalid", "retryable": True},
        owner="invalid-run",
    )

    completed = worker._apply_orchestration_result(
        task,
        OrchestrationResult(
            status="failed_retryable",
            final_run_id=run.id,
            final_role=AgentRole.AUDIT,
            summary="result did not match the wire schema",
            error=AgentError(code="codex_result_invalid", retryable=True),
            feedback_cycles=0,
        ),
    )

    persisted = worker.store.get_reply_task(task.id)
    assert not completed
    assert persisted is not None and persisted.status == "failed"
    assert persisted.error == "codex_result_invalid"
    assert persisted.attempts == task.attempts
    assert len(browser_notifications) == 1


def test_is_runtime_outage_error_classifies_provider_outages():
    from app.agent_runtime_contracts import RuntimeFailureClass
    from app.agent_runtime_router import RoutedCodexExecutionError
    from app.external_retry import ExternalDependencyError
    from app.worker import _is_runtime_outage_error

    def routed(failure_class, *, retryable: bool = True, **kwargs):
        return RoutedCodexExecutionError(
            "runtime_execution_failed",
            "no_eligible_route",
            failure_class=failure_class,
            retryable_external_dependency=retryable,
            **kwargs,
        )

    assert _is_runtime_outage_error(routed(None, retryable=True, runtime_unavailable=True))
    assert _is_runtime_outage_error(routed(RuntimeFailureClass.CAPACITY))
    assert _is_runtime_outage_error(routed(RuntimeFailureClass.TRANSPORT))
    assert _is_runtime_outage_error(
        ExternalDependencyError(
            "codex task agent",
            routed(RuntimeFailureClass.CAPACITY),
            dependency="codex",
        )
    )
    assert not _is_runtime_outage_error(routed(RuntimeFailureClass.AUTHENTICATION))
    assert not _is_runtime_outage_error(
        routed(RuntimeFailureClass.PROCESS, failure_code="friday_runtime_unavailable")
    )
    assert not _is_runtime_outage_error(routed(RuntimeFailureClass.RESULT, retryable=False))
    assert not _is_runtime_outage_error(RuntimeError("runtime_execution_failed"))


def test_consume_once_completes_generation_mismatch_after_terminal_at_max_attempts(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws(
        [conversation()],
        {"cid-1": [trigger]},
    )
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex([]),
        monkeypatch,
        max_task_attempts=1,
    )
    worker.produce_once()
    task = worker.store.list_reply_tasks(statuses=["pending"])[0]
    worker.store.record_reply_attempt(
        conversation_id=task.conversation_id,
        conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id,
        trigger_sender=task.trigger_sender,
        trigger_text=task.trigger_text,
        action="oa_approval",
        sensitivity_kind="general",
        send_status="commented",
    )

    def raise_execution_generation_mismatch(*_args, **_kwargs):
        raise ValueError("execution generation mismatch")

    monkeypatch.setattr(
        worker,
        "_process_queued_task",
        raise_execution_generation_mismatch,
    )

    assert worker.consume_once(max_tasks=1) == 0

    assert worker.store.count_reply_tasks(status="done") == 0
    assert worker.store.count_reply_tasks(status="failed") == 1
    assert worker.store.count_reply_tasks(status="pending") == 0
    assert "reply_task" in [error.kind for error in worker.store.list_errors(limit=10)]


def test_consume_once_records_stale_processing_tasks_before_requeue(
    tmp_path: Path, monkeypatch
):
    notifications = []
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=False,
        trigger_message_id="msg-1",
        trigger_create_time="2026-05-29 11:26:41",
        trigger_sender="ET",
        trigger_text="@Alex Chen 这个怎么处理？",
    )
    claimed = store.claim_reply_tasks(limit=1)
    assert claimed[0].status == "processing"
    agent_claim = _claim_audit_run(
        store,
        claimed[0].id,
        claimed[0].execution_generation,
        owner="crashed-worker",
    )
    store.set_agent_run_session(
        agent_claim.run.id,
        "session-stale-1",
        owner="crashed-worker",
    )
    with store._connect() as db:
        _update_reply_task(
            db, claimed[0].id,
            update_sql={"locked_at": "datetime('now', '-31 minutes')"},
        )
        assert db.execute(
            "update runs set lease_expires_at=datetime('now', '-1 minute') "
            "where id=? and role='audit'",
            (agent_claim.run.id,),
        ).rowcount == 1
    dws = FakeDws([conversation()], {"cid-1": []})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.NO_REPLY, audit_summary="无需回复。")
    )
    worker = DingTalkAutoReplyWorker(
        store=store,
        dws=dws,
        codex=codex,
        now_provider=fixed_worker_now,
        channel_gates=fixed_channel_gates(),
    )
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    worker.consume_once(max_tasks=1)

    assert not any(error.kind == "reply_task_stale" for error in store.list_errors())
    assert notifications == []
    run = _get_audit_run(
        store,
        claimed[0].id,
        claimed[0].execution_generation,
    )
    assert run is not None
    assert run.codex_session_id == "session-stale-1"


def test_stale_processing_without_agent_run_is_recovered_after_short_window(
    tmp_path: Path, monkeypatch
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    store.enqueue_reply_task(
        conversation_id="cid-stale",
        conversation_title="Friday",
        single_chat=False,
        trigger_message_id="msg-stale",
        trigger_create_time="2026-05-29 11:26:41",
        trigger_sender="ET",
        trigger_text="请处理这个任务",
    )
    [task] = store.claim_reply_tasks(limit=1)
    with store._connect() as db:
        _update_reply_task(
            db, task.id,
            update_sql={"locked_at": "datetime('now', '-11 minutes')"},
        )
    worker = DingTalkAutoReplyWorker(
        store=store,
        dws=FakeDws([], {}),
        codex=FakeCodex(
            CodexDecision(action=CodexAction.NO_REPLY, audit_summary="unused")
        ),
        now_provider=fixed_worker_now,
        channel_gates=fixed_channel_gates(),
    )
    monkeypatch.setattr("app.worker.send_macos_notification", lambda **_kwargs: None)

    worker._recover_stale_agent_reply_tasks()

    recovered = store.get_reply_task(task.id)
    assert recovered is not None
    assert recovered.status == "pending"
    assert recovered.error == "stale_before_agent_start"


def test_consume_once_does_not_requeue_stale_task_with_live_agent_lease(
    tmp_path: Path, monkeypatch
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=False,
        trigger_message_id="msg-1",
        trigger_create_time="2026-05-29 11:26:41",
        trigger_sender="ET",
        trigger_text="@Alex Chen 这个怎么处理？",
    )
    claimed = store.claim_reply_tasks(limit=1)
    agent_claim = _claim_audit_run(
        store,
        claimed[0].id,
        claimed[0].execution_generation,
        owner="active-worker",
        lease_seconds=3600,
    )
    store.set_agent_run_session(
        agent_claim.run.id,
        "session-active-1",
        owner="active-worker",
    )
    with store._connect() as db:
        _update_reply_task(
            db, claimed[0].id,
            update_sql={"locked_at": "datetime('now', '-31 minutes')"},
        )
    worker = DingTalkAutoReplyWorker(
        store=store,
        dws=FakeDws([conversation()], {"cid-1": []}),
        codex=FakeCodex([]),
        now_provider=lambda: datetime.now().astimezone(),
        channel_gates=fixed_channel_gates(),
    )
    monkeypatch.setattr("app.worker.send_macos_notification", lambda **_kwargs: None)

    worker.consume_once(max_tasks=1)

    task = store.get_reply_task(claimed[0].id)
    assert task is not None
    assert task.status == "processing"
    assert not any(error.kind == "reply_task_stale" for error in store.list_errors())


def test_stale_processing_recovery_requeues_live_run_after_total_processing_limit(
    tmp_path: Path, monkeypatch
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    store.enqueue_reply_task(
        conversation_id="cid-total-limit",
        conversation_title="Friday",
        single_chat=False,
        trigger_message_id="msg-total-limit",
        trigger_create_time="2026-05-29 11:26:41",
        trigger_sender="ET",
        trigger_text="处理这个任务",
    )
    [task] = store.claim_reply_tasks(limit=1)
    claim = _claim_audit_run(
        store,
        task.id,
        task.execution_generation,
        owner="active-worker",
        lease_seconds=3600,
    )
    store.set_agent_run_session(
        claim.run.id,
        "session-total-limit",
        owner="active-worker",
    )
    with store._connect() as db:
        _update_reply_task(
            db, task.id,
            update_sql={"locked_at": "datetime('now', '-61 minutes')"},
        )
    worker = DingTalkAutoReplyWorker(
        store=store,
        dws=FakeDws([], {}),
        codex=FakeCodex([]),
        now_provider=lambda: datetime.now().astimezone(),
        channel_gates=fixed_channel_gates(),
    )
    monkeypatch.setattr("app.worker.send_macos_notification", lambda **_kwargs: None)

    worker._recover_stale_agent_reply_tasks()

    recovered = store.get_reply_task(task.id)
    assert recovered is not None
    assert recovered.status == "pending"
    assert recovered.error == "stale_agent_turn_recovery"


def test_agent_run_lease_outlives_stale_task_recovery_window():
    assert LEASE_SECONDS > worker_module.STALE_PROCESSING_TASK_SECONDS


def test_consumer_cycle_does_not_requeue_task_claimed_by_another_worker(
    tmp_path: Path,
    monkeypatch,
):
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": []}),
        FakeCodex([]),
        monkeypatch,
    )
    worker.store.enqueue_reply_task(
        conversation_id="cid-orphan",
        conversation_title="Orphan",
        single_chat=False,
        trigger_message_id="msg-orphan",
        trigger_create_time="2026-07-30 09:00:00",
        trigger_sender="Derek",
        trigger_text="handle this",
    )
    orphan = worker.store.claim_reply_tasks(1)[0]

    worker.consume_once(max_tasks=1)

    current = worker.store.get_reply_task(orphan.id)
    assert current is not None
    assert current.status == "processing"
    assert current.execution_generation == orphan.execution_generation


def test_consume_once_does_not_recover_older_single_chat_claim(
    tmp_path: Path,
    monkeypatch,
):
    old_message = message("我先补充第一点", message_id="msg-single-1", single_chat=True)
    old_message.create_time = "2026-05-13 18:00:00"
    new_message = message(
        "我已经算出来了，按这个回复", message_id="msg-single-2", single_chat=True
    )
    new_message.create_time = "2026-05-13 18:01:00"
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [new_message, old_message]},
        unread_messages={"cid-1": [new_message, old_message]},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到，按第二条处理。")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=True,
        trigger_message_id=old_message.open_message_id,
        trigger_create_time=old_message.create_time,
        trigger_sender=old_message.sender_name,
        trigger_text=old_message.content,
        trigger_message_json=old_message.model_dump_json(),
    )
    old_task = worker.store.claim_reply_tasks(limit=1)[0]
    worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=True,
        trigger_message_id=new_message.open_message_id,
        trigger_create_time=new_message.create_time,
        trigger_sender=new_message.sender_name,
        trigger_text=new_message.content,
        trigger_message_json=new_message.model_dump_json(),
    )

    script_no_action(worker)
    assert worker.consume_once(max_tasks=1) == 1

    tasks = {
        task.trigger_message_id: task
        for task in worker.store.list_reply_tasks(
            statuses=("done", "pending", "processing")
        )
    }
    assert tasks["msg-single-1"].id == old_task.id
    assert tasks["msg-single-1"].status == "processing"
    assert tasks["msg-single-1"].locked_at is not None
    assert tasks["msg-single-2"].status == "done"
    assert worker.store.count_reply_tasks(status="processing") == 1
    assert not any(
        error.kind == "reply_task_superseded" for error in worker.store.list_errors()
    )


def test_consume_once_authorization_failure_waits_without_final_failure(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="先按A方案走")
    )
    gates = fixed_channel_gates(dingtalk=ChannelGateState.NEEDS_LOGIN)
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        max_task_attempts=1,
        channel_gates=gates,
    )
    worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=False,
        trigger_message_id=trigger.open_message_id,
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
    )

    assert worker.consume_once(max_tasks=1) == 0
    assert worker.consume_once(max_tasks=1) == 0
    assert worker.store.count_reply_tasks(status="pending") == 1
    assert worker.store.count_reply_tasks(status="failed") == 0
    task = worker.store.list_reply_tasks(statuses=("pending",), limit=1)[0]
    assert task.attempts == 0
    assert task.available_at == ""
    assert len(reply_action_snapshot(worker.store)) == 0
    assert gates["dingtalk"].calls == 2


def test_consume_once_codex_provider_auth_failure_fails_without_auth_recovery(
    tmp_path: Path, monkeypatch
):
    notifications = []
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})

    failure = (
        "unexpected status 401 Unauthorized: invalid api key, "
        "url: https://api.example.invalid/v1/responses"
    )

    codex = FakeCodex([])
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        max_task_attempts=3,
        scripted_runner=FailingTaskRunner(failure),
    )
    monkeypatch.setattr(
        "app.worker.send_browser_notification",
        lambda **kwargs: notifications.append(kwargs) or True,
    )
    worker.produce_once()

    assert worker.consume_once(max_tasks=1) == 0
    assert worker.store.count_reply_tasks(status="pending") == 0
    assert worker.store.count_reply_tasks(status="failed") == 1
    with sqlite3.connect(tmp_path / "worker.sqlite3") as db:
        attempts, error, available_at = db.execute(
            f"select attempts, error, available_at from ({REPLY_TASK_SQL})"
        ).fetchone()
    assert attempts == 1
    assert error.startswith("codex_provider_auth_failed:")
    assert "configured Codex model provider rejected its API key" in error
    assert available_at == ""
    error_kinds = [error.kind for error in worker.store.list_errors(limit=10)]
    assert "reply_task_authorization" not in error_kinds
    assert "reply_task_retry" not in error_kinds
    assert len(notifications) == 1
    assert notifications[0]["title"].startswith("CEO 待处理：")
    assert "状态：failed" in notifications[0]["message"]
    assert "等待授权" not in notifications[0]["message"]


def test_consume_once_native_codex_missing_auth_header_fails_without_recovery(
    tmp_path: Path, monkeypatch
):
    notifications = []
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})

    failure = (
        "unexpected status 401 Unauthorized: Missing bearer or basic "
        "authentication in header, url: "
        "https://api.openai.com/v1/responses"
    )

    codex = FakeCodex([])
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        max_task_attempts=3,
        scripted_runner=FailingTaskRunner(failure),
    )
    monkeypatch.setattr(
        "app.worker.send_browser_notification",
        lambda **kwargs: notifications.append(kwargs) or True,
    )
    worker.produce_once()

    assert worker.consume_once(max_tasks=1) == 0
    assert worker.store.count_reply_tasks(status="pending") == 0
    assert worker.store.count_reply_tasks(status="failed") == 1
    with sqlite3.connect(tmp_path / "worker.sqlite3") as db:
        attempts, error, available_at = db.execute(
            f"select attempts, error, available_at from ({REPLY_TASK_SQL})"
        ).fetchone()
    assert attempts == 1
    assert error.startswith("codex_provider_auth_failed:")
    assert "without a bearer/basic auth header" in error
    assert available_at == ""
    error_kinds = [error.kind for error in worker.store.list_errors(limit=10)]
    assert "reply_task_provider_recovery" not in error_kinds
    assert "reply_task_authorization" not in error_kinds
    assert len(notifications) == 1
    assert notifications[0]["title"].startswith("CEO 待处理：")
    assert "状态：failed" in notifications[0]["message"]
    assert "等待授权" not in notifications[0]["message"]


def test_explicit_codex_provider_missing_auth_header_is_terminal_auth_failure(
    monkeypatch,
):
    monkeypatch.setenv("CEO_CODEX_MODEL_PROVIDER", "custom-responses")

    normalized = worker_module._normalize_codex_stop_error_reason(
        "unexpected status 401 Unauthorized: Missing bearer or basic "
        "authentication in header, url: https://api.example.invalid/v1/responses"
    )

    assert normalized.startswith("codex_provider_auth_failed:")


def test_embeddings_invalid_api_key_is_not_codex_provider_auth_failure():
    reason = (
        "Incorrect API key provided; code=invalid_api_key, url: "
        "https://api.openai.com/v1/embeddings"
    )

    assert worker_module._normalize_codex_stop_error_reason(reason) == reason


def test_consume_once_chatgpt_codex_forbidden_fails_without_auth_recovery(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})

    failure = (
        "unexpected status 403 Forbidden: <html>blocked</html>, "
        "url: https://chatgpt.com/backend-api/codex/responses, "
        "cf-ray: a17c9a26aeb585e3-HKG"
    )

    codex = FakeCodex([])
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        max_task_attempts=3,
        scripted_runner=FailingTaskRunner(failure),
    )
    monkeypatch.setattr("app.worker.send_macos_notification", lambda **_: None)
    worker.produce_once()

    assert worker.consume_once(max_tasks=1) == 0
    assert worker.store.count_reply_tasks(status="pending") == 0
    assert worker.store.count_reply_tasks(status="failed") == 1
    with sqlite3.connect(tmp_path / "worker.sqlite3") as db:
        attempts, error, available_at = db.execute(
            f"select attempts, error, available_at from ({REPLY_TASK_SQL})"
        ).fetchone()
    assert attempts == 1
    assert error.startswith("codex_provider_auth_failed:")
    assert "ChatGPT Codex backend rejected the service session" in error
    assert available_at == ""
    error_kinds = [error.kind for error in worker.store.list_errors(limit=10)]
    assert "reply_task_authorization" not in error_kinds
    assert "reply_task_retry" not in error_kinds


def test_consume_once_codex_provider_transport_failure_waits_for_recovery(
    tmp_path: Path, monkeypatch
):
    notifications = []
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})

    failure = (
        "stream disconnected before completion: error sending request "
        "for url (https://api.openai.com/v1/responses)"
    )

    codex = FakeCodex([])
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        max_task_attempts=3,
        scripted_runner=FailingTaskRunner(failure),
    )
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )
    worker.produce_once()

    assert worker.consume_once(max_tasks=1) == 0
    assert worker.store.count_reply_tasks(status="pending") == 1
    assert worker.store.count_reply_tasks(status="failed") == 0
    with sqlite3.connect(tmp_path / "worker.sqlite3") as db:
        attempts, error, available_at = db.execute(
            f"select attempts, error, available_at from ({REPLY_TASK_SQL})"
        ).fetchone()
    assert attempts == 0
    assert error.startswith("codex_provider_unavailable:")
    assert "disconnected before completion" in error
    assert available_at == "2026-05-13 17:01:00"
    error_kinds = [error.kind for error in worker.store.list_errors(limit=10)]
    assert "reply_task_provider_recovery" in error_kinds
    assert "reply_task_authorization" not in error_kinds
    assert any(
        notification["title"] == "CEO task waiting for Codex provider recovery: Friday"
        for notification in notifications
    )


def test_consume_once_codex_capacity_exhaustion_pauses_without_browser_notice(
    tmp_path: Path, monkeypatch
):
    notifications = []
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [trigger]}),
        FakeCodex([]),
        monkeypatch,
        scripted_runner=FailingTaskRunner(
            "Your workspace is out of credits. Ask your workspace owner to refill."
        ),
    )
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )
    worker.produce_once()

    assert worker.consume_once(max_tasks=1) == 0

    task = worker.store.get_reply_task(1)
    assert task is not None
    assert task.status == "pending"
    assert task.error == "codex_provider_capacity_exhausted"
    assert worker.store.active_codex_capacity_pause(now=fixed_worker_now()) > ""
    assert [error.kind for error in worker.store.list_errors(limit=10)] == [
        "codex_capacity_pause"
    ]
    assert notifications == []


def test_consume_once_external_dependency_honors_attempt_limit(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="先按A方案走")
    )
    runner = FakeAgentResultRunner(
        AutoReplyStore(tmp_path / "worker.sqlite3"),
        [
            (
                explicit_agent_result(
                    ScriptOutcome.FAILED,
                    "remote context compaction unavailable",
                    code="codex_dependency_unavailable",
                    retryable=True,
                ),
                (),
                "dependency-session",
            )
        ],
    )
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        max_task_attempts=1,
        scripted_runner=runner,
    )
    worker.store.upsert_conversation("cid-1", "Friday", False)
    worker.store.upsert_conversation_runtime_session("cid-1", "codex_oauth", "full-codex-session")
    worker.produce_once()

    assert worker.consume_once(max_tasks=1) == 0
    assert worker.store.count_reply_tasks(status="pending") == 0
    assert worker.store.count_reply_tasks(status="failed") == 1
    task = worker.store.list_reply_tasks(statuses=("failed",), limit=1)[0]
    assert task.attempts == 1
    assert task.error == "codex_dependency_unavailable"
    assert worker.store.get_conversation_runtime_session("cid-1", "codex_oauth") == "full-codex-session"
    run = _get_audit_run(
        worker.store,
        task.id,
        task.execution_generation,
    )
    assert run is not None
    assert run.codex_session_id == "dependency-session"
    assert len(reply_action_snapshot(worker.store)) == 1


def test_consume_once_native_codex_transport_fallback_auth_failure_is_terminal(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})

    failure = (
        "stream disconnected before completion: native codex exec transport "
        "fallback ended with unexpected status 401 Unauthorized: Missing "
        "bearer or basic authentication in header, url: "
        "https://api.openai.com/v1/responses"
    )

    codex = FakeCodex([])
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        max_task_attempts=3,
        scripted_runner=FailingTaskRunner(failure),
    )
    monkeypatch.setattr("app.worker.send_macos_notification", lambda **_: None)
    worker.produce_once()

    assert worker.consume_once(max_tasks=1) == 0
    with sqlite3.connect(tmp_path / "worker.sqlite3") as db:
        status, error, available_at = db.execute(
            f"select status, error, available_at from ({REPLY_TASK_SQL})"
        ).fetchone()
    assert status == "failed"
    assert error.startswith("codex_provider_auth_failed:")
    assert "without a bearer/basic auth header" in error
    assert available_at == ""


def test_unresolvable_non_candidate_sender_does_not_block_conversation(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation()],
        {"cid-1": [message("OA审批通知", sender_user_id=None)]},
        current_user_error=RuntimeError("sender not resolved"),
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该回复")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    worker.run_once()

    assert codex.calls == []
    assert final_sent(dws) == []
    assert worker.store.count_errors() == 0


def test_single_chat_rendered_schedule_asks_for_readable_calendar_detail(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True)
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.HANDOFF_TO_HUMAN, reason="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.NEEDS_HUMAN,
        "test_single_chat_rendered_schedule_asks_for_readable_calendar_detail",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert 'dingtalk_calendar' in {material["kind"] for material in _prompt_json_section(agent_prompt(worker), "Raw material references and exact read commands")}
    assert "dws calendar event list --start" in agent_prompt(worker)
    assert final_sent(dws) == []
    assert dws.dings == []
    assert worker.store.has_seen("msg-1") is False
    attempt = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "needs_human"


def test_non_text_calendar_without_detail_asks_for_readable_calendar_detail(
    tmp_path: Path, monkeypatch
):
    trigger = message("日程卡片", single_chat=True, message_type="calendar")
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.HANDOFF_TO_HUMAN, reason="日程详情仍不可读")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.NEEDS_HUMAN,
        "test_non_text_calendar_without_detail_asks_for_readable_calendar_detail",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert "dws calendar event list --start" in agent_prompt(worker)
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.send_status == "needs_human"


def test_calendar_link_message_is_handled_as_calendar_invite(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "好的明哥 dingtalk://dingtalkclient/action/open_mini_app?"
        "page=pages%2Fdetail%2Findex%3FuniqueId%3Dinvite-1%26recurrenceId%3D",
        single_chat=True,
    )
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="国寿Demo思路",
        start_time="2026-05-30T14:00:00+08:00",
        end_time="2026-05-30T15:00:00+08:00",
        description="",
        organizer="吴婷",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_invites["msg-1"] = invite
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.ASK_CLARIFYING_QUESTION,
            reply_text="请补充这场会议希望我决策或输入的内容。",
            reason="calendar_agent_needs_more_context",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_calendar_link_message_is_handled_as_calendar_invite",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "invite-1" in prompt
    assert "dws calendar event get --id invite-1 --format json" in prompt
    assert "国寿Demo思路" not in prompt
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert (
        attempt.codex_reason
        == "test_calendar_link_message_is_handled_as_calendar_invite"
    )
    assert attempt.send_status == "completed"


def test_recurring_calendar_link_uses_instance_id_in_agent_context(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "明天站会讨论 dingtalk://dingtalkclient/action/open_mini_app?"
        "page=pages%2Fdetail%2Findex%3FuniqueId%3Dinvite-1"
        "%26recurrenceId%3D1788931800000",
        single_chat=True,
    )
    assert DingTalkAutoReplyWorker._raw_calendar_event_id(trigger) == (
        "invite-1_1788931800000"
    )


def test_raw_calendar_payload_preserves_wrapped_link_unique_id():
    trigger = DingTalkMessage(
        open_conversation_id="cid-1",
        open_message_id="msg-1",
        conversation_title="Friday",
        single_chat=True,
        sender_name="孙伟",
        sender_open_dingtalk_id="sender-1",
        sender_user_id="sender-user-1",
        message_type="calendar",
        create_time="2026-11-11 16:41:45",
        content="日程邀请",
        raw_payload={"uniqueId": "djUwYzZvZEFUVTU2Z3dYbjBaZVZEZz09", "recurrenceId": "1792467000000"},
    )

    assert DingTalkAutoReplyWorker._raw_calendar_event_id(trigger) == (
        "djUwYzZvZEFUVTU2Z3dYbjBaZVZEZz09_1792467000000"
    )


def test_calendar_invite_still_injects_calendar_context_before_codex(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "明哥看下这个日程 dingtalk://dingtalkclient/action/open_mini_app?"
        "page=pages%2Fdetail%2Findex%3FuniqueId%3Dinvite-1%26recurrenceId%3D",
        single_chat=True,
    )
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="Hyperion 客户复盘会",
        start_time="2026-05-30T14:00:00+08:00",
        end_time="2026-05-30T15:00:00+08:00",
        description="复盘 Hyperion 客户反馈，并确认下周跟进材料。",
        organizer="吴婷",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_invites["msg-1"] = invite
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="日程上下文足够判断。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    script_no_action(worker)
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "dws calendar event get --id invite-1 --format json" in prompt
    assert "Hyperion 客户复盘会" not in prompt
    assert dws.read_doc_calls == []
    assert dws.download_doc_calls == []
    assert dws.search_document_calls == []


def test_bare_calendar_card_uses_unique_pending_invite_from_sender(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    message_time_ms = int(
        datetime(2026, 5, 13, 18, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        * 1000
    )
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="Preseen x RetailCo",
        start_time="2026-05-16T09:00:00+08:00",
        end_time="2026-05-16T10:00:00+08:00",
        description="",
        organizer=trigger.sender_name,
        self_response_status="needsAction",
        status="confirmed",
        created_ms=message_time_ms,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        invite
    ]
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [invite]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="标题和组织者足以判断需要参加客户会议。",
            calendar_response_status="accepted",
            audit_summary="已读取待响应日程；标题和组织者足以判断需要接受。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_bare_calendar_card_uses_unique_pending_invite_from_sender",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "dws calendar event list --start" in prompt
    assert "Preseen x RetailCo" not in prompt
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert (
        attempt.codex_reason
        == "test_bare_calendar_card_uses_unique_pending_invite_from_sender"
    )
    assert attempt.send_status == "completed"
    assert json.loads(attempt.audit_tool_events_json) == []


def test_calendar_response_organizer_error_is_terminal_noop(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="项目组反馈讨论",
        start_time="2026-05-16T09:00:00+08:00",
        end_time="2026-05-16T10:00:00+08:00",
        description="",
        organizer=trigger.sender_name,
        self_response_status="needsAction",
        status="confirmed",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        invite
    ]
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [invite]
    dws.calendar_response_error = DwsError(
        "code: 300000, developerMessage: Cannot change response status of event organizer.",
        code="300000",
    )
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="组织者本人不需要文字回复。",
            calendar_response_status="accepted",
            audit_summary="已读取待响应日程。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.NO_ACTION,
        "test_calendar_response_organizer_error_is_terminal_noop",
    )
    worker.run_once()

    assert final_sent(dws) == []
    assert_calendar_agent_contract(worker, dws)
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"


def test_calendar_response_missing_event_error_is_terminal_noop(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="客户会议",
        start_time="2026-05-16T09:00:00+08:00",
        end_time="2026-05-16T10:00:00+08:00",
        description="",
        organizer="客户",
        self_response_status="needsAction",
        status="confirmed",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        invite
    ]
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [invite]
    dws.calendar_response_error = DwsError(
        "DWS calendar/respond returned Event does not exist",
        code="business_error",
    )
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="日程已不存在，不需要文字回复。",
            calendar_response_status="accepted",
            audit_summary="已读取待响应日程。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.NO_ACTION,
        "test_calendar_response_missing_event_error_is_terminal_noop",
    )
    worker.run_once()

    assert_calendar_agent_contract(worker, dws)
    assert worker.store.count_reply_tasks(status="failed") == 0
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"


def test_send_reply_calendar_response_failure_does_not_send_reply(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="客户续约方案讨论",
        start_time="2026-05-16T09:00:00+08:00",
        end_time="2026-05-16T10:00:00+08:00",
        description="",
        organizer=trigger.sender_name,
        self_response_status="needsAction",
        status="confirmed",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_response_error = DwsError("calendar accept failed", code="500")
    dws.calendar_events["agent-live-read"] = [invite]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="我先参加，重点看续约方案。",
            reason="客户续约会议有明确业务价值，应该参加。",
            calendar_response_status="accepted",
            audit_summary="已读取待响应日程。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    # The calendar accept call failed: a technical failure, not a rule
    # decision, so it ends failed (typed result contract, 2026-09-22).
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.FAILED,
            "test_send_reply_calendar_response_failure_does_not_send_reply",
            code="calendar_response_failed",
        ),
    )
    worker.run_once()

    assert_calendar_agent_contract(worker, dws)
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.send_status == "failed"
    assert attempt.send_error == "calendar_response_failed"
    runner = worker._test_agent_runner
    assert isinstance(runner, FakeAgentResultRunner)
    context = runner.calls[0][2]
    material = next(
        item for item in context.materials if item.kind == "dingtalk_calendar"
    )
    assert material.read_commands[0].startswith("dws calendar event list ")


def test_rendered_calendar_card_without_message_type_uses_unique_pending_invite_without_change_time(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True)
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="MB 营销proposal 终版确认",
        start_time="2026-06-04T10:00:00+08:00",
        end_time="2026-06-04T11:00:00+08:00",
        description="",
        organizer=trigger.sender_name,
        self_response_status="needsAction",
        status="confirmed",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        invite
    ]
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [invite]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="标题足以判断先暂定。",
            calendar_response_status="tentative",
            audit_summary="已按唯一待响应日程匹配裸日程卡片。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_rendered_calendar_card_without_message_type_uses_unique_pending_invite_without_change_time",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "dws calendar event list --start" in prompt
    assert "MB 营销proposal 终版确认" not in prompt
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.codex_reason.startswith(
        "test_rendered_calendar_card_without_message_type"
    )
    assert json.loads(attempt.audit_tool_events_json) == []


def test_bare_calendar_card_enriches_sender_pending_invites_to_match_recent_create_time(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True)
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="吴柯欣 - 招聘专员 - 三面",
        start_time="2026-06-07T13:30:00+08:00",
        end_time="2026-06-07T14:30:00+08:00",
        description="",
        organizer=trigger.sender_name,
        self_response_status="needsAction",
        status="confirmed",
    )
    enriched_invite = invite.model_copy(
        update={
            "description": "候选人：吴柯欣\n岗位：招聘专员\n轮次：三面",
            "created_ms": int(
                datetime(
                    2026,
                    5,
                    13,
                    18,
                    0,
                    0,
                    tzinfo=ZoneInfo("Asia/Shanghai"),
                ).timestamp()
                * 1000
            ),
        }
    )
    older_invite = DwsCalendarEvent(
        event_id="invite-2",
        title="HR 周例会",
        start_time="2026-06-08T13:30:00+08:00",
        end_time="2026-06-08T14:45:00+08:00",
        organizer=trigger.sender_name,
        self_response_status="needsAction",
        status="confirmed",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        invite,
        older_invite,
    ]
    dws.calendar_event_details["invite-1"] = enriched_invite
    dws.calendar_event_details["invite-2"] = older_invite
    dws.calendar_events[f"{enriched_invite.start_time}|{enriched_invite.end_time}"] = [
        enriched_invite
    ]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="已读取候选人面试日程并接受。",
            calendar_response_status="accepted",
            audit_summary="已通过详情接口读取刚创建的待响应日程。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_bare_calendar_card_enriches_sender_pending_invites_to_match_recent_create_time",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "dws calendar event list --start" in prompt
    assert "候选人：吴柯欣" not in prompt
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"


def test_existing_dry_run_calendar_response_is_executed_without_rerunning_codex(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True)
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="不应该重新生成",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    attempt_id = worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id=trigger.open_message_id,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        action="no_reply",
        sensitivity_kind="general",
        codex_reason="标题足以判断需要接受。",
        calendar_event_id="invite-1",
        calendar_response_status="accepted",
        send_status="dry_run",
    )

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_existing_dry_run_calendar_response_is_executed_without_rerunning_codex",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert_calendar_agent_contract(worker, dws)
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(attempt_id)
    assert attempt is not None
    assert attempt.send_status == "completed"
    latest = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert latest.id == attempt_id
    assert latest.action == "agent_run"
    assert latest.send_status == "completed"


def test_retry_existing_calendar_response_missing_event_is_terminal_noop(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True)
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_response_error = DwsError(
        "DWS calendar/respond returned Event does not exist",
        code="business_error",
    )
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    attempt_id = worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id=trigger.open_message_id,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        action="no_reply",
        sensitivity_kind="general",
        codex_reason="标题足以判断需要接受。",
        calendar_event_id="invite-1",
        calendar_response_status="accepted",
        send_status="dry_run",
    )
    script_calendar_result(
        worker,
        ScriptOutcome.NO_ACTION,
        "test_retry_existing_calendar_response_missing_event_is_terminal_noop",
    )
    worker.run_once()

    assert_calendar_agent_contract(worker, dws)
    updated = worker.store.get_reply_attempt(attempt_id)
    assert updated.send_status == "skipped"
    latest = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert latest.id == attempt_id
    assert latest.send_status == "skipped"


def test_calendar_response_respects_worker_dry_run(tmp_path: Path, monkeypatch):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    message_time_ms = int(
        datetime(2026, 5, 13, 18, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        * 1000
    )
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="客户方案确认",
        start_time="2026-05-16T09:00:00+08:00",
        end_time="2026-05-16T10:00:00+08:00",
        organizer=trigger.sender_name,
        self_response_status="needsAction",
        status="confirmed",
        created_ms=message_time_ms,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        invite
    ]
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [invite]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="标题足以判断需要接受。",
            calendar_response_status="accepted",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)
    script_no_action(worker)
    worker.run_once()

    assert_calendar_agent_contract(worker, dws)
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"
    assert json.loads(attempt.audit_tool_events_json) == []


def test_bare_calendar_card_uses_already_accepted_invite_as_context(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    message_time_ms = int(
        datetime(2026, 5, 13, 18, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        * 1000
    )
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="主持会议",
        start_time="2026-05-16T09:00:00+08:00",
        end_time="2026-05-16T10:00:00+08:00",
        description="主持人需要参加。",
        organizer=trigger.sender_name,
        self_response_status="accepted",
        status="confirmed",
        created_ms=message_time_ms,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        invite
    ]
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [invite]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="这个日程已经接受，后面按会议主题准备。",
            reason="日程已经接受，标题和描述足够判断。",
            audit_summary="已按消息时间匹配同一发送人刚创建的日程。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_bare_calendar_card_uses_already_accepted_invite_as_context",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "主持会议" not in prompt
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert (
        attempt.codex_reason
        == "test_bare_calendar_card_uses_already_accepted_invite_as_context"
    )
    assert attempt.send_status == "completed"


def test_bare_calendar_card_prefers_pending_attendee_invite_over_resolved_sender_event(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    resolved_sender_event = DwsCalendarEvent(
        event_id="resolved-1",
        title="售前材料和商机周会",
        start_time="2026-05-16T10:00:00+08:00",
        end_time="2026-05-16T11:00:00+08:00",
        organizer=trigger.sender_name,
        self_response_status="accepted",
        status="confirmed",
        created_ms=int(
            datetime(
                2026, 5, 13, 18, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")
            ).timestamp()
            * 1000
        ),
    )
    pending_attendee_event = DwsCalendarEvent(
        event_id="pending-1",
        title="融资开发关键demo review和风险卡点讨论",
        start_time="2026-05-16T18:30:00+08:00",
        end_time="2026-05-16T20:30:00+08:00",
        organizer="张毅倜(ET)",
        attendees=[trigger.sender_name],
        self_response_status="needsAction",
        status="confirmed",
    )
    accepted_conflict = DwsCalendarEvent(
        event_id="conflict-1",
        title="融资对齐交流",
        start_time="2026-05-16T18:30:00+08:00",
        end_time="2026-05-16T19:00:00+08:00",
        organizer="Riley",
        self_response_status="accepted",
        status="confirmed",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        resolved_sender_event,
        pending_attendee_event,
    ]
    dws.calendar_events[
        f"{pending_attendee_event.start_time}|{pending_attendee_event.end_time}"
    ] = [pending_attendee_event, accepted_conflict]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="融资对齐交流已经占用同一时间，先不接受。",
            calendar_response_status="declined",
            audit_summary="应优先处理待本人响应的 18:30 日程。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_bare_calendar_card_prefers_pending_attendee_invite_over_resolved_sender_event",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "dws calendar event list --start" in prompt
    assert "融资开发关键demo review和风险卡点讨论" not in prompt
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"


def test_already_accepted_calendar_response_is_noop_without_forced_reply(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="商机周会",
        start_time="2026-05-16T09:00:00+08:00",
        end_time="2026-05-16T10:00:00+08:00",
        organizer=trigger.sender_name,
        self_response_status="accepted",
        status="confirmed",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        invite
    ]
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [invite]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="这个会我接受。",
            calendar_response_status="accepted",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.NO_ACTION,
        "test_already_accepted_calendar_response_is_noop_without_forced_reply",
    )
    worker.run_once()

    assert_calendar_agent_contract(worker, dws)
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"
    assert attempt.calendar_response_result_json == ""


def test_send_reply_with_already_accepted_calendar_status_does_not_call_response_api(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="商机周会",
        start_time="2026-05-16T09:00:00+08:00",
        end_time="2026-05-16T10:00:00+08:00",
        organizer=trigger.sender_name,
        self_response_status="accepted",
        status="confirmed",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        invite
    ]
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [invite]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="已看到，按商机清单和客户优先级准备。",
            reason="日程已接受，只同步会前准备重点。",
            calendar_response_status="accepted",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_send_reply_with_already_accepted_calendar_status_does_not_call_response_api",
    )
    worker.run_once()

    assert_calendar_agent_contract(worker, dws)
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.send_status == "completed"
    assert attempt.calendar_response_result_json == ""


def test_calendar_response_verifies_result_before_sending_reply(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="客户复盘",
        start_time="2026-05-16T09:00:00+08:00",
        end_time="2026-05-16T10:00:00+08:00",
        organizer=trigger.sender_name,
        self_response_status="needsAction",
        status="confirmed",
    )
    still_pending = invite.model_copy()
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        invite
    ]
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [invite]
    dws.calendar_event_details["invite-1"] = still_pending
    dws.calendar_response_updates_details = False
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="这个会我接受。",
            reason="需要参加客户复盘。",
            calendar_response_status="accepted",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    # The response could not be verified on read-back: a technical failure,
    # not a rule decision, so it ends failed (typed result contract,
    # 2026-09-22).
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.FAILED,
            "test_calendar_response_verifies_result_before_sending_reply",
            code="calendar_response_unverified",
        ),
    )
    worker.run_once()

    assert_calendar_agent_contract(worker, dws)
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.send_status == "failed"
    assert attempt.send_error == "calendar_response_unverified"
    assert worker.store.has_seen("msg-1") is False


def test_bare_calendar_card_uses_unique_future_accepted_invite_without_change_time(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="【圆桌讨论】测试开发岗位人选画像",
        start_time="2026-05-16T09:00:00+08:00",
        end_time="2026-05-16T10:00:00+08:00",
        description="讨论测试开发岗位画像和候选人结论。",
        organizer=trigger.sender_name,
        self_response_status="accepted",
        comments=["Alan: 第一位候选人弱不推荐，需要会上定取舍。"],
        status="confirmed",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        invite
    ]
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [invite]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="已看到圆桌会，按测试岗位画像和候选人结论来准备。",
            reason="同发送人的唯一未来日程已经匹配。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_bare_calendar_card_uses_unique_future_accepted_invite_without_change_time",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "dws calendar event list --start" in prompt
    assert "【圆桌讨论】测试开发岗位人选画像" not in prompt
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"


def test_bare_calendar_card_uses_closest_recent_pending_invite_from_sender(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    message_time_ms = int(
        datetime(2026, 5, 13, 18, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        * 1000
    )
    matched_invite = DwsCalendarEvent(
        event_id="invite-1",
        title="售前候选人二面",
        start_time="2026-05-16T09:00:00+08:00",
        end_time="2026-05-16T10:00:00+08:00",
        organizer=trigger.sender_name,
        self_response_status="needsAction",
        status="confirmed",
        created_ms=message_time_ms,
    )
    nearby_invite = DwsCalendarEvent(
        event_id="invite-2",
        title="管理工作讨论",
        start_time="2026-05-17T09:00:00+08:00",
        end_time="2026-05-17T10:00:00+08:00",
        organizer=trigger.sender_name,
        self_response_status="needsAction",
        status="confirmed",
        created_ms=message_time_ms + 2 * 60 * 1000,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        matched_invite,
        nearby_invite,
    ]
    dws.calendar_events[f"{matched_invite.start_time}|{matched_invite.end_time}"] = [
        matched_invite
    ]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="候选人二面需要参加。",
            calendar_response_status="accepted",
            audit_summary="已按消息时间匹配最近创建的待响应日程。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_bare_calendar_card_uses_closest_recent_pending_invite_from_sender",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "dws calendar event list --start" in prompt
    assert "售前候选人二面" not in prompt


def test_bare_calendar_card_uses_single_chat_sender_attendee_invite(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    message_time_ms = int(
        datetime(2026, 5, 13, 18, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        * 1000
    )
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="管理工作讨论",
        start_time="2026-05-16T09:00:00+08:00",
        end_time="2026-05-16T10:00:00+08:00",
        description="会议主要结论",
        organizer="系统日历",
        self_response_status="needsAction",
        status="confirmed",
        created_ms=message_time_ms,
        attendees=[trigger.sender_name],
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        invite
    ]
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [invite]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="标题和描述足以判断需要参加。",
            calendar_response_status="accepted",
            audit_summary="已按消息时间匹配刚创建的本人待响应日程。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_bare_calendar_card_uses_single_chat_sender_attendee_invite",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "dws calendar event list --start" in prompt
    assert "管理工作讨论" not in prompt
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"


def test_bare_calendar_card_ignores_sender_pending_invite_changed_too_early(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    message_time_ms = int(
        datetime(2026, 5, 13, 18, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        * 1000
    )
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="过早创建的会议",
        start_time="2026-05-16T09:00:00+08:00",
        end_time="2026-05-16T10:00:00+08:00",
        organizer=trigger.sender_name,
        self_response_status="needsAction",
        status="confirmed",
        created_ms=message_time_ms - 6 * 60 * 1000,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        invite
    ]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.HANDOFF_TO_HUMAN,
            reason="日程创建时间与触发消息不一致，需要人工确认目标。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.NEEDS_HUMAN,
        "test_bare_calendar_card_ignores_sender_pending_invite_changed_too_early",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert "dws calendar event list --start" in agent_prompt(worker)
    assert final_sent(dws) == []
    assert dws.calendar_responses == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.send_status == "needs_human"


def test_bare_calendar_card_does_not_guess_multiple_pending_invites(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        DwsCalendarEvent(
            event_id="invite-1",
            title="客户会 A",
            start_time="2026-05-16T09:00:00+08:00",
            end_time="2026-05-16T10:00:00+08:00",
            organizer=trigger.sender_name,
            self_response_status="needsAction",
            status="confirmed",
        ),
        DwsCalendarEvent(
            event_id="invite-2",
            title="客户会 B",
            start_time="2026-05-17T09:00:00+08:00",
            end_time="2026-05-17T10:00:00+08:00",
            organizer=trigger.sender_name,
            self_response_status="needsAction",
            status="confirmed",
        ),
    ]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.HANDOFF_TO_HUMAN,
            reason="存在多个待响应日程，无法唯一确定目标。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.NEEDS_HUMAN,
        "test_bare_calendar_card_does_not_guess_multiple_pending_invites",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert "dws calendar event list --start" in agent_prompt(worker)
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.send_status == "needs_human"


def test_bare_calendar_card_uses_near_upcoming_invite_without_change_time(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    near_invite = DwsCalendarEvent(
        event_id="invite-1",
        title="【静默会】审工资",
        start_time="2026-05-14T14:30:00+08:00",
        end_time="2026-05-14T15:00:00+08:00",
        organizer=trigger.sender_name,
        self_response_status="needsAction",
        status="confirmed",
    )
    later_invite = DwsCalendarEvent(
        event_id="invite-2",
        title="管理周会",
        start_time="2026-05-16T09:00:00+08:00",
        end_time="2026-05-16T10:00:00+08:00",
        organizer=trigger.sender_name,
        self_response_status="needsAction",
        status="confirmed",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        near_invite,
        later_invite,
    ]
    dws.calendar_events[f"{near_invite.start_time}|{near_invite.end_time}"] = [
        near_invite
    ]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="标题和时间足以判断需要接受这次静默会。",
            calendar_response_status="accepted",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_bare_calendar_card_uses_near_upcoming_invite_without_change_time",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "dws calendar event list --start" in prompt
    assert "【静默会】审工资" not in prompt
    assert final_sent(dws) == []


def test_bare_calendar_card_uses_pending_invite_created_near_message(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    message_time_ms = int(
        datetime(2026, 5, 13, 18, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        * 1000
    )
    older_invite = DwsCalendarEvent(
        event_id="invite-1",
        title="客户会 A",
        start_time="2026-05-16T09:00:00+08:00",
        end_time="2026-05-16T10:00:00+08:00",
        organizer=trigger.sender_name,
        self_response_status="needsAction",
        status="confirmed",
        created_ms=message_time_ms - 2 * 24 * 60 * 60 * 1000,
    )
    matched_invite = DwsCalendarEvent(
        event_id="invite-2",
        title="Mike项目结项会",
        start_time="2026-05-17T09:00:00+08:00",
        end_time="2026-05-17T10:00:00+08:00",
        organizer=trigger.sender_name,
        self_response_status="needsAction",
        status="confirmed",
        created_ms=message_time_ms - 1000,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_events["2026-05-13T17:00:00+08:00|2026-05-27T17:00:00+08:00"] = [
        older_invite,
        matched_invite,
    ]
    dws.calendar_events[f"{matched_invite.start_time}|{matched_invite.end_time}"] = [
        matched_invite
    ]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.ASK_CLARIFYING_QUESTION,
            reply_text="请补充这场会议希望我决策或输入的内容。",
            reason="calendar_agent_needs_more_context",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.NEEDS_HUMAN,
        "test_bare_calendar_card_uses_pending_invite_created_near_message",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "dws calendar event list --start" in prompt
    assert "Mike项目结项会" not in prompt
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.send_status == "needs_human"
    assert (
        attempt.codex_reason
        == "test_bare_calendar_card_uses_pending_invite_created_near_message"
    )


def test_calendar_retry_ignores_old_system_notification_skip(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="客户复盘",
        start_time="2026-05-14T10:00:00+08:00",
        end_time="2026-05-14T11:00:00+08:00",
        description="",
        organizer="Avery",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_invites["msg-1"] = invite
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.ASK_CLARIFYING_QUESTION,
            reply_text="请补充这场会议希望我决策或输入的内容。",
            reason="calendar_agent_needs_more_context",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    old_attempt_id = worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Chat",
        trigger_message_id="msg-1",
        trigger_sender="sender",
        trigger_text="[日程]",
        action=CodexAction.NO_REPLY.value,
        sensitivity_kind="general",
        codex_reason="system_or_notification_message",
        send_status="skipped",
    )
    worker.store.update_reply_attempt(old_attempt_id, send_error="no_reply")

    worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Chat",
        single_chat=True,
        trigger_message_id="msg-1",
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
    )
    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.NEEDS_HUMAN,
        "test_calendar_retry_ignores_old_system_notification_skip",
    )
    worker.consume_once()

    assert len(agent_runner(worker).calls) == 1
    assert_calendar_agent_contract(worker, dws)
    assert final_sent(dws) == []
    latest = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert latest is not None
    assert latest.id == old_attempt_id
    assert latest.action == "agent_run"
    assert (
        latest.codex_reason
        == "test_calendar_retry_ignores_old_system_notification_skip"
    )
    assert latest.send_status == "needs_human"
    assert len(reply_action_snapshot(worker.store)) == 1


def test_calendar_invite_without_description_asks_for_attendance_reason(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="客户复盘",
        start_time="2026-05-14T10:00:00+08:00",
        end_time="2026-05-14T11:00:00+08:00",
        description="",
        organizer="Avery",
    )
    existing = DwsCalendarEvent(
        event_id="event-1",
        title="产品周会",
        start_time="2026-05-14T10:30:00+08:00",
        end_time="2026-05-14T11:30:00+08:00",
        description="固定例会",
        self_response_status="accepted",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_invites["msg-1"] = invite
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [invite, existing]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.ASK_CLARIFYING_QUESTION,
            reply_text="这场和产品周会冲突，请补充为什么需要优先于现有日程。",
            reason="calendar_agent_needs_more_context",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.NEEDS_HUMAN,
        "test_calendar_invite_without_description_asks_for_attendance_reason",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "dws calendar event list --start" in prompt
    assert "客户复盘" in prompt
    assert final_sent(dws) == []
    assert worker.store.has_seen("msg-1") is False
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert (
        attempt.codex_reason
        == "test_calendar_invite_without_description_asks_for_attendance_reason"
    )
    assert attempt.send_status == "needs_human"


def test_calendar_invite_ignores_declined_overlapping_event(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="Mike项目结项会",
        start_time="2026-06-05T10:30:00+08:00",
        end_time="2026-06-05T11:30:00+08:00",
        description="",
        organizer="王天浩",
    )
    declined_existing = DwsCalendarEvent(
        event_id="event-1",
        title="销售周会",
        start_time="2026-06-05T10:00:00+08:00",
        end_time="2026-06-05T12:00:00+08:00",
        description="到期续约",
        status="confirmed",
        self_response_status="declined",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_invites["msg-1"] = invite
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [
        invite,
        declined_existing,
    ]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="已拒绝过重叠会议，标题足以判断新会议可接受。",
            calendar_response_status="accepted",
            audit_summary="已读取日程；重叠会议是 declined，不构成冲突。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_calendar_invite_ignores_declined_overlapping_event",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "dws calendar event list --start" in prompt
    assert "Mike项目结项会" not in prompt
    assert final_sent(dws) == []


def test_calendar_invite_ignores_pending_overlapping_event(tmp_path: Path, monkeypatch):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="客户复盘",
        start_time="2026-05-14T10:00:00+08:00",
        end_time="2026-05-14T11:00:00+08:00",
        description="",
        organizer="Avery",
    )
    pending_existing = DwsCalendarEvent(
        event_id="event-1",
        title="待确认会议",
        start_time="2026-05-14T10:30:00+08:00",
        end_time="2026-05-14T11:30:00+08:00",
        description="待确认",
        status="confirmed",
        self_response_status="needsAction",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_invites["msg-1"] = invite
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [
        invite,
        pending_existing,
    ]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.ASK_CLARIFYING_QUESTION,
            reply_text="请补充这场会议希望我决策或输入的内容。",
            reason="calendar_agent_needs_more_context",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.NEEDS_HUMAN,
        "test_calendar_invite_ignores_pending_overlapping_event",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "dws calendar event list --start" in prompt
    assert "客户复盘" not in prompt
    assert final_sent(dws) == []


def test_calendar_invite_without_description_can_be_tentative_without_conflict(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="客户复盘",
        start_time="2026-05-14T10:00:00+08:00",
        end_time="2026-05-14T11:00:00+08:00",
        description="",
        organizer="Avery",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_invites["msg-1"] = invite
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="标题看起来相关但价值不够明确，先暂定。",
            calendar_response_status="tentative",
            audit_summary="已读取日程；标题足以判断先暂定，不需要聊天追问。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_calendar_invite_without_description_can_be_tentative_without_conflict",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "客户复盘" not in prompt
    assert "dws calendar event list --start" in prompt
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.codex_reason.startswith(
        "test_calendar_invite_without_description_can_be_tentative"
    )


def test_calendar_invite_with_description_asks_codex_to_evaluate_conflict(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="客户升级问题决策",
        start_time="2026-05-14T10:00:00+08:00",
        end_time="2026-05-14T11:00:00+08:00",
        description="需要 Alex 判断是否承诺本周交付，客户 CEO 会参加。",
        organizer="Avery",
    )
    existing = DwsCalendarEvent(
        event_id="event-1",
        title="产品周会",
        start_time="2026-05-14T10:30:00+08:00",
        end_time="2026-05-14T11:30:00+08:00",
        description="固定例会",
        self_response_status="accepted",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_invites["msg-1"] = invite
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [invite, existing]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="这个会议和产品周会冲突。按描述看客户升级问题优先级更高，建议接受这场并请产品周会另约。",
            reason="calendar_conflict_evaluated",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_calendar_invite_with_description_asks_codex_to_evaluate_conflict",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "客户升级问题决策" in prompt
    assert "dws calendar event list --start" in prompt
    assert 'dingtalk_calendar_conflict' in {material["kind"] for material in _prompt_json_section(prompt, "Raw material references and exact read commands")}
    assert "产品周会" in prompt
    assert final_sent(dws) == []
    assert worker.store.has_seen("msg-1") is False
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.codex_reason.startswith(
        "test_calendar_invite_with_description_asks_codex"
    )


def test_calendar_prompt_includes_current_response_status(tmp_path: Path, monkeypatch):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="商机周会",
        start_time="2026-05-14T10:00:00+08:00",
        end_time="2026-05-14T11:00:00+08:00",
        description="过商机清单。",
        organizer="吴婷",
        self_response_status="accepted",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_invites["msg-1"] = invite
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="已看到，按商机清单准备。",
            reason="日程已接受。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.NO_ACTION,
        "test_calendar_prompt_includes_current_response_status",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert '"self_response_status"' not in prompt
    assert "dws calendar event list --start" in prompt


def test_calendar_invite_for_document_review_replies_to_use_document_comment(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="官网文档批阅",
        start_time="2026-05-14T10:00:00+08:00",
        end_time="2026-05-14T11:00:00+08:00",
        description="请 Alex 批阅官网文档并反馈修改意见。",
        organizer="Avery",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_invites["msg-1"] = invite
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="请直接@我文档让我批阅即可，只有存疑再约会。",
            reason="calendar_document_review_redirect",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_calendar_invite_for_document_review_replies_to_use_document_comment",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "dws calendar event list --start" in prompt
    assert "请 Alex 批阅官网文档并反馈修改意见" not in prompt
    assert final_sent(dws) == []


def test_calendar_static_review_description_must_process_task_before_document_redirect(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="【静默会】官网反馈",
        start_time="2026-05-14T10:00:00+08:00",
        end_time="2026-05-14T11:00:00+08:00",
        description=(
            "请根据官网反馈截图和评论直接给处理结论："
            "上线前必须改、后续可优化，并具体到把 A 改成 B。"
        ),
        organizer="Avery",
        comments=["Avery: 重点看首屏定位和客户案例模块，处理完请评论会议。"],
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_invites["msg-1"] = invite
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text=(
                "可以，这个静默会我直接处理：上线前先收敛首屏 CTA 和表单跳转；"
                "后续再优化客户案例的排序。"
            ),
            reason="calendar_static_review_task_processed",
            calendar_response_status="accepted",
            audit_summary="根据静默会描述直接处理官网反馈任务。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_calendar_static_review_description_must_process_task_before_document_redirect",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "上线前必须改、后续可优化" not in prompt
    assert "dws calendar event list --start" in prompt
    assert final_sent(dws) == []


def test_calendar_response_accepts_agent_envelope_domain_payload(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="产品周会",
        start_time="2026-05-14T10:00:00+08:00",
        end_time="2026-05-14T11:00:00+08:00",
        description="讨论客户升级问题。",
        organizer="Avery",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_invites["msg-1"] = invite
    envelope = AgentEnvelope.model_validate(
        {
            "kind": "reply",
            "user_response": {
                "mode": "send_reply",
                "text": "这个会议需要参加，我会按客户升级问题准备。",
                "sensitivity_kind": "general",
            },
            "system_actions": [
                {"type": "send_dingtalk_reply", "reply_text_ref": "user_response.text"}
            ],
            "domain_payload": {"calendar_response_status": "accepted"},
            "audit": {
                "summary": "根据日程标题和描述判断需要参加。",
                "documents": [],
                "confidence": 0.8,
            },
        }
    )
    codex = FakeEnvelopeCodex(envelope)
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_calendar_response_accepts_agent_envelope_domain_payload",
    )
    worker.run_once()

    assert_calendar_agent_contract(worker, dws)
    assert final_sent(dws) == []
    assert codex.calls == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"
    assert json.loads(attempt.audit_tool_events_json) == []


def test_calendar_static_review_exposes_minutes_reference_to_agent(
    tmp_path: Path, monkeypatch
):
    minutes_id = "76327569643331323035353732315f3233333438363436305f30"
    target_url = (
        "https://alidocs.dingtalk.com/i/u/dingdocSelectorV4/save?"
        f"resourceId={minutes_id}&resourceType=SHANJI&createLink=true"
    )
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="【静默会】测试开发工程师 - 候选人A 作业题审阅",
        start_time="2026-05-14T10:00:00+08:00",
        end_time="2026-05-14T11:00:00+08:00",
        description=f"请阅读听记和作业材料后给处理结论：{target_url}",
        organizer=trigger.sender_name,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_invites["msg-1"] = invite
    dws.minutes_infos[minutes_id] = {
        "result": {
            "taskUuid": minutes_id,
            "title": "候选人A测试开发技术面记录",
            "url": f"https://shanji.dingtalk.com/app/transcribes/{minutes_id}",
        }
    }
    dws.minutes_summaries[minutes_id] = {
        "result": {"fullSummary": "候选人测试开发基础较完整，但 Agent 工程化偏浅。"}
    }
    dws.minutes_todos[minutes_id] = {
        "result": {"actions": ['{"value":"Alex 给出是否推进录用的处理结论"}']}
    }
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="不建议直接推进，建议补充作业后再判断。",
            reason="静默会材料已处理，并接受日程。",
            calendar_response_status="accepted",
            audit_summary="读取静默会听记后给出处理结论。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_calendar_static_review_exposes_minutes_reference_to_agent",
    )
    worker.run_once()

    assert dws.minutes_info_calls == []
    assert dws.minutes_summary_calls == []
    assert dws.minutes_todo_calls == []
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "Raw material references and exact read commands" in prompt
    assert minutes_id not in prompt
    assert "dws calendar event list --start" in prompt
    assert dws.doc_comments == []
    assert dws.reply_messages == []
    assert final_sent_at_users(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"
    assert json.loads(attempt.audit_tool_events_json) == []


def test_calendar_document_reference_is_exposed_to_agent_for_reading(
    tmp_path: Path, monkeypatch
):
    doc_url = "https://alidocs.dingtalk.com/i/nodes/no-access"
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="【静默会】材料审阅",
        start_time="2026-05-14T10:00:00+08:00",
        end_time="2026-05-14T11:00:00+08:00",
        description=f"请阅读材料后给处理结论：{doc_url}",
        organizer=trigger.sender_name,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_invites["msg-1"] = invite
    dws.doc_infos[doc_url] = DwsError(
        "forbidden.accessDenied: 你没有权限进行此操作",
        code="forbidden.accessDenied",
    )
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.ASK_CLARIFYING_QUESTION,
            reply_text="我现在没有权限读取这份材料，麻烦补充正文或开权限。",
            reason="calendar_material_unreadable",
            calendar_response_status="accepted",
            audit_summary="静默会材料读取失败，已说明不能判断正文。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.NEEDS_HUMAN,
        "test_calendar_document_reference_is_exposed_to_agent_for_reading",
    )
    worker.run_once()

    assert dws.doc_info_calls == []
    assert dws.read_doc_calls == []
    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "Raw material references and exact read commands" in prompt
    assert 'dingtalk_doc' not in {material["kind"] for material in _prompt_json_section(prompt, "Raw material references and exact read commands")}
    assert doc_url not in prompt
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "needs_human"
    assert (
        attempt.codex_reason
        == "test_calendar_document_reference_is_exposed_to_agent_for_reading"
    )


def test_calendar_invite_with_clear_value_auto_accepts_without_chat_reply(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="关键客户交付决策",
        start_time="2026-05-14T10:00:00+08:00",
        end_time="2026-05-14T11:00:00+08:00",
        description="客户 CEO 参加，需要 Alex 判断本周交付承诺。",
        organizer="Avery",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_invites["msg-1"] = invite
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="Alex 参与有明确业务价值",
            calendar_response_status="accepted",
            audit_summary="日程描述明确，且需要 Alex 做关键客户交付判断。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_calendar_invite_with_clear_value_auto_accepts_without_chat_reply",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert_calendar_agent_contract(worker, dws)
    assert final_sent(dws) == []
    assert worker.store.has_seen("msg-1") is False
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert (
        attempt.codex_reason
        == "test_calendar_invite_with_clear_value_auto_accepts_without_chat_reply"
    )
    assert attempt.send_status == "completed"
    assert json.loads(attempt.audit_tool_events_json) == []


def test_rerun_calendar_card_recovers_event_from_existing_attempt(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="Mike项目同步",
        start_time="2026-06-08T12:30:00+08:00",
        end_time="2026-06-08T13:00:00+08:00",
        description="客户拜访前同步当前项目情况和后续计划。",
        organizer=trigger.sender_name,
        self_response_status="needsAction",
        status="confirmed",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_event_details["invite-1"] = invite
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [invite]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="客户拜访前需要同步项目情况和后续计划，有必要参加。",
            calendar_response_status="accepted",
            audit_summary="已从既有 attempt 恢复日历详情并判断需要接受。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id=trigger.open_message_id,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        action="no_reply",
        sensitivity_kind="general",
        calendar_event_id="invite-1",
        calendar_response_status="accepted",
        send_status="calendar",
    )

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_rerun_calendar_card_recovers_event_from_existing_attempt",
    )
    processed_message_id = worker.rerun_message(
        conversation(single_chat=True),
        trigger.open_message_id,
        force_new_decision=True,
    )

    assert processed_message_id == trigger.open_message_id
    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "dws calendar event list --start" in prompt
    assert "Mike项目同步" not in prompt
    assert final_sent(dws) == []
    attempt = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"


def test_rerun_interactive_card_recovers_richer_trigger_from_existing_attempt(
    tmp_path: Path, monkeypatch
):
    live_trigger = message("[互动卡片]", single_chat=True)
    rich_trigger_text = (
        "这是什么意思来着？\n"
        "https://n.dingtalk.com/dingding/dd-todo/detail/index.html?taskId=todo-1"
    )
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [live_trigger]},
    )
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    captured_tasks = []
    monkeypatch.setattr(
        worker,
        "_process_queued_task",
        lambda _conversation, task: captured_tasks.append(task) or True,
    )
    worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id=live_trigger.open_message_id,
        trigger_sender=live_trigger.sender_name,
        trigger_text=rich_trigger_text,
        action="ask_clarifying_question",
        sensitivity_kind="general",
        send_status="sent",
    )

    worker.rerun_message(
        conversation(single_chat=True),
        live_trigger.open_message_id,
        force_new_decision=True,
    )

    task = worker.store.get_reply_task_for_message("cid-1", "msg-1")
    assert task is not None
    assert task.trigger_text == rich_trigger_text
    assert captured_tasks[0].trigger_text == rich_trigger_text


def test_rerun_calendar_card_matches_already_accepted_invite_from_sender(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="Mike项目同步",
        start_time="2026-05-14T12:30:00+08:00",
        end_time="2026-05-14T13:00:00+08:00",
        description="客户拜访前同步当前项目情况和后续计划。",
        organizer=trigger.sender_name,
        self_response_status="accepted",
        status="confirmed",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="客户拜访前需要同步项目情况和后续计划，有必要参加。",
            calendar_response_status="accepted",
            audit_summary="已从同发送人的已接受日程恢复详情并判断需要接受。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    search_start, search_end = worker._calendar_pending_invite_search_window(trigger)
    dws.calendar_events[f"{search_start}|{search_end}"] = [invite]
    dws.calendar_events[f"{invite.start_time}|{invite.end_time}"] = [invite]
    worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id=trigger.open_message_id,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        action="ask_clarifying_question",
        sensitivity_kind="general",
        codex_reason="calendar_detail_unreadable",
        send_status="sent",
    )

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_rerun_calendar_card_matches_already_accepted_invite_from_sender",
    )
    processed_message_id = worker.rerun_message(
        conversation(single_chat=True),
        trigger.open_message_id,
        force_new_decision=True,
    )

    assert processed_message_id == trigger.open_message_id
    assert len(agent_runner(worker).calls) == 1
    prompt = assert_calendar_agent_contract(worker, dws)
    assert "dws calendar event list --start" in prompt
    assert "Mike项目同步" not in prompt
    assert final_sent(dws) == []
    attempt = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"


def test_calendar_invite_no_reply_without_auto_accept_reason_does_not_accept(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="同步会",
        start_time="2026-05-14T10:00:00+08:00",
        end_time="2026-05-14T11:00:00+08:00",
        description="同步信息。",
        organizer="Avery",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_invites["msg-1"] = invite
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="not relevant",
            audit_summary="不需要处理。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.NO_ACTION,
        "test_calendar_invite_no_reply_without_auto_accept_reason_does_not_accept",
    )
    worker.run_once()

    assert dws.calendar_responses == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"
    assert attempt.send_error == ""


def test_calendar_invite_agent_can_decline_without_chat_reply(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="状态同步会",
        start_time="2026-05-14T10:00:00+08:00",
        end_time="2026-05-14T11:00:00+08:00",
        description="同步信息，不需要 Alex 输入。",
        organizer="Avery",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_invites["msg-1"] = invite
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="会议只是状态同步，不需要本人参加。",
            calendar_response_status="declined",
            audit_summary="已读取日程；描述显示只是同步信息，不需要本人输入。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    _calendar_runner = script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_calendar_invite_agent_can_decline_without_chat_reply",
    )
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert_calendar_agent_contract(worker, dws)
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert (
        attempt.codex_reason
        == "test_calendar_invite_agent_can_decline_without_chat_reply"
    )
    assert attempt.send_status == "completed"
    assert attempt.send_error == ""


def test_queued_calendar_response_completes_task_with_terminal_attempt_update(
    tmp_path: Path, monkeypatch
):
    trigger = message("[日程]", single_chat=True, message_type="calendar")
    invite = DwsCalendarEvent(
        event_id="invite-1",
        title="状态同步会",
        start_time="2026-05-14T10:00:00+08:00",
        end_time="2026-05-14T11:00:00+08:00",
        description="同步信息，不需要 Alex 输入。",
        organizer="Avery",
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.calendar_invites["msg-1"] = invite
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="会议只是状态同步，不需要本人参加。",
            calendar_response_status="declined",
            audit_summary="已读取日程；描述显示只是同步信息，不需要本人输入。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_calendar_result(
        worker,
        ScriptOutcome.COMPLETED,
        "test_queued_calendar_response_completes_task_with_terminal_attempt_update",
    )
    worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=True,
        trigger_message_id="msg-1",
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
    )

    assert worker.consume_once(max_tasks=1) == 1

    assert_calendar_agent_contract(worker, dws)
    assert worker.store.count_reply_tasks(status="done") == 1
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"


def test_structured_link_card_is_skipped_before_codex(tmp_path: Path, monkeypatch):
    trigger = message(
        "\n".join(
            [
                "表单标题",
                "字段一: A",
                "字段二: B",
                "字段三: C",
                "字段四: D",
                "[dingtalk://dingtalkclient/action/open_platform_link?x=1](dingtalk://dingtalkclient/action/open_platform_link?x=1)",
            ]
        ),
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该回复")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    worker.run_once()

    assert codex.calls == []
    assert final_sent(dws) == []
    assert len(reply_action_snapshot(worker.store)) == 0
    assert worker.store.has_seen("msg-1") is True


def test_single_chat_alidocs_card_reaches_codex_as_material_reference(
    tmp_path: Path, monkeypatch
):
    doc_url = "https://alidocs.dingtalk.com/i/nodes/weekly123?utm_source=im"
    canonical_doc_url = "https://alidocs.dingtalk.com/i/nodes/weekly123"
    trigger = message(
        "\n".join(
            [
                "总裁办每周讨论-20260531",
                "![image](https://gw.alicdn.com/imgextra/i4/example.png)",
                "字段一: A",
                "字段二: B",
                f"[{doc_url}]({doc_url})",
            ]
        ),
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="这份周会材料需要先读材料再判断。",
            audit_summary="私聊文档卡片已进入 agent 判断。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    script_no_action(worker)
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert dws.doc_info_calls == []
    assert dws.read_doc_calls == []
    prompt = agent_prompt(worker)
    assert "Raw material references and exact read commands" in prompt
    assert canonical_doc_url in prompt
    assert "dws doc read --node" in prompt
    assert "本周重点：处理项目 owner" not in prompt
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"
    assert final_sent(dws) == []


def test_structured_approval_card_is_processed_by_audit_agent(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "\n".join(
            [
                "闫成成提交的项目立项全流程（第一曲线）",
                "项目经理: 闫成成",
                "销售经理: 曹宇航",
                "项目类型: 点云;图片;视频",
                "总预估数据量: 2546573",
                "[dingtalk://dingtalkclient/action/open_platform_link?pcLink="
                "https%3A%2F%2Faflow.dingtalk.com%2Fdingtalk%2Fpc%2Fquery"
                "%2Fpchomepage.htm%3Fswfrom%3Doa%26dinghash%3Dapproval]"
                "(dingtalk://dingtalkclient/action/open_platform_link?x=1)",
            ]
        ),
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.pending_oa_approvals = [
        DwsOaApprovalCandidate(
            process_instance_id="proc-1",
            title="闫成成提交的项目立项全流程（第一曲线）",
            process_name="项目立项全流程",
        )
    ]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.HANDOFF_TO_HUMAN,
            reason="审批需要本人处理",
            audit_summary="结构化 OA 卡片需要按审批审阅原则处理。",
        )
    )
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
    )
    script_agent_result(
        worker,
        # A genuine human decision is a typed needs_human without an error code.
        explicit_agent_result(
            ScriptOutcome.NEEDS_HUMAN,
            "审批需要本人处理",
        ),
    )

    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert "dws oa +list-pending --format json" not in agent_prompt(worker)
    assert any(item["read_commands"] == [] for item in _prompt_json_section(agent_prompt(worker), "Raw material references and exact read commands"))
    assert len(reply_action_snapshot(worker.store)) == 1
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "needs_human"
    assert dws.oa_approval_actions == []


def test_verified_system_oa_comment_is_persisted_with_approval_history(
    tmp_path: Path, monkeypatch,
):
    from app.system_executor import ActionOutcome, SystemExecutor

    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [message("[Ding]审批待办", single_chat=True)]})
    worker = make_worker(tmp_path, dws, FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)), monkeypatch)
    action = {"description": "Comment on the current approval", "action_identity": "oa-comment",
              "capability": "dingtalk-oa", "operation": "comment",
              "target": {"process_instance_id": "proc-1", "task_id": "task-1"},
              "payload": {"remark": "请补充延期时长、量化目标和复评标准。"}}
    task, candidate, review, consumer, audit, audit_run = _persist_approved_worker_candidate(
        worker.store, action=action,
    )

    class VerifiedComment:
        def dispatch(self, action, *, action_key, candidate):
            return ActionOutcome("verified", {"success": True, "operationRecordId": "comment-1"})

        def reconcile(self, action, *, action_key, candidate):
            raise AssertionError("fresh OA action must dispatch")

    execution = SystemExecutor(worker.store, {("dingtalk-oa", "comment"): VerifiedComment()},
                               owner="test-executor").execute(task, candidate["id"], review["id"])
    result = OrchestrationResult(
        status="executed", final_run_id=audit_run.id, final_role=AgentRole.AUDIT,
        summary="已评论要求补充复评标准。", error=AgentError(), feedback_cycles=0,
        consumer_result=consumer, audit_result=audit, execution_result=execution,
        candidate_id=candidate["id"], review_id=review["id"],
    )
    metadata = worker._orchestration_oa_metadata(task, result)
    assert metadata["oa_process_instance_id"] == "proc-1"
    assert metadata["oa_task_id"] == "task-1"
    assert metadata["oa_action"] == "comment"
    assert metadata["oa_remark"] == "请补充延期时长、量化目标和复评标准。"
    assert json.loads(metadata["oa_action_result_json"]) == {"success": True, "operationRecordId": "comment-1"}
    assert isinstance(metadata["oa_action_receipt_id"], int)
    attempt_metadata = {key: value for key, value in metadata.items() if key != "oa_action_receipt_id"}
    attempt_id = worker.store.record_reply_attempt(
        conversation_id=task.conversation_id, conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id, trigger_sender=task.trigger_sender,
        trigger_text=task.trigger_text, action="agent_run", sensitivity_kind="general",
        send_status="completed", **attempt_metadata,
    )
    attempt = worker.store.get_reply_attempt(attempt_id)
    assert attempt.oa_process_instance_id == "proc-1"
    assert attempt.oa_action == "comment"
    assert json.loads(attempt.oa_action_result_json)["operationRecordId"] == "comment-1"


def test_existing_commented_oa_attempt_is_terminal(tmp_path: Path, monkeypatch):
    trigger = message(
        "[Ding]张静提醒您审批他的录用申请 https://aflow.dingtalk.com/dingtalk/pc/query"
        "/pchomepage.htm?procInstId=proc-1&taskId=task-1&swfrom=oa",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        dry_run=False,
    )
    worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id="msg-1",
        trigger_sender="孙伟",
        trigger_text=trigger.content,
        action="oa_approval",
        sensitivity_kind="internal_finance",
        codex_reason="退回",
        oa_process_instance_id="proc-1",
        oa_task_id="task-1",
        oa_action="退回",
        oa_remark="请补充预算来源。",
        oa_action_result_json='{"errcode":0,"errmsg":"ok"}',
        send_status="commented",
    )

    script_no_action(worker)
    worker.run_once()

    assert len(agent_runner(worker).calls) == 0
    assert dws.oa_approval_actions == []
    assert dws.oa_approval_comments == []
    assert len(reply_action_snapshot(worker.store)) == 1
    latest = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert latest is not None
    assert latest.action == "oa_approval"
    assert latest.send_status == "commented"


def test_failed_attempt_still_exposes_the_real_sent_reply_as_prior_receipt(
    tmp_path: Path, monkeypatch
):
    trigger = message("请处理这件事", single_chat=True)
    worker = make_worker(
        tmp_path,
        FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]}),
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
        dry_run=False,
    )
    task = worker.store.ensure_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=True,
        trigger_message_id="msg-1",
        trigger_create_time="2026-09-07 10:00:00",
        trigger_sender="吴柯欣",
        trigger_text=trigger.content,
    )
    worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id="msg-1",
        trigger_sender="吴柯欣",
        trigger_text=trigger.content,
        action="agent_run",
        sensitivity_kind="none",
        codex_reason="later parser failure",
        send_status="failed",
    )
    worker.store.record_sent_reply(
        "cid-1",
        "msg-1",
        "已经向申请人说明当前处理结果。",
        send_result_json='{"status":"SUCCESS"}',
    )

    receipts = worker._agent_prior_receipts(task)

    assert len(receipts) == 1
    assert receipts[0].operation == "message_delivery"
    assert receipts[0].summary == "已经向申请人说明当前处理结果。"
    assert receipts[0].completed is True


def test_failed_attempt_without_a_real_delivery_is_not_a_prior_receipt(
    tmp_path: Path, monkeypatch
):
    trigger = message("请修正规则", single_chat=True)
    worker = make_worker(
        tmp_path,
        FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]}),
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
        dry_run=False,
    )
    task = worker.store.ensure_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=True,
        trigger_message_id="msg-1",
        trigger_create_time="2026-09-07 10:00:00",
        trigger_sender="李思",
        trigger_text=trigger.content,
    )
    worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id="msg-1",
        trigger_sender="李思",
        trigger_text=trigger.content,
        action="agent_run",
        sensitivity_kind="none",
        codex_reason="feedback_iteration_record_unavailable",
        send_status="failed",
    )

    assert worker._agent_prior_receipts(task) == ()


def test_recovered_oa_attempt_inherits_identity_and_hides_old_failure(
    tmp_path: Path, monkeypatch
):
    oa_url = "https://aflow.dingtalk.com/detail?procInstId=proc-1&taskId=task-1"
    trigger = message(
        f"[Ding]吴柯欣提醒您审批录用申请 {oa_url}",
        single_chat=True,
    )
    worker = make_worker(
        tmp_path,
        FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]}),
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
        dry_run=False,
    )
    failed_id = worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id="msg-1",
        trigger_sender="吴柯欣",
        trigger_text=trigger.content,
        action="agent_run",
        sensitivity_kind="internal_personnel",
        codex_reason="Resource deadlock avoided",
        oa_process_instance_id="proc-1",
        oa_task_id="task-1",
        oa_url=oa_url,
        oa_action="review",
        send_status="failed",
    )

    script_no_action(worker)
    worker.rerun_message(
        conversation(single_chat=True),
        "msg-1",
        force_new_decision=True,
        oa_url=oa_url,
    )

    latest = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert latest is not None
    assert latest.id == failed_id
    assert latest.send_status == "skipped"
    assert latest.oa_process_instance_id == "proc-1"
    assert latest.oa_task_id == "task-1"
    assert latest.oa_action == "review"
    assert worker.store.list_history_items(
        send_statuses=("failed",), object_types=("approval",)
    ) == []
    recovered = worker.store.list_history_items(
        send_statuses=("skipped",), object_types=("approval",)
    )
    assert [item.source_id for item in recovered] == [latest.id]


def test_single_chat_oa_follow_up_reuses_recent_review_target(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "已经补充了二面结论、录用理由、薪资依据、实习目标",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        dry_run=False,
    )
    previous_attempt_id = worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id="msg-old-oa",
        trigger_sender="孙伟",
        trigger_text="[Ding]孙伟提醒您审批他的录用申请",
        action="oa_approval",
        sensitivity_kind="internal_personnel",
        codex_reason="退回",
        oa_process_instance_id="proc-1",
        oa_task_id="task-1",
        oa_url=("https://aflow.dingtalk.com/detail?procInstId=proc-1&taskId=task-1"),
        oa_action="退回",
        oa_remark="请补充二面结论、录用理由、薪资依据、实习目标。",
        oa_action_result_json='{"errcode":0,"errmsg":"ok"}',
        send_status="commented",
    )
    with worker.store._connect() as db:
        update_action(db, "reply_attempts", previous_attempt_id, {
            "created_at": "2026-05-13 09:30:00", "updated_at": "2026-05-13 09:30:00",
        })

    script_no_action(worker)
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert "## Context Facts" in agent_prompt(worker)
    assert dws.oa_approval_actions == []
    attempts = reply_action_snapshot(worker.store)[:2]
    assert attempts[0].trigger_message_id == "msg-1"
    assert attempts[0].action == "agent_run"
    assert attempts[0].send_status == "skipped"


def test_automatic_sync_notification_is_skipped_before_codex(
    tmp_path: Path, monkeypatch
):
    trigger = message("AI 自动同步成功：董事会筹备组纪要", single_chat=True)
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该回复")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    worker.run_once()

    assert codex.calls == []
    assert final_sent(dws) == []
    assert len(reply_action_snapshot(worker.store)) == 0
    assert worker.store.has_seen("msg-1") is True


def test_file_state_notification_is_skipped_before_codex(tmp_path: Path, monkeypatch):
    trigger = message("文档已更新：董事会材料", single_chat=True)
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该回复")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    worker.run_once()

    assert codex.calls == []
    assert final_sent(dws) == []
    assert len(reply_action_snapshot(worker.store)) == 0
    assert worker.store.has_seen("msg-1") is True


def test_project_status_notification_is_skipped_before_codex(
    tmp_path: Path, monkeypatch
):
    trigger = message("项目立项已提交", single_chat=True)
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该回复")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    worker.run_once()

    assert codex.calls == []
    assert final_sent(dws) == []
    assert len(reply_action_snapshot(worker.store)) == 0
    assert worker.store.has_seen("msg-1") is True


def test_status_like_message_with_followup_request_is_processed_by_codex(
    tmp_path: Path, monkeypatch
):
    trigger = message("文件已更新，帮忙看一下", single_chat=True)
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="test",
            audit_summary="带请求的文件状态消息需要交给 agent 判断。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    script_no_action(worker)
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1


def test_question_with_link_still_goes_to_codex(tmp_path: Path, monkeypatch):
    trigger = message(
        "这个链接里的方案怎么看？ https://example.com/a", single_chat=True
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="test",
            audit_summary="只需上下文判断，不需要回复。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    script_no_action(worker)
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1


def test_bare_external_link_is_processed_by_codex(tmp_path: Path, monkeypatch):
    trigger = message("@明哥 https://example.com/a", single_chat=True)
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="test",
            audit_summary="普通外链需要交给 agent 判断。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    script_no_action(worker)
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert final_sent(dws) == []
    assert worker.store.get_reply_attempt(1).action == "agent_run"


def test_bare_dingtalk_internal_link_is_skipped_before_codex(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "@明哥 [dingtalk://dingtalkclient/page/flash_minutes_detail?x=1]"
        "(dingtalk://dingtalkclient/page/flash_minutes_detail?x=1)",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该回复")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    worker.run_once()

    assert codex.calls == []
    assert final_sent(dws) == []
    assert len(reply_action_snapshot(worker.store)) == 0
    assert worker.store.has_seen("msg-1") is True


def test_ai_minutes_permission_request_is_auto_approved_without_codex_or_reply(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "[dingtalk://dingtalkclient/page/flash_minutes_detail?minutesId=minutes-1&from=8]",
        single_chat=True,
    )
    request = DwsMinutesPermissionRequest(
        uuids=["minutes-1"],
        member_uids=[451416406],
        policy_id=3,
        role_sub_resource_ids=["OrigContent", "Summary"],
        cover_permission=False,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.minutes_permission_requests["msg-1"] = request
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    script_no_action(worker)
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert 'dingtalk_minutes' in {material["kind"] for material in _prompt_json_section(agent_prompt(worker), "Raw material references and exact read commands")}
    assert "dws minutes get info --id minutes-1 --format json" in agent_prompt(worker)
    assert final_sent(dws) == []
    assert dws.added_minutes_permissions == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"


def test_ding_approval_reminder_is_processed_by_audit_agent(
    tmp_path: Path, monkeypatch
):
    trigger = message("[Ding]张静提醒您审批他的录用申请", single_chat=True)
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.pending_oa_approvals = [
        DwsOaApprovalCandidate(
            process_instance_id="proc-1",
            title="张静提交的录用申请",
            process_name="录用申请",
        )
    ]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.HANDOFF_TO_HUMAN,
            reason="审批需要本人处理",
            audit_summary="审批催办需要按 OA 审阅原则处理。",
        )
    )
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
    )
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.NEEDS_HUMAN,
            "审批需要本人处理",
            code="oa_review_required",
        ),
    )

    worker.run_once()

    assert len(agent_runner(worker).calls) == 0
    assert dws.oa_approval_actions == []
    assert len(reply_action_snapshot(worker.store)) == 0
    with worker.store._connect() as db:
        event = db.execute(
            "select event_kind, requires_reply from oa_notification_events "
            "where trigger_message_id=?",
            (trigger.open_message_id,),
        ).fetchone()
    assert event["event_kind"] == "chat_reminder"
    assert event["requires_reply"] == 1


def test_oa_approval_missing_applicant_records_failed_delivery(
    tmp_path: Path, monkeypatch
):
    trigger = message("[Ding]刘瑞安提醒您审批他的录用申请", single_chat=True)
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该走聊天回复")
    )
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
    )
    worker._test_agent_runner = FakeAgentResultRunner(
        worker.store,
        [
            (
                explicit_agent_result(
                    ScriptOutcome.NEEDS_HUMAN,
                    "审批申请人缺失，无法发送退回通知。",
                    code="missing_oa_applicant_user_id",
                ),
                (),
                "oa-missing-applicant",
            )
        ],
    )

    worker.run_once()

    assert dws.oa_approval_actions == []
    assert len(reply_action_snapshot(worker.store)) == 0
    assert worker.store.has_seen(trigger.open_message_id) is True


def test_oa_reject_action_still_requires_task_id(tmp_path: Path, monkeypatch):
    trigger = message(
        "[Ding]刘瑞安提醒您审批他的合同审批 "
        "https://aflow.dingtalk.com/detail?procInstId=proc-1",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该走聊天回复")
    )
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        dry_run=False,
    )
    worker._test_agent_runner = FakeAgentResultRunner(
        worker.store,
        [
            (
                explicit_agent_result(
                    ScriptOutcome.NEEDS_HUMAN,
                    "审批实例缺少当前任务 ID。",
                    code="missing_oa_approval_target",
                ),
                (),
                "oa-missing-task",
            )
        ],
    )

    worker.run_once()

    assert dws.oa_approval_actions == []
    assert dws.oa_approval_comments == []
    assert len(reply_action_snapshot(worker.store)) == 0
    assert worker.store.has_seen(trigger.open_message_id) is True


def test_oa_reject_action_requires_parseable_current_user_ownership(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "[Ding]刘瑞安提醒您审批他的合同审批 "
        "https://aflow.dingtalk.com/detail?procInstId=proc-1&taskId=task-1",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该走聊天回复")
    )
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        dry_run=False,
    )
    worker._test_agent_runner = FakeAgentResultRunner(
        worker.store,
        [
            (
                explicit_agent_result(
                    ScriptOutcome.NEEDS_HUMAN,
                    "无法确认审批任务归属。",
                    code="oa_ownership_unverified",
                ),
                (),
                "oa-ownership-unverified",
            )
        ],
    )

    worker.run_once()

    assert dws.oa_approval_actions == []
    assert dws.oa_approval_comments == []
    assert len(reply_action_snapshot(worker.store)) == 0
    assert worker.store.has_seen(trigger.open_message_id) is True
    assert dws.oa_approval_actions == []


def test_oa_approval_does_not_execute_task_that_is_not_current_user(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "[Ding]刘瑞安提醒您审批他的录用申请 "
        "https://aflow.dingtalk.com/detail?procInstId=proc-1&taskId=task-1",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.openapi_oa_details["proc-1"] = {
        "process_instance": {
            "tasks": [
                {
                    "taskid": "task-1",
                    "task_status": "CANCELED",
                    "userid": "principal-user-1",
                },
                {"taskid": "task-2", "task_status": "RUNNING", "userid": "other-user"},
            ]
        }
    }
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该走聊天回复")
    )
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        dry_run=False,
    )
    worker._test_agent_runner = FakeAgentResultRunner(
        worker.store,
        [
            (
                explicit_agent_result(
                    ScriptOutcome.NO_ACTION,
                    "审批任务不属于当前用户。",
                    code="oa_task_not_current_user",
                ),
                (),
                "oa-not-current-user",
            )
        ],
    )

    worker.run_once()

    assert dws.oa_approval_actions == []
    assert len(reply_action_snapshot(worker.store)) == 0
    assert worker.store.has_seen(trigger.open_message_id) is True


def test_ding_approval_reminder_injects_openapi_detail_when_dws_form_is_empty(
    tmp_path: Path, monkeypatch
):
    trigger = message("[Ding]刘瑞安提醒您审批他的录用申请", single_chat=True)
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.pending_oa_approvals = [
        DwsOaApprovalCandidate(
            process_instance_id="proc-1",
            title="刘瑞安提交的录用申请",
            process_name="录用申请",
        )
    ]
    dws.oa_approval_details["proc-1"] = {"result": {"formValueVOS": [{"details": []}]}}
    dws.oa_approval_records["proc-1"] = {"result": {"operationRecords": []}}
    dws.oa_approval_tasks["proc-1"] = {"result": {"taskIdList": [{"taskId": 1}]}}
    dws.openapi_oa_details["proc-1"] = {
        "process_instance": {
            "title": "刘瑞安提交的录用申请",
            "form_component_values": [
                {
                    "name": "试用期工作内容和转正要求",
                    "value": "3个月内完成 Friday 场景闭环",
                }
            ],
            "tasks": [
                {
                    "taskid": "task-1",
                    "task_status": "RUNNING",
                    "userid": "principal-user-1",
                }
            ],
        }
    }
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
    )

    script_no_action(worker)
    worker.run_once()
    assert len(agent_runner(worker).calls) == 0
    assert len(reply_action_snapshot(worker.store)) == 0
    assert worker.store.has_seen(trigger.open_message_id) is True


def test_confirmed_oa_result_replies_to_chat_reminder_once(
    tmp_path: Path, monkeypatch
):
    oa_url = (
        "https://aflow.dingtalk.com/detail?procInstId=proc-1&taskId=task-1"
    )
    trigger = message(
        f"[Ding]刘瑞安提醒您审批他的录用申请 {oa_url}",
        single_chat=True,
    )
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [trigger]},
        send_result={"result": {"processQueryKey": "reply-query-1"}},
    )
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
    )
    worker.store.record_oa_notification_event(
        kind="chat_reminder",
        process_instance_id="proc-1",
        task_id="task-1",
        channel="dingtalk",
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id=trigger.open_message_id,
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
        oa_url=oa_url,
    )
    task = worker.store.ensure_reply_task(
        conversation_id="oa_pending_scan:proc-1",
        conversation_title="审批待办",
        single_chat=True,
        trigger_message_id="oa-pending:proc-1:revision-1",
        trigger_create_time="2026-09-25 10:00:00",
        trigger_sender="Derek OA",
        trigger_text="审批待办",
        trigger_message_json="{}",
        oa_url=oa_url,
    )
    from app.system_executor import ActionOutcome, SystemExecutor

    action = {"description": "Approve current OA", "action_identity": "oa-approve",
              "capability": "dingtalk-oa", "operation": "approve",
              "target": {"process_instance_id": "proc-1", "task_id": "task-1"},
              "payload": {"remark": "审批已通过并回读成功。"}}
    task, candidate, review, consumer, audit, audit_run = _persist_approved_worker_candidate(
        worker.store, action=action, task=task,
    )

    class VerifiedApprove:
        def dispatch(self, action, *, action_key, candidate):
            return ActionOutcome("verified", {"success": True, "taskId": "task-1"})

        def reconcile(self, action, *, action_key, candidate):
            raise AssertionError("fresh OA action must dispatch")

    execution = SystemExecutor(worker.store, {("dingtalk-oa", "approve"): VerifiedApprove()},
                               owner="test-executor").execute(task, candidate["id"], review["id"])
    result = OrchestrationResult(
        status="executed", final_run_id=audit_run.id, final_role=AgentRole.AUDIT,
        summary="审批已通过并回读成功。", error=AgentError(), feedback_cycles=0,
        consumer_result=consumer, audit_result=audit, execution_result=execution,
        candidate_id=candidate["id"], review_id=review["id"],
    )
    metadata = worker._orchestration_oa_metadata(task, result)
    receipt_id = int(metadata.pop("oa_action_receipt_id"))
    attempt_id = worker.store.record_reply_attempt(
        conversation_id=task.conversation_id,
        conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id,
        trigger_sender=task.trigger_sender,
        trigger_text=task.trigger_text,
        action="oa_approval", sensitivity_kind="internal_personnel",
        send_status="completed", **metadata,
    )
    from app.reply_receipt_reference import add_reference
    with worker.store._connect() as db:
        add_reference(
            db, attempt_id=attempt_id, receipt_id=receipt_id,
            expected_body=metadata["oa_action_result_json"],
        )
        update_action(db, "reply_attempts", attempt_id, {"oa_action_result_json": ""})
    assert (
        worker.store.get_reply_attempt(attempt_id).oa_action_result_json
        == metadata["oa_action_result_json"]
    )
    worker._deliver_oa_reminder_results(
        task=task, attempt_id=attempt_id, result=result, audit_run=audit_run,
    )
    worker._deliver_oa_reminder_results(
        task=task, attempt_id=attempt_id, result=result, audit_run=audit_run,
    )

    assert len(dws.reply_messages) == 1
    assert dws.reply_messages[0][:3] == (
        "cid-1",
        trigger.open_message_id,
        trigger.sender_open_dingtalk_id,
    )
    assert "审批结果" in dws.reply_messages[0][3]
    assert "通过" in dws.reply_messages[0][3]


def test_oa_approval_detail_always_includes_openapi_comments(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "[Ding]郑威格提醒您审批他的项目立项 "
        "https://aflow.dingtalk.com/detail?procInstId=proc-1&taskId=task-1",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.oa_approval_details["proc-1"] = {
        "result": {"formValueVOS": [{"name": "项目名称", "value": "奥迪第三曲线项目"}]}
    }
    dws.oa_approval_records["proc-1"] = {
        "result": {
            "operationRecords": [
                {"operationType": "ADD_REMARK", "userId": "principal-user-1"}
            ]
        }
    }
    dws.oa_approval_tasks["proc-1"] = {"result": {"taskIdList": [{"taskId": "task-1"}]}}
    dws.openapi_oa_details["proc-1"] = {
        "process_instance": {
            "title": "郑威格提交的项目立项全流程（第三曲线）",
            "form_component_values": [
                {"name": "项目名称", "value": "奥迪第三曲线项目"}
            ],
            "operation_records": [
                {
                    "operation_type": "ADD_REMARK",
                    "userid": "principal-user-1",
                    "remark": "证据不严谨，需要补充模型对比结论。",
                }
            ],
            "tasks": [
                {
                    "taskid": "task-1",
                    "task_status": "RUNNING",
                    "userid": "principal-user-1",
                }
            ],
        }
    }
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
    )

    script_no_action(worker)
    worker.run_once()
    assert agent_runner(worker).calls == []
    assert len(reply_action_snapshot(worker.store)) == 0
    assert worker.store.has_seen(trigger.open_message_id) is True


def test_oa_approval_detail_param_error_is_recovered_by_openapi(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "[Ding]郑威格提醒您审批他的项目立项 "
        "https://aflow.dingtalk.com/detail?procInstId=proc-1&taskId=task-1",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.oa_approval_details["proc-1"] = DwsError(
        "dws command failed: server_error_code=PARAM_ERROR",
        code="1",
    )
    dws.oa_approval_records["proc-1"] = {
        "result": {"operationRecords": [{"operationType": "START_PROCESS_INSTANCE"}]}
    }
    dws.oa_approval_tasks["proc-1"] = {"result": {"taskIdList": [{"taskId": "task-1"}]}}
    dws.openapi_oa_details["proc-1"] = {
        "process_instance": {
            "title": "郑威格提交的项目立项全流程（第三曲线）",
            "form_component_values": [
                {"name": "项目名称", "value": "奥迪第三曲线项目"}
            ],
            "tasks": [
                {
                    "taskid": "task-1",
                    "task_status": "RUNNING",
                    "userid": "principal-user-1",
                }
            ],
        }
    }
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
    )

    script_no_action(worker)
    worker.run_once()
    assert agent_runner(worker).calls == []
    assert len(reply_action_snapshot(worker.store)) == 0
    assert worker.store.has_seen(trigger.open_message_id) is True


def test_oa_approval_is_not_discovered_when_dws_gate_needs_login(
    tmp_path: Path, monkeypatch
):
    notifications = []
    trigger = message(
        "[Ding]刘瑞安提醒您审批他的录用申请 "
        "https://aflow.dingtalk.com/detail?procInstId=proc-1&taskId=task-1",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.oa_approval_details["proc-1"] = DwsError("not authenticated", code="2")
    dws.oa_approval_records["proc-1"] = DwsError("not authenticated", code="2")
    dws.oa_approval_tasks["proc-1"] = DwsError("not authenticated", code="2")
    dws.openapi_oa_details["proc-1"] = DwsError("not authenticated", code="2")
    dws.auth_status_response = {
        "authenticated": False,
        "token_valid": False,
        "refresh_token_valid": False,
    }
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        channel_gates=fixed_channel_gates(ChannelGateState.NEEDS_LOGIN),
    )
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    worker.run_once()

    assert dws.list_unread_calls == 0
    assert dws.auth_login_starts == 1
    assert notifications == []


def test_oa_approval_dry_run_uses_review_only_mode_and_keeps_live_retry_open(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "[Ding]张静提醒您审批他的录用申请 https://aflow.dingtalk.com/dingtalk/pc/query"
        "/pchomepage.htm?procInstId=proc-1&taskId=task-1&swfrom=oa",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该走聊天回复")
    )
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        dry_run=True,
    )
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.NEEDS_HUMAN,
            "dry-run approval requires live execution",
            code="oa_dry_run_not_executed",
        ),
    )

    worker.run_once()

    assert len(agent_runner(worker).calls) == 0
    assert dws.oa_approval_actions == []
    assert worker.store.count_reply_tasks(status="pending") == 0
    assert len(reply_action_snapshot(worker.store)) == 0


def test_bare_dingtalk_approval_wrapper_reaches_audit_agent(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "[dingtalk://dingtalkclient/action/open_platform_link?pcLink="
        "https%3A%2F%2Faflow.dingtalk.com%2Fdingtalk%2Fpc%2Fquery"
        "%2Fpchomepage.htm%3Fswfrom%3Doa%26dinghash%3Dapproval]"
        "(dingtalk://dingtalkclient/action/open_platform_link?x=1)",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
    )

    script_no_action(worker)
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert "dws oa +list-pending --format json" not in agent_prompt(worker)
    assert any(item["read_commands"] == [] for item in _prompt_json_section(agent_prompt(worker), "Raw material references and exact read commands"))
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"


def test_group_mention_sends_signed_reply(tmp_path: Path, monkeypatch):
    trigger = message(
        "@Alex Chen(明哥) @晓民 这个怎么处理？",
        quoted_content="这个ACL表看一下",
    )
    trigger.mentioned_user_ids = ["principal-user-1", "mentioned-user-1"]
    dws = FakeDws(
        [conversation()],
        {
            "cid-1": [
                trigger,
                message("前面上下文", message_id="msg-0"),
            ]
        },
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="先按A方案走")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, operation_id="group-reply")

    worker.run_once()

    assert final_sent(dws) == []
    assert final_sent_at_users(dws) == []
    assert dws.reply_messages == []
    assert len(agent_runner(worker).calls) == 1
    prompt = agent_prompt(worker)
    assert "Original trigger" in prompt
    assert "Recent conversation context" in prompt
    assert "CEO Agent Prompt" not in prompt
    assert "你是 Alex 的钉钉自动回复分身" not in prompt
    assert _prompt_json_section(prompt, "Original trigger")["conversation_title"] == 'Friday'
    assert "@Alex Chen(明哥) @晓民 这个怎么处理？" in prompt
    original = _prompt_json_section(prompt, "Original trigger")
    assert original["quoted_message"] == {"messageId": "quoted-1", "text": "这个ACL表看一下"}
    assert all(item["message_id"] != "quoted-1" for item in _prompt_json_section(
        prompt, "Recent conversation context",
    ))
    assert "这个ACL表看一下" in prompt
    assert "前面上下文" in prompt


def test_group_reply_replaces_leading_name_with_structured_at(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 帮忙看一下")
    trigger.sender_name = "ET"
    trigger.sender_open_dingtalk_id = "open-et"
    group = conversation()
    dws = FakeDws([group], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="@ET 你要再往下收一层",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, operation_id="group-structured-at")

    worker.run_once()

    assert dws.reply_messages == []
    assert final_sent(dws) == []
    assert final_sent_at_users(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"
    assert json.loads(attempt.audit_tool_events_json) == []


def test_success_notification_keeps_full_reply_text(tmp_path: Path, monkeypatch):
    trigger = message("@Alex Chen(明哥) 请给一下你的看法")
    trigger.mentioned_user_ids = ["principal-user-1"]
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    reply_body = "我倾向于按这个方向收敛：" + "先看行业经验和交付闭环，" * 12
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text=reply_body)
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, operation_id="long-notification-reply")
    notifications: list[dict[str, str | None]] = []
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    worker.run_once()

    assert final_sent(dws) == []
    assert notifications == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"


def test_success_notification_prepares_dingtalk_open_conversation_url(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 请给一下你的看法")
    trigger.mentioned_user_ids = ["principal-user-1"]
    dws = FakeDws(
        [conversation()],
        {"cid-1": [trigger]},
    )
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="收到"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, operation_id="notification-open-url")
    notifications: list[dict[str, str | None]] = []
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    worker.run_once()

    assert dws.client_cid_calls == []
    assert notifications == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert json.loads(attempt.audit_tool_events_json) == []


def test_leak_check_feedback_regenerates_reply_before_blocking(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    trigger.mentioned_user_ids = ["principal-user-1"]
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = SequencedFakeCodex(
        [
            CodexDecision(
                action=CodexAction.SEND_REPLY,
                reply_text="参考 [1]，先按A方案推进",
                audit_summary="只需上下文判断，当前消息已足够确认。",
            ),
            AgentEnvelope.model_validate(
                {
                    "kind": "reply",
                    "user_response": {
                        "mode": "send_reply",
                        "text": "先按A方案推进",
                        "sensitivity_kind": "general",
                    },
                    "system_actions": [
                        {
                            "type": "send_dingtalk_reply",
                            "reply_text_ref": "user_response.text",
                        }
                    ],
                    "domain_payload": {},
                    "audit": {
                        "summary": "收到安全反馈后，改写为不带来源引用的回复。",
                        "documents": [],
                        "confidence": 0.8,
                    },
                }
            ),
        ]
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)
    script_completed_result(worker, operation_id="safe-direct-agent-output")

    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert worker.store.count_errors() == 0
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"
    assert attempt.send_error == ""
    assert json.loads(attempt.audit_tool_events_json) == []


def test_dingtalk_material_links_are_passed_to_codex_without_worker_reading(
    tmp_path: Path, monkeypatch
):
    doc_url = "https://alidocs.dingtalk.com/i/nodes/doc123?utm_source=im"
    canonical_doc_url = "https://alidocs.dingtalk.com/i/nodes/doc123"
    minutes_id = "7632756964333134343836383736303334325f3435313431363430365f35"
    trigger = message(
        "\n".join(
            [
                f"文档: {doc_url}",
                f"听记: dingtalk://dingtalkclient/page/flash_minutes_detail?minutesId={minutes_id}&from=8",
                "@Alex Chen(明哥) 判断这个材料是否能推进",
            ]
        )
    )
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="先读材料再判断")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    script_no_action(worker)
    worker.run_once()

    assert dws.doc_info_calls == []
    assert dws.read_doc_calls == []
    assert dws.minutes_info_calls == []
    assert len(agent_runner(worker).calls) == 1
    prompt = agent_prompt(worker)
    assert "Raw material references and exact read commands" in prompt
    assert canonical_doc_url in prompt
    assert minutes_id in prompt
    assert "dws doc read --node" in prompt
    assert "dws minutes get info --id" in prompt


def test_lark_doc_link_is_passed_to_codex_as_material_reference(
    tmp_path: Path, monkeypatch
):
    doc_url = (
        "https://zhipu-ai.feishu.cn/wiki/MvIOwPyfCiJHo2ku5rZcx3vpnVh?from=from_copylink"
    )
    canonical_doc_url = "https://zhipu-ai.feishu.cn/wiki/MvIOwPyfCiJHo2ku5rZcx3vpnVh"
    trigger = message(f"{doc_url}\n@Alex Chen(明哥) 看下真实需求")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="已按文档判断")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    script_no_action(worker)
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    prompt = agent_prompt(worker)
    assert "Raw material references and exact read commands" in prompt
    assert 'lark_doc' in {material["kind"] for material in _prompt_json_section(prompt, "Raw material references and exact read commands")}
    assert canonical_doc_url in prompt
    assert f"lark-cli docs +fetch --doc {canonical_doc_url}" in prompt
    assert "--doc-format markdown --format json --as bot" in prompt
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"


def test_dingtalk_doc_link_is_passed_to_codex_without_worker_read(
    tmp_path: Path, monkeypatch
):
    doc_url = "https://alidocs.dingtalk.com/i/nodes/doc123?utm_source=im"
    canonical_doc_url = "https://alidocs.dingtalk.com/i/nodes/doc123"
    trigger = message(f"{doc_url} @Alex Chen(明哥) 看下根因和解法")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="按协作方式拆分")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    script_no_action(worker)
    worker.run_once()

    assert dws.doc_info_calls == []
    assert dws.read_doc_calls == []
    assert final_sent(dws) == []
    prompt = agent_prompt(worker)
    assert "Raw material references and exact read commands" in prompt
    assert canonical_doc_url in prompt
    assert "dws doc read --node" in prompt
    assert "根因是协作方式不对" not in prompt
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"


def test_single_chat_doc_material_no_reply_retries_without_worker_read(
    tmp_path: Path, monkeypatch
):
    doc_url = "https://alidocs.dingtalk.com/i/nodes/doc-private?utm_source=im"
    canonical_doc_url = "https://alidocs.dingtalk.com/i/nodes/doc-private"
    trigger = message(
        f"{doc_url}\n帮我看下这个方案",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = SequencedFakeCodex(
        [
            CodexDecision(
                action=CodexAction.NO_REPLY,
                audit_summary="误判为无需回复。",
            ),
            CodexDecision(
                action=CodexAction.SEND_REPLY,
                reply_text="我会先读材料再判断方案。",
                audit_summary="私聊材料引用触发重试。",
            ),
        ]
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    script_no_action(worker)
    worker.run_once()

    assert dws.doc_info_calls == []
    assert dws.read_doc_calls == []
    assert len(agent_runner(worker).calls) == 1
    first_prompt = agent_prompt(worker)
    assert "Raw material references and exact read commands" in first_prompt
    assert canonical_doc_url in first_prompt
    assert "已获取的钉钉材料:" not in first_prompt
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"


def test_single_chat_file_material_no_reply_retries_without_worker_read(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "帮我看下这个文件",
        quoted_content="[文件] 02_下一步推进建议.md",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = SequencedFakeCodex(
        [
            CodexDecision(
                action=CodexAction.NO_REPLY,
                audit_summary="误判为无需回复。",
            ),
            CodexDecision(
                action=CodexAction.SEND_REPLY,
                reply_text="我会先读取文件再判断。",
                audit_summary="私聊文件材料引用触发重试。",
            ),
        ]
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    script_no_action(worker)
    worker.run_once()

    assert dws.search_document_calls == []
    assert dws.download_doc_calls == []
    assert len(agent_runner(worker).calls) == 1
    first_prompt = agent_prompt(worker)
    assert "Raw material references and exact read commands" in first_prompt
    assert 'dingtalk_file' in {material["kind"] for material in _prompt_json_section(first_prompt, "Raw material references and exact read commands")}
    assert "02_下一步推进建议.md" in first_prompt
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"


def test_single_chat_mixed_minutes_and_doc_material_retries_for_doc(
    tmp_path: Path, monkeypatch
):
    minutes_id = "76327569643331323035353732315f3233333438363436305f30"
    doc_url = "https://alidocs.dingtalk.com/i/nodes/doc-private"
    trigger = message(
        "听记和方案一起看：\n"
        "[dingtalk://dingtalkclient/page/flash_minutes_detail?"
        f"minutesId={minutes_id}&from=8]"
        "(dingtalk://dingtalkclient/page/flash_minutes_detail?"
        f"minutesId={minutes_id}&from=8)\n"
        f"{doc_url}",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = SequencedFakeCodex(
        [
            CodexDecision(
                action=CodexAction.NO_REPLY,
                audit_summary="误判为听记单独场景。",
            ),
            CodexDecision(
                action=CodexAction.SEND_REPLY,
                reply_text="我会结合方案材料判断。",
                audit_summary="文档材料触发重试。",
            ),
        ]
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    script_no_action(worker)
    worker.run_once()

    assert dws.minutes_info_calls == []
    assert dws.doc_info_calls == []
    assert len(agent_runner(worker).calls) == 1
    first_prompt = agent_prompt(worker)
    assert 'dingtalk_minutes' in {material["kind"] for material in _prompt_json_section(first_prompt, "Raw material references and exact read commands")}
    assert 'dingtalk_doc' in {material["kind"] for material in _prompt_json_section(first_prompt, "Raw material references and exact read commands")}
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"


def test_dingtalk_doc_permission_setup_is_irrelevant_to_worker_material_references(
    tmp_path: Path, monkeypatch
):
    blocked_url = "https://alidocs.dingtalk.com/i/nodes/blocked123"
    readable_url = "https://alidocs.dingtalk.com/i/nodes/readable456?utm_source=im"
    canonical_blocked_url = "https://alidocs.dingtalk.com/i/nodes/blocked123"
    canonical_readable_url = "https://alidocs.dingtalk.com/i/nodes/readable456"
    trigger = message(
        "\n".join(
            [
                f"第一份材料：{blocked_url}",
                f"第二份材料：{readable_url}",
                "@Derek Zen(磊哥) 按第二份材料判断主叙事",
            ]
        )
    )
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.doc_infos[canonical_blocked_url] = DwsError(
        "forbidden.accessDenied: 你没有权限进行此操作",
        code="forbidden.accessDenied",
    )
    dws.docs[canonical_readable_url] = {
        "title": "OpenAI 合作建议补充版",
        "markdown": "核心结论：Stardust 应主打 Expert Signal Flywheel。",
    }
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
        dry_run=True,
    )
    references = worker._material_references([trigger], [trigger])

    assert dws.doc_info_calls == []
    assert dws.read_doc_calls == []
    assert [(reference.kind, reference.reference) for reference in references] == [
        ("dingtalk_doc", canonical_blocked_url),
        ("dingtalk_doc", canonical_readable_url),
    ]


def test_dingtalk_aitable_link_is_passed_to_codex_without_worker_read(
    tmp_path: Path, monkeypatch
):
    aitable_url = "https://alidocs.dingtalk.com/i/nodes/base123?utm_source=im"
    canonical_url = "https://alidocs.dingtalk.com/i/nodes/base123"
    trigger = message(f"{aitable_url} @Derek Zen(磊哥) 看下进展")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
        dry_run=True,
    )
    references = worker._material_references([trigger], [trigger])

    assert dws.doc_info_calls == []
    assert dws.read_doc_calls == []
    assert dws.get_aitable_base_calls == []
    assert dws.get_aitable_tables_calls == []
    assert dws.query_aitable_record_calls == []
    assert len(references) == 1
    assert references[0].kind == "dingtalk_doc"
    assert references[0].reference == canonical_url


def test_docs_dingtalk_aitable_material_no_reply_retries_without_worker_read(
    tmp_path: Path, monkeypatch
):
    aitable_url = "https://docs.dingtalk.com/i/nodes/base-private?utm_source=im"
    canonical_url = "https://docs.dingtalk.com/i/nodes/base-private"
    trigger = message(
        f"{aitable_url}\n帮我看下这个表格",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = SequencedFakeCodex(
        [
            CodexDecision(
                action=CodexAction.NO_REPLY,
                audit_summary="误判为无需回复。",
            ),
            CodexDecision(
                action=CodexAction.SEND_REPLY,
                reply_text="我会先读表格材料再判断。",
                audit_summary="私聊 AI 表格引用触发重试。",
            ),
        ]
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    script_no_action(worker)
    worker.run_once()

    assert dws.doc_info_calls == []
    assert dws.read_doc_calls == []
    assert dws.get_aitable_base_calls == []
    assert len(agent_runner(worker).calls) == 1
    first_prompt = agent_prompt(worker)
    assert "Raw material references and exact read commands" in first_prompt
    assert canonical_url in first_prompt
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"


def test_dingtalk_doc_link_in_context_is_passed_to_codex_without_worker_read(
    tmp_path: Path, monkeypatch
):
    doc_url = "https://alidocs.dingtalk.com/i/nodes/doc-in-context?utm_source=im"
    canonical_doc_url = "https://alidocs.dingtalk.com/i/nodes/doc-in-context"
    context_doc = message(
        f"[文档] 方案: {doc_url}",
        message_id="doc-msg-1",
    )
    trigger = message(
        "@Alex Chen(明哥) 明哥comments一下",
        message_id="msg-2",
        quoted_content=f"[文档] 方案: {doc_url}",
    )
    dws = FakeDws([conversation()], {"cid-1": [context_doc, trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="先收敛需求")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    script_no_action(worker)
    worker.run_once()

    assert dws.doc_info_calls == []
    assert dws.read_doc_calls == []
    prompt = agent_prompt(worker)
    assert "Raw material references and exact read commands" in prompt
    assert canonical_doc_url in prompt
    assert "下一步建议：先做客户需求收敛" not in prompt


def test_referenced_file_message_is_passed_to_codex_without_worker_read(
    tmp_path: Path, monkeypatch
):
    file_message = message(
        "[文件] 02_下一步推进建议.md",
        message_id="file-msg-1",
    )
    trigger = message(
        "@Alex Chen(明哥) 明哥comments一下",
        message_id="msg-2",
        quoted_content="[文件] 02_下一步推进建议.md",
    )
    trigger.quoted_message_id = "file-msg-1"
    dws = FakeDws([conversation()], {"cid-1": [file_message, trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="建议补边界和owner")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    script_no_action(worker)
    worker.run_once()

    assert dws.search_document_calls == []
    assert dws.download_doc_calls == []
    prompt = agent_prompt(worker)
    assert "Raw material references and exact read commands" in prompt
    assert "02_下一步推进建议.md" in prompt
    assert 'dingtalk_file' in {material["kind"] for material in _prompt_json_section(prompt, "Raw material references and exact read commands")}
    assert any(item["read_commands"] == [] for item in _prompt_json_section(prompt, "Raw material references and exact read commands"))
    assert "建议正文：先明确客户边界" not in prompt


def test_referenced_file_message_includes_drive_download_command(
    tmp_path: Path, monkeypatch
):
    file_message = message(
        "[文件] HSW 平台业务流程、规则与自动化测试规格.md "
        "fileId: Exel2BLV5z6a2P64hPj2OwkzJgk9rpMq url: url "
        "注意：如需下载使用dws drive download命令下载",
        message_id="file-msg-1",
    )
    trigger = message(
        "@Alex Chen(明哥) 这个md是HSW要补充的用户流程材料，新的平台设计要能覆盖其中的内容",
        message_id="msg-2",
        quoted_content="[文件] HSW 平台业务流程、规则与自动化测试规格.md",
    )
    trigger.quoted_message_id = "file-msg-1"
    dws = FakeDws([conversation()], {"cid-1": [file_message, trigger]})
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY, reply_text="我会先读材料再合并规则"
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    script_no_action(worker)
    worker.run_once()

    assert dws.search_document_calls == []
    assert dws.download_doc_calls == []
    prompt = agent_prompt(worker)
    assert any(item["reference"] == 'HSW 平台业务流程、规则与自动化测试规格.md' for item in _prompt_json_section(prompt, "Raw material references and exact read commands"))
    assert (
        '"dws drive download --node Exel2BLV5z6a2P64hPj2OwkzJgk9rpMq '
        "--output <local-path> --format json"
    ) in prompt


def test_referenced_file_context_is_passed_to_codex_without_worker_read(
    tmp_path: Path, monkeypatch
):
    file_message = message(
        "[文件] 02_下一步推进建议.md",
        message_id="file-msg-1",
    )
    trigger = message(
        "@Derek Zen(磊哥) 磊哥comments一下",
        message_id="msg-2",
    )
    dws = FakeDws([conversation()], {"cid-1": [file_message, trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="建议补边界和owner")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    references = worker._material_references([trigger], [file_message, trigger])

    assert dws.search_document_calls == []
    assert dws.download_doc_calls == []
    assert len(references) == 1
    assert references[0].kind == "dingtalk_file"
    assert references[0].reference == "02_下一步推进建议.md"
    assert references[0].source_message_id == "file-msg-1"


def test_referenced_file_with_file_id_is_passed_as_read_command_without_download(
    tmp_path: Path, monkeypatch
):
    file_name = "Stardust_Company_Brief_IMDA_English_20260722152953.pdf"
    file_id = "Exel2BLV5pOEPex5IPjqQX5gWgk9rpMq"
    file_message = message(
        f"[文件] {file_name} fileId: {file_id} url: hidden",
        message_id="file-msg-1",
    )
    trigger = message(
        "最底下的customers部分 可以多写一些大公司，"
        "请 @Derek Zen(磊哥) 直接给我一个改好的pdf版本",
        message_id="msg-2",
    )
    dws = FakeDws([conversation()], {"cid-1": [file_message, trigger]})
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    references = worker._material_references([trigger], [file_message, trigger])

    assert dws.drive_file_download_calls == []
    assert dws.search_document_calls == []
    assert len(references) == 1
    assert references[0].kind == "dingtalk_file"
    assert references[0].reference == file_name
    assert references[0].read_command == (
        f"dws drive download --node {file_id} --output <local-path> --format json"
    )


def test_referenced_file_reference_does_not_download_or_expose_credentials(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "@Derek Zen(磊哥) 磊哥comments一下",
        quoted_content="[文件] 02_下一步推进建议.md",
    )
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.ASK_CLARIFYING_QUESTION,
            reply_text="我现在只能看到文件名，麻烦贴一下正文。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    references = worker._material_references([trigger], [trigger])

    assert dws.search_document_calls == []
    assert dws.download_doc_calls == []
    assert len(references) == 1
    assert references[0].kind == "dingtalk_file"
    assert references[0].reference == "02_下一步推进建议.md"
    assert references[0].read_command == ""


def test_minutes_link_is_passed_to_codex_without_worker_read(
    tmp_path: Path, monkeypatch
):
    minutes_id = "76327569643331323035353732315f3233333438363436305f30"
    trigger = message(
        "[https://alidocs.dingtalk.com/i/u/dingdocSelectorV4/save?"
        f"resourceId={minutes_id}&resourceType=SHANJI&createLink=true]"
        "(https://alidocs.dingtalk.com/i/u/dingdocSelectorV4/save?"
        f"resourceId={minutes_id}&resourceType=SHANJI&createLink=true)\n"
        "[dingtalk://dingtalkclient/page/flash_minutes_detail?"
        f"minutesId={minutes_id}&from=8]"
        "(dingtalk://dingtalkclient/page/flash_minutes_detail?"
        f"minutesId={minutes_id}&from=8)",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
    )
    references = worker._material_references([trigger], [trigger])

    assert dws.minutes_info_calls == []
    assert dws.minutes_summary_calls == []
    assert dws.minutes_todo_calls == []
    assert dws.minutes_transcription_calls == []
    assert len(references) == 1
    assert references[0].kind == "dingtalk_minutes"
    assert references[0].reference == minutes_id


def test_single_chat_minutes_no_reply_does_not_trigger_material_retry(
    tmp_path: Path, monkeypatch
):
    minutes_id = "76327569643331323035353732315f3233333438363436305f30"
    trigger = message(
        "这是一条听记链接\n"
        "[dingtalk://dingtalkclient/page/flash_minutes_detail?"
        f"minutesId={minutes_id}&from=8]"
        "(dingtalk://dingtalkclient/page/flash_minutes_detail?"
        f"minutesId={minutes_id}&from=8)",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = SequencedFakeCodex(
        [
            CodexDecision(
                action=CodexAction.NO_REPLY,
                audit_summary="单独听记链接按上下文判断无需回复。",
            ),
            CodexDecision(
                action=CodexAction.SEND_REPLY,
                reply_text="这次不应该被调用。",
                audit_summary="听记不应触发普通材料重试。",
            ),
        ]
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    script_no_action(worker)
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert dws.minutes_info_calls == []
    prompt = agent_prompt(worker)
    assert "Raw material references and exact read commands" in prompt
    assert minutes_id in prompt
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"


def test_minutes_comment_failure_falls_back_to_original_message_reply(
    tmp_path: Path, monkeypatch
):
    minutes_id = "76327569643331323035353732315f3233333438363436305f30"
    target_url = (
        "https://alidocs.dingtalk.com/i/u/dingdocSelectorV4/save?"
        f"resourceId={minutes_id}&resourceType=SHANJI&createLink=true"
    )
    trigger = message(
        f"[{target_url}]({target_url})\n"
        "[dingtalk://dingtalkclient/page/flash_minutes_detail?"
        f"minutesId={minutes_id}&from=8]"
        "(dingtalk://dingtalkclient/page/flash_minutes_detail?"
        f"minutesId={minutes_id}&from=8)",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.minutes_infos[minutes_id] = {
        "result": {
            "taskUuid": minutes_id,
            "title": "测试开发三面",
            "url": f"https://shanji.dingtalk.com/app/transcribes/{minutes_id}",
        }
    }
    dws.minutes_summaries[minutes_id] = {"result": {"fullSummary": "候选人风险偏高。"}}
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="不建议直接推进，建议补充作业后再判断。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, operation_id="minutes-result-reply")

    worker.run_once()

    assert dws.doc_comments == []
    assert dws.reply_messages == []
    assert final_sent_at_users(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"
    assert attempt.send_error == ""
    assert worker.store.get_sent_reply("cid-1", "msg-1") is None
    assert worker.store.list_errors() == []


def test_plain_shanji_transcribe_link_replies_without_doc_comment(
    tmp_path: Path, monkeypatch
):
    minutes_id = "76327569643334323330373439365f3337343933323031365f39"
    transcribe_url = f"https://shanji.dingtalk.com/app/transcribes/{minutes_id}"
    trigger = message(
        f"@Alex Chen(明哥) [{transcribe_url}]({transcribe_url}) 看下这个听记",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.minutes_infos[minutes_id] = {
        "result": {
            "taskUuid": minutes_id,
            "title": "招聘站会",
            "url": transcribe_url,
        }
    }
    dws.minutes_summaries[minutes_id] = {"result": {"fullSummary": "候选人优先级。"}}
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="先推进刁必颂、代东，其他人放第二梯队。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, operation_id="minutes-direct-reply")

    worker.run_once()

    assert dws.doc_comments == []
    assert dws.reply_messages == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"
    assert worker.store.list_errors() == []


def test_media_id_image_uses_dws_local_download_path(tmp_path: Path, monkeypatch):
    trigger = message(
        "@Alex Chen(明哥) 看下这个图[图片消息](mediaId=@img-token-1)",
        message_id="msg-image-1",
    )
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws_local_path = tmp_path / "dws-downloaded-image.png"
    dws_local_path.write_bytes(TINY_PNG)
    dws.resource_download_urls[("cid-1", "msg-image-1", "@img-token-1", "mediaId")] = {
        "localPath": str(dws_local_path),
        "response": {
            "content": {
                "result": {"downloadUrl": "https://signed.example/message-image.png"}
            }
        },
    }
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="image reviewed",
            audit_summary="只需上下文判断，不需要回复。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    script_no_action(worker)
    worker.run_once()

    assert codex.calls == []
    assert dws.resource_download_url_calls == [
        ("cid-1", "msg-image-1", "@img-token-1", "mediaId")
    ]
    assert dws_local_path.exists() is True
    runner = worker._test_agent_runner
    assert isinstance(runner, FakeAgentResultRunner)
    context = runner.calls[0][2]
    assert any(item.kind == "dingtalk_image" for item in context.materials)
    assert len(context.image_paths) == 1
    resolved_path = Path(context.image_paths[0])
    assert resolved_path.name.endswith(".png")
    assert context.image_sha256s == (
        hashlib.sha256(TINY_PNG).hexdigest(),
    )


def test_quoted_media_id_uses_quoted_message_as_resource_owner(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "@Alex Chen(明哥) 看下这张图",
        message_id="reply-with-quote",
        quoted_content="[图片消息](mediaId=@quoted-image-token)",
    )
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws_local_path = tmp_path / "quoted-image.png"
    dws_local_path.write_bytes(TINY_PNG)
    dws.resource_download_urls[
        ("cid-1", "quoted-1", "@quoted-image-token", "mediaId")
    ] = {"localPath": str(dws_local_path)}
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
    )

    script_no_action(worker)
    worker.run_once()

    assert dws.resource_download_url_calls == [
        ("cid-1", "quoted-1", "@quoted-image-token", "mediaId")
    ]
    assert worker.store.list_errors() == []


def test_quoted_media_download_error_keeps_trigger_identity_and_names_owner(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "@Alex Chen(明哥) 看下这张图",
        message_id="reply-with-quote",
        quoted_content="[图片消息](mediaId=@quoted-image-token)",
    )
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.resource_download_urls[
        ("cid-1", "quoted-1", "@quoted-image-token", "mediaId")
    ] = DwsError("resource download unavailable")
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
    )

    script_no_action(worker)
    worker.run_once()

    error = worker.store.list_errors()[0]
    assert error.message_id == "reply-with-quote"
    assert error.detail.startswith("quoted-1: resource @quoted-image-token error")


def test_quoted_media_without_owner_id_does_not_download_as_reply_media(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "@Alex Chen(明哥) 看下这张图",
        message_id="reply-with-quote",
        quoted_content="[图片消息](mediaId=@quoted-image-token)",
    )
    trigger.quoted_message_id = None
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws_local_path = tmp_path / "reply-image.png"
    dws_local_path.write_bytes(TINY_PNG)
    dws.resource_download_urls[
        ("cid-1", "reply-with-quote", "@quoted-image-token", "mediaId")
    ] = {"localPath": str(dws_local_path)}
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
    )

    script_no_action(worker)
    worker.run_once()

    assert dws.resource_download_url_calls == []
    error = worker.store.list_errors()[0]
    assert "quoted media source message id unavailable" in error.detail


def test_image_download_failure_is_passed_to_codex_prompt(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        "app.notification.request.urlopen",
        lambda *_args, **_kwargs: pytest.fail(
            "unit tests must not call the live browser notification bridge"
        ),
    )
    trigger = message(
        "@Alex Chen(明哥) 看下这个图[图片消息](mediaId=@img-token-1)",
        message_id="msg-image-1",
    )
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.resource_download_urls[("cid-1", "msg-image-1", "@img-token-1", "mediaId")] = (
        DwsError("resource download unavailable")
    )
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.ASK_CLARIFYING_QUESTION,
            reply_text="我这边图片读取失败，你发一个可查看版本我再看。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_agent_result(
        worker,
        # The image could not be downloaded: a technical failure, not a rule
        # decision, so it ends failed (typed result contract, 2026-09-22).
        explicit_agent_result(
            ScriptOutcome.FAILED,
            "image must be read by the agent",
            code="image_read_required",
        ),
    )

    worker.run_once()

    assert dws.resource_download_url_calls == [
        ("cid-1", "msg-image-1", "@img-token-1", "mediaId")
    ]
    assert len(agent_runner(worker).calls) == 1
    prompt = agent_prompt(worker)
    assert codex.calls == []
    assert agent_runner(worker).calls[0][2].image_paths == ()
    assert 'dingtalk_image' in {material["kind"] for material in _prompt_json_section(prompt, "Raw material references and exact read commands")}
    assert "msg-image-1" in prompt
    assert "dws chat message download-media --type mediaId" in prompt
    assert "resource download unavailable" not in prompt
    attempts = reply_action_snapshot(worker.store)
    assert len(attempts) == 1
    assert attempts[0].action == "agent_run"
    assert attempts[0].send_status == "failed"
    errors = worker.store.list_errors()
    assert len(errors) == 1
    assert errors[0].kind == "image_download"
    assert "resource download unavailable" in errors[0].detail


def test_quoted_image_download_failure_is_recorded_on_the_trigger(tmp_path: Path, monkeypatch):
    # Error 16713: the failure was keyed to the quoted image message, which
    # has no task of its own, so it stayed open after the task finished.
    monkeypatch.setattr(
        "app.notification.request.urlopen",
        lambda *_args, **_kwargs: pytest.fail("no live notification bridge"),
    )
    quoted = message("[图片消息](mediaId=@img-token-q)", message_id="quoted-1")
    trigger = message(
        "@Alex Chen(明哥) 看下这个图", message_id="msg-trigger-q", quoted_content="[图片]",
    )
    dws = FakeDws([conversation()], {"cid-1": [quoted, trigger]})
    dws.resource_download_urls[("cid-1", "quoted-1", "@img-token-q", "mediaId")] = (
        DwsError("resource visibility temporarily unavailable")
    )
    worker = make_worker(tmp_path, dws, FakeCodex(CodexDecision(
        action=CodexAction.NO_REPLY, reply_text="",
    )), monkeypatch)
    script_agent_result(worker, explicit_agent_result(
        ScriptOutcome.FAILED, "image unavailable", code="image_read_required",
    ))

    worker.run_once()

    errors = [error for error in worker.store.list_errors() if error.kind == "image_download"]
    assert len(errors) == 1
    assert errors[0].message_id == "msg-trigger-q"
    assert "quoted-1" in errors[0].detail


def test_unavailable_supplemental_image_does_not_block_text_only_result(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "@Alex Chen(明哥) 根据文字确认：明天 10 点开产品评审。附图仅供参考 "
        "[图片消息](mediaId=@img-token-1)",
        message_id="msg-image-supplemental-1",
    )
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.resource_download_urls[("cid-1", "msg-image-supplemental-1", "@img-token-1", "mediaId")] = (
        DwsError("resource download unavailable")
    )
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
    )
    script_agent_result(
        worker,
        explicit_agent_result(ScriptOutcome.NO_ACTION, "文字信息足够，无需读取附图。"),
    )

    worker.run_once()

    assert worker.store.get_reply_attempt(1).send_status == "skipped"
    assert worker.store.count_reply_tasks(status="failed") == 0
    assert "Unavailable image inputs" not in agent_prompt(worker)


def test_dingtalk_doc_read_failure_setup_does_not_block_codex(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "https://alidocs.dingtalk.com/i/nodes/missing @Alex Chen(明哥) 看下"
    )
    canonical_url = "https://alidocs.dingtalk.com/i/nodes/missing"
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.doc_infos[canonical_url] = {
        "contentType": "ALIDOC",
        "extension": "adoc",
        "name": "缺失文档",
        "nodeId": "missing",
    }
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="我先读材料")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, operation_id="document-live-read")

    worker.run_once()

    assert dws.doc_info_calls == []
    assert dws.read_doc_calls == []
    assert len(agent_runner(worker).calls) == 1
    prompt = agent_prompt(worker)
    assert "Raw material references and exact read commands" in prompt
    assert canonical_url in prompt
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"
    assert attempt.send_error == ""


def test_minutes_permission_setup_is_passed_to_codex_without_worker_read(
    tmp_path: Path, monkeypatch
):
    minutes_id = "7632756964333134343836383736303334325f3435313431363430365f35"
    trigger = message(
        "这些初筛的数据，尤其是没有通过的，我就不给你开放读取了。\n"
        f"[听记](dingtalk://dingtalkclient/page/flash_minutes_detail?minutesId={minutes_id}&from=8)",
        single_chat=True,
    )
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.minutes_infos[minutes_id] = DwsError(
        "B_PERMISSION_NoPermission",
        code="B_PERMISSION_NoPermission",
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    script_no_action(worker)
    worker.run_once()

    assert dws.minutes_info_calls == []
    assert len(agent_runner(worker).calls) == 1
    prompt = agent_prompt(worker)
    assert "Raw material references and exact read commands" in prompt
    assert minutes_id in prompt
    assert "B_PERMISSION_NoPermission" not in prompt
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"
    assert worker.store.list_errors() == []


def test_alidocs_permission_setup_is_passed_to_codex_without_worker_read(
    tmp_path: Path, monkeypatch
):
    url = "https://alidocs.dingtalk.com/i/nodes/XPwkYGxZV3BqnwQ0I3dbwZDlWAgozOKL"
    trigger = message(f"@Alex Chen(明哥) 看下这个材料包：{url}")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.doc_infos[url] = DwsError(
        "forbidden.accessDenied: 你没有权限进行此操作",
        code="forbidden.accessDenied",
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    script_no_action(worker)
    worker.run_once()

    assert dws.doc_info_calls == []
    assert dws.read_doc_calls == []
    assert len(agent_runner(worker).calls) == 1
    prompt = agent_prompt(worker)
    assert "Raw material references and exact read commands" in prompt
    assert url in prompt
    assert "forbidden.accessDenied" not in prompt
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"
    assert worker.store.list_errors() == []


def test_codex_stop_with_error_notifies_only_after_task_retries_are_exhausted(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.STOP_WITH_ERROR,
            reason="codex exec failed",
            macos_notify=False,
        )
    )
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        dry_run=True,
        max_task_attempts=1,
    )
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.FAILED,
            "codex exec failed",
            code="codex_exec_failed",
        ),
    )
    notifications: list[dict[str, str | None]] = []
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    worker.run_once()

    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "failed"
    assert notifications == []


def test_codex_auth_required_stop_with_error_is_failed(tmp_path: Path, monkeypatch):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    gate = FixedGate("dingtalk", ChannelGateState.NEEDS_LOGIN)
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        channel_gates={
            "dingtalk": gate,
            "lark": FixedGate("lark", ChannelGateState.READY),
        },
    )
    worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=False,
        trigger_message_id="msg-1",
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
    )

    assert worker.consume_once(max_tasks=1) == 0

    assert worker.store.count_reply_tasks(status="pending") == 1
    assert worker.store.count_reply_tasks(status="failed") == 0
    assert len(reply_action_snapshot(worker.store)) == 0
    assert codex.calls == []
    assert gate.calls == 1


def test_codex_invalid_refresh_token_waits_for_authorization(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    gate = FixedGate("dingtalk", ChannelGateState.NEEDS_LOGIN)
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        channel_gates={
            "dingtalk": gate,
            "lark": FixedGate("lark", ChannelGateState.READY),
        },
    )
    worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=False,
        trigger_message_id="msg-1",
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
    )

    assert worker.consume_once(max_tasks=1) == 0

    assert worker.store.count_reply_tasks(status="pending") == 1
    assert worker.store.count_reply_tasks(status="failed") == 0
    assert len(reply_action_snapshot(worker.store)) == 0
    assert codex.calls == []
    assert gate.calls == 1


def test_codex_invalid_refresh_token_retries_without_duplicate_notification(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    gate = FixedGate("dingtalk", ChannelGateState.NEEDS_LOGIN)
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        channel_gates={
            "dingtalk": gate,
            "lark": FixedGate("lark", ChannelGateState.READY),
        },
    )
    worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=False,
        trigger_message_id="msg-1",
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
    )

    assert worker.consume_once(max_tasks=1) == 0
    assert worker.consume_once(max_tasks=1) == 0

    assert worker.store.count_reply_tasks(status="pending") == 1
    assert worker.store.count_reply_tasks(status="failed") == 0
    assert len(reply_action_snapshot(worker.store)) == 0
    assert _get_audit_run(worker.store, 1, "initial") is None
    assert codex.calls == []
    assert gate.calls == 2


@pytest.mark.parametrize(
    "reason",
    [
        "unexpected status 401 Unauthorized: Missing bearer or basic "
        "authentication in header, url: https://api.openai.com/v1/responses, "
        "cf-ray: abc, request id: req-1",
        "unexpected status 401 Unauthorized: invalid api key (2049), "
        "url: https://api.minimaxi.com/v1/responses",
    ],
)
def test_codex_provider_stop_with_error_records_clear_sanitized_failure(
    tmp_path: Path,
    monkeypatch,
    reason: str,
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.STOP_WITH_ERROR,
            reason=reason,
            macos_notify=False,
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.FAILED,
            reason,
            code="codex_provider_auth_failed",
        ),
    )
    notifications: list[dict[str, str | None]] = []
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    worker.run_once()

    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "failed"
    assert attempt.send_error == "codex_provider_auth_failed"
    assert attempt.codex_reason == reason
    assert worker.store.count_reply_tasks(status="pending") == 0
    assert worker.store.count_reply_tasks(status="failed") == 1
    assert notifications == []


def test_codex_stop_with_error_keeps_queued_task_retryable(tmp_path: Path, monkeypatch):
    notifications: list[dict[str, str | None]] = []
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    reason = (
        "failed to refresh available models: timeout waiting for child process to exit"
    )
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    runner = FakeAgentResultRunner(
        worker.store,
        [
            (
                explicit_agent_result(
                    ScriptOutcome.FAILED,
                    reason,
                    code="model_refresh_timeout",
                    retryable=True,
                ),
                (),
                "session-retry-1",
            ),
            (
                explicit_agent_result(
                    ScriptOutcome.FAILED,
                    reason,
                    code="model_refresh_timeout",
                    retryable=True,
                ),
                (),
                "session-retry-1",
            ),
        ],
    )
    worker._test_agent_runner = runner
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    worker.run_once()

    assert worker.store.count_reply_tasks(status="pending") == 1
    assert worker.store.count_reply_tasks(status="done") == 0
    assert len(reply_action_snapshot(worker.store)) == 1
    failed_attempt = worker.store.get_reply_attempt(1)
    assert failed_attempt is not None
    assert failed_attempt.send_status == "failed"
    assert [
        notification
        for notification in notifications
        if "error" in notification["title"] or "failed" in notification["title"]
    ] == []

    pending = worker.store.list_reply_tasks(statuses=("pending",), limit=1)[0]
    with worker.store._connect() as db:
        _update_reply_task(
            db, pending.id, update_sql={"available_at": "'2026-05-13 17:00:00'"}
        )

    assert worker.consume_once(max_tasks=1) == 0
    assert worker.store.count_reply_tasks(status="pending") == 1
    assert len(reply_action_snapshot(worker.store)) == 1
    assert len(runner.calls) == 2
    assert runner.calls[0][1] == runner.calls[1][1]
    assert codex.calls == []
    assert [
        notification
        for notification in notifications
        if "error" in notification["title"] or "failed" in notification["title"]
    ] == []


def test_dws_transient_dependency_stop_requeues_task_without_sending(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 帮我整理这份听记")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    reason = (
        "dws_transient_dependency_unavailable: "
        "dws minutes list all failed with exit code 6"
    )
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(tmp_path, dws, codex, monkeypatch, max_task_attempts=3)
    worker._test_agent_runner = FakeAgentResultRunner(
        worker.store,
        [
            (
                explicit_agent_result(
                    ScriptOutcome.FAILED,
                    reason,
                    code="dws_transient_dependency_unavailable",
                    retryable=True,
                ),
                (),
                "session-dws-retry",
            )
        ],
    )
    notifications: list[dict[str, str | None]] = []
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    worker.produce_once()
    assert worker.consume_once(max_tasks=1) == 0

    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "failed"
    assert attempt.send_error == "dws_transient_dependency_unavailable"
    assert worker.store.count_reply_tasks(status="pending") == 1
    assert worker.store.count_reply_tasks(status="failed") == 0
    assert final_sent(dws) == []
    assert notifications == []


def test_retryable_codex_timeout_does_not_notify_before_final_failure(
    tmp_path: Path, monkeypatch
):
    notifications = []
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    reason = "process produced no output for 180 seconds"
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        max_task_attempts=2,
    )
    worker._test_agent_runner = FakeAgentResultRunner(
        worker.store,
        [
            (
                explicit_agent_result(
                    ScriptOutcome.FAILED,
                    reason,
                    code="codex_timeout",
                    retryable=True,
                ),
                (),
                "session-timeout",
            )
        ],
    )
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    worker.run_once()

    assert worker.store.count_reply_tasks(status="pending") == 1
    assert worker.store.count_reply_tasks(status="failed") == 0
    assert notifications == []


def test_codex_process_failure_is_terminal_at_attempt_limit(
    tmp_path: Path, monkeypatch
):
    browser_notifications = []
    dismissed_notification_ids = []
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        max_task_attempts=1,
    )

    class ProcessFailureThenSuccessRunner(FakeAgentResultRunner):
        def run(self, task, context, **kwargs):
            if not self.calls:
                claim = _claim_audit_run(
                    self.store,
                    task.id,
                    task.execution_generation,
                    owner=self.owner,
                )
                assert claim.claimed
                self.calls.append(
                    (
                        task.id,
                        task.execution_generation,
                        context,
                        claim.run.codex_session_id,
                    )
                )
                self.store.fail_agent_run(
                    claim.run.id,
                    {"code": "codex_process_failed", "retryable": True},
                    owner=self.owner,
                )
                raise RuntimeError("codex_process_failed")
            return super().run(task, context, **kwargs)

    worker._test_agent_runner = ProcessFailureThenSuccessRunner(
        worker.store,
        [
            (
                explicit_agent_result(ScriptOutcome.NO_ACTION, "无需回复"),
                (),
                "session-recovered",
            )
        ],
    )
    monkeypatch.setattr(
        "app.worker.send_browser_notification",
        lambda **kwargs: browser_notifications.append(kwargs) or True,
    )
    monkeypatch.setattr(
        "app.worker.dismiss_browser_notification",
        lambda notification_id: dismissed_notification_ids.append(notification_id) or True,
    )

    worker.produce_once()
    assert worker.consume_once(max_tasks=1) == 0
    failed = worker.store.list_reply_tasks(statuses=("failed",), limit=1)[0]
    assert failed.attempts == 1
    assert worker.store.count_reply_tasks(status="done") == 0
    assert len(browser_notifications) == 1
    assert browser_notifications[0]["notification_id"] == worker._problem_notification_id(failed)
    assert browser_notifications[0]["detail_url"] == "/attempts/1"
    worker._dismiss_problem_notification(failed)
    assert dismissed_notification_ids == [worker._problem_notification_id(failed)]


def test_invalid_agent_result_stops_at_attempt_limit_without_budget_bypass(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [trigger]}),
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
        max_task_attempts=1,
    )
    worker.store.upsert_conversation("cid-1", "Friday", False)
    worker.store.upsert_conversation_runtime_session("cid-1", "codex_oauth", "bad-session")

    class InvalidResultRunner(FakeAgentResultRunner):
        def run(self, task, context, **kwargs):
            claim = _claim_audit_run(
                self.store,
                task.id,
                task.execution_generation,
                owner=self.owner,
            )
            assert claim.claimed
            self.store.set_agent_run_session(
                claim.run.id,
                "bad-session",
                owner=self.owner,
            )
            self.store.fail_agent_run(
                claim.run.id,
                {"code": "codex_result_invalid", "retryable": True},
                owner=self.owner,
            )
            raise RuntimeError("codex_result_invalid")

    worker._test_agent_runner = InvalidResultRunner(worker.store, [])

    worker.run_once()

    assert worker.store.count_reply_tasks(status="pending") == 0
    assert worker.store.count_reply_tasks(status="failed") == 1
    assert worker.store.get_conversation_runtime_session("cid-1", "codex_oauth") == "bad-session"


@pytest.mark.parametrize(
    "failure_code",
    ("codex_process_failed", "codex_result_invalid", "codex_result_missing"),
)
def test_recoverable_agent_runtime_failure_continues_stuck_conversation_session(
    tmp_path: Path, monkeypatch, failure_code: str
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
    )
    worker.store.upsert_conversation("cid-1", "Friday", False)
    worker.store.upsert_conversation_runtime_session("cid-1", "codex_oauth", "stuck-session")

    class ProcessFailureRunner(FakeAgentResultRunner):
        def run(self, task, context, **kwargs):
            claim = _claim_audit_run(
                self.store,
                task.id,
                task.execution_generation,
                owner=self.owner,
            )
            assert claim.claimed
            self.store.set_agent_run_session(
                claim.run.id,
                "stuck-session",
                owner=self.owner,
            )
            self.store.fail_agent_run(
                claim.run.id,
                {"code": failure_code, "retryable": True},
                owner=self.owner,
            )
            raise RuntimeError(failure_code)

    worker._test_agent_runner = ProcessFailureRunner(worker.store, [])

    worker.run_once()

    assert worker.store.get_conversation_runtime_session("cid-1", "codex_oauth") == "stuck-session"
    failed_run = _get_audit_run(worker.store, 1, "initial")
    assert failed_run is not None
    assert failed_run.codex_session_id == "stuck-session"


def test_repeated_codex_process_failure_does_not_get_an_extra_claim_at_limit(
    tmp_path: Path, monkeypatch
):
    notifications = []
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        max_task_attempts=1,
    )

    class PersistentProcessFailureRunner(FakeAgentResultRunner):
        def run(self, task, context, **kwargs):
            claim = _claim_audit_run(
                self.store,
                task.id,
                task.execution_generation,
                owner=self.owner,
            )
            assert claim.claimed
            self.calls.append(
                (
                    task.id,
                    task.execution_generation,
                    context,
                    claim.run.codex_session_id,
                )
            )
            self.store.fail_agent_run(
                claim.run.id,
                {"code": "codex_process_failed", "retryable": True},
                owner=self.owner,
            )
            raise RuntimeError("codex_process_failed")

    worker._test_agent_runner = PersistentProcessFailureRunner(worker.store, [])
    monkeypatch.setattr(
        "app.worker.send_browser_notification",
        lambda **kwargs: notifications.append(kwargs) or True,
    )

    worker.produce_once()
    assert worker.consume_once(max_tasks=1) == 0
    failed = worker.store.list_reply_tasks(statuses=("failed",), limit=1)[0]
    assert failed.attempts == 1
    assert failed.error == "codex_process_failed"
    assert len(notifications) == 1
    assert notifications[0] == {
        "title": "CEO 待处理：@Alex Chen(明哥) 这个怎么处理？",
        "message": (
            "事项：@Alex Chen(明哥) 这个怎么处理？\n"
            "状态：failed\n"
            "原因：自动处理_process_failed\n"
            "操作：打开审计页查看原因并继续处理。"
        ),
        "url": worker._notification_url(conversation(), attempt_id=1),
        "notification_id": worker._problem_notification_id(failed),
        "detail_url": "/attempts/1",
    }


def test_codex_stop_with_error_retry_waits_for_backoff(tmp_path: Path, monkeypatch):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    reason = "codex exec timed out after 300 seconds"
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    worker._test_agent_runner = FakeAgentResultRunner(
        worker.store,
        [
            (
                explicit_agent_result(
                    ScriptOutcome.FAILED,
                    reason,
                    code="codex_timeout",
                    retryable=True,
                ),
                (),
                "session-timeout",
            )
        ],
    )
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **_: None,
    )

    worker.run_once()

    assert worker.store.count_reply_tasks(status="pending") == 1
    assert worker.store.count_reply_tasks(status="done") == 0
    retried = worker.store.claim_reply_tasks(
        limit=1,
        now="2026-05-13 17:00:59",
    )
    assert retried == []
    pending = worker.store.list_reply_tasks(statuses=("pending",), limit=1)[0]
    assert pending.available_at == "2026-05-13 17:01:00"
    assert pending.error == "codex_timeout"
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.send_status == "failed"


def test_stale_processing_task_with_terminal_attempt_is_requeued_not_completed(
    tmp_path: Path, monkeypatch
):
    db_path = tmp_path / "worker.sqlite3"
    trigger = message("[日程] 晚饭", message_id="msg-calendar", message_type="calendar")
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该重跑")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Morgan",
        single_chat=True,
        trigger_message_id="msg-calendar",
        trigger_create_time="2026-05-13 18:00:00",
        trigger_sender="Morgan",
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
    )
    claimed = worker.store.claim_reply_tasks(limit=1)[0]
    worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Morgan",
        trigger_message_id="msg-calendar",
        trigger_sender="Morgan",
        trigger_text=trigger.content,
        action="send_reply",
        sensitivity_kind="general",
        send_status="calendar",
    )
    with sqlite3.connect(db_path) as db:
        _update_reply_task(
            db, claimed.id,
            update_sql={"locked_at": "datetime('now', '-31 minutes')"},
        )
    script_no_action(worker)
    assert worker.consume_once(max_tasks=1) == 1

    assert worker.store.count_reply_tasks(status="done") == 1
    assert worker.store.count_reply_tasks(status="processing") == 0
    assert worker.store.count_errors() == 0
    assert len(agent_runner(worker).calls) == 1
    attempts = reply_action_snapshot(worker.store)[:10]
    assert [attempt.action for attempt in attempts] == ["agent_run"]


def test_critical_info_unavailable_stop_with_error_fails_queued_task(
    tmp_path: Path, monkeypatch
):
    notifications = []
    trigger = message("@Alex Chen(明哥) 帮忙看一下这个审批材料")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    reason = (
        "critical_info_unavailable: dws oa approval detail failed and "
        "required approval material is unavailable"
    )
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        max_task_attempts=3,
    )
    worker._test_agent_runner = FakeAgentResultRunner(
        worker.store,
        [
            (
                explicit_agent_result(
                    ScriptOutcome.FAILED,
                    reason,
                    code="critical_info_unavailable",
                ),
                (),
                "session-critical-info",
            )
        ],
    )
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )
    worker.produce_once()

    assert worker.consume_once(max_tasks=1) == 0

    assert worker.store.count_reply_tasks(status="pending") == 0
    assert worker.store.count_reply_tasks(status="failed") == 1
    assert worker.store.count_reply_tasks(status="done") == 0
    task = worker.store.list_reply_tasks(statuses=("failed",), limit=1)[0]
    assert task.error == "critical_info_unavailable"
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "failed"
    assert attempt.send_error == "critical_info_unavailable"
    assert final_sent(dws) == []
    # A failed task now raises the same generic local notification as a
    # needs_human one (8de3aa91, docs/runtime-mechanism.md 失败与人工决策通知);
    # the macOS fallback is used because no browser bridge is reachable here.
    assert len(notifications) == 1
    assert notifications[0]["title"].startswith("CEO 待处理：")
    assert notifications[0]["url"] == (
        "http://127.0.0.1:8765/open-attempt?attempt_id=1"
    )


def test_xiaoqing_unavailable_without_mcp_call_forces_retry(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 请看一下候选人赵强的录用申请")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    reason = "小青面试系统结构化读取能力暂时不可用。"
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    runner = FakeAgentResultRunner(
        worker.store,
        [
            (
                explicit_agent_result(
                    ScriptOutcome.FAILED,
                    reason,
                    code="xiaoqing_interview_unavailable",
                    retryable=True,
                ),
                (),
                "session-xiaoqing",
            )
        ],
    )
    worker._test_agent_runner = runner
    worker.produce_once()

    worker.consume_once(max_tasks=1)

    assert len(runner.calls) == 1
    assert codex.calls == []
    task = worker.store.list_reply_tasks(statuses=("pending",), limit=1)[0]
    assert task.error == "xiaoqing_interview_unavailable"
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.codex_reason == reason
    assert attempt.send_status == "failed"


def test_queued_stop_with_error_becomes_terminal_at_retry_limit(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    reason = "codex exec timed out after 300 seconds"
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        max_task_attempts=2,
    )
    runner = FakeAgentResultRunner(
        worker.store,
        [
            (
                explicit_agent_result(
                    ScriptOutcome.FAILED,
                    reason,
                    code="codex_timeout",
                    retryable=True,
                ),
                (),
                "session-timeout",
            ),
            (
                explicit_agent_result(
                    ScriptOutcome.FAILED,
                    reason,
                    code="codex_timeout",
                    retryable=True,
                ),
                (),
                "session-timeout",
            ),
        ],
    )
    worker._test_agent_runner = runner
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **_: None,
    )
    worker.produce_once()

    assert worker.consume_once(max_tasks=1) == 0
    assert worker.store.count_reply_tasks(status="pending") == 1
    assert len(reply_action_snapshot(worker.store)) == 1
    pending = worker.store.list_reply_tasks(limit=1, statuses=["pending"])[0]
    assert pending.available_at == "2026-05-13 17:01:00"

    assert worker.consume_once(max_tasks=1) == 0
    assert worker.store.count_reply_tasks(status="pending") == 1
    assert len(reply_action_snapshot(worker.store)) == 1
    assert len(runner.calls) == 1

    with worker.store._connect() as db:
        _update_reply_task(
            db, pending.id, update_sql={"available_at": "'2026-05-13 17:00:00'"}
        )

    assert worker.consume_once(max_tasks=1) == 0
    assert worker.store.count_reply_tasks(status="pending") == 0
    assert worker.store.count_reply_tasks(status="failed") == 1
    assert len(reply_action_snapshot(worker.store)) == 1
    assert len(runner.calls) == 2
    assert runner.calls[0][1] == runner.calls[1][1]


def test_queued_failed_non_send_attempt_does_not_create_duplicate_attempt(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该重新生成")
    )
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        max_task_attempts=1,
    )
    worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=False,
        trigger_message_id="msg-1",
        trigger_create_time=trigger.create_time,
        trigger_sender="孙伟",
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
    )
    worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id="msg-1",
        trigger_sender="孙伟",
        trigger_text=trigger.content,
        action="handoff_to_human",
        sensitivity_kind="general",
        send_status="failed",
        codex_reason="handoff delivery failed",
    )

    script_no_action(worker)
    assert worker.consume_once(max_tasks=1) == 1

    assert worker.store.count_reply_tasks(status="done") == 1
    assert len(reply_action_snapshot(worker.store)) == 1
    assert len(agent_runner(worker).calls) == 1
    latest = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert latest is not None
    assert latest.action == "agent_run"
    assert latest.send_status == "skipped"


def test_worker_has_no_service_side_reply_body_rewriter():
    assert not hasattr(DingTalkAutoReplyWorker, "_native_reply_body")


def test_resume_prompt_only_includes_turn_message_without_repeating_thread_prompt(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="handled"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    worker.store.upsert_conversation("cid-1", title="Friday", single_chat=False)
    worker.store.upsert_conversation_runtime_session("cid-1", "codex_oauth", "session-1")

    script_no_action(worker)
    worker.run_once()

    prompt = agent_prompt(worker)
    assert agent_runner(worker).calls[0][3] == ""
    assert codex.calls == []
    assert "## Context Facts" in prompt
    assert "### Execution stage" in prompt
    assert "## Runtime Invariants" not in prompt
    assert "CEO Agent Prompt" not in prompt
    assert "你是 Alex 的钉钉自动回复分身" not in prompt
    assert "回答任何问题前，先检索本地 workspace" not in prompt
    assert "graphify query" not in prompt
    assert "@Alex Chen(明哥) 这个怎么处理？" in prompt


def test_stale_codex_resume_retries_same_thread_before_opening_new_thread(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    assert worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=False,
        trigger_message_id="msg-1",
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
    )
    task = worker.store.get_reply_task_for_message("cid-1", "msg-1")
    assert task is not None
    claimed_task = worker.store.claim_reply_task(
        task.id,
        now="2026-05-13 17:00:00",
    )
    assert claimed_task is not None
    claim = _claim_audit_run(
        worker.store,
        task.id,
        task.execution_generation,
        owner="dead-worker",
        lease_seconds=60,
        now="2026-05-13 17:00:00",
    )
    worker.store.set_agent_run_session(
        claim.run.id,
        "session-1",
        owner="dead-worker",
        now="2026-05-13 17:00:00",
    )
    with worker.store._connect() as db:
        _update_reply_task(
            db, task.id,
            update_sql={"locked_at": "datetime('now', '-31 minutes')"},
        )
        db.execute(
            "update runs set lease_expires_at=datetime('now', '-1 minute') where id=?",
            (claim.run.id,),
        )
    worker.now_provider = lambda: (
        datetime.now(tz=ZoneInfo("Asia/Shanghai")) + timedelta(minutes=1)
    )

    script_no_action(worker)
    assert worker.consume_once(max_tasks=1) == 1

    assert agent_runner(worker).calls[0][3] == "session-1"
    assert codex.calls == []
    runs = worker.store.list_agent_runs_for_task_generation(
        task.id,
        task.execution_generation,
    )
    assert [(run.turn_attempt, run.status, run.codex_session_id) for run in runs] == [
        (0, "failed", "session-1"),
        (1, "completed", "session-1"),
    ]
    assert len(reply_action_snapshot(worker.store)) == 1
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"
    assert worker.store.list_errors() == []


@pytest.mark.parametrize(
    "stale_reason",
    [
        "thread/resume failed: no rollout found for thread id session-1 (code -32600)",
        (
            "2026-05-27T02:03:54.663595Z ERROR codex_rollout::list: "
            "state db returned stale rollout path for thread session-1: "
            "/Users/principal/.codex/sessions/2026/05/18/rollout-session-1.jsonl"
        ),
    ],
)
def test_stale_codex_resume_clears_session_and_retries_with_new_user_message(
    tmp_path: Path, monkeypatch, stale_reason: str
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    runner = FakeAgentResultRunner(
        worker.store,
        [
            (
                explicit_agent_result(
                    ScriptOutcome.FAILED,
                    stale_reason,
                    code=stale_reason,
                ),
                (),
                "unused-session",
            )
        ],
    )
    worker._test_agent_runner = runner
    assert worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=False,
        trigger_message_id="msg-1",
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
    )
    task = worker.store.get_reply_task_for_message("cid-1", "msg-1")
    assert task is not None
    claimed_task = worker.store.claim_reply_task(
        task.id,
        now="2026-05-13 17:00:00",
    )
    assert claimed_task is not None
    claim = _claim_audit_run(
        worker.store,
        task.id,
        task.execution_generation,
        owner="dead-worker",
        lease_seconds=60,
        now="2026-05-13 17:00:00",
    )
    worker.store.set_agent_run_session(
        claim.run.id,
        "session-1",
        owner="dead-worker",
        now="2026-05-13 17:00:00",
    )
    with worker.store._connect() as db:
        _update_reply_task(
            db, task.id,
            update_sql={"locked_at": "datetime('now', '-31 minutes')"},
        )
        db.execute(
            "update runs set lease_expires_at=datetime('now', '-1 minute') where id=?",
            (claim.run.id,),
        )
    worker.now_provider = lambda: (
        datetime.now(tz=ZoneInfo("Asia/Shanghai")) + timedelta(minutes=1)
    )

    assert worker.consume_once(max_tasks=1) == 0

    assert runner.calls[0][3] == "session-1"
    run = _get_audit_run(
        worker.store,
        task.id,
        task.execution_generation,
    )
    assert run is not None
    assert run.codex_session_id == "session-1"
    assert run.status == "failed"
    assert len(reply_action_snapshot(worker.store)) == 1
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "failed"
    assert attempt.send_error == stale_reason
    assert worker.store.list_errors() == []


def test_sent_reply_records_recall_key_from_send_result(tmp_path: Path, monkeypatch):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws(
        [conversation()],
        {"cid-1": [trigger]},
        send_result={"result": {"processQueryKey": "key-1"}},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="先按A方案走")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, operation_id="reply-with-receipt")

    worker.run_once()

    assert worker.store.get_sent_reply("cid-1", "msg-1") is None
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"
    run = _get_audit_run(worker.store, 1, "initial")
    assert run is not None
    assert run.status == "completed"


def test_existing_dry_run_attempt_does_not_call_codex_again(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该重新生成")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)
    script_completed_result(worker, operation_id="dry-run-rerun")
    attempt_id = worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id="msg-1",
        trigger_sender="孙伟",
        trigger_text=trigger.content,
        action="send_reply",
        sensitivity_kind="general",
        draft_reply_text="先按A方案走",
        send_status="dry_run",
    )
    worker.store.update_reply_attempt(
        attempt_id,
        final_reply_text="> 孙伟: @Alex Chen(明哥) 这个怎么处理？\n\n"
        "<@sender-user-1> 先按A方案走（by明哥分身）",
    )

    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert final_sent(dws) == []
    assert len(reply_action_snapshot(worker.store)) == 1
    latest = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert latest is not None
    assert latest.action == "agent_run"
    assert latest.send_status == "completed"


def test_failed_send_retries_existing_final_reply_without_calling_codex(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws(
        [conversation()],
        {"cid-1": [trigger]},
        send_result={"result": {"processQueryKey": "key-1"}},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该重新生成")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, operation_id="failed-send-rerun")
    final_reply = (
        "> 孙伟: @Alex Chen(明哥) 这个怎么处理？\n\n"
        "<@sender-user-1> 先按A方案走（by明哥分身）"
    )
    attempt_id = worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id="msg-1",
        trigger_sender="孙伟",
        trigger_text=trigger.content,
        action="send_reply",
        sensitivity_kind="general",
        draft_reply_text="先按A方案走",
        send_status="failed",
    )
    worker.store.update_reply_attempt(
        attempt_id,
        final_reply_text=final_reply,
        send_error="network",
    )

    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert final_sent(dws) == []
    assert final_sent_at_users(dws) == []
    assert dws.reply_messages == []
    attempt = worker.store.get_reply_attempt(attempt_id)
    assert attempt is not None
    assert attempt.send_status == "completed"
    latest = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert latest is not None
    assert latest.id == attempt_id
    assert latest.action == "agent_run"
    assert latest.send_status == "completed"
    assert worker.store.get_sent_reply("cid-1", "msg-1") is None


def test_sent_reply_prevents_retry_when_latest_attempt_failed(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该重新生成")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.NO_ACTION, "existing sent receipt is current"
        ),
    )
    worker.store.record_sent_reply(
        conversation_id="cid-1",
        trigger_message_id="msg-1",
        reply_text="已经发过的回复",
        send_result_json='{"ok": true}',
    )
    failed_attempt_id = worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id="msg-1",
        trigger_sender="孙伟",
        trigger_text=trigger.content,
        action="stop_with_error",
        sensitivity_kind="general",
        send_status="failed",
    )
    worker.store.update_reply_attempt(
        failed_attempt_id,
        send_error="linked document read failed",
    )

    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert final_sent(dws) == []
    assert len(reply_action_snapshot(worker.store)) == 1
    latest = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert latest is not None
    assert latest.action == "agent_run"
    assert latest.send_status == "skipped"


def test_rerun_message_retries_existing_failed_attempt_without_calling_codex(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该重新生成")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, operation_id="manual-failed-rerun")
    final_reply = (
        "> 孙伟: @Alex Chen(明哥) 这个怎么处理？\n\n"
        "<@sender-user-1> 先按A方案走（by明哥分身）"
    )
    attempt_id = worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id="msg-1",
        trigger_sender="孙伟",
        trigger_text=trigger.content,
        action="send_reply",
        sensitivity_kind="general",
        send_status="failed",
    )
    worker.store.update_reply_attempt(
        attempt_id,
        final_reply_text=final_reply,
        send_error="network",
    )

    processed = worker.rerun_message(conversation(), "msg-1")

    assert processed == "msg-1"
    assert len(agent_runner(worker).calls) == 1
    assert final_sent(dws) == []
    assert worker.store.get_reply_attempt(attempt_id).send_status == "completed"
    latest = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert latest is not None
    assert latest.id == attempt_id
    assert latest.action == "agent_run"
    assert latest.send_status == "completed"


def test_rerun_message_cleans_legacy_group_reply_wrappers(tmp_path: Path, monkeypatch):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该重新生成")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, operation_id="legacy-wrapper-rerun")
    attempt_id = worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id="msg-1",
        trigger_sender="孙伟",
        trigger_text=trigger.content,
        action="send_reply",
        sensitivity_kind="general",
        send_status="failed",
    )
    worker.store.update_reply_attempt(
        attempt_id,
        final_reply_text=(
            "> 孙伟: 这个怎么处理？\n\n<@sender-user-1> 先按A方案走（by明哥分身）"
        ),
        send_error="network",
    )

    processed = worker.rerun_message(conversation(), "msg-1")

    assert processed == "msg-1"
    assert len(agent_runner(worker).calls) == 1
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(attempt_id)
    assert attempt is not None
    assert attempt.final_reply_text == ""
    assert attempt.send_status == "completed"
    latest = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert latest is not None
    assert latest.id == attempt_id
    assert latest.action == "agent_run"
    assert latest.send_status == "completed"


def test_rerun_message_can_force_new_codex_decision(tmp_path: Path, monkeypatch):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="改走B方案")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, operation_id="corrected-action")
    assert worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=False,
        trigger_message_id="msg-1",
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
    )
    original_task = worker.store.get_reply_task_for_message("cid-1", "msg-1")
    assert original_task is not None
    claimed_original = worker.store.claim_reply_task(original_task.id)
    assert claimed_original is not None
    worker.store.complete_reply_task(
        original_task.id,
        expected_execution_generation=claimed_original.execution_generation,
    )
    old_attempt_id = worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id="msg-1",
        trigger_sender="孙伟",
        trigger_text=trigger.content,
        action="send_reply",
        sensitivity_kind="general",
        send_status="sent",
    )

    worker.rerun_message(conversation(), "msg-1", force_new_decision=True)

    assert len(agent_runner(worker).calls) == 1
    assert len(reply_action_snapshot(worker.store)) == 1
    attempt = worker.store.get_reply_attempt(old_attempt_id)
    assert attempt is not None
    assert attempt.send_status == "completed"
    latest = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert latest is not None
    assert latest.id == old_attempt_id
    assert latest.action == "agent_run"
    assert latest.send_status == "completed"
    rerun_task = worker.store.get_reply_task_for_message("cid-1", "msg-1")
    assert rerun_task is not None
    assert rerun_task.execution_generation != original_task.execution_generation
    assert final_sent(dws) == []


def test_rerun_message_looks_up_trigger_by_id_when_recent_context_expired(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws(
        [conversation()],
        {"cid-1": []},
        unread_messages={"cid-1": []},
    )
    dws.mentioned_messages["cid-1"] = [trigger]
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="改走B方案")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, operation_id="expired-context-rerun")

    processed = worker.rerun_message(
        conversation(),
        "msg-1",
        force_new_decision=True,
    )

    assert processed == "msg-1"
    assert dws.recent_message_reads[0] == "cid-1"
    assert dws.recent_message_reads.count("cid-1") == 2
    assert dws.unread_message_reads == ["cid-1", "cid-1"]
    assert dws.messages_by_id_reads == [["msg-1"]]
    assert len(agent_runner(worker).calls) == 1
    assert final_sent(dws) == []


def test_rerun_message_reuses_persisted_service_trigger_without_chat_lookup(
    tmp_path: Path, monkeypatch
):
    service_conversation = DingTalkConversation(
        open_conversation_id="oa_pending_scan",
        title="审批待办",
        single_chat=True,
        unread_point=0,
    )
    trigger = message(
        "请审阅当前审批。",
        message_id="oa-pending:proc-1:revision-1",
        single_chat=True,
    ).model_copy(
        update={
            "open_conversation_id": "oa_pending_scan",
            "conversation_title": "审批待办",
            "raw_payload": {
                "source": "oa_pending_scan",
                "processInstanceId": "proc-1",
                "taskId": "task-1",
            },
        }
    )
    dws = FakeDws(
        [service_conversation],
        {"oa_pending_scan": []},
        unread_messages={"oa_pending_scan": []},
    )
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    assert worker.store.enqueue_reply_task(
        conversation_id=trigger.open_conversation_id,
        conversation_title=trigger.conversation_title,
        single_chat=trigger.single_chat,
        trigger_message_id=trigger.open_message_id,
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
        channel="dingtalk",
    )
    script_agent_result(
        worker,
        explicit_agent_result(ScriptOutcome.NO_ACTION, "approval already reviewed"),
    )

    processed = worker.rerun_message(
        service_conversation,
        trigger.open_message_id,
        force_new_decision=True,
    )

    assert processed == trigger.open_message_id
    assert dws.recent_message_reads == []
    assert dws.unread_message_reads == []
    assert dws.messages_by_id_reads == []


def test_rerun_oa_synthetic_trigger_resolves_current_task_across_conversation_ids(
    tmp_path: Path, monkeypatch
):
    requested_conversation = DingTalkConversation(
        open_conversation_id="oa_pending_scan",
        title="审批待办",
        single_chat=True,
        unread_point=0,
    )
    trigger = message(
        "请审阅当前审批。",
        message_id="oa-pending:proc-1:revision-1:2026-10-17",
        single_chat=True,
    ).model_copy(
        update={
            "open_conversation_id": "oa_pending_scan:proc-1",
            "conversation_title": "审批待办",
            "raw_payload": {
                "source": "oa_pending_scan",
                "processInstanceId": "proc-1",
                "taskId": "task-1",
            },
        }
    )
    dws = FakeDws(
        [requested_conversation],
        {"oa_pending_scan": []},
        unread_messages={"oa_pending_scan": []},
    )
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    assert worker.store.enqueue_reply_task(
        conversation_id=trigger.open_conversation_id,
        conversation_title=trigger.conversation_title,
        single_chat=trigger.single_chat,
        trigger_message_id=trigger.open_message_id,
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
        channel="dingtalk",
    )
    assert worker.store.get_reply_task_by_trigger_message_id(
        trigger.open_message_id
    ) is not None
    script_agent_result(
        worker,
        explicit_agent_result(ScriptOutcome.NO_ACTION, "still waiting for details"),
    )

    processed = worker.rerun_message(
        requested_conversation,
        trigger.open_message_id,
        force_new_decision=True,
    )

    assert processed == trigger.open_message_id
    assert dws.recent_message_reads == []
    assert dws.unread_message_reads == []
    assert dws.messages_by_id_reads == []


def test_rerun_missing_oa_synthetic_trigger_never_queries_dingtalk_by_id(
    tmp_path: Path, monkeypatch
):
    service_conversation = DingTalkConversation(
        open_conversation_id="oa_pending_scan:proc-1",
        title="审批待办",
        single_chat=True,
        unread_point=0,
    )
    dws = FakeDws(
        [service_conversation],
        {service_conversation.open_conversation_id: []},
        unread_messages={service_conversation.open_conversation_id: []},
    )
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)

    with pytest.raises(
        ValueError, match="OA pending service trigger is no longer persisted"
    ):
        worker.rerun_message(
            service_conversation,
            "oa-pending:proc-1:revision-1:2026-10-17",
            force_new_decision=True,
        )

    assert dws.recent_message_reads == []
    assert dws.unread_message_reads == []
    assert dws.messages_by_id_reads == []


def test_rerun_message_does_not_resend_when_trigger_already_has_sent_reply(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="改走B方案")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.NO_ACTION, "existing sent receipt is current"
        ),
    )
    attempt_id = worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id="msg-1",
        trigger_sender="孙伟",
        trigger_text=trigger.content,
        action="send_reply",
        sensitivity_kind="general",
        send_status="sent",
    )
    worker.store.record_sent_reply(
        conversation_id="cid-1",
        trigger_message_id="msg-1",
        reply_text="已经发过的回复",
        send_result_json='{"ok": true}',
    )

    worker.rerun_message(conversation(), "msg-1")

    assert len(agent_runner(worker).calls) == 1
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(attempt_id)
    assert attempt is not None
    assert attempt.send_status == "skipped"
    latest = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert latest is not None
    assert latest.id == attempt_id
    assert latest.action == "agent_run"
    assert latest.send_status == "skipped"
    assert worker.store.count_sent_replies() == 1


def test_force_new_rerun_can_resend_when_trigger_already_has_sent_reply(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="改走B方案")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, operation_id="corrected-resend")
    attempt_id = worker.store.record_reply_attempt(
        conversation_id="cid-1",
        conversation_title="Friday",
        trigger_message_id="msg-1",
        trigger_sender="孙伟",
        trigger_text=trigger.content,
        action="send_reply",
        sensitivity_kind="general",
        send_status="sent",
    )
    worker.store.record_sent_reply(
        conversation_id="cid-1",
        trigger_message_id="msg-1",
        reply_text="已经发过的回复",
        send_result_json='{"ok": true}',
    )

    worker.rerun_message(conversation(), "msg-1", force_new_decision=True)

    assert len(agent_runner(worker).calls) == 1
    assert final_sent(dws) == []
    old_attempt = worker.store.get_reply_attempt(attempt_id)
    assert old_attempt is not None
    assert old_attempt.send_status == "completed"
    attempt = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert attempt is not None
    assert attempt.id == attempt_id
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"
    assert json.loads(attempt.audit_tool_events_json) == []
    assert attempt.send_error == ""
    assert worker.store.count_sent_replies() == 1


def test_force_new_rerun_starts_fresh_codex_session(tmp_path: Path, monkeypatch):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.NO_REPLY),
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    worker.store.upsert_conversation("cid-1", "Friday", False)
    worker.store.upsert_conversation_runtime_session("cid-1", "codex_oauth", "old-session")

    script_no_action(worker)
    worker.rerun_message(conversation(), "msg-1", force_new_decision=True)

    assert codex.calls == []
    run = _get_audit_run(
        worker.store, 1, worker.store.get_reply_task(1).execution_generation
    )
    assert run is not None
    assert run.codex_session_id != "old-session"
    assert "## Context Facts" in agent_prompt(worker)
    assert "### Execution stage" in agent_prompt(worker)
    assert "## Runtime Invariants" not in agent_prompt(worker)
    assert "你是 Alex 的钉钉自动回复分身" not in agent_prompt(worker)


def test_rerun_message_uses_explicit_oa_url_when_trigger_has_no_link(
    tmp_path: Path, monkeypatch
):
    trigger = message("[Ding]刘瑞安提醒您审批他的录用申请", single_chat=True)
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    dws.openapi_oa_details["proc-1"] = {
        "process_instance": {
            "title": "刘瑞安提交的录用申请",
            "form_component_values": [
                {"name": "试用期工作内容和转正要求", "value": "完成 PM 关键项目交付"}
            ],
            "tasks": [
                {
                    "taskid": "task-1",
                    "task_status": "RUNNING",
                    "userid": "principal-user-1",
                }
            ],
        }
    }
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY))
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
    )

    script_no_action(worker)
    worker.rerun_message(
        conversation(single_chat=True),
        "msg-1",
        force_new_decision=True,
        oa_url="https://aflow.dingtalk.com/detail?procInstId=proc-1&taskId=task-1",
    )
    runner = worker._test_agent_runner
    assert isinstance(runner, FakeAgentResultRunner)
    context = runner.calls[0][2]
    material = next(item for item in context.materials if item.kind == "dingtalk_oa")
    assert '"process_instance_id": "proc-1"' in material.reference
    assert '"task_id": "task-1"' in material.reference
    assert material.read_commands == (
        f"{central_python()} -m app.cli read-oa-approval-detail --instance-id proc-1",
        "dws oa approval tasks --instance-id proc-1 --format json",
    )


def test_reply_attempt_records_codex_audit_fields(tmp_path: Path, monkeypatch):
    dws = FakeDws(
        [conversation()],
        {"cid-1": [message("@Alex Chen(明哥) 这个候选人是否推进？")]},
    )
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="先补岗位画像和简历再判断",
            audit_documents=[
                {
                    "path": "面试/项目经理/岗位画像.md",
                    "title": "项目经理岗位画像",
                    "relevance": "判断候选人是否匹配",
                }
            ],
            audit_summary="缺少简历内容，因此要求补齐材料后再判断。",
        ),
        audit_tool_events=[
            {
                "tool": "exec_command",
                "command": "rg -n 岗位 /Users/principal/Documents/memory/面试",
            }
        ],
        next_session_id="session-1",
        transcript_start_line=4,
        transcript_end_line=12,
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    safe_events = (
        {
            "type": "item.started",
            "item": {
                "id": "evidence-read",
                "type": "command_execution",
                "metadata": {"effect": "read_only"},
            },
        },
        {
            "type": "item.completed",
            "item": {
                "id": "evidence-read",
                "type": "command_execution",
                "metadata": {"effect": "read_only"},
            },
            "result": {"status": "completed"},
        },
    )
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.COMPLETED,
            "缺少简历内容，因此要求补齐材料后再判断。",
        ),
        events=safe_events,
        receipts=(execution_receipt("candidate-follow-up"),),
        session_id="session-1",
    )

    worker.run_once()

    _native_script_events(tmp_path, monkeypatch, "session-1", safe_events)

    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.audit_documents_json == "[]"
    assert attempt.audit_tool_events_json == "[]"
    run = worker.store.get_agent_run(attempt.agent_run_id)
    assert [event["type"] for event in run.tool_events] == ["item.completed"]
    assert run.tool_events[0]["item"]["id"] == "evidence-read"
    assert run.tool_events[0]["item"]["metadata"] == {"effect": "read_only"}
    assert attempt.audit_summary == "缺少简历内容，因此要求补齐材料后再判断。"
    assert attempt.codex_session_id == "session-1"
    assert attempt.codex_transcript_start_line == 0
    assert attempt.codex_transcript_end_line == 2


def test_prompt_includes_dynamic_similar_corpus_examples_without_static_style_profile(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation()],
        {"cid-1": [message("@Alex Chen(明哥) 这个项目排期怎么处理？")]},
    )
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="dry run"))
    style_records = [
        CorpusRecord(
            source_type="dingtalk",
            source_title="Friday",
            timestamp="2026-05-13",
            context="项目排期要不要改",
            principal_reply="先定优先级，再确认谁负责、什么时候交付、怎么验收。",
            message_id="style-1",
            conversation_id="cid-style-1",
            speaker_name="明哥",
            metadata_json="{}",
        ),
        CorpusRecord(
            source_type="dingtalk",
            source_title="HR",
            timestamp="2026-05-13",
            context="候选人怎么样",
            principal_reply="先看岗位匹配，再看负责范围和是否真正承担过结果。",
            message_id="style-2",
            conversation_id="cid-style-2",
            speaker_name="明哥",
            metadata_json="{}",
        ),
        CorpusRecord(
            source_type="dingtalk",
            source_title="技术部",
            timestamp="2026-05-13",
            context="项目排期风险",
            principal_reply="先把风险拆成产品、算法和交付三类，每类只留一个负责人和一个截止时间。",
            message_id="style-3",
            conversation_id="cid-style-3",
            speaker_name="明哥",
            metadata_json="{}",
        ),
        CorpusRecord(
            source_type="dingtalk",
            source_title="项目群",
            timestamp="2026-05-13",
            context="项目排期延期怎么拆",
            principal_reply="先判断延期是不是影响客户承诺，再决定砍范围、加资源还是换里程碑。",
            message_id="style-4",
            conversation_id="cid-style-4",
            speaker_name="明哥",
            metadata_json="{}",
        ),
        CorpusRecord(
            source_type="dingtalk",
            source_title="研发群",
            timestamp="2026-05-13",
            context="项目排期和负责人不清楚",
            principal_reply="先把负责人写到任务上，再把验收口径写清楚，否则排期没有意义。",
            message_id="style-5",
            conversation_id="cid-style-5",
            speaker_name="明哥",
            metadata_json="{}",
        ),
    ]
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        style_profile="# Alex Style Profile\n- 先结论，再解释原因。",
        style_records=style_records,
    )

    script_no_action(worker)
    worker.run_once()

    prompt = agent_prompt(worker)
    assert "Alex 语气规则:" not in prompt
    assert "- 先结论，再解释原因。" not in prompt
    assert "相似历史回复风格例子" not in prompt
    assert "先定优先级，再确认谁负责、什么时候交付、怎么验收。" not in prompt
    assert "先看岗位匹配" not in prompt
    assert "cid-style-1" not in prompt
    assert _prompt_json_section(prompt, "Original trigger")["conversation_title"] == 'Friday'
    assert "## Context Facts" in prompt
    assert "### Execution stage" in prompt
    assert "## Runtime Invariants" not in prompt


def test_prompt_includes_similar_human_feedback_examples(tmp_path: Path, monkeypatch):
    dws = FakeDws(
        [conversation(single_chat=True)],
        {
            "cid-1": [
                message(
                    "明哥，这个本地工具我跑通过，你先安装试试。",
                    single_chat=True,
                )
            ]
        },
    )
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="dry run"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    attempt_id = worker.store.record_reply_attempt(
        conversation_id="cid-old",
        conversation_title="Avery",
        trigger_message_id="msg-old",
        trigger_sender="Avery",
        trigger_text="你先安装试试这个本地工具",
        action="handoff_to_human",
        sensitivity_kind="general",
        codex_reason="要求 Alex 安装本地工具，应交给本人。",
    )
    worker.store.record_reply_feedback(
        attempt_id,
        feedback=(
            "这类请求不要直接交给本人；先推动可交接动作，要求对方先提交代码或整理材料。"
        ),
        corrected_reply_text="你把代码提交一下，然后代码提交了，就可以让别人帮你看了",
    )

    script_no_action(worker)
    worker.run_once()

    prompt = agent_prompt(worker)
    assert "相似人工纠偏样本" not in prompt
    assert "不要直接交给本人" not in prompt
    assert "你把代码提交一下" not in prompt
    assert "msg-old" not in prompt
    assert "cid-old" not in prompt
    runner = worker._test_agent_runner
    assert isinstance(runner, FakeAgentResultRunner)
    assert runner.calls[0][2].prior_receipts == ()


def test_group_name_reference_without_direct_at_does_not_queue(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation()],
        {"cid-1": [message("@张晓民(Xiaomin张晓民) 这个和明哥预期一致")]},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该回复")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    worker.run_once()

    assert codex.calls == []
    assert final_sent(dws) == []


def test_algorithm_owner_multi_mention_is_framed_as_principal_responsibility(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation()],
        {
            "cid-1": [
                message(
                    "@ET(张毅倜(ET)) @Alex Chen(明哥) "
                    "aijam是否可以把算法大神们纳入进来？",
                    message_id="msg-algo-owner",
                )
            ]
        },
    )
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY, reply_text="可以，算法这边应该参与"
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, "算法 owner 已处理请求。")

    worker.run_once()

    assert final_sent(dws) == []
    assert worker.store.get_reply_attempt(1).send_status == "completed"
    prompt = agent_prompt(worker)
    assert "aijam是否可以把算法大神们纳入进来？" in prompt
    assert "Original trigger" in prompt


def test_group_direct_mention_found_in_recent_context_is_queued(
    tmp_path: Path, monkeypatch
):
    old_direct_mention = message(
        "@Alex Chen(明哥) 旧消息看一下",
        message_id="msg-old",
    )
    old_direct_mention.create_time = "2026-05-15 18:34:47"
    latest_unread = message("最新未读只是同步进展", message_id="msg-new")
    latest_unread.create_time = "2026-05-15 18:35:47"
    dws = FakeDws(
        [conversation()],
        {
            "cid-1": [
                old_direct_mention,
                latest_unread,
            ]
        },
        unread_messages={"cid-1": [latest_unread]},
    )
    dws.mentioned_messages = {"cid-1": [old_direct_mention]}
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="我看一下")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, "已处理上下文中的直接 mention。")

    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert final_sent(dws) == []
    assert worker.store.get_reply_attempt(1).send_status == "completed"


def test_group_seen_direct_mention_found_in_recent_context_does_not_queue(
    tmp_path: Path, monkeypatch
):
    old_direct_mention = message(
        "@Alex Chen(明哥) 旧消息看一下",
        message_id="msg-old",
    )
    latest_unread = message("最新未读只是同步进展", message_id="msg-new")
    dws = FakeDws(
        [conversation()],
        {
            "cid-1": [
                old_direct_mention,
                latest_unread,
            ]
        },
        unread_messages={"cid-1": [latest_unread]},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该回复")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    worker.store.mark_seen("msg-old", "cid-1")

    worker.run_once()

    assert codex.calls == []
    assert final_sent(dws) == []


def test_prompt_context_limits_after_sorting_reverse_chronological_history():
    messages = []
    for index in range(25):
        item = message(f"history {index}", message_id=f"msg-{index}")
        item.create_time = f"2026-05-13 18:{index:02d}:00"
        messages.append(item)
    reverse_chronological = list(reversed(messages))

    context = DingTalkAutoReplyWorker._prompt_context_messages(
        reverse_chronological,
        [],
        previous_limit=20,
    )

    assert [item.open_message_id for item in context] == [
        f"msg-{index}" for index in range(5, 25)
    ]


def test_group_stale_direct_mention_found_in_recent_context_does_not_queue(
    tmp_path: Path, monkeypatch
):
    stale_direct_mention = message(
        "@Alex Chen(明哥) 旧消息看一下",
        message_id="msg-old",
    )
    stale_direct_mention.create_time = "2026-04-30 17:34:59"
    latest_unread = message("最新未读只是同步进展", message_id="msg-new")
    latest_unread.create_time = "2026-05-15 18:35:47"
    dws = FakeDws(
        [conversation()],
        {
            "cid-1": [
                stale_direct_mention,
                latest_unread,
            ]
        },
        unread_messages={"cid-1": [latest_unread]},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该回复")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    worker.run_once()

    assert codex.calls == []
    assert final_sent(dws) == []


def test_okr_review_request_is_enqueued_after_agent_queue_action(
    tmp_path: Path, monkeypatch
):
    trigger = message("帮我审核 OKR", single_chat=True)
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="用户明确请求审核 OKR，交给 OKR handler 处理。",
            system_actions=[{"type": "queue_okr_review"}],
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    runner = FakeAgentResultRunner(
        worker.store,
        [
            (
                explicit_agent_result(
                    ScriptOutcome.COMPLETED,
                    "OKR review completed by the audit executor",
                ),
                effect_events("okr-review", {"success": True}),
                "okr-review-session",
            )
        ],
    )
    worker._test_agent_runner = runner

    worker.run_once()

    _native_script_events(tmp_path, monkeypatch, "okr-review-session",
                          effect_events("okr-review", {"success": True}))

    assert codex.calls == []
    assert runner.calls[0][2].trigger_text == "帮我审核 OKR"
    assert worker.store.claim_okr_review_requests(1) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"
    run = worker.store.get_agent_run(attempt.agent_run_id)
    assert run is not None
    assert run.tool_events[-1]["item"]["result"]["success"] is True


def test_okr_review_request_uses_explicit_quarter_from_trigger(
    tmp_path: Path, monkeypatch
):
    trigger = message("请帮我 review Q2 OKR", single_chat=True)
    trigger.create_time = "2026-07-03 10:00:00"
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="用户明确请求审核 Q2 OKR，交给 OKR handler 处理。",
            system_actions=[{"type": "queue_okr_review"}],
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    runner = FakeAgentResultRunner(
        worker.store,
        [
            (
                explicit_agent_result(
                    ScriptOutcome.COMPLETED,
                    "2026 Q2 OKR review completed by the audit executor",
                ),
                effect_events(
                    "okr-review-q2",
                    {"success": True, "period_label": "2026 Q2"},
                ),
                "okr-q2-session",
            )
        ],
    )
    worker._test_agent_runner = runner

    worker.run_once()

    _native_script_events(tmp_path, monkeypatch, "okr-q2-session",
                          effect_events("okr-review-q2", {"success": True, "period_label": "2026 Q2"}))

    assert codex.calls == []
    assert runner.calls[0][2].trigger_text == "请帮我 review Q2 OKR"
    assert worker.store.claim_okr_review_requests(1) == []
    attempt = worker.store.get_reply_attempt(1)
    run = worker.store.get_agent_run(attempt.agent_run_id)
    assert run is not None
    events = run.tool_events
    assert events[-1]["item"]["result"]["period_label"] == "2026 Q2"


def test_okr_mentions_without_agent_queue_action_do_not_fetch_okr_source(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "@Alex Chen(明哥) Q3 OKR 季度会请大家准备，AI 打分只是材料同步。",
        single_chat=False,
    )
    dws = FakeDws([conversation(single_chat=False)], {"cid-1": [trigger]})
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="通知同步"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    worker.okr_live_source = type(
        "LiveSource",
        (),
        {
            "fetch_user_okr": lambda self, user_id, period_label: (_ for _ in ()).throw(
                AssertionError("OKR source should not be called")
            )
        },
    )()

    script_no_action(worker)
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert worker.store.claim_okr_review_requests(1) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"
    assert final_sent(dws) == []


def test_okr_review_missing_live_source_fails_after_agent_queue_action(
    tmp_path: Path, monkeypatch
):
    trigger = message("帮我审核 OKR", single_chat=True)
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="用户明确请求审核 OKR，交给 OKR handler 处理。",
            system_actions=[{"type": "queue_okr_review"}],
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, max_task_attempts=1)
    runner = FakeAgentResultRunner(
        worker.store,
        [
            (
                explicit_agent_result(
                    ScriptOutcome.FAILED,
                    "OKR live source is not configured",
                    code="okr_live_source_not_configured",
                ),
                (),
                "okr-missing-source-session",
            )
        ],
    )
    worker._test_agent_runner = runner

    worker.run_once()

    assert codex.calls == []
    assert worker.store.claim_okr_review_requests(1) == []
    attempt = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "failed"
    assert attempt.send_error == "okr_live_source_not_configured"
    assert worker.store.count_reply_tasks(status="failed") == 1
    assert worker.store.list_errors(limit=10) == []
    assert final_sent(dws) == []


def test_okr_review_live_source_error_fails_after_agent_queue_action(
    tmp_path: Path, monkeypatch
):
    trigger = message("帮我审核 OKR", single_chat=True)
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="用户明确请求审核 OKR，交给 OKR handler 处理。",
            system_actions=[{"type": "queue_okr_review"}],
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, max_task_attempts=1)
    runner = FakeAgentResultRunner(
        worker.store,
        [
            (
                explicit_agent_result(
                    ScriptOutcome.FAILED,
                    "Dingteam OKR live source failed: page API module missing",
                    code="okr_live_source_module_missing",
                ),
                (),
                "okr-source-error-session",
            )
        ],
    )
    worker._test_agent_runner = runner

    worker.run_once()

    assert codex.calls == []
    assert worker.store.claim_okr_review_requests(1) == []
    attempt = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "failed"
    assert attempt.send_error == "okr_live_source_module_missing"
    assert worker.store.count_reply_tasks(status="failed") == 1
    assert worker.store.count_reply_tasks(status="done") == 0
    assert worker.store.list_errors(limit=10) == []
    assert final_sent(dws) == []


def test_okr_review_dingteam_login_expiry_is_a_failure_not_a_human_decision(
    tmp_path: Path, monkeypatch
):
    trigger = message("帮我审核 OKR", single_chat=True)
    dws = FakeDws([conversation(single_chat=True)], {"cid-1": [trigger]})
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="用户明确请求审核 OKR，交给 OKR handler 处理。",
            system_actions=[{"type": "queue_okr_review"}],
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, max_task_attempts=1)
    runner = FakeAgentResultRunner(
        worker.store,
        [
            (
                explicit_agent_result(
                    ScriptOutcome.NEEDS_HUMAN,
                    "Dingteam OKR requires login",
                    code="okr_authorization_required",
                    authorization_required=True,
                ),
                (),
                "okr-auth-session",
            )
        ],
    )
    worker._test_agent_runner = runner

    worker.run_once()

    attempt = worker.store.get_latest_reply_attempt_for_trigger("cid-1", "msg-1")
    assert attempt is not None
    assert attempt.action == "agent_run"
    # Derek, 2026-09-25: an expired Dingteam login is a technical, external
    # failure, not a decision for a person. Only the standard
    # `authorization_required` code may carry an authorization needs_human, so
    # this OKR-specific code is rejected as a human projection and the run
    # ends failed (kept out of Attention as an external cause).
    assert attempt.send_status == "failed"
    assert worker.store.count_reply_tasks(status="failed") == 1
    assert worker.store.claim_okr_review_requests(1) == []
    assert final_sent(dws) == []


def test_queued_okr_review_ack_delivery_failure_requeues_after_agent_queue_action(
    tmp_path: Path, monkeypatch
):
    trigger = message("帮我审核 OKR", single_chat=True)
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [trigger]},
        send_error=RuntimeError("send failed"),
    )
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.NO_REPLY,
            reason="用户明确请求审核 OKR，交给 OKR handler 处理。",
            system_actions=[{"type": "queue_okr_review"}],
        )
    )
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        max_task_attempts=2,
    )
    started, _completed = effect_events("okr-review-ack", {"success": True})
    runner = FakeAgentResultRunner(
        worker.store,
        [
            (
                explicit_agent_result(
                    ScriptOutcome.FAILED,
                    "OKR review acknowledgement result is unknown",
                    code="okr_ack_side_effect_unknown",
                ),
                (started,),
                "okr-unknown-session",
            )
        ],
    )
    worker._test_agent_runner = runner
    worker.store.enqueue_reply_task(
        conversation_id=trigger.open_conversation_id,
        conversation_title=trigger.conversation_title,
        single_chat=trigger.single_chat,
        trigger_message_id=trigger.open_message_id,
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
    )

    assert worker.consume_once(max_tasks=1) == 0

    assert codex.calls == []
    assert worker.store.count_reply_tasks(status="done") == 0
    assert worker.store.count_reply_tasks(status="failed") == 1
    assert worker.store.claim_okr_review_requests(1) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt.action == "agent_run"
    assert attempt.send_status == "failed"
    assert attempt.send_error == "okr_ack_side_effect_unknown"
    assert worker.store.get_agent_run(1).status == "failed"


def test_single_chat_old_candidate_context_does_not_become_new_question(
    tmp_path: Path, monkeypatch
):
    old_candidate_context = message(
        "这个候选人怎么样？",
        message_id="msg-old-candidate",
        single_chat=True,
    )
    old_candidate_context.create_time = "2026-05-13 17:00:00"
    latest_unread = message("好的", message_id="msg-new-ok", single_chat=True)
    latest_unread.create_time = "2026-05-13 18:00:00"
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [old_candidate_context, latest_unread]},
        unread_messages={"cid-1": [latest_unread]},
    )
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="ack only"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    script_no_action(worker)
    worker.run_once()

    assert final_sent(dws) == []
    assert len(agent_runner(worker).calls) == 1
    runner = worker._test_agent_runner
    assert isinstance(runner, FakeAgentResultRunner)
    context = runner.calls[0][2]
    assert context.trigger_text == "好的"
    assert "这个候选人怎么样？" in [item.text for item in context.messages]


def test_single_chat_recent_context_after_seen_is_processed_when_unread_empty(
    tmp_path: Path, monkeypatch
):
    handled = message(
        "paper是不是也要开始准备了？", message_id="msg-handled", single_chat=True
    )
    handled.create_time = "2026-05-13 17:44:34"
    sent_reply = principal_message(
        "对，paper不要等所有数据都齐了再启动。",
        message_id="msg-principal-reply",
        create_time="2026-05-13 17:45:31",
    )
    new_peer_message = message(
        "我比较想先把hsw弄出来，目前的novelty更强一点",
        message_id="msg-new-peer-1",
        single_chat=True,
    )
    new_peer_message.create_time = "2026-05-13 17:47:44"
    latest_peer_message = message(
        "如果他们确实比较感兴趣的话能拉他们弄点合作或者挂个名之类的就更好一些",
        message_id="msg-new-peer-2",
        single_chat=True,
    )
    latest_peer_message.create_time = "2026-05-13 17:50:01"
    dws = FakeDws(
        [],
        {
            "cid-1": [
                latest_peer_message,
                new_peer_message,
                sent_reply,
                handled,
            ]
        },
        unread_messages={"cid-1": []},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="我倾向先推 HSW。")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    worker.store.upsert_conversation("cid-1", "Friday", True)
    worker.store.mark_seen("msg-handled", "cid-1")
    script_completed_result(worker, "已处理恢复窗口中的最新私聊。")

    worker.produce_once(recovery=True)
    worker.consume_once()

    assert len(agent_runner(worker).calls) == 1
    runner = worker._test_agent_runner
    assert isinstance(runner, FakeAgentResultRunner)
    context = runner.calls[0][2]
    assert "拉他们弄点合作或者挂个名" in context.trigger_text
    assert any("我比较想先把hsw弄出来" in item.text for item in context.messages)
    assert final_sent(dws) == []
    attempts = reply_action_snapshot(worker.store)[:10]
    assert attempts[0].trigger_message_id == "msg-new-peer-2"


def test_single_chat_recovery_processes_unseen_gap_before_later_seen_anchor(
    tmp_path: Path, monkeypatch
):
    handled = message("前面已经处理过", message_id="msg-seen-old", single_chat=True)
    handled.create_time = "2026-05-13 16:50:00"
    missed = message(
        "这条如果窗口开着也要处理",
        message_id="msg-missed-gap",
        single_chat=True,
    )
    missed.create_time = "2026-05-13 17:10:00"
    manual_context = principal_message(
        "后面我手动说了另一件事",
        message_id="msg-principal-after-gap",
        create_time="2026-05-13 17:20:00",
    )
    later_seen = message(
        "后面这条已经处理", message_id="msg-seen-new", single_chat=True
    )
    later_seen.create_time = "2026-05-13 17:30:00"
    dws = FakeDws(
        [],
        {
            "cid-1": [
                later_seen,
                manual_context,
                missed,
                handled,
            ]
        },
        unread_messages={"cid-1": []},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="我会处理这条。")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    worker.store.upsert_conversation("cid-1", "吴婷", True)
    worker.store.mark_seen("msg-seen-old", "cid-1")
    worker.store.mark_seen("msg-seen-new", "cid-1")

    script_no_action(worker)
    worker.produce_once(recovery=True)
    worker.consume_once()

    assert len(agent_runner(worker).calls) == 1
    runner = worker._test_agent_runner
    assert isinstance(runner, FakeAgentResultRunner)
    context = runner.calls[0][2]
    assert context.trigger_text == "这条如果窗口开着也要处理"
    attempts = reply_action_snapshot(worker.store)[:10]
    assert attempts[0].trigger_message_id == "msg-missed-gap"


def test_single_chat_recovery_requeues_revised_pending_calendar_card(
    tmp_path: Path, monkeypatch
):
    original = message(
        "[日程] 过一下邀请码\n时间：2026-09-14 10:24 - 12:30",
        message_id="msg-calendar-revised",
        single_chat=True,
        message_type="calendar",
    )
    revised = original.model_copy(
        update={
            "content": "[日程] 过一下邀请码\n时间：2026-09-14 15:45 - 16:45"
        }
    )
    invite = DwsCalendarEvent(
        event_id="invite-revised",
        title="过一下邀请码",
        start_time="2026-09-14T15:45:00+08:00",
        end_time="2026-09-14T16:45:00+08:00",
        description="",
        organizer=original.sender_name,
        self_response_status="needsAction",
        status="confirmed",
    )
    dws = FakeDws(
        [],
        {"cid-1": [revised]},
        unread_messages={"cid-1": []},
    )
    dws.calendar_invites[revised.open_message_id] = invite
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="test")),
        monkeypatch,
    )
    worker.store.upsert_conversation("cid-1", "Friday", True)
    task_id = worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=True,
        trigger_message_id=original.open_message_id,
        trigger_create_time=original.create_time,
        trigger_sender=original.sender_name,
        trigger_text=original.content,
        trigger_message_json=original.model_dump_json(),
    )
    assert task_id is not None
    claimed = worker.store.claim_reply_task(task_id)
    assert claimed is not None
    worker.store.complete_reply_task(
        task_id,
        expected_execution_generation=claimed.execution_generation,
    )
    # Terminal TaskInput bodies are compacted and intentionally excluded from
    # the recent-conversation projection. A separate recent activity fact is
    # what makes this conversation eligible for the recovery scan in current
    # storage; the revised calendar message itself remains unseen.
    worker.store.mark_seen("msg-calendar-recovery-anchor", "cid-1")
    assert worker.store.has_seen("msg-calendar-recovery-anchor")
    assert not worker.store.has_seen(original.open_message_id)
    before = worker.store.get_reply_task(task_id)
    assert before is not None and before.status == "done"

    assert worker.produce_once(recovery=True) == 1

    recovered = worker.store.get_reply_task(task_id)
    assert recovered is not None
    assert recovered.status == "pending"
    assert recovered.trigger_message_id == original.open_message_id
    assert recovered.trigger_text == revised.content
    assert recovered.execution_generation != before.execution_generation
    assert recovered.input_version == before.input_version + 1
    inputs = worker.store.list_reply_task_inputs(task_id)
    assert len(inputs) == 2
    assert inputs[0]["input_compacted"] == 1
    assert inputs[0]["trigger_text"] == ""
    assert json.loads(inputs[0]["input_provenance_json"])["trigger_text"] == {
        "sha256": hashlib.sha256(original.content.encode("utf-8")).hexdigest(),
        "bytes": len(original.content.encode("utf-8")),
    }
    assert inputs[1]["input_compacted"] == 0
    assert inputs[1]["trigger_text"] == revised.content
    assert inputs[0]["input_revision_key"] == ""
    assert inputs[1]["input_revision_key"]
    assert worker.produce_once(recovery=True) == 0


def test_single_chat_recovery_keeps_seen_non_calendar_message_deduped(
    tmp_path: Path, monkeypatch
):
    original = message(
        "原消息",
        message_id="msg-seen-revised",
        single_chat=True,
    )
    revised = original.model_copy(update={"content": "编辑后的普通消息"})
    dws = FakeDws(
        [],
        {"cid-1": [revised]},
        unread_messages={"cid-1": []},
    )
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="test")),
        monkeypatch,
    )
    worker.store.upsert_conversation("cid-1", "Friday", True)
    worker.store.mark_seen(original.open_message_id, "cid-1")

    assert worker.produce_once(recovery=True) == 0
    assert worker.store.list_reply_tasks(limit=10) == []


def test_single_chat_recovery_does_not_requeue_resolved_calendar_card(
    tmp_path: Path, monkeypatch
):
    original = message(
        "[日程] 已处理邀请\n时间：2026-09-14 10:00 - 11:00",
        message_id="msg-calendar-resolved",
        single_chat=True,
        message_type="calendar",
    )
    revised = original.model_copy(
        update={"content": "[日程] 已处理邀请\n时间：2026-09-14 15:00 - 16:00"}
    )
    dws = FakeDws(
        [],
        {"cid-1": [revised]},
        unread_messages={"cid-1": []},
    )
    dws.calendar_invites[revised.open_message_id] = DwsCalendarEvent(
        event_id="invite-resolved",
        title="已处理邀请",
        start_time="2026-09-14T15:00:00+08:00",
        end_time="2026-09-14T16:00:00+08:00",
        description="",
        organizer=original.sender_name,
        self_response_status="accepted",
        status="confirmed",
    )
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="test")),
        monkeypatch,
    )
    worker.store.upsert_conversation("cid-1", "Friday", True)
    task_id = worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=True,
        trigger_message_id=original.open_message_id,
        trigger_create_time=original.create_time,
        trigger_sender=original.sender_name,
        trigger_text=original.content,
        trigger_message_json=original.model_dump_json(),
    )
    assert task_id is not None
    claimed = worker.store.claim_reply_task(task_id)
    assert claimed is not None
    worker.store.complete_reply_task(
        task_id,
        expected_execution_generation=claimed.execution_generation,
    )
    worker.store.mark_seen(original.open_message_id, "cid-1")

    assert worker.produce_once(recovery=True) == 0
    unchanged = worker.store.get_reply_task(task_id)
    assert unchanged is not None
    assert unchanged.status == "done"
    assert unchanged.input_compacted and unchanged.trigger_text == ""
    assert json.loads(unchanged.input_provenance_json)["trigger_text"] == {
        "sha256": hashlib.sha256(original.content.encode("utf-8")).hexdigest(),
        "bytes": len(original.content.encode("utf-8")),
    }


def test_single_chat_recovery_does_not_coalesce_across_current_user_context(
    tmp_path: Path, monkeypatch
):
    seen_anchor = message("已经处理过", message_id="msg-seen-anchor", single_chat=True)
    seen_anchor.create_time = "2026-05-13 16:50:00"
    first_missed = message(
        "第一段要处理", message_id="msg-first-missed", single_chat=True
    )
    first_missed.create_time = "2026-05-13 17:10:00"
    current_user = principal_message(
        "中间我说了另一件事",
        message_id="msg-current-user-between",
        create_time="2026-05-13 17:20:00",
    )
    second_missed = message(
        "第二段也要处理", message_id="msg-second-missed", single_chat=True
    )
    second_missed.create_time = "2026-05-13 17:30:00"
    dws = FakeDws(
        [],
        {
            "cid-1": [
                second_missed,
                current_user,
                first_missed,
                seen_anchor,
            ]
        },
        unread_messages={"cid-1": []},
    )
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="test")),
        monkeypatch,
    )
    worker.store.upsert_conversation("cid-1", "吴婷", True)
    worker.store.mark_seen("msg-seen-anchor", "cid-1")

    assert worker.produce_once(recovery=True) == 2

    tasks = sorted(worker.store.list_reply_tasks(limit=10), key=lambda task: task.id)
    assert [task.trigger_message_id for task in tasks] == [
        "msg-first-missed",
        "msg-second-missed",
    ]


def test_message_only_recovery_leaves_calendar_invitation_to_calendar_scan(
    tmp_path: Path, monkeypatch
):
    seen_anchor = message("已经处理过", message_id="msg-seen-anchor", single_chat=True)
    seen_anchor.create_time = "2026-05-13 16:50:00"
    missed_message = message(
        "需要跟进这个客户问题",
        message_id="msg-missed-message",
        single_chat=True,
    )
    missed_message.create_time = "2026-05-13 17:10:00"
    current_user = principal_message(
        "收到，我晚点确认",
        message_id="msg-current-user-between",
        create_time="2026-05-13 17:20:00",
    )
    calendar_invitation = message(
        "[日程] 客户方案评审",
        message_id="msg-missed-calendar-invitation",
        single_chat=True,
        message_type="calendar",
    )
    calendar_invitation.create_time = "2026-05-13 17:30:00"
    dws = FakeDws(
        [],
        {
            "cid-1": [
                calendar_invitation,
                current_user,
                missed_message,
                seen_anchor,
            ]
        },
        unread_messages={"cid-1": []},
    )
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="test")),
        monkeypatch,
    )
    worker.store.upsert_conversation("cid-1", "吴婷", True)
    worker.store.mark_seen("msg-seen-anchor", "cid-1")

    assert worker.produce_once(recovery=True, calendar_only=False) == 1

    tasks = sorted(worker.store.list_reply_tasks(limit=10), key=lambda task: task.id)
    assert [task.trigger_message_id for task in tasks] == [
        "msg-missed-message",
    ]


def test_single_chat_empty_unread_without_seen_anchor_does_not_process_old_context(
    tmp_path: Path, monkeypatch
):
    old_message = message("这个候选人怎么样？", message_id="msg-old", single_chat=True)
    old_message.create_time = "2026-05-13 17:00:00"
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [old_message]},
        unread_messages={"cid-1": []},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该回复")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    worker.run_once()

    assert codex.calls == []
    assert final_sent(dws) == []


def test_initial_prompt_context_includes_previous_20_plus_unread_tail(
    tmp_path: Path, monkeypatch
):
    old_messages = [
        message(f"历史上下文 {index:02d}", message_id=f"old-{index:02d}")
        for index in range(25)
    ]
    for index, old_message in enumerate(old_messages):
        old_message.create_time = f"2026-05-13 17:{index:02d}:00"
    trigger = message("@Alex Chen(明哥) 这个需要你看一下", message_id="trigger-msg")
    trigger.create_time = "2026-05-13 18:00:00"
    downstream = message("我已经处理好了", message_id="downstream-msg")
    downstream.create_time = "2026-05-13 18:01:00"
    dws = FakeDws(
        [conversation()],
        {"cid-1": old_messages},
        unread_messages={"cid-1": [trigger, downstream]},
    )
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="handled"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    script_no_action(worker)
    worker.run_once()

    assert final_sent(dws) == []
    assert len(agent_runner(worker).calls) == 1
    runner = worker._test_agent_runner
    assert isinstance(runner, FakeAgentResultRunner)
    context = runner.calls[0][2]
    context_texts = [item.text for item in context.messages]
    assert "历史上下文 04" not in context_texts
    assert "历史上下文 05" in context_texts
    assert "历史上下文 24" in context_texts
    assert context.trigger_text == "@Alex Chen(明哥) 这个需要你看一下"
    assert "我已经处理好了" in context_texts


def test_resumed_prompt_context_only_includes_messages_after_last_seen(
    tmp_path: Path, monkeypatch
):
    before_seen = message("旧上下文，不应重复", message_id="old-before")
    before_seen.create_time = "2026-05-13 17:00:00"
    last_seen = message("上次已经处理到这里", message_id="old-seen")
    last_seen.create_time = "2026-05-13 17:10:00"
    after_seen = message("上次回复后的补充信息", message_id="after-seen")
    after_seen.create_time = "2026-05-13 17:20:00"
    trigger = message(
        "@Alex Chen(明哥) 结合上面的补充再看一下", message_id="trigger-msg"
    )
    trigger.create_time = "2026-05-13 18:00:00"
    dws = FakeDws(
        [conversation()],
        {"cid-1": [before_seen, last_seen, after_seen]},
        unread_messages={"cid-1": [trigger]},
    )
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="handled"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    worker.store.upsert_conversation("cid-1", title="Friday", single_chat=False)
    worker.store.upsert_conversation_runtime_session("cid-1", "codex_oauth", "session-1")
    worker.store.mark_seen("old-seen", "cid-1")

    script_no_action(worker)
    worker.run_once()

    runner = worker._test_agent_runner
    assert isinstance(runner, FakeAgentResultRunner)
    context = runner.calls[0][2]
    context_texts = [item.text for item in context.messages]
    run = worker.store.get_agent_run(1)
    assert run is not None
    assert run.codex_session_id == "worker-test-session-1"
    assert "旧上下文，不应重复" in context_texts
    assert "上次已经处理到这里" in context_texts
    assert "上次回复后的补充信息" in context_texts
    assert context.trigger_text == "@Alex Chen(明哥) 结合上面的补充再看一下"


def test_no_reply_action_does_not_send(tmp_path: Path, monkeypatch):
    trigger = message("@Alex Chen(明哥) cc一下")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.mentioned_messages = {"cid-1": [trigger]}
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="cc only"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_agent_result(
        worker,
        explicit_agent_result(ScriptOutcome.NO_ACTION, "cc only"),
    )
    store = worker.store

    worker.run_once()

    assert final_sent(dws) == []
    assert dws.sent == []
    assert store.has_seen("msg-1") is False
    attempt = store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"
    assert attempt.codex_reason == "cc only"


def test_untyped_handoff_is_failed_not_escalated_as_a_principal_decision(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 不要分身，真人看一下")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    dws.mentioned_messages = {"cid-1": [trigger]}
    codex = FakeCodex(CodexDecision(action=CodexAction.HANDOFF_TO_HUMAN))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.NEEDS_HUMAN,
            "需要本人处理。",
            code="needs_human",
            typed_decision=False,
        ),
    )
    store = worker.store

    worker.run_once()

    assert final_sent(dws) == []
    assert dws.reply_messages == []
    assert dws.created_text_emotions == [("处理中", "处理中", "")]
    assert dws.message_text_emotions == []
    assert dws.dings == []
    attempt = store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.final_reply_text == ""
    assert attempt.send_status == "failed"
    assert attempt.send_error == "invalid_needs_human_result"
    sent_reply = store.get_sent_reply("cid-1", "msg-1")
    assert sent_reply is None
    assert store.count_errors() == 0


def test_service_handoff_notification_is_not_enqueued_from_self_chat(
    tmp_path: Path, monkeypatch
):
    handoff = message(
        (
            f"{HANDOFF_NOTIFICATION_PREFIX}\n"
            "[会议群]晋升答辩 张静: @所有人 请评委填写评分\n"
            "previous split-person reply: none"
        ),
        message_id="handoff-notification",
        single_chat=True,
        sender_user_id=None,
    )
    handoff.sender_name = "磊哥"
    handoff.sender_open_dingtalk_id = "ding-robot-open-id"
    direct = conversation(single_chat=True)
    direct.title = "磊哥"
    dws = FakeDws(
        [direct],
        {"cid-1": [handoff]},
        unread_messages={"cid-1": [handoff]},
    )
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
    )

    queued = worker.produce_once()

    assert queued == 0
    assert worker.store.has_seen("handoff-notification") is True
    assert worker.store.count_reply_tasks() == 0


def test_new_principal_mention_is_processed(tmp_path: Path, monkeypatch):
    latest = message(
        "@Morgan（Morgan） @Alex Chen（明哥）请明哥看一下2026年的战略主线这样写是否合适？[图片消息]",
        message_id="msg-after-handoff",
    )
    latest.create_time = "2026-05-13 18:10:00"
    latest.sender_name = "Morgan"
    dws = FakeDws([conversation()], {"cid-1": [latest]})
    dws.conversations[0].title = "26年董事会筹备组"
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="战略主线建议这样调整")
    )
    notifications: list[dict[str, str | None]] = []
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    store = worker.store
    script_completed_result(worker, "已处理新的 principal mention。")
    store.upsert_conversation("cid-1", "26年董事会筹备组", False)
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert final_sent(dws) == []
    assert store.has_seen("msg-after-handoff") is False
    assert notifications == []
    attempt = store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"


def test_group_unread_without_principal_mention_is_ignored(tmp_path: Path, monkeypatch):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    store.upsert_conversation("cid-1", "MKT core", False)
    latest = message(
        "［文件】星尘数据B轮融资 BP_20260526.pptx-2.pptx",
        message_id="file-after-handoff",
        message_type="file",
    )
    latest.create_time = "2026-05-13 18:10:00"
    dws = FakeDws([conversation()], {"cid-1": [latest]})
    dws.conversations[0].title = "MKT core"
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    notifications: list[dict[str, str | None]] = []
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )
    worker = DingTalkAutoReplyWorker(
        store=store,
        dws=dws,
        codex=codex,
        now_provider=fixed_worker_now,
        channel_gates=fixed_channel_gates(),
    )

    worker.run_once()

    assert codex.calls == []
    assert final_sent(dws) == []
    assert store.has_seen("file-after-handoff") is False
    assert notifications == []


def test_group_unread_without_principal_mention_reads_unread_tail_but_does_not_queue(
    tmp_path: Path, monkeypatch
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    latest = message(
        "无关同步",
        message_id="msg-unmentioned",
    )
    latest.create_time = "2026-05-13 18:10:00"
    group = conversation()
    group.title = "无关群"
    group.single_chat = False
    group.unread_point = 1
    dws = FakeDws(
        [group],
        {"cid-1": [latest]},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = DingTalkAutoReplyWorker(
        store=store,
        dws=dws,
        codex=codex,
        now_provider=fixed_worker_now,
        channel_gates=fixed_channel_gates(),
    )

    worker.run_once()

    assert dws.unread_message_reads[0] == "cid-1"
    assert store.list_errors() == []
    assert codex.calls == []
    assert final_sent(dws) == []


def test_recovery_due_group_unread_without_principal_mention_reads_unread_tail_but_does_not_queue(
    tmp_path: Path, monkeypatch
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    latest = message(
        "无关同步",
        message_id="msg-unmentioned",
    )
    latest.create_time = "2026-05-13 18:10:00"
    group = conversation()
    group.title = "无关群"
    group.single_chat = False
    group.unread_point = 1
    dws = FakeDws(
        [group],
        {"cid-1": [latest]},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = DingTalkAutoReplyWorker(
        store=store,
        dws=dws,
        codex=codex,
        now_provider=fixed_worker_now,
        channel_gates=fixed_channel_gates(),
    )
    worker.produce_once(recovery=True)
    worker.consume_once()

    assert dws.unread_message_reads == ["cid-1"]
    assert store.list_errors() == []
    assert codex.calls == []
    assert final_sent(dws) == []


def test_recovery_requeues_failed_reply_once_when_new_context_arrives(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws([], {})
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    worker.store.set_current_user_id("principal-user")
    worker.store.upsert_org_user_profile(
        "another-user", "Another sender", "open-another-user", None, set()
    )
    task = worker.store.ensure_reply_task(
        conversation_id="cid-recovery-context",
        conversation_title="Recovery context",
        single_chat=False,
        trigger_message_id="msg-original",
        trigger_create_time="2026-10-13 17:00:00",
        trigger_sender="Mina",
        trigger_text="Please decide based on the current context.",
    )
    claimed = worker.store.claim_reply_task(task.id)
    assert claimed is not None
    worker.store.fail_reply_task(
        task.id,
        "audit_revision_exhausted",
        expected_execution_generation=claimed.execution_generation,
    )
    with worker.store._connect() as db:
        _update_reply_task(
            db, task.id, update_sql={"updated_at": "'2026-10-13 10:00:00'"}
        )
    conversation = DingTalkConversation(
        open_conversation_id="cid-recovery-context",
        title="Recovery context",
        single_chat=False,
        unread_point=0,
    )
    later_message = DingTalkMessage(
        open_conversation_id=conversation.open_conversation_id,
        open_message_id="msg-after-failure",
        conversation_title=conversation.title,
        single_chat=False,
        sender_name="Mina",
        raw_payload={"senderId": "principal-user"},
        create_time="2026-10-13 19:01:00",
        content="Here is the updated decision context.",
    )
    earlier_message = later_message.model_copy(
        update={
            "open_message_id": "msg-before-failure",
            "create_time": "2026-10-13 17:00:00",
        }
    )

    assert worker._requeue_failed_reply_tasks_for_new_context(
        conversation, [earlier_message]
    ) == 0

    assert worker._requeue_failed_reply_tasks_for_new_context(
        conversation, [later_message]
    ) == 0

    external_later_message = later_message.model_copy(
        update={
            "open_message_id": "msg-from-other-sender",
            "sender_user_id": None,
            "raw_payload": {"senderId": "another-user"},
        }
    )
    assert worker._requeue_failed_reply_tasks_for_new_context(
        conversation, [external_later_message]
    ) == 1
    rerun = worker.store.get_reply_task(task.id)
    assert rerun is not None and rerun.status == "pending"
    assert rerun.execution_generation != claimed.execution_generation
    assert worker._requeue_failed_reply_tasks_for_new_context(
        conversation, [external_later_message]
    ) == 0


def test_dry_run_group_unread_without_principal_mention_is_ignored(
    tmp_path: Path, monkeypatch
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    store.upsert_conversation("cid-1", "26年董事会筹备组", False)
    latest = message(
        "可以东风集团（京东云渠道）",
        message_id="msg-after-handoff",
    )
    latest.create_time = "2026-05-13 18:10:00"
    dws = FakeDws([conversation()], {"cid-1": [latest]})
    dws.conversations[0].title = "26年董事会筹备组"
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    notifications: list[dict[str, str | None]] = []
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )
    worker = DingTalkAutoReplyWorker(
        store=store,
        dws=dws,
        codex=codex,
        dry_run=True,
        now_provider=fixed_worker_now,
        channel_gates=fixed_channel_gates(),
    )

    worker.run_once()

    assert codex.calls == []
    assert final_sent(dws) == []
    assert store.has_seen("msg-after-handoff") is False
    assert notifications == []


def test_single_chat_unread_is_processed_without_mention(tmp_path: Path, monkeypatch):
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [message("这个今天能拍吗？", single_chat=True)]},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="可以，先推进")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, "已直接完成私聊请求。")

    worker.run_once()

    assert final_sent(dws) == []
    assert dws.reply_messages == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.send_status == "completed"
    assert attempt.direct_user_id == ""
    assert attempt.direct_open_dingtalk_id == ""
    assert attempt.final_reply_text == ""
    assert worker.store.get_agent_run(1).status == "completed"


def test_user_runtime_term_in_trigger_does_not_block_safe_reply(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation(single_chat=True)],
        {
            "cid-1": [
                message(
                    "明哥，你是怎么解决codex上下文压缩失败的问题的？", single_chat=True
                )
            ]
        },
    )
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="我会把长任务拆小，每一步都留清楚验收口径。",
            audit_summary="只需上下文判断。",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, "已处理关于运行时的安全回复。")

    worker.run_once()

    assert final_sent(dws) == []
    assert "codex上下文压缩失败" in agent_prompt(worker)
    assert worker.store.get_reply_attempt(1).send_status == "completed"


def test_single_chat_current_user_message_does_not_call_codex(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [principal_message("AI自动抓取，用于会议纪要整理")]},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该回复")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, "只处理首个 batch。")

    worker.run_once()

    assert codex.calls == []
    assert final_sent(dws) == []


def test_single_chat_peer_message_before_current_user_unread_is_processed(
    tmp_path: Path, monkeypatch
):
    peer = message(
        "这个会议链接需要你看一下",
        message_id="msg-peer-before-self",
        single_chat=True,
    )
    peer.create_time = "2026-05-13 18:00:00"
    own_followup = principal_message(
        "基于项目的未完成事项：请确认流程状态",
        message_id="msg-self-after-peer",
        create_time="2026-05-13 18:03:00",
    )
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [peer, own_followup]},
        unread_messages={"cid-1": [peer, own_followup]},
    )
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)

    assert worker.produce_once() == 1

    tasks = worker.store.claim_reply_tasks(limit=10)
    assert len(tasks) == 1
    assert tasks[0].trigger_message_id == "msg-peer-before-self"
    assert tasks[0].trigger_text == "这个会议链接需要你看一下"


def test_run_once_max_batches_stops_after_limit(tmp_path: Path, monkeypatch):
    conv_1 = DingTalkConversation(
        open_conversation_id="cid-1",
        title="技术部",
        single_chat=False,
        unread_point=1,
    )
    conv_2 = DingTalkConversation(
        open_conversation_id="cid-2",
        title="产品部",
        single_chat=False,
        unread_point=1,
    )
    dws = FakeDws(
        [conv_1, conv_2],
        {
            "cid-1": [message("@Alex Chen(明哥) 第一个问题", message_id="msg-1")],
            "cid-2": [message("@Alex Chen(明哥) 第二个问题", message_id="msg-2")],
        },
    )
    codex = FakeCodex(CodexDecision(action=CodexAction.SEND_REPLY, reply_text="先推进"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    script_no_action(worker)
    worker.run_once(max_batches=1)

    assert len(agent_runner(worker).calls) == 1
    assert final_sent(dws) == []
    assert worker.store.has_seen("msg-1") is False
    assert worker.store.has_seen("msg-2") is False
    assert worker.store.count_reply_tasks(status="done") == 1


def test_single_chat_same_display_name_without_current_user_id_still_calls_codex(
    tmp_path: Path, monkeypatch
):
    same_name_message = message(
        "这个事情你怎么看？",
        single_chat=True,
        sender_user_id=None,
    )
    same_name_message.sender_name = "明哥"
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [same_name_message]},
    )
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="handled"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    script_no_action(worker)
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert final_sent(dws) == []


def test_message_before_current_user_reply_does_not_call_codex(
    tmp_path: Path, monkeypatch
):
    requester = message(
        "@Alex Chen(明哥) push了",
        message_id="msg-before-self",
    )
    requester.create_time = "2026-05-13 08:45:50"
    manual_reply = principal_message(
        "@孙伟(孙伟) 我merge了",
        message_id="msg-self-after",
        create_time="2026-05-13 11:00:03",
    )
    dws = FakeDws(
        [conversation()],
        {"cid-1": [requester, manual_reply]},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该回复")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, "已处理可读取的会话。")

    worker.run_once()

    assert codex.calls == []
    assert final_sent(dws) == []


def test_message_after_current_user_reply_still_calls_codex(
    tmp_path: Path, monkeypatch
):
    manual_reply = principal_message(
        "这个ACL表@张晓民(Xiaomin张晓民) 看一下",
        message_id="msg-self-before",
        create_time="2026-05-13 15:15:14",
    )
    requester = message(
        "@Alex Chen(明哥) 我和孙伟聊下",
        message_id="msg-after-self",
    )
    requester.create_time = "2026-05-13 15:16:49"
    dws = FakeDws(
        [conversation()],
        {"cid-1": [manual_reply, requester]},
    )
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="handled"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    script_no_action(worker)
    worker.run_once()

    assert len(agent_runner(worker).calls) == 1
    assert "@Alex Chen(明哥) 我和孙伟聊下" in agent_prompt(worker)
    runner = worker._test_agent_runner
    assert isinstance(runner, FakeAgentResultRunner)
    context = runner.calls[0][2]
    assert context.trigger_text == "@Alex Chen(明哥) 我和孙伟聊下"
    assert "这个ACL表@张晓民(Xiaomin张晓民) 看一下" in [
        item.text for item in context.messages
    ]


def test_read_failure_records_error_and_continues_next_conversation(
    tmp_path: Path, monkeypatch
):
    bad_conversation = DingTalkConversation(
        open_conversation_id="cid-bad",
        title="bad",
        single_chat=False,
        unread_point=1,
    )
    good_conversation = DingTalkConversation(
        open_conversation_id="cid-good",
        title="good",
        single_chat=False,
        unread_point=1,
    )
    good_message = message(
        "@Alex Chen(明哥) 这个怎么处理？",
        message_id="msg-good",
    )
    good_message.open_conversation_id = "cid-good"
    dws = FakeDws(
        [bad_conversation, good_conversation],
        {"cid-good": [good_message]},
        read_errors={"cid-bad": RuntimeError("forbidden request")},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="先按A方案走")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)

    script_no_action(worker)
    worker.run_once()

    assert final_sent(dws) == []
    assert len(agent_runner(worker).calls) == 1
    assert agent_runner(worker).calls[0][2].conversation_id == "cid-good"


def test_group_mention_from_unread_conversation_is_processed_when_unread_tail_misses_it(
    tmp_path: Path, monkeypatch
):
    unread_tail = message("后续同步进展", message_id="msg-tail")
    unread_tail.create_time = "2026-05-25 17:53:12"
    missed_mention = message(
        "@Alex Chen(明哥) 要不现在对一下",
        message_id="msg-mentioned",
    )
    missed_mention.create_time = "2026-05-25 16:20:14"
    conv = conversation()
    conv.unread_point = 6
    dws = FakeDws(
        [conv],
        {"cid-1": [unread_tail]},
        unread_messages={"cid-1": [unread_tail]},
    )
    dws.mentioned_messages = {"cid-1": [missed_mention]}
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="现在可以对")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    script_no_action(worker)
    worker.run_once()

    attempts = reply_action_snapshot(worker.store)[:10]
    assert len(agent_runner(worker).calls) == 1
    assert attempts[0].trigger_message_id == "msg-mentioned"
    assert attempts[0].send_status == "skipped"


def test_group_agent_name_mention_from_search_is_processed_when_mentions_miss_it(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("CEO_AGENT_NAMES", "磊哥")
    agent_mention = message(
        "@磊哥 要不现在对一下",
        message_id="msg-agent-mentioned",
    )
    agent_mention.create_time = "2026-05-25 16:20:14"
    dws = FakeDws([], {})
    dws.mentioned_messages = {}
    dws.broadcast_messages = {"cid-1": [agent_mention]}
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="现在可以对")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    script_no_action(worker)
    worker.run_once()

    attempts = reply_action_snapshot(worker.store)[:10]
    assert len(agent_runner(worker).calls) == 1
    assert attempts[0].trigger_message_id == "msg-agent-mentioned"
    assert attempts[0].send_status == "skipped"


def test_group_mention_from_unread_payload_is_processed_when_mention_lookup_misses_it(
    tmp_path: Path, monkeypatch
):
    unread_mention = message(
        "@Alex Chen(明哥) 官网反馈这条帮忙看一下",
        message_id="msg-unread-mention",
    )
    unread_mention.create_time = "2026-05-25 17:53:12"
    conv = conversation()
    conv.unread_point = 4
    dws = FakeDws(
        [conv],
        {"cid-1": [unread_mention]},
        unread_messages={"cid-1": [unread_mention]},
    )
    dws.mentioned_messages = {}
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="这条我看一下")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    script_no_action(worker)
    worker.run_once()

    attempts = reply_action_snapshot(worker.store)[:10]
    assert dws.unread_message_reads[0] == "cid-1"
    assert len(agent_runner(worker).calls) == 1
    assert attempts[0].trigger_message_id == "msg-unread-mention"
    assert attempts[0].send_status == "skipped"


def test_produce_once_triggers_only_latest_consecutive_group_mention_from_same_sender(
    tmp_path: Path, monkeypatch
):
    first = message(
        "@Alex Chen(明哥) 先看第一点",
        message_id="msg-mentioned-1",
    )
    first.create_time = "2026-05-28 13:21:54"
    second = message(
        "@曹宇航(Yuhang Cao) @Alex Chen(明哥) 再看第二点",
        message_id="msg-mentioned-2",
    )
    second.create_time = "2026-05-28 13:24:02"
    third = message(
        "@Alex Chen(明哥) @曹宇航(Yuhang Cao) 最后总结一下",
        message_id="msg-mentioned-3",
    )
    third.create_time = "2026-05-28 13:27:41"
    dws = FakeDws(
        [conversation()],
        {"cid-1": [first, second, third]},
        unread_messages={"cid-1": [first, second, third]},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    queued = worker.produce_once()

    tasks = worker.store.claim_reply_tasks(limit=10)
    assert queued == 1
    assert len(tasks) == 1
    assert tasks[0].trigger_message_id == "msg-mentioned-3"
    assert tasks[0].trigger_text == "@Alex Chen(明哥) @曹宇航(Yuhang Cao) 最后总结一下"
    assert codex.calls == []


def test_produce_once_triggers_only_latest_single_chat_message(
    tmp_path: Path, monkeypatch
):
    first = message("先看第一点", message_id="msg-single-1", single_chat=True)
    first.create_time = "2026-05-28 13:21:54"
    second = message("再看第二点", message_id="msg-single-2", single_chat=True)
    second.create_time = "2026-05-28 13:24:02"
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [first, second]},
        unread_messages={"cid-1": [first, second]},
    )
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)

    queued = worker.produce_once()

    tasks = worker.store.claim_reply_tasks(limit=10)
    assert queued == 1
    assert len(tasks) == 1
    assert tasks[0].trigger_message_id == "msg-single-2"
    assert tasks[0].trigger_text == "再看第二点"


def test_produce_once_replaces_pending_single_chat_task_with_latest_message(
    tmp_path: Path, monkeypatch
):
    first = message("先看第一点", message_id="msg-single-1", single_chat=True)
    first.create_time = "2026-05-28 13:21:54"
    second = message("再看第二点", message_id="msg-single-2", single_chat=True)
    second.create_time = "2026-05-28 13:24:02"
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [first]},
        unread_messages={"cid-1": [first]},
    )
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex([]),
        monkeypatch,
        fast_path_unread_backoff=timedelta(minutes=5),
    )

    assert worker.produce_once() == 1

    dws.messages = {"cid-1": [first, second]}
    dws.unread_messages = {"cid-1": [first, second]}
    assert worker.produce_once() == 1

    tasks = worker.store.list_reply_tasks(statuses=("pending",), limit=10)
    assert len(tasks) == 1
    assert tasks[0].trigger_message_id == "msg-single-2"
    assert tasks[0].trigger_text == "再看第二点"


def test_produce_once_triggers_only_latest_group_thread_reply(
    tmp_path: Path, monkeypatch
):
    first_thread_reply = message(
        "@Alex Chen(明哥) 这个 thread 先看第一点",
        message_id="msg-thread-1",
        quoted_content="同一个 thread",
        sender_user_id="sender-user-1",
    )
    first_thread_reply.create_time = "2026-05-28 13:21:54"
    other_topic = message(
        "@Alex Chen(明哥) 另一个话题",
        message_id="msg-other-topic",
        sender_user_id="sender-user-2",
    )
    other_topic.create_time = "2026-05-28 13:22:54"
    latest_thread_reply = message(
        "@Alex Chen(明哥) 这个 thread 最后看这里",
        message_id="msg-thread-2",
        quoted_content="同一个 thread",
        sender_user_id="sender-user-3",
    )
    latest_thread_reply.create_time = "2026-05-28 13:24:02"
    dws = FakeDws(
        [conversation()],
        {"cid-1": [first_thread_reply, other_topic, latest_thread_reply]},
        unread_messages={
            "cid-1": [first_thread_reply, other_topic, latest_thread_reply]
        },
    )
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)

    queued = worker.produce_once()

    tasks = sorted(
        worker.store.claim_reply_tasks(limit=10),
        key=lambda task: task.trigger_create_time,
    )
    assert queued == 2
    assert [task.trigger_message_id for task in tasks] == [
        "msg-other-topic",
        "msg-thread-2",
    ]
    assert tasks[1].trigger_text == "@Alex Chen(明哥) 这个 thread 最后看这里"


def test_single_chat_oa_card_followup_triggers_followup_only(
    tmp_path: Path, monkeypatch
):
    oa_card = message(
        "Roy Han's 招聘需求申请\n"
        "申请人: Roy Han\n"
        "招聘岗位: 大模型数据项目实习生\n"
        "[dingtalk://dingtalkclient/action/open_platform_link?"
        "pcLink=https%3A%2F%2Faflow.dingtalk.com%2Fdingtalk%2Fpc%2Fquery"
        "%3FprocInstId%3Dproc-1%26taskId%3Dtask-1%26swfrom%3Doa"
        "%26dinghash%3Dapproval](dingtalk://dingtalkclient/action/open_platform_link)",
        message_id="msg-oa-card",
        single_chat=True,
    )
    oa_card.create_time = "2026-06-08 18:36:39"
    followup = message(
        "磊哥请你的分身审核一遍，并判断这个需求是否必要，以及是否有其他建议",
        message_id="msg-followup",
        single_chat=True,
    )
    followup.create_time = "2026-06-08 18:36:57"
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [oa_card, followup]},
        unread_messages={"cid-1": [oa_card, followup]},
    )
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)

    queued = worker.produce_once()

    tasks = worker.store.claim_reply_tasks(limit=10)
    assert queued == 1
    assert len(tasks) == 1
    assert tasks[0].trigger_message_id == "msg-followup"
    assert (
        tasks[0].trigger_text
        == "磊哥请你的分身审核一遍，并判断这个需求是否必要，以及是否有其他建议"
    )
    merged = DingTalkMessage.model_validate_json(tasks[0].trigger_message_json)
    assert merged.open_message_id == "msg-followup"


def test_fast_path_followup_does_not_inherit_oa_target_from_recent_context(
    tmp_path: Path, monkeypatch
):
    oa_card = message(
        "贾金鹏提交的项目立项全流程（第一曲线）\n"
        "项目经理: 贾金鹏\n"
        "销售经理: 曹宇航\n"
        "[dingtalk://dingtalkclient/action/open_platform_link?"
        "pcLink=https%3A%2F%2Faflow.dingtalk.com%2Fdingtalk%2Fpc%2Fquery"
        "%2Fpchomepage.htm%3FprocInstId%3Dproc-1%26taskId%3Dtask-1"
        "%26swfrom%3Doa%26dinghash%3Dapproval]"
        "(dingtalk://dingtalkclient/action/open_platform_link)",
        message_id="msg-oa-card",
        single_chat=True,
    )
    oa_card.create_time = "2026-05-13 17:59:00"
    followup = message(
        "这个是审批链接，您看下有问题吗",
        message_id="msg-followup",
        single_chat=True,
    )
    followup.create_time = "2026-05-13 18:00:00"
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [oa_card, followup]},
        unread_messages={"cid-1": [followup]},
    )
    worker = make_worker(
        tmp_path,
        dws,
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="missing route")),
        monkeypatch,
    )

    assert worker.produce_once() == 1
    task = worker.store.list_reply_tasks(statuses=("pending",), limit=1)[0]
    assert "coalesced_message_ids" not in task.trigger_message_json
    dws.conversations = []
    script_no_action(worker)
    assert worker.consume_once() == 1
    runner = worker._test_agent_runner
    assert isinstance(runner, FakeAgentResultRunner)
    assert all(item.kind != "dingtalk_oa" for item in runner.calls[0][2].materials)
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "skipped"
    assert worker.store.count_reply_tasks(status="done") == 1


def test_mark_seen_tracks_all_latest_trigger_message_ids(tmp_path: Path, monkeypatch):
    first = message("@Alex Chen(明哥) 先看第一点", message_id="msg-mentioned-1")
    second = message("@Alex Chen(明哥) 再看第二点", message_id="msg-mentioned-2")
    third = message("@Alex Chen(明哥) 最后总结一下", message_id="msg-mentioned-3")
    dws = FakeDws([conversation()], {"cid-1": [first, second, third]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.NO_REPLY, reason="no action needed")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    trigger = DingTalkAutoReplyWorker._latest_trigger_message([first, second, third])

    worker._mark_seen([trigger])

    assert worker.store.has_seen("msg-mentioned-1") is True
    assert worker.store.has_seen("msg-mentioned-2") is True
    assert worker.store.has_seen("msg-mentioned-3") is True


def test_latest_trigger_message_uses_input_order_for_equal_timestamps():
    older = message("first", message_id="msg-older", single_chat=True)
    newer = message("second", message_id="msg-newer", single_chat=True)
    older.create_time = newer.create_time = "2026-05-13 20:26:00"

    trigger = DingTalkAutoReplyWorker._latest_trigger_message([older, newer])

    assert trigger.open_message_id == "msg-newer"
    assert trigger.raw_payload["coalesced_message_ids"] == [
        "msg-older",
        "msg-newer",
    ]


def test_group_all_mention_from_unread_conversation_is_processed(
    tmp_path: Path, monkeypatch
):
    all_mention = message("@所有人 今天需要同步一下项目风险", message_id="msg-all")
    all_mention.create_time = "2026-05-25 17:53:12"
    dws = FakeDws(
        [conversation()],
        {"cid-1": [all_mention]},
        unread_messages={"cid-1": [all_mention]},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="我看一下风险点")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    script_no_action(worker)
    worker.run_once()

    attempts = reply_action_snapshot(worker.store)[:10]
    assert len(agent_runner(worker).calls) == 1
    assert attempts[0].trigger_message_id == "msg-all"
    assert attempts[0].send_status == "skipped"


def test_group_all_mention_is_case_insensitive_for_ascii_alias(
    tmp_path: Path, monkeypatch
):
    all_mention = message("@All 请大家看一下官网更新内容", message_id="msg-all-case")
    all_mention.create_time = "2026-05-28 04:04:53"
    dws = FakeDws(
        [conversation()],
        {"cid-1": [all_mention]},
        unread_messages={"cid-1": [all_mention]},
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="我看一下")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    script_no_action(worker)
    worker.run_once()

    attempts = reply_action_snapshot(worker.store)[:10]
    assert len(agent_runner(worker).calls) == 1
    assert attempts[0].trigger_message_id == "msg-all-case"
    assert attempts[0].send_status == "skipped"


def test_group_mention_from_read_conversation_is_processed_from_mentions(
    tmp_path: Path, monkeypatch
):
    mentioned = message(
        "@Alex Chen(明哥) 明哥，你的数字分身在你睡着的时候还会运作吗？",
        message_id="msg-mkt-mention",
    )
    mentioned.open_conversation_id = "cid-mkt"
    mentioned.conversation_title = "MKT core"
    mentioned.create_time = "2026-05-25 19:21:56"
    dws = FakeDws(
        [],
        {"cid-mkt": [mentioned]},
        unread_messages={"cid-mkt": []},
    )
    dws.mentioned_messages = {"cid-mkt": [mentioned]}
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY, reply_text="会，但只处理需要回复的消息"
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    script_no_action(worker)
    worker.run_once()

    attempts = reply_action_snapshot(worker.store)[:10]
    assert len(agent_runner(worker).calls) == 1
    assert attempts[0].conversation_title == "MKT core"
    assert attempts[0].trigger_message_id == "msg-mkt-mention"
    assert attempts[0].send_status == "skipped"


def test_group_all_mention_from_read_conversation_is_processed_from_broadcast_search(
    tmp_path: Path, monkeypatch
):
    broadcast = message(
        "@All 新的官网更新一共16页，请大家打开每一个html文档",
        message_id="msg-website-all",
    )
    broadcast.open_conversation_id = "cid-website"
    broadcast.conversation_title = "官网迭代群"
    broadcast.create_time = "2026-05-28 04:04:53"
    dws = FakeDws(
        [],
        {"cid-website": [broadcast]},
        unread_messages={"cid-website": []},
    )
    dws.broadcast_messages = {"cid-website": [broadcast]}
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="我看一下官网内容")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    script_no_action(worker)
    worker.run_once()

    attempts = reply_action_snapshot(worker.store)[:10]
    assert len(agent_runner(worker).calls) == 1
    assert attempts[0].conversation_title == "官网迭代群"
    assert attempts[0].trigger_message_id == "msg-website-all"
    assert attempts[0].send_status == "skipped"


def test_current_user_all_mention_is_filtered_from_broadcast_search(
    tmp_path: Path, monkeypatch
):
    broadcast = message(
        "@所有人 我已经更新完了",
        message_id="msg-self-all",
        sender_user_id="principal-user-1",
    )
    broadcast.open_conversation_id = "cid-website"
    broadcast.conversation_title = "官网迭代群"
    broadcast.create_time = "2026-05-28 04:04:53"
    dws = FakeDws(
        [],
        {"cid-website": [broadcast]},
        unread_messages={"cid-website": []},
    )
    dws.broadcast_messages = {"cid-website": [broadcast]}
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    assert worker._broadcast_messages_by_conversation() == {}


def test_broadcast_filter_does_not_resolve_sender_without_stable_identity(
    tmp_path: Path, monkeypatch
):
    broadcast = message(
        "@所有人 系统通知",
        message_id="msg-system-all",
    )
    broadcast.sender_name = "数据小蜜"
    broadcast.sender_user_id = None
    broadcast.sender_open_dingtalk_id = None
    broadcast.open_conversation_id = "cid-website"
    broadcast.conversation_title = "官网迭代群"
    dws = FakeDws([], {"cid-website": [broadcast]})
    dws.broadcast_messages = {"cid-website": [broadcast]}
    codex = FakeCodex(CodexDecision(action=CodexAction.NO_REPLY, reason="not relevant"))
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    assert worker._broadcast_messages_by_conversation() == {"cid-website": [broadcast]}
    assert dws.current_user_checks == []


def test_read_group_mention_is_skipped_when_later_current_user_text_replied(
    tmp_path: Path, monkeypatch
):
    mentioned = message(
        "@Alex Chen(明哥) 明哥，你的数字分身在你睡着的时候还会运作吗？",
        message_id="msg-mkt-mention",
    )
    mentioned.open_conversation_id = "cid-mkt"
    mentioned.conversation_title = "MKT core"
    mentioned.create_time = "2026-05-25 19:21:56"
    manual_reply = principal_message(
        "会的，晚上也会处理需要回复的消息",
        message_id="msg-principal-text",
        create_time="2026-05-25 19:24:00",
    )
    manual_reply.open_conversation_id = "cid-mkt"
    manual_reply.conversation_title = "MKT core"

    class ContextAwareFakeDws(FakeDws):
        def read_recent_messages(self, conversation: DingTalkConversation):
            if conversation.open_conversation_id == "cid-mkt":
                if conversation.last_message_create_at is None:
                    return [manual_reply, mentioned]
                return [mentioned]
            return super().read_recent_messages(conversation)

    dws = ContextAwareFakeDws(
        [],
        {"cid-mkt": [manual_reply, mentioned]},
        unread_messages={"cid-mkt": []},
    )
    dws.mentioned_messages = {"cid-mkt": [mentioned]}
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    worker.produce_once(recovery=True)
    worker.consume_once()

    assert codex.calls == []
    assert reply_action_snapshot(worker.store)[:10] == []


def test_read_group_mention_after_seen_message_is_processed_from_mentions(
    tmp_path: Path, monkeypatch
):
    handled = message(
        "@Alex Chen(明哥) 客户问 Hyperion 怎么讲？",
        message_id="msg-handled",
    )
    handled.open_conversation_id = "cid-hyperion"
    handled.conversation_title = "奔驰北美-Hyperion需求"
    handled.create_time = "2026-05-29 14:19:12"
    bot_reply = principal_message(
        "不能讲成 persona 报告，要讲成 marketing 决策盲区。",
        message_id="msg-bot-reply",
        create_time="2026-05-29 14:32:48",
    )
    bot_reply.open_conversation_id = "cid-hyperion"
    bot_reply.conversation_title = "奔驰北美-Hyperion需求"
    follow_up = message(
        "@Alex Chen(明哥) 这个好。@何耘光(Jack He(Yunguang He)) 我喜欢明哥分身的答案，更抓客户胃口",
        message_id="msg-follow-up",
    )
    follow_up.open_conversation_id = "cid-hyperion"
    follow_up.conversation_title = "奔驰北美-Hyperion需求"
    follow_up.create_time = "2026-05-29 14:35:51"
    conversation_record = conversation()
    conversation_record.open_conversation_id = "cid-hyperion"
    conversation_record.title = "奔驰北美-Hyperion需求"
    conversation_record.unread_point = 0

    dws = FakeDws(
        [],
        {"cid-hyperion": [handled, bot_reply, follow_up]},
        unread_messages={"cid-hyperion": []},
    )
    dws.mentioned_messages = {"cid-hyperion": [follow_up]}
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)
    worker.store.upsert_conversation("cid-hyperion", "奔驰北美-Hyperion需求", False)
    worker.store.mark_seen("msg-handled", "cid-hyperion")

    queued = worker.produce_once(recovery=True)

    tasks = worker.store.claim_reply_tasks(limit=10)
    assert queued == 1
    assert len(tasks) == 1
    assert tasks[0].trigger_message_id == "msg-follow-up"
    assert "我喜欢明哥分身的答案" in tasks[0].trigger_text
    assert dws.recent_message_reads == ["cid-hyperion"]


def test_own_group_reply_does_not_hide_an_unanswered_group_mention(
    tmp_path: Path, monkeypatch
):
    """The service's own reply must not read as the user having spoken last.

    A group reply is delivered under the user's identity, so counting it as the
    user's latest message would cut off the mention it was still owed.
    """
    handled = message(
        "@Alex Chen(明哥) 和我迭代一下材料",
        message_id="msg-handled",
    )
    handled.open_conversation_id = "cid-iter"
    handled.conversation_title = "迭代群"
    handled.create_time = "2026-05-29 21:53:36"
    missed = message(
        "@Alex Chen(明哥) 这个分身能读群历史和群文件吗？",
        message_id="msg-missed",
    )
    missed.open_conversation_id = "cid-iter"
    missed.conversation_title = "迭代群"
    missed.create_time = "2026-05-29 21:55:10"
    delivery = dict(
        channel="dingtalk",
        delivery_key="agent-message:cid-iter:msg-handled",
        body="可以，别先把我屏蔽了。",
        original_text="@Alex Chen(明哥) 和我迭代一下材料",
        feedback_base_url="",
    )
    auto_reply = principal_message(
        compose_outbound_postfix(**delivery).final_body,
        message_id="msg-auto-reply",
        create_time="2026-05-29 21:55:41",
    )
    auto_reply.open_conversation_id = "cid-iter"
    auto_reply.conversation_title = "迭代群"
    conversation_record = conversation()
    conversation_record.open_conversation_id = "cid-iter"
    conversation_record.title = "迭代群"
    conversation_record.unread_point = 0

    dws = FakeDws(
        [],
        {"cid-iter": [handled, missed, auto_reply]},
        unread_messages={"cid-iter": []},
    )
    dws.mentioned_messages = {"cid-iter": [missed]}
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="不应该调用")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)
    worker.store.prepare_outbound_postfix(**delivery)
    worker.store.upsert_conversation("cid-iter", "迭代群", False)
    worker.store.mark_seen("msg-handled", "cid-iter")

    queued = worker.produce_once(recovery=True)

    tasks = worker.store.claim_reply_tasks(limit=10)
    assert queued == 1
    assert len(tasks) == 1
    assert tasks[0].trigger_message_id == "msg-missed"
    assert "能读群历史和群文件吗" in tasks[0].trigger_text
    assert dws.recent_message_reads == ["cid-iter"]


def test_group_mentions_are_processed_by_message_time_not_fetch_order(
    tmp_path: Path, monkeypatch
):
    older_mention = message(
        "@Alex Chen(明哥) 怎么规避客户拿给别的 vendor 比价？",
        message_id="msg-older-mention",
    )
    older_mention.create_time = "2026-05-26 07:54:36"
    newer_mention = message(
        "@Alex Chen(明哥) 明哥请审一下这个文档，给一下意见",
        message_id="msg-newer-mention",
    )
    newer_mention.create_time = "2026-05-26 08:34:57"
    latest_file = message("[文件] 新版文档.docx", message_id="msg-latest-file")
    latest_file.create_time = "2026-05-26 08:57:46"
    dws = FakeDws(
        [conversation()],
        {
            "cid-1": [
                latest_file,
                newer_mention,
                older_mention,
            ]
        },
        unread_messages={"cid-1": [latest_file]},
    )
    dws.mentioned_messages = {
        "cid-1": [
            older_mention,
            newer_mention,
        ]
    }
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="我看一下")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    script_no_action(worker)
    worker.run_once()

    attempts = reply_action_snapshot(worker.store)[:10]
    assert len(agent_runner(worker).calls) == 1
    assert len(attempts) == 1
    assert attempts[0].trigger_message_id == "msg-newer-mention"
    assert attempts[0].trigger_text == ""
    provenance = json.loads(attempts[0].trigger_text_provenance_json)
    assert {key: provenance[key] for key in ("sha256", "bytes")} == {
        "sha256": hashlib.sha256(newer_mention.content.encode("utf-8")).hexdigest(),
        "bytes": len(newer_mention.content.encode("utf-8")),
    }
    settled_task = worker.store.get_reply_task(provenance["reply_task_id"])
    assert settled_task is not None
    assert settled_task.trigger_message_id == newer_mention.open_message_id
    assert provenance["matching_input_id"] in {
        item["id"] for item in worker.store.list_reply_task_inputs(settled_task.id)
    }


def test_current_user_file_does_not_hide_unanswered_group_mention(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "@Alex Chen(明哥) 明哥，你的数字分身在你睡着的时候还会运作吗？",
        message_id="msg-trigger",
    )
    trigger.create_time = "2026-05-25 19:21:56"
    self_file = principal_message(
        "[文件] 北京星尘_B轮融资BP_图片版_19页.pdf",
        message_id="msg-self-file",
        create_time="2026-05-26 03:49:28",
    )
    dws = FakeDws(
        [conversation()],
        {"cid-1": [self_file, trigger]},
        unread_messages={"cid-1": [self_file]},
    )
    dws.mentioned_messages = {"cid-1": [trigger]}
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY, reply_text="会，但只处理需要回复的消息"
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    script_no_action(worker)
    worker.run_once()

    attempts = reply_action_snapshot(worker.store)[:10]
    assert len(agent_runner(worker).calls) == 1
    assert attempts[0].trigger_message_id == "msg-trigger"


def test_processing_ack_does_not_hide_unanswered_group_mention(
    tmp_path: Path, monkeypatch
):
    trigger = message(
        "@Alex Chen(明哥) 明哥请审一下这个文档，给一下意见",
        message_id="msg-trigger",
    )
    trigger.create_time = "2026-05-26 08:34:57"
    ack = principal_message(
        PROCESSING_ACK,
        message_id="msg-processing-ack",
        create_time="2026-05-26 09:05:36",
    )
    dws = FakeDws(
        [conversation()],
        {"cid-1": [ack, trigger]},
        unread_messages={"cid-1": [ack]},
    )
    dws.mentioned_messages = {"cid-1": [trigger]}
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="我看一下")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch, dry_run=True)

    script_no_action(worker)
    worker.run_once()

    prompt = agent_prompt(worker)
    attempts = reply_action_snapshot(worker.store)[:10]
    assert attempts[0].trigger_message_id == "msg-trigger"
    assert PROCESSING_ACK not in prompt
    assert "请审一下这个文档" in prompt


def test_untyped_personnel_subject_gap_is_failed_not_escalated(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [message("这个人后续怎么处理？", single_chat=True)]},
    )
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.HANDOFF_TO_HUMAN,
            reason="missing personnel subject",
            sensitivity_kind=SensitivityKind.INTERNAL_PERSONNEL,
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.NEEDS_HUMAN,
            "missing personnel subject",
            code="needs_human",
            typed_decision=False,
        ),
    )

    worker.run_once()

    assert final_sent(dws) == []
    attempts = reply_action_snapshot(worker.store)[:10]
    assert attempts[0].action == "agent_run"
    assert attempts[0].send_status == "failed"
    assert attempts[0].send_error == "invalid_needs_human_result"
    assert attempts[0].codex_reason == "missing personnel subject"
    assert attempts[0].final_reply_text == ""
    assert attempts[0].draft_reply_text == ""


def test_internal_personnel_question_allows_private_self_subject(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [message("我转正怎么看？", single_chat=True)]},
    )
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="你这次转正材料看起来可以，但后续要补齐闭环。",
            sensitivity_kind=SensitivityKind.INTERNAL_PERSONNEL,
            personnel_subject_user_id="sender-user-1",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, "Agent verified the requester is the subject.")

    worker.run_once()

    assert final_sent(dws) == []
    assert "我转正怎么看" in agent_prompt(worker)


def test_internal_personnel_question_allows_private_hr_requester(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [message("张三绩效怎么定？", single_chat=True)]},
    )
    dws.hr_users.add("sender-user-1")
    dws.manager_chains["subject-user-1"] = ["sender-user-1"]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="先按事实反馈",
            sensitivity_kind=SensitivityKind.INTERNAL_PERSONNEL,
            personnel_subject_user_id="subject-user-1",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, "Agent handled the HR personnel request.")

    worker.run_once()

    assert final_sent(dws) == []
    assert dws.manager_chain_calls == []


def test_internal_personnel_question_does_not_auto_allow_manager(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [message("张三绩效怎么定？", single_chat=True)]},
    )
    dws.user_profiles["subject-user-1"] = DwsUserProfile(
        user_id="subject-user-1",
        name="张三",
        department_ids={"dept-1"},
    )
    dws.manager_chains["subject-user-1"] = ["sender-user-1"]
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="这个涉及其他人的人事信息，我不能直接回答。",
            sensitivity_kind=SensitivityKind.INTERNAL_PERSONNEL,
            personnel_subject_user_id="subject-user-1",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, "Agent refused disclosure after live checks.")

    worker.run_once()

    assert final_sent(dws) == []
    assert dws.user_profile_calls == []


def test_internal_personnel_question_refuses_unrelated_requester(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [message("张三绩效怎么定？", single_chat=True)]},
    )
    dws.user_profiles["subject-user-1"] = DwsUserProfile(
        user_id="subject-user-1",
        name="张三",
        department_ids={"dept-1"},
    )
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="这个涉及其他人的人事信息，我不能直接回答。",
            sensitivity_kind=SensitivityKind.INTERNAL_PERSONNEL,
            personnel_subject_user_id="subject-user-1",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(
        worker, "Agent refused disclosure to an unrelated requester."
    )

    worker.run_once()

    assert final_sent(dws) == []
    assert dws.user_profile_calls == []


def test_internal_personnel_question_allows_agent_reply_in_group(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation(single_chat=False)],
        {"cid-1": [message("@Alex Chen(明哥) 我绩效怎么定？", single_chat=False)]},
    )
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="你这次可以按高绩效处理",
            sensitivity_kind=SensitivityKind.INTERNAL_PERSONNEL,
            personnel_subject_user_id="sender-user-1",
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, "Agent handled a group personnel request.")

    worker.run_once()

    assert final_sent(dws) == []
    assert "我绩效怎么定" in agent_prompt(worker)


def test_candidate_question_missing_context_uses_agent_clarifying_question(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [message("这个候选人怎么样？", single_chat=True)]},
    )
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.ASK_CLARIFYING_QUESTION,
            reply_text="我这边没找到这个候选人的面试记录和岗位信息，你把简历或面试听记发我一下。",
            sensitivity_kind=SensitivityKind.EXTERNAL_CANDIDATE,
            candidate_context_known=False,
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, "Agent asked for the genuinely missing evidence.")

    worker.run_once()

    assert final_sent(dws) == []
    assert "这个候选人怎么样" in agent_prompt(worker)


def test_candidate_question_allows_related_department_requester(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [message("这个候选人怎么样？", single_chat=True)]},
    )
    dws.user_departments["sender-user-1"] = {"dept-sales"}
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="可以推进",
            sensitivity_kind=SensitivityKind.EXTERNAL_CANDIDATE,
            candidate_context_known=True,
            candidate_department_ids=["dept-sales"],
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, "Agent handled the candidate request.")

    worker.run_once()

    assert final_sent(dws) == []
    assert dws.user_department_calls == []


def test_candidate_question_refuses_unrelated_department_requester(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [message("这个候选人怎么样？", single_chat=True)]},
    )
    dws.user_departments["sender-user-1"] = {"dept-product"}
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="这个候选人信息只回答相关部门的人。",
            sensitivity_kind=SensitivityKind.EXTERNAL_CANDIDATE,
            candidate_context_known=True,
            candidate_department_ids=["dept-sales"],
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, "Agent refused candidate disclosure.")

    worker.run_once()

    assert final_sent(dws) == []
    assert dws.user_department_calls == []


def test_candidate_question_allows_group_reply_without_sender_department_check(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation(single_chat=False)],
        {"cid-1": [message("@Alex Chen(明哥) 这个候选人怎么样？", single_chat=False)]},
    )
    dws.user_departments["sender-user-1"] = {"dept-product"}
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="可以推进",
            sensitivity_kind=SensitivityKind.EXTERNAL_CANDIDATE,
            candidate_context_known=True,
            candidate_department_ids=["dept-sales"],
        )
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    script_completed_result(worker, "Agent handled the group candidate request.")

    worker.run_once()

    assert final_sent(dws) == []
    assert dws.user_department_calls == []


def test_permission_lookup_failure_records_error_and_does_not_send(
    tmp_path: Path, monkeypatch
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    monkeypatch.setattr("app.worker.send_macos_notification", lambda **_: None)
    dws = FakeDws(
        [conversation(single_chat=True)],
        {"cid-1": [message("张三绩效怎么定？", single_chat=True, sender_user_id=None)]},
    )
    codex = FakeCodex(
        CodexDecision(
            action=CodexAction.SEND_REPLY,
            reply_text="先按事实反馈",
            sensitivity_kind=SensitivityKind.INTERNAL_PERSONNEL,
            personnel_subject_user_id="subject-user-1",
        )
    )
    worker = DingTalkAutoReplyWorker(
        store=store,
        dws=dws,
        codex=codex,
        now_provider=fixed_worker_now,
        channel_gates=fixed_channel_gates(),
    )

    worker.run_once()

    assert final_sent(dws) == []
    assert store.count_errors() == 1
    assert store.has_seen("msg-1") is False


def test_dry_run_does_not_mutate_terminal_state(tmp_path: Path, monkeypatch):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    monkeypatch.setattr("app.worker.send_macos_notification", lambda **_: None)
    dws = FakeDws(
        [conversation()], {"cid-1": [message("@Alex Chen(明哥) 这个怎么处理？")]}
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="先按A方案走")
    )
    worker = DingTalkAutoReplyWorker(
        store=store,
        dws=dws,
        codex=codex,
        dry_run=True,
        now_provider=fixed_worker_now,
        channel_gates=fixed_channel_gates(),
    )

    worker.run_once()

    assert final_sent(dws) == []
    assert store.has_seen("msg-1") is False
    assert store.count_sent_replies() == 0


def test_send_failure_records_error_and_does_not_mark_seen(tmp_path: Path, monkeypatch):
    dws = FakeDws(
        [conversation()],
        {"cid-1": [message("@Alex Chen(明哥) 这个怎么处理？")]},
        send_error=RuntimeError("send failed"),
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="先按A方案走")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    store = worker.store
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.FAILED,
            "The native send outcome is unknown.",
            code="send_result_unknown",
        ),
    )

    worker.run_once()

    assert store.has_seen("msg-1") is False
    assert store.count_sent_replies() == 0
    assert store.count_errors() == 0
    assert store.count_reply_tasks(status="failed") == 1
    assert dws.send_attempt_count == 0
    attempt = store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "failed"
    assert attempt.retry_count == 0
    assert attempt.send_error == "send_result_unknown"
    run = store.get_agent_run(1)
    assert run is not None
    assert run.status == "failed"


def test_send_failure_requeues_reply_task_for_consumer_retry(
    tmp_path: Path, monkeypatch
):
    dws = FakeDws(
        [conversation()],
        {"cid-1": [message("@Alex Chen(明哥) 这个怎么处理？")]},
        send_error=RuntimeError("send failed"),
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="先按A方案走")
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    store = worker.store
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.FAILED,
            "The native send failed before any side effect.",
            code="send_failed_before_effect",
            retryable=True,
        ),
    )

    worker.run_once()

    assert store.has_seen("msg-1") is False
    assert store.count_sent_replies() == 0
    assert store.count_reply_tasks(status="pending") == 1
    assert store.count_reply_tasks(status="done") == 0
    retried = store.claim_reply_tasks(limit=1)
    assert len(retried) == 1
    assert (
        retried[0].execution_generation == store.get_reply_task(1).execution_generation
    )
    attempt = store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.send_status == "failed"
    assert attempt.send_error == "send_failed_before_effect"


def test_retryable_consumer_send_failure_at_limit_emits_one_terminal_notification(
    tmp_path: Path, monkeypatch
):
    notifications = []
    dws = FakeDws(
        [conversation()],
        {"cid-1": [message("@Alex Chen(明哥) 这个怎么处理？")]},
        send_error=RuntimeError("send failed"),
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="先按A方案走")
    )
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        max_task_attempts=1,
    )
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.FAILED,
            "The native send failed before any side effect.",
            code="send_failed_before_effect",
            retryable=True,
        ),
    )
    monkeypatch.setattr(
        "app.worker.send_browser_notification",
        lambda **kwargs: notifications.append(kwargs) or True,
    )
    worker.produce_once()

    worker.consume_once(max_tasks=1)

    assert len(notifications) == 1
    assert worker.store.count_reply_tasks(status="pending") == 0
    assert worker.store.count_reply_tasks(status="failed") == 1
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "failed"
    assert dws.send_attempt_count == 0


def test_pat_authorization_error_is_recorded_as_failed_without_retry_or_url(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    dws = FakeDws(
        [conversation()],
        {"cid-1": [trigger]},
        send_error=DwsError(
            "dws command failed with exit code 4: PAT_HIGH_RISK_NO_PERMISSION",
            code="PAT_HIGH_RISK_NO_PERMISSION",
        ),
    )
    codex = FakeCodex(
        CodexDecision(action=CodexAction.SEND_REPLY, reply_text="先按A方案走")
    )
    gate = FixedGate("dingtalk", ChannelGateState.NEEDS_LOGIN)
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        channel_gates={
            "dingtalk": gate,
            "lark": FixedGate("lark", ChannelGateState.READY),
        },
    )
    store = worker.store
    store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=False,
        trigger_message_id=trigger.open_message_id,
        trigger_create_time=trigger.create_time,
        trigger_sender=trigger.sender_name,
        trigger_text=trigger.content,
        trigger_message_json=trigger.model_dump_json(),
    )

    assert worker.consume_once(max_tasks=1) == 0

    assert dws.send_attempt_count == 0
    assert store.has_seen("msg-1") is False
    assert store.count_sent_replies() == 0
    assert store.count_reply_tasks(status="pending") == 1
    assert len(reply_action_snapshot(store)) == 0
    assert gate.calls == 1
    assert codex.calls == []


def test_untyped_handoff_ding_failure_does_not_create_a_human_ack(
    tmp_path: Path, monkeypatch
):
    notifications: list[dict[str, str | None]] = []
    dws = FakeDws(
        [conversation()],
        {"cid-1": [message("@Alex Chen(明哥) 不要分身，真人看一下")]},
        ding_error=RuntimeError("ding failed"),
    )
    codex = FakeCodex(CodexDecision(action=CodexAction.HANDOFF_TO_HUMAN))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    store = worker.store
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.NEEDS_HUMAN,
            "Agent requested principal review.",
            code="needs_human",
            typed_decision=False,
        ),
    )
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )
    monkeypatch.setattr("app.worker.send_browser_notification", lambda **_: False)

    worker.run_once()

    assert final_sent(dws) == []
    assert dws.bot_direct_messages == []
    assert dws.message_text_emotions == []
    assert store.has_seen("msg-1") is False
    assert store.count_errors() == 0
    assert store.count_reply_tasks(status="failed") == 1
    # A failed task now raises the same generic local notification as a
    # needs_human one (8de3aa91, docs/runtime-mechanism.md 失败与人工决策通知);
    # the macOS fallback is used because no browser bridge is reachable here.
    assert len(notifications) == 1
    assert notifications[0]["title"].startswith("CEO 待处理：")
    assert notifications[0]["url"] == (
        "http://127.0.0.1:8765/open-attempt?attempt_id=1"
    )
    attempt = store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "failed"
    assert attempt.send_error == "invalid_needs_human_result"


def test_untyped_needs_human_agent_attempt_is_failed_not_published_as_a_decision(
    tmp_path: Path, monkeypatch
):
    browser_notifications: list[dict[str, str | None]] = []
    trigger = message("@Alex Chen(明哥) 需要本人确认")
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [trigger]}),
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
    )
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.NEEDS_HUMAN,
            "需要本人确认。",
            code="principal_confirmation_required",
            typed_decision=False,
        ),
    )
    monkeypatch.setattr(
        "app.notification._send_browser_notification",
        lambda **kwargs: browser_notifications.append(kwargs) or True,
    )
    monkeypatch.setattr("app.worker.send_macos_notification", lambda **_: None)

    worker.run_once()

    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.send_status == "failed"
    assert attempt.send_error == "invalid_needs_human_result"
    persisted_options = json.loads(attempt.human_decision_options_json)
    assert persisted_options == []
    assert browser_notifications == [
        {
            "title": "CEO 待处理：@Alex Chen(明哥) 需要本人确认",
            "message": (
                "事项：@Alex Chen(明哥) 需要本人确认\n"
                "状态：failed\n"
                "原因：需要本人确认。\n"
                "操作：打开审计页查看原因并继续处理。"
            ),
            "url": worker._notification_url(conversation(), attempt_id=attempt.id),
            "notification_id": worker._problem_notification_id(
                worker.store.get_reply_task(1)
            ),
            "detail_url": f"/attempts/{attempt.id}",
        }
    ]


def test_untyped_needs_human_agent_attempt_sends_generic_failed_notification(
    tmp_path: Path, monkeypatch
):
    notifications: list[dict[str, str | None]] = []
    trigger = message("@Alex Chen(明哥) 需要本人确认")
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [trigger]}),
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
    )
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.NEEDS_HUMAN,
            "需要本人确认。",
            code="principal_confirmation_required",
            typed_decision=False,
        ),
    )
    monkeypatch.setattr("app.worker.send_browser_notification", lambda **_: False)
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )

    worker.run_once()

    assert len(notifications) == 1
    assert notifications[0]["title"].startswith("CEO 待处理：")
    assert notifications[0]["url"] == (
        "http://127.0.0.1:8765/open-attempt?attempt_id=1"
    )


def test_retryable_failed_agent_attempt_does_not_notify_before_limit(
    tmp_path: Path, monkeypatch
):
    browser_notifications: list[dict[str, str | None]] = []
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [trigger]}),
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
        max_task_attempts=3,
    )
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.FAILED,
            "provider temporarily unavailable",
            code="provider_unavailable",
            retryable=True,
        ),
    )
    monkeypatch.setattr(
        "app.notification._send_browser_notification",
        lambda **kwargs: browser_notifications.append(kwargs) or True,
    )
    monkeypatch.setattr("app.worker.send_macos_notification", lambda **_: None)

    worker.run_once()

    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.send_status == "failed"
    assert worker.store.count_reply_tasks(status="pending") == 1
    assert browser_notifications == []


def test_provider_capacity_failure_stays_pending_after_retry_limit(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [trigger]}),
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
        max_task_attempts=1,
    )
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.FAILED,
            "Codex provider capacity is temporarily unavailable.",
            code="codex_provider_capacity_exhausted",
            retryable=True,
        ),
    )
    monkeypatch.setattr("app.worker.send_macos_notification", lambda **_: None)

    worker.run_once()

    task = worker.store.get_reply_task(1)
    assert task is not None
    assert task.status == "pending"
    assert task.error == "codex_provider_capacity_exhausted"
    assert task.available_at > ""
    assert task.attempts == 0
    assert worker.store.active_codex_capacity_pause(now=fixed_worker_now()) > ""


def test_capacity_recovery_process_failures_remain_retryable_after_one_day(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [trigger]}),
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
        max_task_attempts=1,
    )
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.FAILED,
            "Codex provider capacity is temporarily unavailable.",
            code="codex_provider_capacity_exhausted",
            retryable=True,
        ),
    )
    monkeypatch.setattr("app.worker.send_macos_notification", lambda **_: None)

    worker.run_once()
    task = worker.store.get_reply_task(1)
    assert task is not None
    assert task.status == "pending"
    assert task.attempts == 0

    next_day = fixed_worker_now() + timedelta(days=1, minutes=1)
    worker.now_provider = lambda: next_day
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.FAILED,
            "Codex exited before returning a result.",
            code="codex_process_failed",
            retryable=True,
        ),
    )

    worker.run_once()

    task = worker.store.get_reply_task(1)
    assert task is not None
    assert task.status == "pending"
    assert task.attempts == 0
    assert task.error == "codex_provider_capacity_exhausted"
    assert datetime.fromisoformat(task.available_at) > next_day.replace(tzinfo=None)


def test_capacity_recovery_completes_when_codex_recovers_next_day(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 这个怎么处理？")
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {"cid-1": [trigger]}),
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
        max_task_attempts=1,
    )
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.FAILED,
            "Codex provider capacity is temporarily unavailable.",
            code="codex_provider_capacity_exhausted",
            retryable=True,
        ),
    )
    monkeypatch.setattr("app.worker.send_macos_notification", lambda **_: None)
    worker.run_once()

    worker.now_provider = lambda: fixed_worker_now() + timedelta(days=1, minutes=1)
    script_agent_result(
        worker,
        explicit_agent_result(ScriptOutcome.NO_ACTION, "无需回复"),
    )

    worker.run_once()

    task = worker.store.get_reply_task(1)
    assert task is not None
    assert task.status == "done"
    assert task.error == ""
    assert worker.store.codex_capacity_failure_count() == 0


def test_capacity_retry_backoff_grows_and_caps(tmp_path: Path, monkeypatch):
    worker = make_worker(
        tmp_path,
        FakeDws([], {}),
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
    )
    now = fixed_worker_now()
    worker.now_provider = lambda: now

    assert worker._codex_capacity_retry_available_at() == "2026-05-13 17:30:00"
    assert worker.store.open_codex_capacity_pause(
        retry_at="2026-05-13T17:30:00+00:00",
        now=now,
    )
    now += timedelta(minutes=31)
    assert worker._codex_capacity_retry_available_at() == "2026-05-13 18:31:00"
    assert worker.store.open_codex_capacity_pause(
        retry_at="2026-05-13T18:31:00+00:00",
        now=now,
    )
    now += timedelta(hours=1, minutes=1)
    assert worker._codex_capacity_retry_available_at() == "2026-05-13 20:32:00"
    assert worker.store.open_codex_capacity_pause(
        retry_at="2026-05-13T20:32:00+00:00",
        now=now,
    )
    now += timedelta(hours=2, minutes=1)
    assert worker._codex_capacity_retry_available_at() == "2026-05-14 00:33:00"
    assert worker.store.open_codex_capacity_pause(
        retry_at="2026-05-14T00:33:00+00:00",
        now=now,
    )
    now += timedelta(hours=4, minutes=1)
    assert worker._codex_capacity_retry_available_at() == "2026-05-14 04:34:00"


def test_codex_capacity_pause_skips_claiming_pending_reply_tasks(
    tmp_path: Path, monkeypatch
):
    worker = make_worker(
        tmp_path,
        FakeDws([conversation()], {}),
        FakeCodex(CodexDecision(action=CodexAction.NO_REPLY)),
        monkeypatch,
    )
    worker.store.enqueue_reply_task(
        conversation_id="cid-1",
        conversation_title="Friday",
        single_chat=False,
        trigger_message_id="msg-capacity",
        trigger_create_time="2026-05-13 10:00:00",
        trigger_sender="孙伟",
        trigger_text="请处理这个事项",
        trigger_message_json="{}",
    )
    now = fixed_worker_now()
    retry_at = (now + timedelta(minutes=30)).isoformat()
    assert worker.store.open_codex_capacity_pause(retry_at=retry_at, now=now)

    assert worker.consume_once(max_tasks=1) == 0

    assert worker.store.count_reply_tasks(status="pending") == 1
    assert worker.store.count_reply_tasks(status="processing") == 0


def test_untyped_handoff_does_not_fall_back_to_local_human_delivery(
    tmp_path: Path, monkeypatch
):
    notifications: list[dict[str, str | None]] = []
    dws = FakeDws(
        [conversation()],
        {"cid-1": [message("@Alex Chen(明哥) 不要分身，真人看一下")]},
        ding_error=RuntimeError("ding failed"),
        send_error=RuntimeError("bot failed"),
    )
    codex = FakeCodex(CodexDecision(action=CodexAction.HANDOFF_TO_HUMAN))
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    store = worker.store
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.NEEDS_HUMAN,
            "Agent requested principal review.",
            code="needs_human",
            typed_decision=False,
        ),
    )
    monkeypatch.setattr(
        "app.worker.send_macos_notification",
        lambda **kwargs: notifications.append(kwargs),
    )
    monkeypatch.setattr("app.worker.send_browser_notification", lambda **_: False)

    worker.run_once()

    assert store.list_errors() == []
    assert dws.dings == []
    assert dws.bot_direct_messages == []
    # A failed task now raises the same generic local notification as a
    # needs_human one (8de3aa91, docs/runtime-mechanism.md 失败与人工决策通知);
    # the macOS fallback is used because no browser bridge is reachable here.
    assert len(notifications) == 1
    assert notifications[0]["title"].startswith("CEO 待处理：")
    assert notifications[0]["url"] == (
        "http://127.0.0.1:8765/open-attempt?attempt_id=1"
    )
    attempt = store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "failed"
    assert attempt.send_error == "invalid_needs_human_result"


def test_untyped_handoff_text_emotion_failure_does_not_create_a_human_task(
    tmp_path: Path, monkeypatch
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    dws = FakeDws(
        [conversation()],
        {"cid-1": [message("@Alex Chen(明哥) 不要分身，真人看一下")]},
    )
    dws.text_emotion_error = DwsError(
        "token verified failed",
        code="TOKEN_VERIFIED_FAILED",
    )
    codex = FakeCodex(CodexDecision(action=CodexAction.HANDOFF_TO_HUMAN))
    worker = make_worker(
        tmp_path,
        dws,
        codex,
        monkeypatch,
        max_task_attempts=1,
    )
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.NEEDS_HUMAN,
            "Agent requested principal review.",
            code="needs_human",
            typed_decision=False,
        ),
    )
    worker.produce_once()

    assert worker.consume_once(max_tasks=1) == 0

    assert final_sent(dws) == []
    assert dws.message_text_emotions == []
    assert dws.dings == []
    assert store.has_seen("msg-1") is False
    assert store.count_reply_tasks(status="failed") == 1
    attempt = store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "failed"
    assert attempt.send_error == "invalid_needs_human_result"


def test_persists_codex_last_session_id_after_decision(tmp_path: Path, monkeypatch):
    dws = FakeDws([conversation()], {"cid-1": [message("@Alex Chen(明哥) cc一下")]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.NO_REPLY, reason="cc only"),
        next_session_id="session-1",
    )
    worker = make_worker(tmp_path, dws, codex, monkeypatch)
    store = worker.store
    script_agent_result(
        worker,
        explicit_agent_result(ScriptOutcome.NO_ACTION, "cc only"),
        session_id="session-1",
    )

    worker.run_once()

    assert store.get_conversation_runtime_session("cid-1", "codex_oauth") is None
    run = store.get_agent_run(1)
    assert run is not None
    assert run.codex_session_id == "session-1"


def test_stale_codex_last_session_id_is_not_persisted(tmp_path: Path, monkeypatch):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    monkeypatch.setattr("app.worker.send_macos_notification", lambda **_: None)
    dws = FakeDws([conversation()], {"cid-1": [message("@Alex Chen(明哥) cc一下")]})
    codex = FakeCodex(
        CodexDecision(action=CodexAction.NO_REPLY, reason="cc only"),
        last_session_id="stale-session",
    )
    worker = DingTalkAutoReplyWorker(
        store=store,
        dws=dws,
        codex=codex,
        now_provider=fixed_worker_now,
        channel_gates=fixed_channel_gates(),
    )

    worker.run_once()

    assert store.get_conversation_runtime_session("cid-1", "codex_oauth") is None


def test_mail_reply_action_executes_before_chat_and_persists_result(
    tmp_path: Path, monkeypatch
):
    trigger = message("@Alex Chen(明哥) 审批并回复这封邮件")
    dws = FakeDws([conversation()], {"cid-1": [trigger]})
    decision = CodexDecision(
        action=CodexAction.SEND_REPLY,
        reply_text="邮件已审阅并回复。",
        system_actions=[
            {
                "type": "dws_mail_reply",
                "mailbox": "derek@example.com",
                "message_id": "mail-1",
                "subject": "Re: 评奖结果",
                "content": "确认无误，可以发布。",
            },
            {"type": "send_dingtalk_reply", "reply_text_ref": "user_response.text"},
        ],
    )
    worker = make_worker(tmp_path, dws, FakeCodex(decision), monkeypatch)
    script_agent_result(
        worker,
        explicit_agent_result(
            ScriptOutcome.COMPLETED,
            "Agent replied to the mail and then acknowledged the chat.",
        ),
        receipts=(
            execution_receipt("mail-1", "mail message reply", "b" * 64),
            execution_receipt("dingtalk-reply", "chat message reply", "c" * 64),
        ),
    )

    worker.run_once()

    assert dws.mail_replies == []
    assert final_sent(dws) == []
    attempt = worker.store.get_reply_attempt(1)
    assert attempt is not None
    assert attempt.action == "agent_run"
    assert attempt.send_status == "completed"
    assert worker.store.get_agent_run(1).status == "completed"


def test_historical_audit_claim_without_canonical_provider_receipt_does_not_project_send(tmp_path):
    """A historical Audit claim and tool output do not constitute reviewed execution."""
    store = AutoReplyStore(tmp_path / "historical-claim.sqlite3")
    store.enqueue_reply_task(
        conversation_id="cid-1", conversation_title="Group", single_chat=False,
        trigger_message_id="trigger-1", trigger_create_time="2026-10-04 01:00:00",
        trigger_sender="Derek", trigger_text="Please send",
    )
    task = store.claim_reply_tasks(limit=1)[0]
    audit_run = store.claim_agent_run(
        task.id, task.execution_generation, role=AgentRole.AUDIT,
        proposal_revision=0, turn_attempt=0, parent_agent_run_id=None,
        operation_id="historical-audit", owner="audit",
    ).run
    _record_send_receipt(store, audit_run.id, "trigger-1", owner="audit")
    store.complete_agent_run(audit_run.id, {
        "outcome": "executed", "summary": "Claimed a send",
        "external_result": {"operation_id": "historical-audit",
                            "live_result_reference": {"message_id": "trigger-1", "delivered": True}},
    }, owner="audit")
    assert store.count_sent_replies() == 0
    assert store.get_sent_reply("cid-1", "trigger-1") is None
    assert store.list_verified_candidate_actions(task.id) == []


def test_reviewed_open_task_handle_is_durable_and_replay_does_not_resend(tmp_path):
    from app.system_executor import ActionOutcome, SystemExecutor

    store = AutoReplyStore(tmp_path / "task-handle.sqlite3")
    action = {"description": "Ask applicant", "action_identity": "clarify",
              "capability": "dingtalk-chat", "operation": "send_direct_message",
              "target": {"open_dingtalk_id": "open-recipient"},
              "payload": {"content": "「其它企业」具体是指哪些企业？"}}
    task, candidate, review, _consumer, _audit, _run = _persist_approved_worker_candidate(
        store, action=action,
    )
    provider_result = {"openTaskId": "ug+Jh+8XPcnS1FFI0wAyhKR/URa7bVoH7cclvy4tUao="}

    class VerifiedSend:
        calls = 0

        def dispatch(self, action, *, action_key, candidate):
            self.calls += 1
            return ActionOutcome("verified", provider_result)

        def reconcile(self, action, *, action_key, candidate):
            raise AssertionError("verified handle must not be replayed")

    handler = VerifiedSend()
    executor = SystemExecutor(store, {("dingtalk-chat", "send_direct_message"): handler},
                              owner="test-executor")
    first = executor.execute(task, candidate["id"], review["id"])
    second = executor.execute(task, candidate["id"], review["id"])
    assert first.outcome == second.outcome == "executed"
    assert handler.calls == 1
    assert store.count_sent_replies() == 1
    sent = store.get_sent_reply("cid-1", "trigger-1")
    assert sent.reply_text == "「其它企业」具体是指哪些企业？"
    assert json.loads(store.get_candidate_external_action(sent.external_action_key)["provider_result_json"]) == provider_result


def test_audit_result_without_consumer_payload_uses_canonical_execution_projection(tmp_path):
    from app.system_executor import ActionOutcome, SystemExecutor

    store = AutoReplyStore(tmp_path / "lineage.sqlite3")
    action = {"description": "Reply", "action_identity": "reply-1",
              "capability": "dingtalk-chat", "operation": "send_group_message",
              "target": {"conversation_id": "cid-1"},
              "payload": {"content": "已收到，按这个安排。"}}
    task, candidate, review, _consumer, audit, audit_run = _persist_approved_worker_candidate(
        store, action=action,
    )

    class VerifiedSend:
        def dispatch(self, action, *, action_key, candidate):
            return ActionOutcome("verified", {"openTaskId": "openTask-lineage"})

        def reconcile(self, action, *, action_key, candidate):
            raise AssertionError("fresh action must dispatch")

    execution = SystemExecutor(store, {("dingtalk-chat", "send_group_message"): VerifiedSend()},
                               owner="test-executor").execute(task, candidate["id"], review["id"])
    result = OrchestrationResult(
        status="executed", final_run_id=audit_run.id, final_role=AgentRole.AUDIT,
        summary="sent", error=AgentError(), feedback_cycles=0,
        audit_result=audit, execution_result=execution,
        candidate_id=candidate["id"], review_id=review["id"],
    )
    assert result.consumer_result is None
    assert execution.outcome == "executed"
    assert store.get_sent_reply("cid-1", "trigger-1").reply_text == "已收到，按这个安排。"
    assert store.count_sent_replies() == 1



def test_retryable_context_refresh_infra_failures_do_not_exhaust_task_attempts(
    tmp_path, monkeypatch
):
    trigger = message('@Alex Chen(明哥) synthetic retry test')
    worker = make_worker(tmp_path, FakeDws([conversation()], {'cid-1':[trigger]}), FakeCodex([]), monkeypatch)
    worker.produce_once()
    result = OrchestrationResult(status='failed_retryable',final_run_id=0,
        final_role=AgentRole.CONSUMER,summary='source read failed CTX503',
        error=AgentError(code='agent_context_refresh_failed',retryable=True,source_code='CTX503'),feedback_cycles=0)
    for _ in range(3):
        task = worker.store.claim_reply_tasks(1,now='2099-01-01 00:00:00')[0]
        assert worker._apply_orchestration_result(task,result) is False
        current = worker.store.get_reply_task(task.id)
        assert current.attempts == 0
        assert current.status == 'pending'
        assert current.error == 'agent_context_refresh_failed'
    assert worker.store.claim_reply_tasks(1,now='2099-01-02 00:00:00')


def test_direct_calendar_scan_pages_without_chat_and_deduplicates_instances(tmp_path, monkeypatch):
    dws = FakeDws([], {})
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    event = DwsCalendarEvent(
        event_id="series_1", title="Design", organizer="Alex",
        start_time="2026-05-13T11:00:00-07:00", end_time="2026-05-13T12:00:00-07:00",
        status="confirmed", self_response_status="needsAction",
    )
    other = event.model_copy(update={"event_id": "series_2"})
    def page(*, start, end, cursor):
        if cursor:
            assert cursor == "next"
            return dict(events=[event, other], has_more=False)
        return dict(events=[
            event,
            event.model_copy(update={"event_id": "cancel", "status": "cancelled"}),
            event.model_copy(update={"event_id": "mine", "organizer_details": {"self": True}}),
            event.model_copy(update={"event_id": "old", "end_time": "2026-05-12T12:00:00-07:00"}),
            *[event.model_copy(update={"event_id": state, "self_response_status": state})
              for state in ("accepted", "declined", "tentative", "")],
        ], has_more=True, next_cursor="next")
    monkeypatch.setattr(dws, "list_calendar_events_page", page, raising=False)
    monkeypatch.setattr(dws, "list_unread_conversations", lambda **kw: pytest.fail("chat"))
    assert worker.produce_calendar_invites(max_tasks=1) == 1
    assert worker.produce_calendar_invites(max_tasks=1) == 1
    assert worker.produce_calendar_invites(max_tasks=1) == 0
    tasks = worker.store.list_reply_tasks(statuses=("pending",), limit=10)
    assert len(tasks) == 2
    triggers = [DingTalkMessage.model_validate_json(t.trigger_message_json) for t in tasks]
    assert all("参会决定" in m.content and "已有沟通" in m.content for m in triggers)
    assert {worker._raw_calendar_event_id(m) for m in triggers} == {"series_1", "series_2"}
    assert all(worker._is_service_task_trigger(m) and worker._is_calendar_message(m) for m in triggers)
    assert dws.calendar_responses == []
    original = next(t for t in tasks if t.trigger_message_id == "calendar:series_1")
    claimed = worker.store.claim_reply_task(original.id)
    worker.store.complete_reply_task(original.id, expected_execution_generation=claimed.execution_generation)
    assert worker.produce_calendar_invites() == 0
    event = event.model_copy(update={"start_time": "2026-05-13T11:30:00-07:00"})
    assert worker.produce_calendar_invites() == 1
    assert worker.produce_calendar_invites() == 0


def test_direct_calendar_scan_reports_incomplete_listing(tmp_path, monkeypatch):
    dws = FakeDws([], {})
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    monkeypatch.setattr(dws, "list_calendar_events_page",
                        lambda **kw: dict(events=[], has_more=True, next_cursor="loop"), raising=False)
    with pytest.raises(ValueError, match="cursor"):
        worker.produce_calendar_invites(max_tasks=3)


@pytest.mark.parametrize("interruption", ["batch_limit", "unavailable"])
def test_producer_resumes_unscanned_conversations_without_another_message(
    tmp_path, monkeypatch, interruption
):
    conversations = []
    messages = {}
    for cid in ("first", "second"):
        conversations.append(DingTalkConversation(
            open_conversation_id=cid, title=cid, single_chat=True, unread_point=1,
            last_message_create_at=int(fixed_worker_now().timestamp() * 1000) - 1000,
        ))
        trigger = message("请看一下", message_id="msg-" + cid, single_chat=True)
        trigger.open_conversation_id = cid
        messages[cid] = [trigger]
    dws = FakeDws(conversations, messages, unread_messages=messages)
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    if interruption == "unavailable":
        dws.list_error = DwsError("discovery timeout", code="6")
        worker.produce_once(calendar_only=False)
        dws.list_error = None
        remaining = 2
    else:
        assert worker.produce_once(max_tasks=1, calendar_only=False) == 1
        remaining = 1
    assert worker.produce_once(calendar_only=False) == remaining
    assert worker.produce_once(calendar_only=False) == 0
    assert {t.trigger_message_id for t in worker.store.list_reply_tasks(limit=10)} == {
        "msg-first", "msg-second"
    }


def test_direct_calendar_scan_series_and_clarification_followup(tmp_path, monkeypatch):
    from app.calendar_followup import Clarification

    dws = FakeDws([], {})
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    now = worker._now()
    event = DwsCalendarEvent(
        event_id="series_1", series_master_id="series", title="Design", organizer="Morgan",
        start_time=(now + timedelta(days=11)).isoformat(),
        end_time=(now + timedelta(days=11, hours=1)).isoformat(),
        status="confirmed", self_response_status="needsAction",
    )
    second = event.model_copy(update={"event_id": "series_2"})

    def page(*, start, end, cursor):
        assert datetime.fromisoformat(end) - datetime.fromisoformat(start) == timedelta(days=14)
        return dict(events=[event, second], has_more=False)

    monkeypatch.setattr(dws, "list_calendar_events_page", page, raising=False)
    assert worker.produce_calendar_invites() == 1
    assert worker.produce_calendar_invites() == 0
    task = worker.store.claim_reply_tasks(1, now="2099-01-01 00:00:00")[0]
    worker.store.complete_reply_task(task.id, expected_execution_generation=task.execution_generation)
    question = Clarification("calendar:series_1", 17, now - timedelta(hours=2), "Which design?", False)
    history = worker.store.calendar_invitation_history
    monkeypatch.setattr(worker.store, "calendar_invitation_history", lambda: (history()[0], [question]))
    assert worker.produce_calendar_invites() == 1
    current = worker.store.claim_reply_tasks(1, now="2099-01-01 00:00:00")[0]
    assert current.id == task.id and current.execution_generation != task.execution_generation
    assert "Which design?" in current.trigger_text
    worker.store.complete_reply_task(current.id, expected_execution_generation=current.execution_generation)
    assert worker.produce_calendar_invites() == 1
    following = worker.store.claim_reply_tasks(1, now="2099-01-01 00:00:00")[0]
    assert following.id != task.id and "同系列已发询问" in following.trigger_text
    assert worker.produce_calendar_invites() == 0


def test_calendar_scans_near_first_and_rotates_distant_windows(tmp_path, monkeypatch):
    dws = FakeDws([], {})
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    now = worker._now()
    calls = []
    event = DwsCalendarEvent(
        event_id="far", title="Remote", organizer="Alex",
        start_time=(now + timedelta(days=16)).isoformat(),
        end_time=(now + timedelta(days=16, hours=1)).isoformat(),
        status="confirmed", self_response_status="needsAction",
    )
    def page(*, start, end, cursor):
        offset = (datetime.fromisoformat(start) - now).days
        calls.append(offset)
        return dict(events=[event] if offset == 14 else [], has_more=False)
    monkeypatch.setattr(dws, "list_calendar_events_page", page, raising=False)
    assert worker.produce_calendar_invites() == 1
    assert worker.produce_calendar_invites() == 0
    assert calls == [0, 14, 0, 28]


def test_calendar_revisits_changed_commitment_but_not_page_order(tmp_path, monkeypatch):
    dws = FakeDws([], {})
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    now = worker._now()
    invite = DwsCalendarEvent(
        event_id="new", title="Recurring review", organizer="Alex",
        start_time=(now + timedelta(hours=3)).isoformat(),
        end_time=(now + timedelta(hours=4)).isoformat(),
        status="confirmed", self_response_status="needsAction",
    )
    booked = invite.model_copy(update=dict(event_id="accepted", title="Client workshop",
        organizer_details={"self": True}, self_response_status="accepted"))
    adjacent = booked.model_copy(update=dict(event_id="next", title="Travel",
        start_time=(now + timedelta(hours=5)).isoformat(),
        end_time=(now + timedelta(hours=6)).isoformat()))
    events = [invite, booked, adjacent]
    def page(*, start, end, cursor):
        return dict(events=events if datetime.fromisoformat(start) == now else [], has_more=False)
    monkeypatch.setattr(dws, "list_calendar_events_page", page, raising=False)
    assert worker.produce_calendar_invites() == 1
    task = worker.store.claim_reply_tasks(1, now="2099-01-01 00:00:00")[0]
    assert "Client workshop" in task.trigger_text and "本人组织" in task.trigger_text
    assert "Travel" in task.trigger_text
    assert "客户会优先于内部例会" in task.trigger_text
    assert "默认保留原安排，拒绝本次邀请" not in task.trigger_text
    worker.store.complete_reply_task(task.id, expected_execution_generation=task.execution_generation)
    events.reverse()
    assert worker.produce_calendar_invites() == 0
    events.remove(booked)
    assert worker.produce_calendar_invites() == 1


@pytest.mark.parametrize("kind", ["richText", "text", "reply"])
def test_mixed_image_caption_is_not_a_notification(kind):
    image = "[图片消息](mediaId=@example)"
    ask = "@Alex Chen(明哥) 明天能确认吗？"
    skip = DingTalkAutoReplyWorker._is_system_or_notification_message
    for body in (image + ask, ask + image, image + image + ask):
        assert not skip(message(body, message_type=kind))
    assert skip(message(image, message_type="richText"))
    assert skip(message(image + ask, message_type="system"))

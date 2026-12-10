from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol

from app.agent_context import AgentTaskContext, AuditTurnContext, PriorReceipt
from app.agent_contracts import (
    AuditAgentResult,
    AuditFeedback,
    AuditOutcome,
    ConsumerAgentResult,
    ConsumerOutcome,
    ConsumerProposal,
    SystemExecutionResult,
    parse_persisted_consumer_result,
)
from app.agent_result import AgentError, ResultParseError
from app.agent_turn_runner import AgentTurnRunResult
from app.codex_capacity import is_codex_provider_recovery_code
from app.external_retry import DEFAULT_MAX_RETRY_DELAY_SECONDS, retry_delay_seconds
from app.external_retry import MAX_AUTOMATIC_ATTEMPTS
from app.reviewed_candidates import rejected_content_changed
from app.store import AgentRole, AgentRun, AutoReplyStore, ReplyTask

from app.consumer_purpose import purpose_for_context
from app.oa_review_request import is_queued_oa_review_request
from app.consumer_purpose_retry import (
    MAX_PURPOSE_RETRIES, PurposeRetryBudget, RetryBudgetExhausted,
    RETRY_REQUESTED, RETRY_EXHAUSTED,
    utc_time, verified_access_request,
)

MAX_TURNS_PER_PROCESS = 32
# Audit returns and rejects are the normal business loop: a task may be sent
# back this many times before it ends audit_revision_exhausted. Technical
# retries have their own budget and never consume these.
MAX_CONTENT_FEEDBACK_CYCLES = 10
# Re-prompting the Consumer to confirm an uncertain message delivery.
MAX_UNCERTAIN_DELIVERY_REVISIONS = 3
MAX_ROLE_ATTEMPTS_PER_PROCESS = 2
# A role is allowed one initial turn and three retries in the same proposal.
MAX_CONSECUTIVE_FAILED_TURNS = MAX_AUTOMATIC_ATTEMPTS
EXTERNAL_DEPENDENCY_WAIT_ERRORS = frozenset(
    {"agent_context_refresh_failed", RETRY_REQUESTED}
)
MAX_EXECUTION_STAGES = 16


def _scheduled_consumer_work_receipts(
    task: ReplyTask, run: AgentRun,
) -> tuple[dict[str, object], ...]:
    """Project service-owned receipts from the exact scheduled Consumer parent."""
    if (
        task.channel != "scheduled"
        or run.reply_task_id != task.id
        or run.execution_generation != task.execution_generation
        or run.role is not AgentRole.CONSUMER
        or run.status != "completed"
    ):
        return ()
    receipts: list[dict[str, object]] = []
    for event in run.tool_events:
        if not isinstance(event, dict):
            continue
        item = event.get("item")
        if (
            event.get("type") != "item.completed"
            or not isinstance(item, dict)
            or item.get("type") != "mcp_tool_call"
            or item.get("server") != "agent_cli"
            or item.get("tool") != "consumer_document_write"
            or item.get("error")
            or item.get("status") == "failed"
        ):
            continue
        envelope = item.get("result")
        if isinstance(envelope, str):
            try:
                result = json.loads(envelope)
            except json.JSONDecodeError:
                continue
        elif isinstance(envelope, dict):
            if envelope.get("isError") is True:
                continue
            result = envelope.get("structuredContent", envelope.get("structured_content"))
            if result is None:
                blocks = envelope.get("content")
                if (
                    isinstance(blocks, list) and len(blocks) == 1
                    and isinstance(blocks[0], dict)
                    and blocks[0].get("type") == "text"
                    and isinstance(blocks[0].get("text"), str)
                ):
                    try:
                        result = json.loads(blocks[0]["text"])
                    except json.JSONDecodeError:
                        continue
        else:
            continue
        if not isinstance(result, dict):
            continue
        operation = result.get("operation")
        node_id = result.get("node_id")
        title = result.get("title")
        provider_result = result.get("provider_result")
        if (
            operation not in {"created", "updated"}
            or not isinstance(node_id, str) or not node_id
            or not isinstance(title, str) or not title
            or result.get("ok") is not True or result.get("status") != "success"
            or not isinstance(provider_result, dict)
        ):
            continue
        provider_bytes = json.dumps(
            provider_result, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        receipt = {
            "consumer_run_id": run.id,
            "tool_call_id": str(item.get("call_id") or item.get("id") or ""),
            "operation": operation,
            "document_node_id": node_id,
            "document_title": title,
            "provider_result_sha256": hashlib.sha256(provider_bytes).hexdigest(),
            "provider_result_bytes": len(provider_bytes),
        }
        if receipt not in receipts:
            receipts.append(receipt)
    return tuple(receipts)


class ConsumerRunner(Protocol):
    def run(
        self,
        task: ReplyTask,
        context: AgentTaskContext,
        *,
        proposal_revision: int,
        parent_agent_run_id: int | None,
        feedback: AuditFeedback | None = None,
    ) -> AgentTurnRunResult[ConsumerAgentResult]: ...


class AuditRunner(Protocol):
    def run(
        self,
        task: ReplyTask,
        context: AuditTurnContext,
        *,
        turn_attempt: int,
        parent_agent_run_id: int,
    ) -> AgentTurnRunResult[AuditAgentResult]: ...


class CandidateExecutor(Protocol):
    def execute(
        self, task: ReplyTask, candidate_id: int, review_id: int, *, context: AgentTaskContext
    ) -> SystemExecutionResult: ...


@dataclass(frozen=True)
class OrchestrationResult:
    status: str
    final_run_id: int
    final_role: AgentRole
    summary: str
    error: AgentError
    feedback_cycles: int
    feedback: AuditFeedback | None = None
    consumer_result: ConsumerAgentResult | None = None
    audit_result: AuditAgentResult | None = None
    retry_after_seconds: float = 0.0
    execution_result: SystemExecutionResult | None = None
    candidate_id: int | None = None
    review_id: int | None = None


@dataclass(frozen=True)
class _NextConsumer:
    proposal_revision: int
    parent_run_id: int | None
    feedback: AuditFeedback | None
    deferred_error_code: str = ""
    stage_index: int = 0
    predecessor_review_id: int | None = None
    permission_return_required: bool = False


@dataclass(frozen=True)
class _NextAudit:
    proposal_revision: int
    turn_attempt: int
    parent_run_id: int
    candidate: ConsumerAgentResult
    candidate_id: int
    candidate_digest: str
    deferred_error_code: str = ""


@dataclass(frozen=True)
class _NextPurposeAction:
    consumer_run: AgentRun
    consumer_result: ConsumerAgentResult
    candidate_id: int
    feedback_cycles: int


@dataclass(frozen=True)
class _NextExecution:
    consumer_run: AgentRun
    audit_run: AgentRun
    consumer_result: ConsumerAgentResult
    audit_result: AuditAgentResult
    candidate_id: int
    review_id: int
    feedback_cycles: int


@dataclass(frozen=True)
class _Deferred:
    run: AgentRun | None
    code: str
    feedback_cycles: int
    detail: str = ""
    source_error: AgentError | None = None
    retry_after_seconds: float = 0.0


def _enrich_oa_applicant_target(
    proposal: ConsumerProposal,
    context: AgentTaskContext,
) -> ConsumerProposal:
    open_dingtalk_id = str(
        context.trigger_raw_payload.get("originatorOpenDingTalkId") or ""
    ).strip()
    applicant_user_id = str(
        context.trigger_raw_payload.get("originatorUserid") or ""
    ).strip()
    if not open_dingtalk_id or not applicant_user_id:
        return proposal
    actions = []
    changed = False
    for action in proposal.actions:
        target = action.target
        if (
            not isinstance(target, dict)
            or str(target.get("user_id") or "").strip() != applicant_user_id
        ):
            actions.append(action)
            continue
        if target.get("open_dingtalk_id") == open_dingtalk_id:
            actions.append(action)
            continue
        updated_target = dict(target)
        updated_target["open_dingtalk_id"] = open_dingtalk_id
        actions.append(action.model_copy(update={"target": updated_target}))
        changed = True
    if not changed:
        return proposal
    return proposal.model_copy(update={"actions": tuple(actions)})


class AgentOrchestrator:
    """Resume persisted whole-candidate reviews and execute only their bound plans."""

    def __init__(
        self,
        *,
        store: AutoReplyStore,
        consumer: ConsumerRunner,
        audit: AuditRunner,
        system_executor: CandidateExecutor | None = None,
        now: Callable[[], datetime] | None = None,
    ):
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.store, self.consumer, self.audit, self.system_executor = (
            store,
            consumer,
            audit,
            system_executor,
        )

    def persisted_terminal_result(self, task: ReplyTask) -> OrchestrationResult | None:
        """Resume persisted work before deciding whether an Agent context is needed."""
        self._wake_oa_permission_wait(task)
        state = self._derive_state(task)
        return state if isinstance(state, OrchestrationResult) else None

    def process(
        self,
        task: ReplyTask,
        context: AgentTaskContext,
        *,
        refresh_context: Callable[[], AgentTaskContext],
    ) -> OrchestrationResult:
        _validate_refreshed_task_context(task, context)
        self._wake_oa_permission_wait(task)
        attempts: dict[tuple[AgentRole, int], int] = {}
        for _ in range(MAX_TURNS_PER_PROCESS):
            state = self._derive_state(task)
            if isinstance(state, OrchestrationResult):
                return state
            if isinstance(state, _Deferred):
                return self._deferred_result(state)
            if isinstance(state, _NextPurposeAction):
                if self.system_executor is None:
                    return self._purpose_terminal(state, "failed_terminal",
                        AgentError(code="system_executor_unavailable", retryable=False))
                purpose = (state.consumer_result.purpose_output or {}).get("purpose")
                budget = self._purpose_budget(task, str(purpose))
                executed = self.system_executor.execute_consumer_permission_request(
                    task, state.candidate_id, state.consumer_result,
                    permission_budget=budget, now=self.now(),
                )
                if executed.outcome != "executed":
                    if executed.error.code == "permission_request_failed":
                        next_state = self._permission_return_handoff(
                            task, state.consumer_run, state.consumer_result,
                            state.candidate_id, state.feedback_cycles,
                            failed_access_request=True,
                        )
                        if isinstance(next_state, OrchestrationResult):
                            return next_state
                        state = next_state
                    else:
                        return self._purpose_terminal(state,
                            _failure_status(executed.error), executed.error, executed)
                else:
                    next_state = self._purpose_access_request_state(task, state.consumer_run,
                        state.consumer_result, state.candidate_id, state.feedback_cycles)
                    if isinstance(next_state, OrchestrationResult):
                        return next_state
                    state = next_state
            if isinstance(state, _NextExecution):
                try:
                    current_context = refresh_context()
                    _validate_refreshed_task_context(task, current_context)
                except Exception as exc:
                    return self._deferred_result(_Deferred(state.audit_run,
                        "agent_context_refresh_failed", state.feedback_cycles,
                        _context_refresh_failure_detail(exc), _context_refresh_error(exc)))
                if self.system_executor is None:
                    return self._candidate_terminal(
                        state,
                        "failed_terminal",
                        AgentError(code="system_executor_unavailable", retryable=False),
                    )
                executed = self.system_executor.execute(
                    task, state.candidate_id, state.review_id, context=current_context
                )
                if executed.error.code == "business_state_changed":
                    state = self._business_revision(state)
                elif executed.error.code == "external_action_reconciliation_incomplete":
                    # Readback could not tell whether the earlier attempt took
                    # effect; sending again could duplicate it.
                    return self._candidate_terminal(
                        state, "needs_human", executed.error, executed
                    )
                elif executed.error.code == "external_action_input_invalid":
                    # Derive the correction from persisted execution evidence,
                    # including after a process restart.
                    continue
                elif (
                    executed.outcome == "failed"
                    and executed.error.code == "external_action_uncertain"
                    and (receipt_feedback := _message_receipt_feedback(state.consumer_result))
                ):
                    state = _NextConsumer(
                        state.consumer_run.proposal_revision + 1,
                        state.audit_run.id,
                        receipt_feedback,
                        stage_index=state.consumer_result.stage_index,
                        predecessor_review_id=state.consumer_result.predecessor_review_id,
                    )
                elif (
                    executed.outcome == "executed"
                    and (state.consumer_result.purpose_output or {}).get("action") == "request_access"
                ):
                    next_state = self._purpose_retry_state(task, state, request_completed=True)
                    if isinstance(next_state, OrchestrationResult):
                        return next_state
                    state = next_state
                elif (
                    executed.outcome != "executed"
                    or not state.consumer_result.continue_after_execution
                ):
                    status = (
                        _failure_status(executed.error)
                        if executed.outcome == "failed"
                        else executed.outcome
                    )
                    return self._candidate_terminal(
                        state, status, executed.error, executed
                    )
                elif state.consumer_result.stage_index + 1 >= MAX_EXECUTION_STAGES:
                    return self._candidate_terminal(
                        state,
                        "failed_terminal",
                        AgentError(
                            code="execution_stage_limit_reached", retryable=False
                        ),
                        executed,
                    )
                else:
                    state = _NextConsumer(
                        state.consumer_run.proposal_revision + 1,
                        state.audit_run.id,
                        None,
                        stage_index=state.consumer_result.stage_index + 1,
                        predecessor_review_id=state.review_id,
                    )
            role = (
                AgentRole.CONSUMER
                if isinstance(state, _NextConsumer)
                else AgentRole.AUDIT
            )
            key = (role, state.proposal_revision)
            bound = 1 if state.deferred_error_code else MAX_ROLE_ATTEMPTS_PER_PROCESS
            if attempts.get(key, 0) >= bound:
                return self._retry_exhausted_result(
                    task, role=role, proposal_revision=state.proposal_revision
                )
            if isinstance(state, _NextConsumer):
                purpose = purpose_for_context(context, task)
                budget = self._purpose_budget(task, purpose)
                saved = budget.state()
                if saved and not saved.get("closed") and not state.permission_return_required:
                    current_time = self.now()
                    try:
                        budget._check(saved, current_time)
                        delay = (utc_time(saved["next_at"]) - current_time).total_seconds()
                        if delay > 0:
                            return self._deferred_result(_Deferred(None, RETRY_REQUESTED,
                                self._feedback_cycles(task), retry_after_seconds=delay))
                        next_turn = self.store.next_agent_run_turn_attempt(
                            task.id, task.execution_generation, role=AgentRole.CONSUMER,
                            proposal_revision=state.proposal_revision,
                        )
                        budget.reserve(f"{task.id}:{task.execution_generation}:{state.proposal_revision}:{next_turn}", current_time)
                    except RetryBudgetExhausted as exc:
                        if self._manual_permission_access_check(task, purpose, saved):
                            pass
                        else:
                            exhausted = self._permission_wait_exhausted(
                                task, str(exc), purpose=purpose
                            )
                            if isinstance(exhausted, OrchestrationResult):
                                return exhausted
                            state = exhausted
            attempts[key] = attempts.get(key, 0) + 1
            try:
                fresh = refresh_context()
                _validate_refreshed_task_context(task, fresh)
                fresh = self._with_persisted_evidence(task, fresh, state)
            except Exception as exc:
                return self._deferred_result(
                    _Deferred(
                        None,
                        "agent_context_refresh_failed",
                        self._feedback_cycles(task),
                        _context_refresh_failure_detail(exc),
                        _context_refresh_error(exc),
                    )
                )
            try:
                if isinstance(state, _NextConsumer):
                    fresh = replace(
                        fresh,
                        stage_index=state.stage_index,
                        predecessor_review_id=state.predecessor_review_id,
                        permission_return_required=state.permission_return_required,
                    )
                    self.consumer.run(
                        task,
                        fresh,
                        proposal_revision=state.proposal_revision,
                        parent_agent_run_id=state.parent_run_id,
                        feedback=state.feedback,
                    )
                else:
                    consumer_parent = self._validate_audit_parent(task, state)
                    if task.channel == "scheduled":
                        generation_runs = self.store.list_agent_runs_for_task_generation(
                            task.id, task.execution_generation
                        )
                        scheduled_work_receipts = []
                        for consumer_run in generation_runs:
                            if consumer_run.role is not AgentRole.CONSUMER:
                                continue
                            event_run = self.store.get_agent_run(
                                consumer_run.id, load_events=True
                            ) or consumer_run
                            scheduled_work_receipts.extend(
                                _scheduled_consumer_work_receipts(task, event_run)
                            )
                    else:
                        scheduled_work_receipts = ()
                    previous_review = (
                        self.store.get_candidate_review_for_audit_run(consumer_parent.parent_agent_run_id)
                        if consumer_parent.parent_agent_run_id else None
                    )
                    previous_result = (
                        AuditAgentResult.model_validate_json(previous_review["result_json"])
                        if previous_review else None
                    )
                    self.audit.run(
                        task,
                        AuditTurnContext(
                            task=fresh,
                            proposal_revision=state.proposal_revision,
                            operation_id=_operation_id(task, state.proposal_revision),
                            candidate=state.candidate,
                            candidate_digest=state.candidate_digest,
                            audit_rules="",
                            scheduled_work_receipts=tuple(scheduled_work_receipts),
                            previous_revision_review=(
                                previous_result if previous_result is not None
                                and previous_result.outcome in (AuditOutcome.RETURN, AuditOutcome.REJECT)
                                else None
                            ),
                        ),
                        turn_attempt=state.turn_attempt,
                        parent_agent_run_id=state.parent_run_id,
                    )
            except (RuntimeError, ResultParseError) as exc:
                if str(exc) in {
                    "agent_run_unavailable",
                    "audit_consumer_parent_invalid",
                    "codex_session_locked",
                    "runtime_provider_unreachable",
                }:
                    return self._deferred_result(
                        _Deferred(None, str(exc), self._feedback_cycles(task))
                    )
                # The runner persists its classified failure before raising; derive
                # the next bounded technical attempt from that durable run.
                if not self.store.list_agent_runs_for_task_generation(
                    task.id, task.execution_generation, load_events=False
                ):
                    raise
        return self._deferred_result(
            _Deferred(None, "agent_turn_limit_reached", self._feedback_cycles(task))
        )

    def _validate_audit_parent(self, task: ReplyTask, state: _NextAudit) -> AgentRun:
        parent = self.store.get_agent_run(state.parent_run_id, load_events=False)
        if (
            parent is None
            or parent.reply_task_id != task.id
            or parent.execution_generation != task.execution_generation
            or parent.role is not AgentRole.CONSUMER
            or parent.proposal_revision != state.proposal_revision
            or parent.status != "completed"
        ):
            raise RuntimeError("audit_consumer_parent_invalid")
        return parent

    def _consumer_result(self, run: AgentRun) -> ConsumerAgentResult:
        candidate = self.store.adopted_candidate_for_consumer_run(run.id)
        if candidate is None:
            raise ValueError("completed Consumer candidate unavailable")
        return parse_persisted_consumer_result(candidate["candidate_json"])

    def _audit_result(self, run: AgentRun) -> AuditAgentResult:
        review = self.store.get_candidate_review_for_audit_run(run.id)
        if review is None:
            raise ValueError("completed Audit review unavailable")
        return AuditAgentResult.model_validate_json(review["result_json"])

    def _derive_state(self, task: ReplyTask):
        runs = self.store.list_agent_runs_for_task_generation(
            task.id, task.execution_generation, load_events=False
        )
        consumers = sorted(
            (r for r in runs if r.role is AgentRole.CONSUMER),
            key=lambda r: (r.proposal_revision, r.turn_attempt, r.id),
        )
        if not consumers:
            return _NextConsumer(0, None, None)
        consumer = consumers[-1]
        # A later technical turn cannot erase the durable complete candidate
        # in this exact revision and parent lineage. Its failure remains history.
        for prior in reversed(consumers):
            if (prior.proposal_revision, prior.parent_agent_run_id) != (
                consumer.proposal_revision, consumer.parent_agent_run_id
            ) or prior.status != "completed":
                continue
            try:
                completed = self._consumer_result(prior)
            except ValueError:
                continue
            if completed.outcome is not ConsumerOutcome.FAILED:
                consumer = prior
                break
        cycles = self._feedback_cycles_by_runs(runs)
        technical = self._technical_state(task, consumer, cycles)
        if technical is not None:
            if isinstance(technical, _Deferred):
                return technical
            if technical.status != "failed_retryable":
                return technical
            parent = (
                self.store.get_agent_run(consumer.parent_agent_run_id, load_events=False)
                if consumer.parent_agent_run_id
                else None
            )
            feedback = (
                self._audit_result(parent).feedback
                if parent and parent.status == "completed"
                else None
            )
            if feedback is None and parent and parent.status == "completed":
                execution = self.store.get_candidate_execution(parent.parent_agent_run_id)
                if execution:
                    feedback = _action_validation_feedback(
                        SystemExecutionResult.model_validate_json(execution["result_json"])
                    )
            if feedback is None and parent and parent.status == "completed":
                uncertain_delivery = self._uncertain_message_delivery(parent)
                feedback = (
                    uncertain_delivery["feedback"]
                    if uncertain_delivery is not None else None
                )
            # Technical attempts stay in the same revision and use its original
            # parent; they do not spend a content feedback cycle.
            return _NextConsumer(
                consumer.proposal_revision,
                consumer.parent_agent_run_id,
                feedback,
                technical.error.code if _is_waiting_failure(technical.error) else "",
                **self._stage_for_parent(parent),
                permission_return_required=self._is_permission_return_turn(task, consumer),
            )
        try:
            result = self._consumer_result(consumer)
        except ValueError:
            return self._run_terminal(
                consumer, "failed_terminal",
                AgentError(code="completed_consumer_candidate_unavailable", retryable=False), cycles,
            )
        if result.outcome is ConsumerOutcome.FAILED:
            return self._run_terminal(
                consumer, _failure_status(result.error), result.error, cycles, result
            )
        parent = (
            self.store.get_agent_run(consumer.parent_agent_run_id, load_events=False)
            if consumer.parent_agent_run_id
            else None
        )
        if parent:
            previous = self._audit_result(parent)
            expected_stage = self._stage_for_parent(parent)
            if (
                result.stage_index != expected_stage["stage_index"]
                or result.predecessor_review_id
                != expected_stage["predecessor_review_id"]
            ):
                return self._run_terminal(
                    consumer,
                    "failed_terminal",
                    AgentError(code="candidate_stage_lineage_invalid", retryable=False),
                    cycles,
                    result,
                )
            if previous.outcome is AuditOutcome.REJECT:
                original = self.store.adopted_candidate_for_consumer_run(
                    parent.parent_agent_run_id
                )
                if original is None or not rejected_content_changed(
                    original["candidate_json"], result
                ):
                    return self._run_terminal(
                        consumer,
                        "failed_terminal",
                        AgentError(
                            code="rejected_candidate_unchanged", retryable=False
                        ),
                        cycles,
                        result,
                    )
        elif result.stage_index != 0 or result.predecessor_review_id is not None:
            return self._run_terminal(
                consumer,
                "failed_terminal",
                AgentError(code="candidate_stage_lineage_invalid", retryable=False),
                cycles,
                result,
            )
        candidate = self.store.persist_review_candidate(task, consumer, result)
        purpose_action = (result.purpose_output or {}).get("action")
        if purpose_action == "request_access":
            return self._purpose_access_request_state(
                task, consumer, result, candidate["id"], cycles,
            )
        if purpose_action == "retry":
            return self._purpose_retry_from_consumer(
                task, consumer, result, candidate["id"], cycles,
            )
        audits = sorted(
            (
                r
                for r in runs
                if r.role is AgentRole.AUDIT and r.parent_agent_run_id == consumer.id
            ),
            key=lambda r: (r.turn_attempt, r.id),
        )
        if not audits:
            return _NextAudit(
                consumer.proposal_revision,
                0,
                consumer.id,
                result,
                candidate["id"],
                candidate["candidate_digest"],
            )
        audit = audits[-1]
        technical = self._technical_state(task, audit, cycles)
        if technical is not None:
            if (
                isinstance(technical, _Deferred)
                or technical.status != "failed_retryable"
            ):
                return technical
            return _NextAudit(
                consumer.proposal_revision,
                audit.turn_attempt + 1,
                consumer.id,
                result,
                candidate["id"],
                candidate["candidate_digest"],
                technical.error.code if _is_waiting_failure(technical.error) else "",
            )
        try:
            review_result = self._audit_result(audit)
        except ValueError:
            return self._run_terminal(
                audit, "failed_terminal",
                AgentError(code="completed_audit_result_unavailable", retryable=False), cycles, result,
            )
        if review_result.outcome is AuditOutcome.FAILED:
            return self._run_terminal(
                audit,
                _failure_status(review_result.error),
                review_result.error,
                cycles,
                result,
                review_result,
            )
        if (
            review_result.proposal_revision != consumer.proposal_revision
            or review_result.candidate_digest != candidate["candidate_digest"]
        ):
            return self._run_terminal(
                audit,
                "failed_terminal",
                AgentError(code="candidate_review_binding_invalid", retryable=False),
                cycles,
                result,
                review_result,
            )
        prior_review = self.store.get_candidate_review_for_audit_run(audit.id)
        if candidate["invalidated_at"]:
            execution = self.store.get_candidate_execution(candidate["id"])
            if execution and execution["result_json"]:
                result_after_execution = SystemExecutionResult.model_validate_json(execution["result_json"])
                if result_after_execution.error.code == "business_state_changed" and prior_review:
                    return self._business_revision(_NextExecution(consumer, audit, result, review_result, candidate["id"], prior_review["id"], cycles))
            return self._run_terminal(audit, "failed_terminal", AgentError(code="review_candidate_invalidated", retryable=False), cycles, result, review_result)
        review = self.store.record_candidate_review(
            candidate["id"], audit.id, review_result
        )
        stage_cycles = self._feedback_cycles_by_runs(
            runs, stage_index=result.stage_index
        )
        if review_result.outcome in (AuditOutcome.RETURN, AuditOutcome.REJECT):
            if stage_cycles > MAX_CONTENT_FEEDBACK_CYCLES:
                return self._run_terminal(
                    audit,
                    "failed_terminal",
                    AgentError(code="audit_revision_exhausted", retryable=False),
                    cycles,
                    result,
                    review_result,
                )
            return _NextConsumer(
                consumer.proposal_revision + 1,
                audit.id,
                review_result.feedback,
                stage_index=result.stage_index,
                predecessor_review_id=result.predecessor_review_id,
                permission_return_required=self._is_permission_return_turn(task, consumer),
            )
        current = self.store.current_reviewed_candidate(
            task.id, task.execution_generation
        )
        if current is None:
            # A supplement is preserved and the standard user-input rerun path
            # creates a new generation; this old candidate cannot execute.
            return self._run_terminal(
                audit,
                "failed_terminal",
                AgentError(code="review_candidate_invalidated", retryable=False),
                cycles,
                result,
                review_result,
            )
        state = _NextExecution(
            consumer,
            audit,
            result,
            review_result,
            candidate["id"],
            review["id"],
            cycles,
        )
        if (
            result.outcome is ConsumerOutcome.NEEDS_HUMAN
            and not current["selection_id"]
        ):
            return self._candidate_terminal(state, "needs_human", review_result.error)
        if result.outcome is ConsumerOutcome.RETRY:
            return self._purpose_retry_state(task, state)
        if result.outcome is ConsumerOutcome.NO_ACTION:
            uncertain_delivery = self._uncertain_message_delivery(parent)
            if uncertain_delivery is not None:
                if (
                    consumer.proposal_revision
                    - uncertain_delivery["proposal_revision"]
                    >= MAX_UNCERTAIN_DELIVERY_REVISIONS
                ):
                    return self._candidate_terminal(
                        state,
                        "failed_terminal",
                        AgentError(code="external_action_uncertain", retryable=False),
                    )
                return _NextConsumer(
                    consumer.proposal_revision + 1,
                    audit.id,
                    uncertain_delivery["feedback"],
                    stage_index=result.stage_index,
                    predecessor_review_id=result.predecessor_review_id,
                )
            return self._candidate_terminal(state, "no_action", review_result.error)
        execution = self.store.get_candidate_execution(candidate["id"])
        if execution and execution["status"] == "uncertain":
            feedback = _message_receipt_feedback(result)
            if feedback is not None:
                return _NextConsumer(
                    consumer.proposal_revision + 1,
                    audit.id,
                    feedback,
                    stage_index=result.stage_index,
                    predecessor_review_id=result.predecessor_review_id,
                )
        if execution and execution["status"] in (
            "done",
            "skipped",
            "failed",
        ):
            executed = SystemExecutionResult.model_validate_json(
                execution["result_json"]
            )
            if executed.error.code == "external_action_input_invalid":
                invalid_attempts = 0
                for run in runs:
                    if run.role is not AgentRole.CONSUMER:
                        continue
                    prior = self.store.get_candidate_execution(run.id)
                    if prior and SystemExecutionResult.model_validate_json(prior["result_json"]).error.code == "external_action_input_invalid":
                        invalid_attempts += 1
                if invalid_attempts >= MAX_AUTOMATIC_ATTEMPTS:
                    return self._candidate_terminal(state, "failed_terminal", executed.error, executed)
                return _NextConsumer(
                    consumer.proposal_revision + 1,
                    audit.id,
                    _action_validation_feedback(executed),
                    stage_index=result.stage_index,
                    predecessor_review_id=result.predecessor_review_id,
                )
            if executed.outcome == "executed" and (result.purpose_output or {}).get("action") == "request_access":
                return self._purpose_retry_state(task, state, request_completed=True)
            if executed.outcome == "executed" and result.continue_after_execution:
                if result.stage_index + 1 >= MAX_EXECUTION_STAGES:
                    return self._candidate_terminal(
                        state,
                        "failed_terminal",
                        AgentError(
                            code="execution_stage_limit_reached", retryable=False
                        ),
                        executed,
                    )
                return _NextConsumer(
                    consumer.proposal_revision + 1,
                    audit.id,
                    None,
                    stage_index=result.stage_index + 1,
                    predecessor_review_id=review["id"],
                )
            status = (
                _failure_status(executed.error)
                if executed.outcome == "failed"
                else executed.outcome
            )
            return self._candidate_terminal(state, status, executed.error, executed)
        return state

    def _purpose_budget(self, task, purpose):
        return PurposeRetryBudget(self.store,
            task.business_object_key or f"reply-task:{task.id}", purpose)

    def _wake_oa_permission_wait(self, task: ReplyTask) -> None:
        input_id = task.claimed_input_id or task.current_input_id
        if not input_id or not task.conversation_id.startswith("oa_pending_scan:"):
            return
        budget = self._purpose_budget(task, "oa")
        saved = budget.state()
        if (
            not saved or saved.get("closed") or not saved.get("next_at")
            or input_id <= saved.get("latest_evidence_input_id", 0)
        ):
            return
        source = json.loads(task.trigger_message_json).get("raw_payload", {})
        if source.get("source") != "oa_pending_scan":
            return
        process_id = source.get("processInstanceId")
        if source.get("oa_review_has_new_evidence") is not True and not (
            process_id and is_queued_oa_review_request(
                self.store, process_id, task.trigger_message_id
            )
        ):
            return
        for item in self.store.list_reply_task_inputs(task.id):
            if item["id"] == input_id and item["trigger_message_id"] == task.trigger_message_id:
                budget.wake_for_oa_input(
                    input_id=input_id, received_at=utc_time(item["created_at"]), now=self.now()
                )
                break

    def _manual_permission_access_check(self, task, purpose, saved) -> bool:
        """Allow one explicit post-grant read without extending the retry budget."""
        attempt_id = int(getattr(task, "manual_rerun_attempt_id", 0) or 0)
        if not attempt_id:
            return False
        attempt = self.store.get_reply_attempt(attempt_id)
        if (
            attempt is None
            or str(getattr(attempt, "send_status", "")).lower() != "blocked"
            or getattr(attempt, "send_error", "") != RETRY_EXHAUSTED
        ):
            return False
        prior_run = self.store.get_agent_run(attempt.agent_run_id, load_events=False) if attempt.agent_run_id else None
        if (
            prior_run is None
            or prior_run.role is not AgentRole.CONSUMER
            or prior_run.execution_generation == task.execution_generation
        ):
            return False
        if (
            saved.get("count", 0) < MAX_PURPOSE_RETRIES
            and self.now() < utc_time(saved.get("deadline", "9999-12-31T23:59:59+00:00"))
        ):
            return False
        current_runs = self.store.list_agent_runs_for_task_generation(
            task.id, task.execution_generation, load_events=False
        )
        if current_runs:
            return False
        return self._purpose_budget(task, purpose).claim_manual_access_check(
            attempt_id=attempt_id,
            generation=task.execution_generation,
            now=self.now(),
        )

    def _permission_wait_exhausted(self, task, detail, *, purpose="oa",
                                   run_id: int | None = None):
        if not run_id:
            runs = self.store.list_agent_runs_for_task_generation(
                task.id, task.execution_generation, load_events=False
            )
            consumers = [run for run in runs if run.role is AgentRole.CONSUMER and run.status == "completed"]
            if consumers:
                run_id = max(consumers, key=lambda run: run.id).id
        if not run_id and purpose == "oa":
            budget = self._purpose_budget(task, "oa")
            turn = {"proposal_revision": 0, "parent_run_id": None,
                    "stage_index": 0, "predecessor_review_id": None}
            if not budget.claim_oa_return_turn(
                source_consumer_run_id=0, now=self.now(),
                bootstrap_without_source=True, reply_task_id=task.id,
                execution_generation=task.execution_generation, **turn,
            ):
                return OrchestrationResult(
                    "needs_human", 0, AgentRole.CONSUMER,
                    "OA permission retry exhausted, but no source run can be bound to a return proposal",
                    AgentError(), self._feedback_cycles(task),
                )
            return _NextConsumer(
                proposal_revision=0, parent_run_id=None, feedback=None,
                stage_index=0, predecessor_review_id=None,
                permission_return_required=True,
            )
        if not run_id and task.business_object_key:
            # A repeated fresh trigger after an already-claimed return turn
            # must wait on the original run instead of sending another return.
            run_id = self.store.latest_completed_consumer_run_id_for_business_object(
                task.business_object_key
            )
        if not run_id:
            return OrchestrationResult(
                "permission_blocked", 0, AgentRole.CONSUMER, detail,
                AgentError(code=RETRY_EXHAUSTED, retryable=False),
                self._feedback_cycles(task),
            )
        return OrchestrationResult(
            "permission_blocked", run_id, AgentRole.CONSUMER,
            detail, AgentError(code=RETRY_EXHAUSTED, retryable=False),
            self._feedback_cycles(task),
        )

    def _permission_return_handoff(
        self, task, consumer, result, candidate_id, cycles, *, failed_access_request=False,
        proposal_revision=None, parent_run_id=None, stage_index=None,
        predecessor_review_id=None,
    ):
        purpose = (result.purpose_output or {}).get("purpose", "oa")
        if purpose != "oa":
            return self._permission_wait_exhausted(
                task, "permission retry exhausted outside an OA review", run_id=consumer.id
            )
        budget = self._purpose_budget(task, purpose)
        turn = {
            "proposal_revision": (consumer.proposal_revision if proposal_revision is None
                                  else proposal_revision),
            "parent_run_id": (consumer.parent_agent_run_id if parent_run_id is None
                              else parent_run_id),
            "stage_index": (result.stage_index if stage_index is None else stage_index),
            "predecessor_review_id": (result.predecessor_review_id
                                      if predecessor_review_id is None
                                      else predecessor_review_id),
        }
        if not budget.claim_oa_return_turn(
            source_consumer_run_id=consumer.id,
            now=self.now(),
            failed_access_request=failed_access_request,
            reply_task_id=task.id,
            execution_generation=task.execution_generation,
            **turn,
        ):
            return OrchestrationResult(
                "needs_human", consumer.id, AgentRole.CONSUMER,
                "OA return proposal was not produced after permission handling was exhausted",
                AgentError(), cycles, consumer_result=result, candidate_id=candidate_id,
            )
        persisted_turn = (budget.state() or {}).get("oa_return_turn") or turn
        return _NextConsumer(
            proposal_revision=persisted_turn["proposal_revision"],
            parent_run_id=persisted_turn["parent_run_id"],
            feedback=None,
            stage_index=persisted_turn["stage_index"],
            predecessor_review_id=persisted_turn["predecessor_review_id"],
            permission_return_required=True,
        )

    def _is_permission_return_turn(self, task, consumer):
        state = self._purpose_budget(task, "oa").state() or {}
        turn = state.get("oa_return_turn") or {}
        if not turn:
            return False
        if turn.get("reply_task_id") is not None:
            return bool(
                turn.get("reply_task_id") == task.id == consumer.reply_task_id
                and turn.get("execution_generation") == task.execution_generation
                == consumer.execution_generation
                and consumer.proposal_revision >= turn.get("proposal_revision", 0)
            )
        # Older reservations predate task/generation fields; their source run
        # provides the same binding without changing persisted legacy state.
        source_id = state.get("oa_return_source_consumer_run_id")
        source = self.store.get_agent_run(int(source_id), load_events=False) if source_id else None
        return bool(
            source
            and source.reply_task_id == task.id == consumer.reply_task_id
            and source.execution_generation == task.execution_generation
            == consumer.execution_generation
            and consumer.proposal_revision >= turn.get("proposal_revision", 0)
        )

    def _purpose_terminal(self, state, status, error, execution=None):
        return OrchestrationResult(status, state.consumer_run.id, AgentRole.CONSUMER,
            execution.summary if execution else state.consumer_result.summary,
            error, state.feedback_cycles, consumer_result=state.consumer_result,
            execution_result=execution, candidate_id=state.candidate_id)

    def _purpose_access_request_state(self, task, consumer, result, candidate_id, cycles):
        output = result.purpose_output or {}
        target = output.get("target") or {}
        file_id = target.get("file_id")
        budget = self._purpose_budget(task, output.get("purpose", "oa"))
        request = budget.access_request_for_file(file_id) if isinstance(file_id, str) else None
        if request is not None and request.get("status") == "verified":
            try:
                wake = budget.schedule(request["action_key"], utc_time(request["created_at"]),
                    f"consumer:{consumer.id}", self.now())
            except RetryBudgetExhausted:
                return self._permission_return_handoff(
                    task, consumer, result, candidate_id, cycles
                )
            delay = (wake - self.now()).total_seconds()
            if delay > 0:
                return self._deferred_result(_Deferred(None, RETRY_REQUESTED, cycles,
                    retry_after_seconds=delay))
            return _NextConsumer(consumer.proposal_revision, consumer.parent_agent_run_id,
                None, stage_index=result.stage_index,
                predecessor_review_id=result.predecessor_review_id)
        if request is not None:
            if request.get("status") in {"dispatching", "uncertain"}:
                return _NextPurposeAction(consumer, result, candidate_id, cycles)
            if request.get("status") == "failed":
                return self._permission_return_handoff(
                    task, consumer, result, candidate_id, cycles,
                    failed_access_request=True,
                )
            return self._purpose_terminal(_NextPurposeAction(consumer, result, candidate_id, cycles),
                "failed_terminal", AgentError(code="permission_request_" + request.get("status", "uncertain"), retryable=False))
        return _NextPurposeAction(consumer, result, candidate_id, cycles)

    def _purpose_retry_from_consumer(self, task, consumer, result, candidate_id, cycles):
        output = result.purpose_output or {}
        purpose, refs = output.get("purpose", "oa"), output.get("evidence_refs", [])
        try:
            receipt, requested_at = verified_access_request(self.store, task, refs)
            wake = self._purpose_budget(task, purpose).schedule(
                receipt, requested_at, f"consumer:{consumer.id}", self.now())
        except RetryBudgetExhausted:
            return self._permission_return_handoff(
                task, consumer, result, candidate_id, cycles
            )
        except ValueError as exc:
            return OrchestrationResult("failed_terminal", consumer.id, AgentRole.CONSUMER,
                str(exc), AgentError(code="consumer_retry_receipt_invalid", source_code=str(exc)),
                cycles, consumer_result=result, candidate_id=candidate_id)
        delay = (wake - self.now()).total_seconds()
        if delay > 0:
            return self._deferred_result(_Deferred(None, RETRY_REQUESTED, cycles,
                retry_after_seconds=delay))
        return _NextConsumer(consumer.proposal_revision, consumer.parent_agent_run_id,
            None, stage_index=result.stage_index,
            predecessor_review_id=result.predecessor_review_id)

    def _purpose_retry_state(self, task, state, *, request_completed=False):
        if request_completed and state.consumer_result.stage_index + 1 >= MAX_EXECUTION_STAGES:
            return self._candidate_terminal(state, "failed_terminal", AgentError(code="execution_stage_limit_reached"))
        output = state.consumer_result.purpose_output
        purpose = output["purpose"]
        refs = output["evidence_refs"]
        if request_completed:
            refs = [row["external_action_key"]
                    for row in self.store.list_verified_candidate_actions(task.id)
                    if row["candidate_id"] == state.candidate_id]
        try:
            receipt, requested_at = verified_access_request(self.store, task, refs)
            wake = self._purpose_budget(task, purpose).schedule(
                receipt, requested_at, str(state.review_id), self.now())
        except RetryBudgetExhausted:
            return self._permission_return_handoff(
                task, state.consumer_run, state.consumer_result,
                state.candidate_id, state.feedback_cycles,
                proposal_revision=state.consumer_run.proposal_revision + 1,
                parent_run_id=state.audit_run.id,
                **self._stage_for_parent(state.audit_run),
            )
        except ValueError as exc:
            return self._candidate_terminal(state, "failed_terminal", AgentError(code="consumer_retry_receipt_invalid", source_code=str(exc)))
        delay = (wake - self.now()).total_seconds()
        if delay > 0:
            return self._deferred_result(_Deferred(None, RETRY_REQUESTED,
                state.feedback_cycles, retry_after_seconds=delay))
        if request_completed:
            return _NextConsumer(state.consumer_run.proposal_revision + 1,
                state.audit_run.id, None, stage_index=state.consumer_result.stage_index + 1,
                predecessor_review_id=state.review_id)
        return _NextConsumer(state.consumer_run.proposal_revision + 1,
            state.audit_run.id, None, stage_index=state.consumer_result.stage_index,
            predecessor_review_id=state.consumer_result.predecessor_review_id)

    def _with_persisted_evidence(self, task, context, state):
        receipts = {receipt.receipt_id: receipt for receipt in context.prior_receipts}
        for row in self.store.list_verified_candidate_actions(task.id):
            receipts[row["external_action_key"]] = PriorReceipt(
                receipt_id=row["external_action_key"], operation=row["operation"],
                summary=json.dumps({"stage_index": row["stage_index"],
                    "action_identity": row["action_identity"],
                    "target": json.loads(row["target_identifiers_json"]),
                    "result": json.loads(row["provider_result_json"])}, ensure_ascii=False),
                completed=True,
            )
        changes = context.business_state_changes
        budget = self._purpose_budget(task, purpose_for_context(context, task)).state()
        if budget:
            changes = changes + ({"purpose_retry_budget": budget},)
            access_by_key = {item.get("action_key"): item
                for item in budget.get("access_requests", []) if item.get("action_key")}
            for item in budget.get("receipts", []):
                receipt = item.get("receipt")
                if not isinstance(receipt, str) or not receipt:
                    continue
                access = access_by_key.get(receipt, {})
                receipts[receipt] = PriorReceipt(
                    receipt_id=receipt, operation="dingtalk-oa.comment",
                    summary=json.dumps({"state": "verified", "file_id": access.get("file_id"),
                        "requested_at": item.get("requested_at"),
                        "provider_result": access.get("result", {})}, ensure_ascii=False),
                    completed=True,
                )
        parent_id = state.parent_run_id
        review = self.store.get_candidate_review_for_audit_run(parent_id) if parent_id else None
        execution = self.store.get_candidate_execution(review["candidate_id"]) if review else None
        if execution and execution["result_json"]:
            result = SystemExecutionResult.model_validate_json(execution["result_json"])
            if result.error.code == "business_state_changed" and result.external_result:
                changes = (*changes, result.external_result.live_result_reference)
        uncertain_delivery = self._uncertain_message_delivery(
            self.store.get_agent_run(parent_id, load_events=False)
            if parent_id else None
        )
        if uncertain_delivery is not None:
            candidate_id = uncertain_delivery["candidate_id"]
            receipts[f"uncertain:{candidate_id}"] = PriorReceipt(
                receipt_id=f"uncertain:{candidate_id}",
                operation="dingtalk_message_delivery_verification",
                summary=json.dumps({
                    "state": "uncertain",
                    "instruction": (
                        "A prior accepted message send has no verified delivery receipt. "
                        "Reconcile its provider task/readback before proposing any new send."
                    ),
                    "execution_summary": uncertain_delivery["execution_summary"],
                }, ensure_ascii=False),
                completed=False,
            )
        return replace(context,
            prior_receipts=tuple(receipts.values()),
            prior_human_decisions=tuple(self.store.list_human_decision_evidence(task.id)),
            business_state_changes=changes,
        )

    def _uncertain_message_delivery(self, audit_run):
        while audit_run is not None and audit_run.status == "completed":
            review = self.store.get_candidate_review_for_audit_run(audit_run.id)
            execution = (
                self.store.get_candidate_execution(review["candidate_id"])
                if review else None
            )
            if execution is not None and execution["status"] == "uncertain":
                original = (
                    self.store.get_agent_run(
                        audit_run.parent_agent_run_id, load_events=False
                    )
                    if audit_run.parent_agent_run_id else None
                )
                if original is not None and original.status == "completed":
                    result = self._consumer_result(original)
                    feedback = _message_receipt_feedback(result)
                    if feedback is not None:
                        execution_result = SystemExecutionResult.model_validate_json(
                            execution["result_json"]
                        )
                        return {
                            "candidate_id": review["candidate_id"],
                            "execution_summary": execution_result.summary,
                            "feedback": feedback,
                            "proposal_revision": original.proposal_revision,
                        }
            consumer = (
                self.store.get_agent_run(
                    audit_run.parent_agent_run_id, load_events=False
                )
                if audit_run.parent_agent_run_id else None
            )
            if consumer is None or not consumer.parent_agent_run_id:
                break
            audit_run = self.store.get_agent_run(
                consumer.parent_agent_run_id, load_events=False
            )
        return None

    def _business_revision(self, state: _NextExecution) -> _NextConsumer:
        adopted = self.store.get_review_candidate(state.consumer_run.id)
        if adopted is None:
            raise ValueError("completed Consumer adoption is missing")
        return _NextConsumer(
            state.consumer_run.proposal_revision + 1,
            state.audit_run.id,
            None,
            stage_index=adopted["stage_index"],
            predecessor_review_id=adopted["predecessor_review_id"],
        )

    def _stage_for_parent(self, parent: AgentRun | None) -> dict[str, object]:
        if parent is None:
            return {"stage_index": 0, "predecessor_review_id": None}
        previous_candidate = self._consumer_result(
            self.store.get_agent_run(parent.parent_agent_run_id, load_events=False)
        )
        review = self.store.get_candidate_review_for_audit_run(parent.id)
        if review is None:
            raise ValueError("Audit adoption is unavailable for stage context")
        adopted = self.store.get_review_candidate(review["candidate_id"])
        if adopted is None:
            raise ValueError("Consumer adoption is unavailable for stage context")
        execution = self.store.get_candidate_execution(review["candidate_id"])
        if (self._audit_result(parent).outcome is AuditOutcome.APPROVE
            and (
                previous_candidate.continue_after_execution
                or (previous_candidate.purpose_output or {}).get("action") == "request_access"
            )
            and execution and execution["status"] == "done"):
            review_id = review["id"]
            return {
                "stage_index": adopted["stage_index"] + 1,
                "predecessor_review_id": review_id,
            }
        return {
            "stage_index": adopted["stage_index"],
            "predecessor_review_id": adopted["predecessor_review_id"],
        }

    def _technical_state(self, task: ReplyTask, run: AgentRun, cycles: int):
        if run.status == "completed":
            return None
        if run.status == "running":
            if self.store.agent_run_lease_is_active(run.id):
                return _Deferred(run, "agent_run_active", cycles)
            self.store.fail_expired_agent_run(
                run.id,
                {"code": f"{run.role.value}_lease_expired", "retryable": True},
                expected_execution_generation=task.execution_generation,
            )
            run = self.store.get_agent_run(run.id, load_events=False)
        error = _run_error(run)
        if error.code == "provider_risk_rejected" or error.source_code == "provider_risk_rejected":
            return self._run_terminal(run, "failed_terminal", error.model_copy(update={"retryable":False}), cycles)
        if error.retryable and not error.authorization_required:
            runs = self.store.list_agent_runs_for_task_generation(
                task.id,
                task.execution_generation,
                load_events=False,
            )
            failed_turns = _consecutive_failed_turns([
                prior
                for prior in runs
                if prior.role is run.role
                and prior.proposal_revision == run.proposal_revision
            ])
            if failed_turns >= MAX_CONSECUTIVE_FAILED_TURNS:
                return self._retry_exhausted_result(
                    task,
                    role=run.role,
                    proposal_revision=run.proposal_revision,
                )
        if error.code in EXTERNAL_DEPENDENCY_WAIT_ERRORS and error.retryable:
            retry_after = self._dependency_retry_after_seconds(task, run, error.code)
            if task.error != error.code:
                return _Deferred(
                    run,
                    error.code,
                    cycles,
                    error.source_code or error.code,
                    error,
                    retry_after,
                )
            return self._run_terminal(
                run,
                "failed_retryable",
                error,
                cycles,
                retry_after_seconds=retry_after,
            )
        if (
            error.retryable
            and _is_waiting_failure(error)
            and not _retryable_route_error_can_resume(task, error)
        ):
            return _Deferred(run, error.code, cycles)
        return self._run_terminal(run, _failure_status(error), error, cycles)

    @staticmethod
    def _run_terminal(
        run,
        status,
        error,
        cycles,
        consumer=None,
        audit=None,
        *,
        retry_after_seconds=0.0,
    ):
        source = error.source_code or error.code
        summary = audit.summary if audit else consumer.summary if consumer else source
        if error.code:
            summary = f"{source}: {summary}" if source != summary else summary
        return OrchestrationResult(
            status,
            run.id,
            run.role,
            summary,
            error,
            cycles,
            consumer_result=consumer,
            audit_result=audit,
            feedback=audit.feedback if audit else None,
            retry_after_seconds=retry_after_seconds,
        )

    def _dependency_retry_after_seconds(
        self, task: ReplyTask, run: AgentRun, error_code: str
    ) -> float:
        runs = self.store.list_agent_runs_for_task_generation(
            task.id, task.execution_generation, load_events=False
        )
        failed_turns = 0
        for prior in sorted(
            (
                item
                for item in runs
                if item.role is run.role
                and item.proposal_revision == run.proposal_revision
            ),
            key=lambda item: (item.turn_attempt, item.id),
            reverse=True,
        ):
            if prior.status != "failed" or _run_error(prior).code != error_code:
                break
            failed_turns += 1
        return retry_delay_seconds(
            60,
            failed_turns - 1,
            max_delay_seconds=DEFAULT_MAX_RETRY_DELAY_SECONDS,
        )

    def _candidate_terminal(self, state, status, error, execution=None):
        output = state.consumer_result.purpose_output
        if output and output["action"] != "request_access" and status in {"executed", "no_action", "skipped"}:
            task = self.store.get_reply_task(state.consumer_run.reply_task_id)
            self._purpose_budget(task, output["purpose"]).close()
        return OrchestrationResult(
            status,
            state.audit_run.id,
            AgentRole.AUDIT,
            execution.summary if execution else state.consumer_result.summary,
            error,
            state.feedback_cycles,
            consumer_result=state.consumer_result,
            audit_result=state.audit_result,
            execution_result=execution,
            candidate_id=state.candidate_id,
            review_id=state.review_id,
        )

    def _feedback_cycles(self, task):
        return self._feedback_cycles_by_runs(
            self.store.list_agent_runs_for_task_generation(
                task.id, task.execution_generation, load_events=False
            )
        )

    def _feedback_cycles_by_runs(self, runs, stage_index=None):
        count = 0
        by_id = {r.id: r for r in runs}
        for run in runs:
            if run.role is not AgentRole.AUDIT or run.status != "completed":
                continue
            try:
                review = self._audit_result(run)
                parent = by_id.get(run.parent_agent_run_id)
                if review.outcome in (AuditOutcome.RETURN, AuditOutcome.REJECT) and (
                    stage_index is None
                    or (parent and self._consumer_result(parent).stage_index == stage_index)
                ):
                    count += 1
            except ValueError:
                continue
        return count

    def _retry_exhausted_result(
        self,
        task: ReplyTask,
        *,
        role: AgentRole,
        proposal_revision: int,
    ) -> OrchestrationResult:
        runs = self.store.list_agent_runs_for_task_generation(
            task.id,
            task.execution_generation,
            load_events=False,
        )
        latest = next(
            (
                run
                for run in reversed(runs)
                if run.role is role and run.proposal_revision == proposal_revision
            ),
            None,
        )
        if latest is None:
            raise RuntimeError("agent retry exhausted without a persisted role turn")
        # Keep the persisted run's real failure code.  The retry budget is an
        # orchestration detail and must not hide the source failure (for
        # example, a live OKR read failure) behind a generic wrapper.
        underlying = _run_error(latest)
        code = underlying.code or f"{role.value}_retry_exhausted"
        # The Agent's own wording is the only concrete cause of a
        # `agent_reported_failure`; keep it beside the code.
        cause = (
            f"{code} ({underlying.source_code})"
            if underlying.source_code and underlying.source_code != code
            else code
        )
        summary = code
        if code != f"{role.value}_retry_exhausted":
            summary = f"{cause}; {role.value} retry attempts exhausted"
        diagnostics = {
            "stage": underlying.stage,
            "source": underlying.source,
            "source_code": underlying.source_code,
        }
        failed_turns = _consecutive_failed_turns(
            [
                run
                for run in runs
                if run.role is role and run.proposal_revision == proposal_revision
            ]
        )
        if (
            underlying.retryable
            and not underlying.authorization_required
            and failed_turns >= MAX_CONSECUTIVE_FAILED_TURNS
        ):
            # Every pass reached the same wall. Scheduled executions and email
            # tasks hand the attempt back when they defer, so nothing else
            # counts these passes: 2026-09-26 an Audit turn on reply task
            # 385880 was run 310 times in one generation, each refusing to
            # resubmit an already executed proposal.
            return OrchestrationResult(
                status="failed_terminal",
                final_run_id=latest.id,
                final_role=role,
                summary=(
                    f"{cause}; {role.value} turns failed {failed_turns} times in a "
                    "row, retries stopped"
                ),
                error=AgentError(code=code, retryable=False, **diagnostics),
                feedback_cycles=self._feedback_cycles(task),
            )
        # Inner turn retries are only a transport/runtime budget. Preserve
        # the persisted error's retryability so the task-level worker can
        # apply the single exponential-backoff ceiling consistently.
        retry_after = 0.0
        if underlying.retryable and not underlying.authorization_required:
            retry_after = _next_pass_delay_seconds(failed_turns)
        return OrchestrationResult(
            status=_failure_status(underlying),
            final_run_id=latest.id,
            final_role=role,
            summary=summary,
            error=AgentError(
                code=code,
                retryable=underlying.retryable,
                authorization_required=underlying.authorization_required,
                **diagnostics,
            ),
            feedback_cycles=self._feedback_cycles(task),
            retry_after_seconds=retry_after,
        )

    @staticmethod
    def _deferred_result(state: _Deferred) -> OrchestrationResult:
        run = state.run
        summary = state.detail or state.code
        if state.code == "confirmation_required":
            summary = (
                "外部提供方拒绝执行：需要运行时确认；这不是业务决策，未执行外部动作。"
            )
        return OrchestrationResult(
            status=_failure_status(state.source_error) if state.source_error else "failed_retryable",
            final_run_id=run.id if run is not None else 0,
            final_role=run.role if run is not None else AgentRole.CONSUMER,
            summary=summary,
            error=state.source_error or AgentError(
                code=state.code,
                retryable=True,
            ),
            feedback_cycles=state.feedback_cycles,
            retry_after_seconds=state.retry_after_seconds,
        )


def _validate_refreshed_task_context(
    task: ReplyTask, context: AgentTaskContext
) -> None:
    if not isinstance(context, AgentTaskContext) or (
        context.task_id,
        context.channel,
        context.conversation_id,
        context.trigger_message_id,
    ) != (task.id, task.channel, task.conversation_id, task.trigger_message_id):
        raise ValueError("refreshed agent context does not match reply task")


def _context_refresh_error(exc: Exception) -> AgentError:
    from app.dws_client import DwsError
    return AgentError(
        code="agent_context_refresh_failed",
        retryable=exc.retryable_external_dependency if isinstance(exc, DwsError) else True,
        authorization_required=isinstance(exc, DwsError) and (exc.needs_authorization or exc.needs_login),
        stage="context_refresh",
        source=str(getattr(exc, "server_key", "") or type(exc).__name__),
        source_code=str(getattr(exc, "code", "") or ""),
    )


def _context_refresh_failure_detail(exc: Exception) -> str:
    from app.agent_turn_runner import _runtime_failure_detail
    return f"agent_context_refresh_failed: {_runtime_failure_detail(exc)}"


def _operation_id(task: ReplyTask, revision: int) -> str:
    return f"agent-task:{task.id}:{task.execution_generation}:proposal:{revision}"


def _action_validation_feedback(execution: SystemExecutionResult) -> AuditFeedback | None:
    if execution.error.code != "external_action_input_invalid":
        return None
    evidence = execution.external_result.live_result_reference if execution.external_result else {}
    return AuditFeedback(
        rule="Local send validation failed before dispatch; the message was not sent.",
        observation=json.dumps(evidence, ensure_ascii=False),
        requested_revision="Correct the action parameters from verified source identities and submit a new candidate for Audit. Do not repeat the rejected parameters or repeat already verified actions.",
    )


def _message_receipt_feedback(result: ConsumerAgentResult) -> AuditFeedback | None:
    proposal = result.proposal
    if proposal is None or len(proposal.actions) != 1:
        return None
    action = proposal.actions[0]
    if action.capability != "dingtalk-chat" or action.operation not in {
        "send_message", "send_group_message", "send_direct_message", "reply_to_message",
    }:
        return None
    return AuditFeedback(
        rule="A message send without a verified provider receipt is not successful.",
        observation=(
            "System Execution accepted this message action but could not verify that it "
            "was delivered."
        ),
        requested_revision=(
            "Check with dws whether the message was actually sent, and do not resend until "
            "you know. If it was sent, or you cannot tell, return no_action and say which. "
            "If it was not sent and the source request is still current, propose it again "
            "for Audit to review. If the source request has expired or its OA source is "
            "terminal, return no_action. Never claim a send you did not see; the provider "
            "may return the message without the service's feedback-link suffix."
        ),
    )


def _failure_status(error: AgentError) -> str:
    return "failed_retryable" if error.retryable else "failed_terminal"


def _run_error(run: AgentRun) -> AgentError:
    try:
        payload = json.loads(run.structured_error_json or "{}")
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    # Never hide the run's concrete failure behind a catch-all code. A
    # missing/malformed code is classified as an execution failure with
    # bounded diagnostics by the caller.
    code = str(payload.get("code") or "execution_failed")
    return AgentError.model_validate(
        {
            "code": code,
            "retryable": payload.get("retryable") is True,
            "authorization_required": payload.get("authorization_required") is True,
            "stage": str(payload.get("stage") or ""),
            "source": str(payload.get("source") or ""),
            "source_code": str(payload.get("source_code") or ""),
            "session_continuable": payload.get("session_continuable") is True,
        }
    )


def _is_waiting_failure(error: AgentError) -> bool:
    """A failure that waits for the runtime or a person, not the Agent's fault."""
    return (
        error.authorization_required
        or error.code in EXTERNAL_DEPENDENCY_WAIT_ERRORS
        or error.code
        in {
            "runtime_execution_failed",
            "runtime_provider_unreachable",
            "runtime_provider_auth_failed",
        }
        or is_codex_provider_recovery_code(error.code)
    )


def _consecutive_failed_turns(role_runs: list[AgentRun]) -> int:
    """Count the failed turns a role has run in a row on one proposal revision."""
    count = 0
    newest_first = sorted(
        role_runs, key=lambda item: (item.turn_attempt, item.id), reverse=True
    )
    for run in newest_first:
        if run.status != "failed":
            break
        count += 1
    return count


def _next_pass_delay_seconds(failed_turns: int) -> float:
    """The wait before the next pass, on the schedule the DingTalk worker uses."""
    # Imported here: the worker imports this module.
    from app.worker import (
        REPLY_TASK_RETRY_BASE_DELAY_SECONDS,
        REPLY_TASK_RETRY_MAX_DELAY_SECONDS,
    )

    passes = max(failed_turns // MAX_ROLE_ATTEMPTS_PER_PROCESS, 1)
    return retry_delay_seconds(
        REPLY_TASK_RETRY_BASE_DELAY_SECONDS,
        passes - 1,
        max_delay_seconds=REPLY_TASK_RETRY_MAX_DELAY_SECONDS,
    )


def _retryable_route_error_can_resume(task: ReplyTask, error: AgentError) -> bool:
    """A deferred error or an explicit safe recovery permits one fresh turn."""
    return task.error == error.code or bool(task.recovery_code)

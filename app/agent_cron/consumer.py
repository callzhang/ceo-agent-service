from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
import logging
from time import sleep
from typing import Protocol

from app.agent_cron.commands import (
    SERVICE_COMMAND_EXECUTION_KIND,
    ServiceCommandResult,
    ServiceCommandRegistry,
)
from app.agent_cron.context import (
    ScheduledAgentContext,
    ScheduledAgentContextBuilder,
    validate_scheduled_execution_availability,
)
from app.agent_cron.minutes_batches import MinutesBatch, minutes_sources
from app.agent_cron.seeds import MINUTES_BATCH_PROMPTS
from app.config import workspace_path
from app.minutes_sync import short_minutes_ids
from app.task_artifacts import task_artifact_directory
from app.agent_cron.models import ScheduledTaskRun
from app.agent_cron.options import ScheduledRuntimeTemporarilyUnavailable, scheduled_route_order
from app.agent_cron.scheduler import EXECUTION_UNAVAILABLE
from app.agent_orchestrator import OrchestrationResult
from app.agent_result import AgentError
from app.agent_runtime_production import ProductionAgentRuntime
from app.dispatcher.models import ClaimGuard, ClaimLostError, DispatchEnvelope
from app.dws_client import is_transient_dependency_error
from app.external_retry import retry_delay_seconds
from app.worker import MAX_REPLY_TASK_ATTEMPTS
from app.store import AgentRole, AutoReplyStore, ReplyTask
from app.manual_rerun import build_manual_rerun_instruction
from app.notification import send_macos_notification
from app.task_scanners import OAPendingListUnavailable


SERVICE_COMMAND_FAILED = "scheduled_task_service_command_failed"
EXECUTION_RUNTIME_UNAVAILABLE = "scheduled_task_runtime_unavailable"
OA_PENDING_LIST_RETRY_DELAYS = (30, 60)
# How long a dependency has to stay unreachable before the outage is an
# incident rather than a blip.  Below it the trigger record is the only fact;
# at it, one Attention entry is written for the whole outage, and the next
# success resolves it.
TRANSIENT_DEPENDENCY_ESCALATION = timedelta(minutes=15)
# A streak is an outage only when it also holds this many failed attempts
# (the current one included).  One slow failing run can last longer than the
# window by itself, so elapsed time alone reported two slow failures as an
# outage (2026-12-17: runs of 27 and 10 minutes).
TRANSIENT_DEPENDENCY_ESCALATION_ATTEMPTS = 3
logger = logging.getLogger(__name__)


class ScheduledOrchestrator(Protocol):
    def process(self, task: ReplyTask, context, *, refresh_context): ...


class ScheduledTaskTriggerConsumer:
    """Finish a Cron trigger: run its service command, or create its Agent input."""

    def __init__(
        self,
        *,
        store: AutoReplyStore,
        option_service,
        commands: ServiceCommandRegistry,
        now=None,
        notification_sender=send_macos_notification,
    ) -> None:
        self._store = store
        self._builder = ScheduledAgentContextBuilder(option_service)
        self._commands = commands
        self._now = now or (lambda: datetime.now(UTC))
        self._notification_sender = notification_sender

    def __call__(self, envelope: DispatchEnvelope, guard: ClaimGuard) -> None:
        now = self._now().astimezone(UTC)
        guard.assert_current(now)
        run = self._store.get_scheduled_task_run(int(envelope.source_id))
        if run is None:
            raise ValueError("scheduled task run does not exist")
        if run.snapshot.command:
            self._run_service_command(run, guard)
            return
        try:
            built = self._builder.build(run, reply_task_id=0)
        except ValueError as exc:
            reason = f"{EXECUTION_UNAVAILABLE}: {exc}"
            self._store.record_error(
                f"scheduled-task:{run.scheduled_task_id}", run.event_id,
                EXECUTION_UNAVAILABLE, reason,
            )
            guard.finish_source(now, status="skipped", reason=reason)
            return
        self._store.dispatch_scheduled_task_reply_execution(
            run.id, owner=guard.token.owner,
            claim_generation=guard.token.generation,
            execution_context_json=built.to_execution_json(), now=now,
        )
        guard.accept_atomic_source_completion()

    def _transient_outage_is_an_incident(
        self, run: ScheduledTaskRun, failed_at: datetime
    ) -> bool:
        """True once this dependency has been failing long enough to report.

        The current failure is not persisted yet, so the streak is measured
        from the earlier consecutive failures.  One entry is written per
        outage: while it is still unresolved, later failures add nothing.
        """
        started_at, earlier_failures = self._store.scheduled_task_failure_streak(
            run, outage_window=TRANSIENT_DEPENDENCY_ESCALATION
        )
        if (
            started_at is None
            or failed_at - started_at < TRANSIENT_DEPENDENCY_ESCALATION
            or earlier_failures + 1 < TRANSIENT_DEPENDENCY_ESCALATION_ATTEMPTS
        ):
            return False
        return not self._store.has_unresolved_error(
            f"scheduled-task:{run.scheduled_task_id}", SERVICE_COMMAND_FAILED
        )

    def _run_command(
        self, run: ScheduledTaskRun, guard: ClaimGuard,
    ) -> ServiceCommandResult | None:
        command = run.snapshot.command
        context = self._builder.build_consumer_context(run)
        retry_oa_read = command == "scan-oa-approvals"
        retry_delays = iter(OA_PENDING_LIST_RETRY_DELAYS if retry_oa_read else ())
        while True:
            if retry_oa_read and self._store.has_later_scheduled_service_success(run):
                return None
            try:
                return self._commands.run_with_result(command, consumer_context=context)
            except OAPendingListUnavailable:
                delay = next(retry_delays, None)
                if delay is None:
                    raise
            logger.info(
                "scheduled_oa_pending_read_retry",
                extra={"scheduled_task_run_id": run.id, "retry_delay_seconds": delay},
            )
            sleep(delay)
            guard.assert_current(self._now().astimezone(UTC))

    def _run_service_command(self, run: ScheduledTaskRun, guard: ClaimGuard) -> None:
        """Run the command inside the trigger claim; the trigger is the only fact.

        The command is idempotent, so a claim lost mid-run simply reruns it on
        the next claim.  Success links the command as the trigger's execution;
        failure ends the trigger as ``failed``, and raises Attention unless it
        is a dependency that has not yet been unreachable long enough to count
        as an outage.
        """
        command = run.snapshot.command
        if run.execution_kind or run.execution_id:
            if (
                run.execution_kind != SERVICE_COMMAND_EXECUTION_KIND
                or run.execution_id != command
            ):
                raise ValueError("persisted service command execution does not match snapshot")
            guard.finish_source(self._now().astimezone(UTC), status="dispatched")
            self._store.resolve_errors_recovered_by_scheduled_service_command()
            return
        try:
            command_result = self._run_command(run, guard)
        except ClaimLostError:
            raise
        except Exception as exc:  # noqa: BLE001 - the trigger records this failure fact
            reason = f"{SERVICE_COMMAND_FAILED}: {exc}"
            failed_at = self._now().astimezone(UTC)
            # A dependency that is briefly unreachable is one external event,
            # not one incident per trigger: a per-minute command would
            # otherwise write an Attention entry every minute of a DNS outage
            # (31 of them on 2026-09-11).  Staying silent through a long outage
            # is the opposite failure, so once the dependency has been failing
            # for TRANSIENT_DEPENDENCY_ESCALATION the outage is reported once.
            # Every other failure raises Attention on every trigger.
            report_failure = (
                not is_transient_dependency_error(exc)
                or self._transient_outage_is_an_incident(run, failed_at)
            )
            if report_failure:
                self._store.record_error(
                    f"scheduled-task:{run.scheduled_task_id}", run.event_id,
                    SERVICE_COMMAND_FAILED,
                    f"Scheduled task {run.snapshot.task_id} ({run.snapshot.name}) "
                    f"command {command} failed for event {run.event_id}: {exc}",
                    exception=exc,
                )
            guard.finish_source(failed_at, status="failed", reason=reason)
            if report_failure:
                self._store.resolve_errors_recovered_by_scheduled_service_command()
                self._notification_sender(
                    title=f"定时任务失败：{run.snapshot.name}",
                    message=f"{run.snapshot.name} 执行失败：{exc}",
            )
            return
        now = self._now().astimezone(UTC)
        if command_result is None:
            guard.finish_source(now, status="skipped", reason="covered_by_later_service_success")
            return
        if command_result.skipped:
            guard.finish_source(now, status="skipped", reason=command_result.summary)
            return
        self._store.link_scheduled_task_run_execution(
            run.id, owner=guard.token.owner,
            execution_kind=SERVICE_COMMAND_EXECUTION_KIND, execution_id=command,
            result_summary=command_result.summary,
            now=now,
        )
        guard.finish_source(now, status="dispatched")
        self._store.coalesce_empty_scheduled_occurrence(
            run.id, command_result=command_result,
        )
        self._store.resolve_errors_recovered_by_scheduled_service_command()
        logger.info(
            "scheduled_task_service_command_completed",
            extra={
                "scheduled_task_id": run.scheduled_task_id,
                "scheduled_task_run_id": run.id,
                "service_command": command,
                "service_command_summary": command_result.summary,
            },
        )


class ScheduledAgentConsumer:
    """Run a claimed scheduled execution through the ordinary Audit lifecycle."""

    def __init__(
        self, *, store: AutoReplyStore, option_service,
        orchestrator_factory: Callable[[ScheduledAgentContext], ScheduledOrchestrator],
        now: Callable[[], datetime] | None = None,
        notification_sender=send_macos_notification,
    ) -> None:
        self._store = store
        self._option_service = option_service
        self._orchestrator_factory = orchestrator_factory
        self._now = now or (lambda: datetime.now(UTC))
        self._notification_sender = notification_sender

    def __call__(self, envelope: DispatchEnvelope, guard: ClaimGuard) -> None:
        now = self._now().astimezone(UTC)
        guard.assert_current(now)
        current = self._store.get_reply_task(int(envelope.source_id))
        task = (self._store.get_reply_task_for_execution(
            current.id, current.execution_generation
        ) if current is not None else None)
        if task is None or task.channel != "scheduled" or task.status != "processing":
            raise ValueError("scheduled execution source is not claimed")
        run = self._store.get_scheduled_task_run_for_reply_execution(task.id)
        if run is None or run.dispatch_status != "dispatched":
            raise ValueError("scheduled trigger dispatch fact is missing")
        try:
            built = ScheduledAgentContext.from_execution_json(
                task.trigger_message_json, reply_task_id=task.id
            )
        except ValueError as exc:
            # A malformed persisted snapshot is a pre-Agent execution
            # condition.  Do not hand it back to the dispatcher forever: the
            # scheduled source has already been dispatched and must be closed
            # with an auditable skip, just like any other unavailable context.
            reason = f"{EXECUTION_UNAVAILABLE}: {exc}"
            guard.assert_current(self._now().astimezone(UTC))
            self._store.skip_scheduled_reply_task(
                task.id,
                reason,
                expected_execution_generation=task.execution_generation,
                dispatcher_owner=guard.token.owner,
                dispatcher_generation=guard.token.generation,
                now=self._now().astimezone(UTC),
            )
            self._store.record_error(
                f"scheduled-task:{run.scheduled_task_id}", run.event_id,
                EXECUTION_UNAVAILABLE, reason,
            )
            guard.accept_atomic_source_completion()
            return
        batch = None
        try:
            validate_scheduled_execution_availability(self._option_service, built)
        except ScheduledRuntimeTemporarilyUnavailable as exc:
            result = OrchestrationResult(
                status="failed_retryable", final_run_id=0, final_role=AgentRole.CONSUMER,
                summary=f"{EXECUTION_UNAVAILABLE}: {exc}",
                error=AgentError(code=EXECUTION_RUNTIME_UNAVAILABLE, retryable=True),
                feedback_cycles=0,
            )
        except ValueError as exc:
            reason = f"{EXECUTION_UNAVAILABLE}: {exc}"
            guard.assert_current(self._now().astimezone(UTC))
            self._store.skip_scheduled_reply_task(
                task.id, reason,
                expected_execution_generation=task.execution_generation,
                dispatcher_owner=guard.token.owner,
                dispatcher_generation=guard.token.generation,
                now=self._now().astimezone(UTC),
            )
            self._store.record_error(
                f"scheduled-task:{run.scheduled_task_id}", run.event_id,
                EXECUTION_UNAVAILABLE, reason,
            )
            guard.accept_atomic_source_completion()
            return
        else:
            built = replace(built, context=replace(
                built.context,
                manual_rerun=build_manual_rerun_instruction(self._store, task),
            ))
            if built.context.trigger_text in MINUTES_BATCH_PROMPTS:
                batch = MinutesBatch(workspace_path(), task.execution_generation)
                rows = batch.prepare(short_ids=short_minutes_ids(self._store))
                if not rows:
                    self._store.skip_scheduled_reply_task(
                        task.id, "minutes_no_batch_due",
                        expected_execution_generation=task.execution_generation,
                        dispatcher_owner=guard.token.owner,
                        dispatcher_generation=guard.token.generation,
                        now=self._now().astimezone(UTC),
                    )
                    guard.accept_atomic_source_completion()
                    return
                directory = task_artifact_directory(task.id, task.execution_generation, create=True)
                (directory / "minutes-batch.json").write_text(
                    json.dumps(rows, ensure_ascii=False), encoding="utf-8"
                )
                sources = directory / "minutes-sources.json"
                if not sources.exists():
                    sources.write_text(
                        json.dumps(minutes_sources(batch.workspace, rows), ensure_ascii=False),
                        encoding="utf-8",
                    )
            result = self._orchestrator_factory(built).process(
                task, built.context, refresh_context=lambda: built.context,
            )
        guard.assert_current(self._now().astimezone(UTC))
        if result.status == "failed_retryable":
            execution_retry = (
                (result.execution_result is not None
                 and result.error.code != "execution_claim_unavailable")
                or result.error.code in {
                    "agent_context_refresh_failed", EXECUTION_RUNTIME_UNAVAILABLE,
                }
            ) and not result.error.authorization_required
            if execution_retry and task.attempts >= MAX_REPLY_TASK_ATTEMPTS:
                # Leave uncertain action/receipt state intact; only automatic
                # task retries stop. The original approval and plan remain.
                result = replace(
                    result, status="failed_terminal",
                    error=result.error.model_copy(update={"retryable": False}),
                    summary=f"{result.summary}; Task retry attempts exhausted ({task.attempts})",
                )
            else:
                delay = max(60.0, result.retry_after_seconds)
                if execution_retry:
                    delay = max(delay, retry_delay_seconds(60, max(task.attempts - 1, 0)))
                available_at = ""
                if delay > 0:
                    available_at = (
                        self._now().astimezone(UTC) + timedelta(seconds=delay)
                    ).strftime("%Y-%m-%d %H:%M:%S")
                self._store.defer_reply_task(
                    task.id, result.error.code or "agent_failed",
                    expected_execution_generation=task.execution_generation,
                    available_at=available_at, refund_attempt=not execution_retry,
                )
                return
        mapping = {
            "executed": ("done", "completed", ""),
            "no_action": ("done", "skipped", ""),
            "needs_human": ("needs_human", "needs_human", result.error.code or "needs_human"),
            "skipped": ("skipped", "skipped", result.error.code),
            "dry_run": ("done", "dry_run", result.error.code),
            "failed_terminal": ("failed", "failed", result.error.code or "agent_failed"),
        }
        if result.status not in mapping:
            raise ValueError("invalid scheduled orchestration status")
        task_status, send_status, error = mapping[result.status]
        if batch is not None and result.status in ("executed", "no_action"):
            try:
                batch.accept(directory / "results.jsonl")
            except (OSError, ValueError) as exc:
                task_status, send_status, error = "failed", "failed", "minutes_batch_invalid"
                result = replace(result, summary=f"{error}: {exc}")
        if result.final_run_id == 0 and task_status == "failed":
            self._store.finalize_reply_task_without_run(
                task_id=task.id, expected_execution_generation=task.execution_generation,
                task_status=task_status, task_error=error, available_at="",
                conversation_id=task.conversation_id,
                conversation_title=task.conversation_title,
                trigger_message_id=task.trigger_message_id,
                trigger_sender=task.trigger_sender, trigger_text=task.trigger_text,
                codex_reason=result.summary, audit_summary=result.summary,
                send_status=send_status, send_error=error, channel="scheduled",
            )
            self._notification_sender(
                title=f"定时任务失败：{run.snapshot.name}",
                message=result.summary or error,
            )
            from app.task_artifacts import cleanup_terminal_task_artifacts

            cleanup_terminal_task_artifacts(self._store, task.id)
            return
        final_run = self._store.get_agent_run(result.final_run_id)
        if final_run is None:
            raise RuntimeError("scheduled orchestration final run was not persisted")
        decision_options = result.consumer_result.decision_options if result.consumer_result else ()
        handoff_options = result.consumer_result.handoff_options if result.consumer_result else ()
        self._store.finalize_orchestrated_reply_task(
            task_id=task.id, expected_execution_generation=task.execution_generation,
            run_id=final_run.id, task_status=task_status, task_error=error,
            available_at="", conversation_id=task.conversation_id,
            conversation_title=task.conversation_title,
            trigger_message_id=task.trigger_message_id,
            trigger_sender=task.trigger_sender, trigger_text=task.trigger_text,
            audit_tool_events_json=json.dumps(final_run.tool_events),
            audit_summary=result.summary,
            human_decision_options_json=json.dumps(
                [item.model_dump(mode="json") for item in (
                    handoff_options if handoff_options else decision_options
                )], ensure_ascii=False,
            ),
            send_status=send_status, send_error=error, channel="scheduled",
        )
        if task_status == "failed":
            self._notification_sender(
                title=f"定时任务失败：{run.snapshot.name}",
                message=result.summary or error,
            )
        from app.task_artifacts import cleanup_terminal_task_artifacts

        cleanup_terminal_task_artifacts(self._store, task.id)


def build_scheduled_orchestrator(
    *, store: AutoReplyStore, built: ScheduledAgentContext,
    runtime: ProductionAgentRuntime, dry_run: bool = False,
):
    """Build both roles in the saved workdir, starting on the saved route.

    The saved route is tried first; a failure there takes the same fallback as
    every other Agent turn, using the service's live route health.
    """
    from app.agent_orchestrator import AgentOrchestrator
    from app.audit_agent import AuditAgentRunner
    from app.consumer_agent import ConsumerAgentRunner
    from app.system_executor import SystemExecutor
    from app.dws_client import DwsClient

    routes = scheduled_route_order(built.route, runtime.config.routes)
    scoped_config = runtime.config.model_copy(update={"routes": routes})
    execution_environment = scheduled_execution_environment(dry_run)
    common = {
        "store": store, "workspace": built.workspace,
        "runtime_config": scoped_config,
        "runtime_router": runtime.router.with_routes(routes),
        "reasoning_effort": built.reasoning_effort,
        "skill_protocol_override": built.skill_protocol,
        "skill_protocol_source": built.skill_protocol_source,
        "refresh_runtime_capabilities": runtime.refresh_runtime_capabilities,
        "execution_environment": execution_environment,
    }
    return AgentOrchestrator(
        store=store, consumer=ConsumerAgentRunner(**common, source_client=DwsClient()),
        audit=AuditAgentRunner(**common),
        system_executor=SystemExecutor(store=store, dws=DwsClient(), dry_run=dry_run),
    )


def scheduled_execution_environment(dry_run: bool) -> dict[str, str]:
    """Pin the service execution mode for every local scheduled Agent child."""
    value = "1" if dry_run else "0"
    return {
        "CEO_DRY_RUN": value,
        "CEO_NOT_SEND_MESSAGE": value,
    }

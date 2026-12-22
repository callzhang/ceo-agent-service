from __future__ import annotations
from collections import deque
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import hashlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.agent_contracts import AuditAgentResult, ConsumerAgentResult
from app.agent_cli import build_role_server
from app.agent_cron.commands import (
    SERVICE_COMMAND_EXECUTION_KIND,
    ServiceCommandRegistry,
)
from tests.scheduled_command_results import unknown_service_result
from app.agent_cron.consumer import (
    SERVICE_COMMAND_FAILED,
    ScheduledAgentConsumer,
    ScheduledTaskTriggerConsumer,
    build_scheduled_orchestrator,
)
from app.agent_cron.context import ScheduledAgentContextBuilder
from app.agent_cron.models import ScheduledTaskSkillRef
from app.agent_cron.options import ScheduledRuntimeTemporarilyUnavailable
from app.agent_orchestrator import AgentOrchestrator, MAX_CONSECUTIVE_FAILED_TURNS
from app.agent_result import AgentError
from app.agent_runtime_production import (
    RuntimeCapabilityRegistry,
    build_production_agent_runtime,
)
from app.agent_runtime_contracts import CredentialMode, RuntimeKind, RuntimeRoute
from app.agent_runtime_contracts import LOCAL_SERVICE_RUNTIME_CAPABILITIES
from app.agent_turn_runner import AgentTurnRunResult
from app.dispatcher.adapters import (
    ReplyQueueAdapter, ScheduledExecutionQueueAdapter, ScheduledTaskQueueAdapter,
)
from app.dispatcher.models import ClaimGuard
from app.dws_client import DwsError
from app.skill_files import SkillDocument
from app.store import AgentRole, AutoReplyStore, NATIVE_REPLY_TASK_CURRENT_SQL
from app.state_definitions import state_projection

NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


class Options:
    def __init__(self, managed, operation, kind=RuntimeKind.CODEX_CLI):
        self.managed, self.operation, self.kind = managed, operation, kind
        self.available = True
        self.managed_available = True
        self.operation_available = True

    def resolve_runtime_route(self, name, **_kwargs):
        if not self.available:
            raise ValueError("runtime unavailable")
        if (
            self.kind is RuntimeKind.FRIDAY_RUNTIME
            and _kwargs.get("required_capabilities")
        ):
            raise ValueError("runtime missing local service capabilities")
        return RuntimeRoute(
            name=name, runtime_kind=self.kind,
            credential_mode=CredentialMode.LOCAL_OAUTH, model="configured",
        )

    def resolve_managed_skill_revision(self, **_kwargs):
        if not self.managed_available:
            raise ValueError("managed revision unavailable")
        return self.managed

    def resolve_operation_skill(self, _name):
        if not self.operation_available:
            raise ValueError("operation Skill unavailable")
        return self.operation


def fixture(
    tmp_path,
    *,
    kind=RuntimeKind.CODEX_CLI,
    runtime_options=None,
    required_runtime_capabilities=(),
    previously_muted=False,
):
    store = AutoReplyStore(tmp_path / "cron.sqlite3")
    skill = store.create_managed_skill("managed-check", "Managed Check")
    revision = store.create_managed_skill_revision(
        skill.id,
        "---\nname: managed-check\ndescription: exact\nmetadata:\n  managed_by: ceo-agent-service\n---\n\nEXACT MANAGED BODY\n",
        source="settings",
    )
    path = tmp_path / "operation" / "SKILL.md"
    path.parent.mkdir()
    path.write_text("EXACT OPERATION BODY")
    raw = path.read_bytes()
    operation = SkillDocument(
        name="operation-check", description="operation", managed_by=None,
        path=path, content=raw.decode(), sha256=hashlib.sha256(raw).hexdigest(),
        raw_bytes=raw,
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    task = store.create_scheduled_task(
        name="Check", prompt="Only snapshot", cron_expression="0 * * * * *",
        timezone_name="UTC", runtime_id="runtime",
        runtime_options=runtime_options or {"model": "saved", "reasoning_effort": "high"},
        required_runtime_capabilities=required_runtime_capabilities,
        working_directory=str(workspace), enabled=True,
        skill_refs=(
            ScheduledTaskSkillRef(
                skill_source="managed", skill_name="managed-check",
                managed_skill_id=skill.id, managed_revision_id=revision.id, position=0,
            ),
            ScheduledTaskSkillRef(
                skill_source="operation", skill_name="operation-check", position=1,
            ),
        ), now=NOW,
    )
    if previously_muted:
        mute_legacy_schedule(store, task.id)
    run = store.create_scheduled_task_run(
        task.id, trigger_kind="manual", scheduled_for=NOW, now=NOW
    )
    return store, run, Options(revision, operation, kind)


def claim(adapter, source_id, owner, *, now=NOW):
    envelope = adapter.claim(
        now, owner=owner, owner_pid=42, lease=timedelta(minutes=5)
    )
    assert envelope and envelope.source_id == str(source_id)
    return envelope, ClaimGuard(adapter=adapter, envelope=envelope, owner=owner)


def commands(
    produce_once=lambda: unknown_service_result("produce-once queued=0"),
    *, scan_oa=lambda: unknown_service_result("scan-oa-approvals queued=0"),
):
    return ServiceCommandRegistry({
        "email-message-check-once": lambda: unknown_service_result("email-message-check-once discovered=0"),
        "produce-once": produce_once,
        "calendar-invites-once": lambda: unknown_service_result("calendar-invites-once queued=0"),
        "recover-recent-messages": lambda: unknown_service_result("recover-recent-messages queued=0"),
        "wechat-produce-once": lambda: unknown_service_result("wechat produce-once queued=0"),
        "scan-meetings-once": lambda: unknown_service_result("scan-meetings-once queued=0"),
        "scan-oa-approvals": scan_oa,
        "scan-meeting-todos-once": lambda: unknown_service_result("scan-meeting-todos-once queued=0"),
        "request-minutes-access": lambda: unknown_service_result("request-minutes-access requested=0"),
        "sync-minutes-once": lambda: unknown_service_result("sync-minutes-once queued=0"),
    })


def dispatch(store, run, options, *, registry=None, now=NOW, notification_sender=None):
    adapter = ScheduledTaskQueueAdapter(store, owner_alive=lambda _pid: False)
    envelope, guard = claim(adapter, run.id, "trigger", now=now)
    ScheduledTaskTriggerConsumer(
        store=store, option_service=options, commands=registry or commands(),
        now=lambda: now, **({"notification_sender": notification_sender} if notification_sender else {}),
    )(envelope, guard)
    return store.get_scheduled_task_run(run.id)


def mute_legacy_schedule(store, task_id):
    with sqlite3.connect(store.path) as db:
        db.execute("update schedules set notify_on_completion=0 where id=?", (task_id,))


def command_task_run(store, *, previously_muted=False):
    task = store.create_scheduled_task(
        name="Producer", command="produce-once", cron_expression="0 * * * * *",
        timezone_name="UTC", enabled=True, now=NOW,
    )
    if previously_muted:
        mute_legacy_schedule(store, task.id)
    return store.create_scheduled_task_run(
        task.id, trigger_kind="manual", scheduled_for=NOW, now=NOW
    )


@pytest.mark.parametrize("session_expired", [False, True])
def test_minutes_access_distinguishes_owner_wait_from_login_failure(
    tmp_path, monkeypatch, session_expired,
):
    from contextlib import contextmanager
    from app import cli, minutes_console_browser
    from app.minutes_access import MinutesAccessRequest, MinutesBrowserSessionExpired

    class RestrictedDws:
        def get_minutes_info(self, _task_uuid):
            raise DwsError("denied", "1", business_message="no permission", server_key="minutes")

    class Console:
        def list_backend_minutes(self):
            return [{"row_key": key, "size": "10 MB"} for key in ("notified", "ownerless")]

        def request_access(self, task_uuid, *, reason):
            applications.append(task_uuid)
            return MinutesAccessRequest(
                "requested" if task_uuid == "notified" else "unresolved",
            )

    @contextmanager
    def signed_in_console():
        if session_expired:
            raise MinutesBrowserSessionExpired("service login expired")
        yield Console()

    monkeypatch.setattr(cli, "DwsClient", lambda **kwargs: RestrictedDws())
    monkeypatch.setattr(minutes_console_browser, "signed_in_console", signed_in_console)
    store = AutoReplyStore(tmp_path / "minutes.sqlite3")
    task = store.create_scheduled_task(
        name="Minutes", command="request-minutes-access", cron_expression="0 * * * * *",
        timezone_name="UTC", enabled=True, now=NOW,
    )
    run = store.create_scheduled_task_run(
        task.id, trigger_kind="manual", scheduled_for=NOW, now=NOW,
    )
    applications, alerts = [], []
    registry = cli._service_command_registry(store, None, cli.WorkerSettings(db_path=store.path))

    result = dispatch(store, run, None, registry=registry, notification_sender=lambda **alert: alerts.append(alert))

    if session_expired:
        assert result.dispatch_status == "failed"
        assert "service login expired" in result.skip_or_error_reason
        assert len(alerts) == 1
        assert applications == []
    else:
        assert result.dispatch_status == "dispatched"
        assert "waiting_for_owner=1" in result.result_summary
        assert "unresolved=1" in result.result_summary
        assert alerts == []
        assert applications == ["notified", "ownerless"]


def test_service_command_failure_notifies_even_if_previously_muted(tmp_path):
    store = AutoReplyStore(tmp_path / "command-muted.sqlite3")
    run = command_task_run(store, previously_muted=True)
    notifications = []

    def fail():
        raise RuntimeError("command failed")

    persisted = dispatch(
        store, run, None, registry=commands(fail),
        notification_sender=lambda **kwargs: notifications.append(kwargs),
    )
    assert persisted.dispatch_status == "failed"
    assert notifications == [{
        "title": "定时任务失败：Producer", "message": "Producer 执行失败：command failed",
    }]


@pytest.mark.parametrize(
    ("failure", "expected_status", "expected_reads"),
    [
        ("transient", "dispatched", 2),
        ("newer_success", "skipped", 1),
        ("already_covered", "skipped", 0),
        ("other_schedule_success", "dispatched", 2),
        ("persistent", "failed", 3),
        ("nontransient", "failed", 1),
        ("after_read", "failed", 1),
    ],
)
def test_scheduled_oa_scan_retries_only_uncovered_pre_write_reads(
    tmp_path, monkeypatch, failure, expected_status, expected_reads,
):
    from app import agent_cron, cli
    from app.agent_cron.commands import ServiceCommandResult
    from app.task_scanners import OA_PENDING_SCANNER

    store = AutoReplyStore(tmp_path / "oa-scan.sqlite3")
    task = store.create_scheduled_task(
        name="OA pending scan", command="scan-oa-approvals",
        cron_expression="0 * * * *", timezone_name="UTC", enabled=True,
        now=NOW,
    )
    run = store.create_scheduled_task_run(
        task.id, trigger_kind="scheduled", scheduled_for=NOW, now=NOW,
    )
    clock = [NOW]
    reads = []
    delays = []
    adapter = ScheduledTaskQueueAdapter(store, owner_alive=lambda _pid: True)
    network_error = DwsError("DNS unavailable", code="NETWORK_ERROR")

    class Provider:
        def list_pending_oa_approvals(self, **page):
            reads.append(page["page"])
            if failure == "nontransient":
                raise DwsError("authorization required", code="PERMISSION_DENIED")
            if failure == "persistent" or (len(reads) == 1 and failure != "after_read"):
                raise network_error
            return []

        def read_oa_approval_tasks(self, _process):
            raise AssertionError("empty pending list has no approval tasks to read")

        def read_oa_process_instance_openapi(self, _process):
            raise AssertionError("empty pending list has no approval to read")

    def later_success(task_id):
        newer = store.create_scheduled_task_run(
            task_id, trigger_kind="manual", scheduled_for=clock[0], now=clock[0],
        )
        _, newer_guard = claim(adapter, newer.id, "newer", now=clock[0])
        store.link_scheduled_task_run_execution(
            newer.id, owner="newer", execution_kind=SERVICE_COMMAND_EXECUTION_KIND,
            execution_id=task.command, result_summary="scan-oa-approvals queued=0",
            now=clock[0],
        )
        newer_guard.finish_source(clock[0], status="dispatched")

    def delay(seconds):
        delays.append(seconds)
        clock[0] += timedelta(seconds=seconds)
        if failure == "newer_success":
            later_success(task.id)
        if failure == "other_schedule_success":
            other = store.create_scheduled_task(
                name="Another OA scan", command=task.command,
                cron_expression="0 * * * *", timezone_name="UTC", now=clock[0],
            )
            later_success(other.id)

    def scan():
        count = cli.scan_oa_approvals_command(SimpleNamespace(
            db_path=store.path, ding_robot_code="", ding_robot_name="",
            ding_receiver_user_id="", oa_pending_scan_lookback_days=365,
        ))
        return ServiceCommandResult(f"scan-oa-approvals queued={count}")

    monkeypatch.setattr(cli, "DwsClient", lambda **_settings: Provider())
    monkeypatch.setattr(agent_cron.consumer, "sleep", delay)
    if failure == "after_read":
        def fail_after_read(_store):
            raise network_error

        monkeypatch.setattr(AutoReplyStore, "backfill_oa_audit_metadata", fail_after_read)
    envelope, guard = claim(adapter, run.id, "original")
    if failure == "already_covered":
        clock[0] += timedelta(seconds=1)
        later_success(task.id)
    ScheduledTaskTriggerConsumer(
        store=store, option_service=None, commands=commands(scan_oa=scan),
        now=lambda: clock[0],
    )(envelope, guard)

    persisted = store.get_scheduled_task_run(run.id)
    assert persisted.dispatch_status == expected_status
    assert reads == [1] * expected_reads
    if failure in {"transient", "other_schedule_success"}:
        assert persisted.result_summary == "scan-oa-approvals queued=0"
        assert store.get_daily_scan_state(OA_PENDING_SCANNER)["last_error"] == ""
        assert delays == [30]
    if failure in {"newer_success", "already_covered"}:
        assert persisted.result_summary == ""
        assert persisted.skip_or_error_reason == "covered_by_later_service_success"
        assert delays == ([30] if failure == "newer_success" else [])
    if failure == "persistent":
        assert delays == [30, 60]
        assert "DNS unavailable" in persisted.skip_or_error_reason
    if failure in {"nontransient", "after_read"}:
        assert delays == []


def error_rows(store):
    return [row.model_dump() for row in reversed(store.list_errors())]


def audit(outcome, revision, digest):
    return AuditAgentResult.model_validate({
        "outcome": outcome, "summary": outcome, "proposal_revision": revision,
        "candidate_digest": digest,
        "feedback": ({"rule": "evidence", "observation": "revise",
                      "requested_revision": "replace"}
                     if outcome in {"return", "reject"} else None),
        "error": {"code": "", "retryable": False},
        "risk": "low", "confidence": 1.0,
        "rule_coverage": 1.0, "information_completeness": 1.0,
    })


def proposal(label):
    return ConsumerAgentResult.model_validate({
        "outcome": "proposal", "summary": label,
        "proposal": {"objective": label, "sourced_facts": [], "authored_judgment": "",
                     "actions": [{"description": label,
                                  "action_identity": "stable-action",
                                  "capability": "agent_cli.dws",
                                  "operation": "chat message send",
                                  "target": {"group": "cron"},
                                  "payload": {"argv": ["dws", "chat", "message", "send"]}}]},
        "error": {"code": "", "retryable": False},
        "risk": "low", "confidence": 1.0,
        "rule_coverage": 1.0, "information_completeness": 1.0,
    })


def no_action(label):
    return ConsumerAgentResult.model_validate({
        "outcome": "no_action", "summary": label, "proposal": None,
        "decision_options": [], "error": {"code": "", "retryable": False},
        "risk": "low", "confidence": 1.0,
        "rule_coverage": 1.0, "information_completeness": 1.0,
    })


class Consumer:
    def __init__(self, store, *results): self.store, self.results = store, deque(results)
    def run(self, task, _context, *, proposal_revision, parent_agent_run_id, feedback=None):
        claimed = self.store.claim_agent_run(
            task.id, task.execution_generation, role=AgentRole.CONSUMER,
            proposal_revision=proposal_revision, turn_attempt=0,
            parent_agent_run_id=parent_agent_run_id, operation_id="", owner="consumer",
        )
        result = self.results.popleft()
        self.store.complete_agent_run(claimed.run.id, result.model_dump(mode="json"), owner="consumer")
        return AgentTurnRunResult(claimed.run.id, result, 0, 1)


class Audit:
    def __init__(self, store, *results): self.store, self.results = store, deque(results)
    def run(self, task, context, *, turn_attempt, parent_agent_run_id):
        claimed = self.store.claim_agent_run(
            task.id, task.execution_generation, role=AgentRole.AUDIT,
            proposal_revision=context.proposal_revision, turn_attempt=turn_attempt,
            parent_agent_run_id=parent_agent_run_id, operation_id=context.operation_id,
            owner="audit",
        )
        result = audit(self.results.popleft(), context.proposal_revision, context.candidate_digest)
        self.store.complete_agent_run(claimed.run.id, result.model_dump(mode="json"), owner="audit")
        return AgentTurnRunResult(claimed.run.id, result, 0, 1)


def test_context_uses_exact_snapshot_and_rejects_unsupported_thinking(tmp_path):
    _store, run, options = fixture(tmp_path)
    built = ScheduledAgentContextBuilder(options).build(run, reply_task_id=7)
    assert built.context.trigger_text == "Only snapshot"
    assert built.context.messages == built.context.materials == ()
    assert built.route.model == "saved" and built.reasoning_effort == "high"
    assert "EXACT MANAGED BODY" not in built.skill_protocol
    assert options.operation.sha256 not in built.skill_protocol
    assert "agent_cli.read_task_skill(name)" in built.skill_protocol
    assert built.skill_names == ("managed-check", "operation-check")
    assert [material.name for material in built.skill_materials] == [
        "managed-check", "operation-check",
    ]
    assert "EXACT MANAGED BODY" in built.skill_materials[0].content
    assert options.operation.sha256 in built.skill_materials[1].content
    assert "EXACT MANAGED BODY" not in built.context.render()
    serialized = built.to_execution_json()
    assert "EXACT MANAGED BODY" in serialized
    restored = type(built).from_execution_json(
        serialized, reply_task_id=7,
    )
    assert restored.skill_names == built.skill_names
    assert restored.skill_materials == built.skill_materials
    assert restored.skill_protocol_source == "generated_discovery"
    assert restored.context.skill_names == built.skill_names
    assert restored.context.skill_protocol_source == "generated_discovery"
    assert "EXACT MANAGED BODY" not in restored.context.render()
    for kind in (RuntimeKind.CLAUDE_CLI, RuntimeKind.FRIDAY_RUNTIME):
        _store, run, options = fixture(
            tmp_path / kind.value, kind=kind,
            runtime_options={"model": "saved", "thinking": "high"},
        )
        with pytest.raises(ValueError, match="does not support reasoning effort"):
            ScheduledAgentContextBuilder(options).build(run, reply_task_id=7)


def test_context_rejects_remote_runtime_for_local_service_task(tmp_path):
    _store, run, options = fixture(
        tmp_path,
        kind=RuntimeKind.FRIDAY_RUNTIME,
        runtime_options={"model": "saved"},
        required_runtime_capabilities=tuple(
            sorted(LOCAL_SERVICE_RUNTIME_CAPABILITIES)
        ),
    )

    with pytest.raises(ValueError, match="missing local service capabilities"):
        ScheduledAgentContextBuilder(options).build(run, reply_task_id=7)


@pytest.mark.parametrize(
    ("dry_run", "ambient", "expected"),
    (
        (True, "0", "1"),
        (False, "1", "0"),
    ),
)
def test_scheduled_orchestrator_pins_parent_execution_mode_for_both_roles(
    tmp_path, monkeypatch, dry_run, ambient, expected
):
    monkeypatch.setenv("CEO_DRY_RUN", ambient)
    monkeypatch.setenv("CEO_NOT_SEND_MESSAGE", ambient)
    store, run, options = fixture(tmp_path)
    built = ScheduledAgentContextBuilder(options).build(run, reply_task_id=7)
    monkeypatch.setenv("CEO_AGENT_RUNTIME_ROUTES", "codex_oauth")
    runtime = build_production_agent_runtime(store=store, workspace=tmp_path)

    orchestrator = build_scheduled_orchestrator(
        store=store,
        built=built,
        runtime=runtime,
        dry_run=dry_run,
    )

    expected_environment = {
        "CEO_DRY_RUN": expected,
        "CEO_NOT_SEND_MESSAGE": expected,
    }
    assert orchestrator.consumer.execution_environment == expected_environment
    assert orchestrator.audit.execution_environment == expected_environment
    assert orchestrator.consumer.skill_protocol_source == "generated_discovery"
    assert orchestrator.audit.skill_protocol_source == "generated_discovery"


def test_legacy_scheduled_execution_protocol_remains_explicit_custom(tmp_path):
    _store, run, options = fixture(tmp_path)
    built = ScheduledAgentContextBuilder(options).build(run, reply_task_id=7)
    payload = json.loads(built.to_execution_json())
    payload["skill_protocol"] = "LEGACY EXPLICIT CUSTOM INSTRUCTIONS"
    payload.pop("skill_names")
    payload.pop("skill_materials")
    payload.pop("skill_protocol_source")

    restored = type(built).from_execution_json(
        json.dumps(payload), reply_task_id=7,
    )

    assert restored.skill_names == ()
    assert restored.skill_materials == ()
    assert restored.skill_protocol_source == "explicit_custom"
    assert restored.context.skill_protocol_override == (
        "LEGACY EXPLICIT CUSTOM INSTRUCTIONS"
    )
    assert restored.context.skill_protocol_source == "explicit_custom"


def test_scheduled_orchestrator_starts_on_the_saved_route_and_keeps_the_fallback(tmp_path, monkeypatch):
    store, run, options = fixture(tmp_path)
    built = ScheduledAgentContextBuilder(options).build(run, reply_task_id=7)
    monkeypatch.setenv("CEO_AGENT_RUNTIME_ROUTES", "claude_oauth,codex_oauth")
    runtime = build_production_agent_runtime(store=store, workspace=tmp_path)
    built = replace(
        built,
        route=next(route for route in runtime.config.routes if route.name == "codex_oauth"),
    )

    orchestrator = build_scheduled_orchestrator(
        store=store, built=built, runtime=runtime
    )

    for role in (orchestrator.consumer, orchestrator.audit):
        assert role.forced_runtime_route is None
        assert [route.name for route in role.runtime_config.routes] == [
            "codex_oauth",
            "claude_oauth",
        ]


def test_scheduled_audit_is_read_only_and_system_executor_owns_actions(tmp_path, monkeypatch):
    from app.system_executor import SystemExecutor

    store, run, options = fixture(tmp_path)
    built = ScheduledAgentContextBuilder(options).build(run, reply_task_id=7)
    monkeypatch.setenv("CEO_AGENT_RUNTIME_ROUTES", "codex_oauth")
    runtime = build_production_agent_runtime(store=store, workspace=tmp_path)
    orchestrator = build_scheduled_orchestrator(store=store, built=built, runtime=runtime)

    assert isinstance(orchestrator.system_executor, SystemExecutor)
    assert not hasattr(orchestrator.audit, "domain_continuation")


def test_trigger_dispatches_once_and_generic_reply_adapter_excludes_it(tmp_path):
    store, run, options = fixture(tmp_path)
    persisted = dispatch(store, run, options)
    assert persisted.dispatch_status == "dispatched"
    task = store.get_reply_task(int(persisted.execution_id))
    assert task.channel == "scheduled" and task.status == "pending"
    assert ReplyQueueAdapter(store).claim(
        NOW, owner="generic", owner_pid=42, lease=timedelta(minutes=5)
    ) is None
    claimed = ScheduledExecutionQueueAdapter(store).claim(
        NOW, owner="execution", owner_pid=42, lease=timedelta(minutes=5)
    )
    assert claimed and claimed.source_id == persisted.execution_id

    with store._connect() as db:
        visible = db.execute(
            "select runs.dispatch_status from "
            f"({NATIVE_REPLY_TASK_CURRENT_SQL}) tasks join schedule_occurrences runs "
            "on runs.execution_kind='reply_task' "
            "and runs.execution_id=cast(tasks.id as text) "
            "where tasks.channel='scheduled'"
        ).fetchall()
    assert visible and {row["dispatch_status"] for row in visible} == {"dispatched"}


def test_atomic_dispatch_rolls_back_source_link_run_and_ledger_on_interrupt(tmp_path):
    store, run, options = fixture(tmp_path)
    adapter = ScheduledTaskQueueAdapter(store, owner_alive=lambda _pid: False)
    envelope, _guard = claim(adapter, run.id, "trigger")
    built = ScheduledAgentContextBuilder(options).build(run, reply_task_id=0)
    with store._connect() as db:
        db.execute(
            "create trigger abort_scheduled_dispatch before update of dispatch_status "
            "on schedule_occurrences when new.dispatch_status='dispatched' "
            "begin select raise(abort, 'interrupted'); end"
        )
    with pytest.raises(Exception, match="interrupted"):
        store.dispatch_scheduled_task_reply_execution(
            run.id, owner="trigger", claim_generation=envelope.generation,
            execution_context_json=built.to_execution_json(), now=NOW,
        )
    persisted = store.get_scheduled_task_run(run.id)
    assert persisted.dispatch_status == "pending" and persisted.execution_id == ""
    with store._connect() as db:
        assert db.execute(
            f"select count(*) from ({NATIVE_REPLY_TASK_CURRENT_SQL}) where channel='scheduled'"
        ).fetchone()[0] == 0
        ledger = db.execute(
            f"select terminal_at from ({state_projection('dispatcher_claim_leases')}) "
            "where adapter_name='scheduled' and source_id=?", (str(run.id),)
        ).fetchone()
    assert ledger["terminal_at"] == ""
    with store._connect() as db:
        db.execute("drop trigger abort_scheduled_dispatch")
    finished, source = store.dispatch_scheduled_task_reply_execution(
        run.id, owner="trigger", claim_generation=envelope.generation,
        execution_context_json=built.to_execution_json(), now=NOW,
    )
    assert finished.dispatch_status == "dispatched"
    assert finished.execution_id == str(source.id)
    assert store.list_reply_tasks(channel="scheduled") == [source]


def test_command_trigger_runs_in_process_and_never_creates_an_agent_input(tmp_path):
    store = AutoReplyStore(tmp_path / "command.sqlite3")
    run = command_task_run(store)
    calls = []

    def produce_once():
        calls.append("produce-once")
        return unknown_service_result("produce-once queued=2")

    notifications = []
    persisted = dispatch(store, run, None, registry=commands(produce_once), notification_sender=lambda **kwargs: notifications.append(kwargs))

    assert calls == ["produce-once"]
    assert persisted.dispatch_status == "dispatched"
    assert persisted.execution_kind == SERVICE_COMMAND_EXECUTION_KIND
    assert persisted.execution_id == "produce-once"
    assert persisted.dispatched_at == NOW
    assert persisted.result_summary == "produce-once queued=2"
    assert notifications == []
    assert store.list_reply_tasks(channel="scheduled") == []
    assert ScheduledExecutionQueueAdapter(store).claim(
        NOW, owner="execution", owner_pid=42, lease=timedelta(minutes=5)
    ) is None
    assert error_rows(store) == []
    assert ScheduledTaskQueueAdapter(store, owner_alive=lambda _pid: False).claim(
        NOW, owner="again", owner_pid=42, lease=timedelta(minutes=5)
    ) is None


def test_command_trigger_resumes_persisted_result_without_reexecuting(tmp_path):
    store = AutoReplyStore(tmp_path / "command-resume.sqlite3")
    run = command_task_run(store)
    adapter = ScheduledTaskQueueAdapter(store)
    envelope, guard = claim(adapter, run.id, "trigger")
    store.link_scheduled_task_run_execution(
        run.id, owner="trigger", execution_kind=SERVICE_COMMAND_EXECUTION_KIND,
        execution_id="produce-once", result_summary="produce-once queued=2", now=NOW,
    )
    calls = []
    consumer = ScheduledTaskTriggerConsumer(
        store=store, option_service=None,
        commands=commands(lambda: calls.append("unexpected replay") or "produce-once queued=0"), now=lambda: NOW,
    )
    consumer(envelope, guard)
    persisted = store.get_scheduled_task_run(run.id)
    assert calls == []
    assert persisted.dispatch_status == "dispatched"
    assert persisted.result_summary == "produce-once queued=2"


def test_command_trigger_rejects_mismatched_persisted_execution(tmp_path):
    store = AutoReplyStore(tmp_path / "command-mismatch.sqlite3")
    run = command_task_run(store)
    adapter = ScheduledTaskQueueAdapter(store)
    envelope, guard = claim(adapter, run.id, "trigger")
    store.link_scheduled_task_run_execution(
        run.id, owner="trigger", execution_kind=SERVICE_COMMAND_EXECUTION_KIND,
        execution_id="calendar-invites-once", result_summary="other command", now=NOW,
    )
    calls = []
    consumer = ScheduledTaskTriggerConsumer(
        store=store, option_service=None,
        commands=commands(lambda: calls.append("unexpected replay") or "produce-once queued=0"), now=lambda: NOW,
    )
    with pytest.raises(ValueError, match="persisted service command execution"):
        consumer(envelope, guard)
    assert calls == []
    assert store.get_scheduled_task_run(run.id).dispatch_status == "pending"


def test_command_trigger_passes_only_snapshot_consumer_prompt_and_skills(tmp_path):
    store, agent_run, options = fixture(tmp_path)
    snapshot = agent_run.snapshot
    command_refs = tuple(
        ScheduledTaskSkillRef(
            skill_source=ref.skill_source,
            skill_name=ref.skill_name,
            managed_skill_id=ref.managed_skill_id,
            managed_revision_id=ref.managed_revision_id,
            position=ref.position,
        )
        for ref in snapshot.skill_refs
    )
    command_task = store.create_scheduled_task(
        name="Producer",
        command="produce-once",
        prompt=(
            "使用 $managed-check 与 $operation-check 处理 Trigger 发现的真实输入。"
        ),
        cron_expression="0 * * * * *",
        timezone_name="UTC",
        skill_refs=command_refs,
        enabled=True,
        now=NOW,
    )
    run = store.create_scheduled_task_run(
        command_task.id,
        trigger_kind="manual",
        scheduled_for=NOW,
        now=NOW,
    )
    earlier_adapter = ScheduledTaskQueueAdapter(
        store, owner_alive=lambda _pid: False
    )
    _earlier_envelope, earlier_guard = claim(
        earlier_adapter, agent_run.id, "earlier-trigger"
    )
    earlier_guard.finish_source(NOW, status="skipped", reason="test setup")

    class CapturingCommands:
        context = None

        def run(self, name, *, consumer_context):
            assert name == "produce-once"
            self.context = consumer_context
            return "produce-once queued=1"

        def run_with_result(self, name, *, consumer_context):
            from app.agent_cron.commands import ServiceCommandResult

            self.run(name, consumer_context=consumer_context)
            return ServiceCommandResult(
                "produce-once queued=1", (("queued", 1),), True,
            )

    registry = CapturingCommands()
    persisted = dispatch(store, run, options, registry=registry)

    assert persisted.dispatch_status == "dispatched"
    assert registry.context is not None
    assert registry.context.prompt == command_task.prompt
    assert registry.context.skill_names == ("managed-check", "operation-check")
    assert "agent_cli.read_task_skill(name)" in registry.context.skill_protocol
    assert "managed-check" in registry.context.skill_protocol
    assert "operation-check" in registry.context.skill_protocol
    assert "EXACT MANAGED BODY" not in registry.context.skill_protocol
    assert "EXACT OPERATION BODY" not in registry.context.skill_protocol
    assert [material.name for material in registry.context.skill_materials] == [
        "managed-check",
        "operation-check",
    ]
    assert (
        "## Managed Skill: managed-check"
        in registry.context.skill_materials[0].content
    )
    assert "revision_id:" in registry.context.skill_materials[0].content
    assert "sha256:" in registry.context.skill_materials[0].content
    assert "EXACT MANAGED BODY" in registry.context.skill_materials[0].content
    assert (
        "## Operation Skill: operation-check"
        in registry.context.skill_materials[1].content
    )
    assert "source:" in registry.context.skill_materials[1].content
    assert "sha256:" in registry.context.skill_materials[1].content
    assert "EXACT OPERATION BODY" in registry.context.skill_materials[1].content


def test_command_trigger_failure_ends_the_trigger_and_raises_attention(tmp_path):
    store = AutoReplyStore(tmp_path / "command-failed.sqlite3")
    run = command_task_run(store)

    def produce_once():
        raise RuntimeError("dws unreachable")

    notifications = []
    persisted = dispatch(store, run, None, registry=commands(produce_once), notification_sender=lambda **kwargs: notifications.append(kwargs))

    assert persisted.dispatch_status == "failed"
    assert persisted.skip_or_error_reason == (
        f"{SERVICE_COMMAND_FAILED}: dws unreachable"
    )
    assert persisted.execution_kind == "" and persisted.execution_id == ""
    assert store.list_reply_tasks(channel="scheduled") == []
    rows = error_rows(store)
    assert [row["kind"] for row in rows] == [SERVICE_COMMAND_FAILED]
    assert rows[0]["conversation_id"] == f"scheduled-task:{run.scheduled_task_id}"
    assert rows[0]["message_id"] == run.event_id
    assert "produce-once" in rows[0]["detail"] and "dws unreachable" in rows[0]["detail"]
    assert notifications == [{"title": "定时任务失败：Producer", "message": "Producer 执行失败：dws unreachable"}]


def test_command_failure_after_schedule_retirement_preserves_run_and_closes_incident(tmp_path):
    store = AutoReplyStore(tmp_path / "command-retired.sqlite3")
    run = command_task_run(store)

    def produce_once():
        task = store.get_scheduled_task(run.scheduled_task_id)
        store.delete_scheduled_task(task.id, expected_version=task.version)
        raise RuntimeError("provider returned after retirement")

    persisted = dispatch(store, run, None, registry=commands(produce_once))

    assert persisted.dispatch_status == "failed"
    assert persisted.skip_or_error_reason.endswith("provider returned after retirement")
    [incident] = store.list_errors()
    assert incident.message_id == run.event_id
    assert incident.resolved_at
    assert incident.resolution == "scheduled service command retired"


def test_a_briefly_unreachable_dependency_does_not_raise_attention(tmp_path):
    store = AutoReplyStore(tmp_path / "command-transient.sqlite3")
    run = command_task_run(store)

    def produce_once():
        raise DwsError(
            "dws command failed with exit code 1; code=NETWORK_ERROR; "
            "stderr=DNS resolution failed"
        )

    persisted = dispatch(store, run, None, registry=commands(produce_once))

    # The trigger still records the failure; one DNS outage must not write one
    # Attention entry per minute on top of it.
    assert persisted.dispatch_status == "failed"
    assert persisted.skip_or_error_reason.startswith(SERVICE_COMMAND_FAILED)
    assert error_rows(store) == []


def test_a_provider_outage_that_does_not_recover_is_reported_once(tmp_path):
    store = AutoReplyStore(tmp_path / "command-outage.sqlite3")
    first = command_task_run(store)
    task_id = first.scheduled_task_id

    def unreachable():
        raise DwsError(
            "dws command failed with exit code 1; code=NETWORK_ERROR; "
            "stderr=DNS resolution failed"
        )

    registry = commands(unreachable)
    # The first failure may still be a blip, so only the trigger records it.
    dispatch(store, first, None, registry=registry)
    assert error_rows(store) == []

    def attempt(minutes):
        moment = NOW + timedelta(minutes=minutes)
        run = store.create_scheduled_task_run(
            task_id, trigger_kind="manual", scheduled_for=moment, now=moment
        )
        return dispatch(store, run, None, registry=registry, now=moment)

    # Still inside the window: one external event, no Attention yet.
    attempt(5)
    assert error_rows(store) == []

    # The dependency has now been unreachable for longer than the window, so
    # the outage is reported instead of staying silent.
    persisted = attempt(20)
    assert persisted.dispatch_status == "failed"
    rows = error_rows(store)
    assert [row["kind"] for row in rows] == [SERVICE_COMMAND_FAILED]

    # The same outage continuing adds nothing: one entry, not one per trigger.
    attempt(25)
    attempt(30)
    assert len(error_rows(store)) == 1


def test_two_slow_failures_are_not_an_outage_even_when_far_apart(tmp_path):
    """One slow failing run can outlast the window alone; count attempts too."""
    store = AutoReplyStore(tmp_path / "command-slow-failures.sqlite3")
    first = command_task_run(store)
    task_id = first.scheduled_task_id
    notifications = []

    def unreachable():
        raise DwsError(
            "dws command failed with exit code 1; code=NETWORK_ERROR; "
            "stderr=DNS resolution failed"
        )

    registry = commands(unreachable)
    dispatch(
        store, first, None, registry=registry,
        notification_sender=lambda **kwargs: notifications.append(kwargs),
    )
    moment = NOW + timedelta(minutes=27)
    second = store.create_scheduled_task_run(
        task_id, trigger_kind="manual", scheduled_for=moment, now=moment
    )
    dispatch(
        store, second, None, registry=registry, now=moment,
        notification_sender=lambda **kwargs: notifications.append(kwargs),
    )

    assert error_rows(store) == []
    assert notifications == []


def test_skipped_poll_cannot_clear_incident_but_empty_success_can(tmp_path):
    from app.agent_cron.commands import ServiceCommandResult

    store = AutoReplyStore(tmp_path / "skip.sqlite3")
    first = command_task_run(store)
    source = f"scheduled-task:{first.scheduled_task_id}"

    def fail():
        raise RuntimeError("unavailable")

    def attempt(minutes, result):
        now = datetime.now(UTC) + timedelta(minutes=minutes)
        run = store.create_scheduled_task_run(
            first.scheduled_task_id, trigger_kind="manual", scheduled_for=now, now=now
        )
        return dispatch(store, run, None, registry=commands(lambda: result), now=now)

    dispatch(store, first, None, registry=commands(fail), notification_sender=lambda **kw: None)
    skipped = attempt(1, ServiceCommandResult("busy", skipped=True))
    assert skipped.dispatch_status == "skipped"
    assert skipped.skip_or_error_reason == "busy"
    assert not skipped.execution_id and not store.has_later_scheduled_service_success(first)
    assert store.has_unresolved_error(source, SERVICE_COMMAND_FAILED)
    empty = attempt(2, ServiceCommandResult("busy", (("queued", 0),), True))
    assert empty.dispatch_status == "dispatched"
    assert not store.has_unresolved_error(source, SERVICE_COMMAND_FAILED)


def test_network_failure_after_scheduler_gap_gets_a_fresh_recovery_window(tmp_path):
    store = AutoReplyStore(tmp_path / "wake.sqlite3")
    first = command_task_run(store)
    notices = []

    def offline():
        raise TimeoutError("mail connection unavailable")

    def attempt(minutes, command=offline):
        now = NOW + timedelta(minutes=minutes)
        run = first if minutes == 0 else store.create_scheduled_task_run(
            first.scheduled_task_id, trigger_kind="manual", scheduled_for=now, now=now
        )
        return dispatch(store, run, None, registry=commands(command), now=now,
                        notification_sender=lambda **kw: notices.append(kw))

    for minute in (0, 22, 23, 26):
        assert attempt(minute).dispatch_status == "failed"
    assert not notices and not error_rows(store)
    assert attempt(27, lambda: unknown_service_result("recovered")).dispatch_status == "dispatched"
    assert not notices
    for minute in (28, 34, 43, 44):
        attempt(minute)
    assert len(notices) == 1


def test_transient_service_outage_coalesces_macos_failure_notifications(tmp_path):
    store = AutoReplyStore(tmp_path / "command-outage-notifications.sqlite3")
    first = command_task_run(store)
    task_id = first.scheduled_task_id
    notifications = []

    def unreachable():
        raise DwsError(
            "dws command failed with exit code 1; code=NETWORK_ERROR; "
            "stderr=DNS resolution failed"
        )

    registry = commands(unreachable)
    dispatch(
        store, first, None, registry=registry,
        notification_sender=lambda **kwargs: notifications.append(kwargs),
    )
    assert notifications == []

    def attempt(minutes, command_registry):
        moment = NOW + timedelta(minutes=minutes)
        run = store.create_scheduled_task_run(
            task_id, trigger_kind="manual", scheduled_for=moment, now=moment
        )
        return dispatch(
            store, run, None, registry=command_registry, now=moment,
            notification_sender=lambda **kwargs: notifications.append(kwargs),
        )

    attempt(5, registry)
    assert notifications == []

    attempt(20, registry)
    assert notifications == [{
        "title": "定时任务失败：Producer",
        "message": "Producer 执行失败：dws command failed with exit code 1; "
        "code=NETWORK_ERROR; stderr=DNS resolution failed",
    }]

    attempt(25, registry)
    assert len(notifications) == 1

    recovered = attempt(
        30, commands(lambda: unknown_service_result("produce-once queued=1"))
    )
    assert recovered.dispatch_status == "dispatched"
    assert recovered.result_summary == "produce-once queued=1"
    assert len(notifications) == 1


def test_command_registry_rejects_bindings_that_do_not_match_the_catalog():
    with pytest.raises(ValueError, match="match the catalog exactly"):
        ServiceCommandRegistry({})
    with pytest.raises(ValueError, match="match the catalog exactly"):
        ServiceCommandRegistry({"produce-once": lambda: ""})
    with pytest.raises(ValueError, match="match the catalog exactly"):
        ServiceCommandRegistry({
            "produce-once": lambda: "", "wechat-produce-once": lambda: "",
            "extra": lambda: "",
        })
    with pytest.raises(ValueError, match="service_command_not_registered"):
        commands().run("unknown-service-command")


def test_preflight_loss_skips_before_source_or_agent_fact(tmp_path):
    store, run, options = fixture(tmp_path)
    options.available = False
    adapter = ScheduledTaskQueueAdapter(store, owner_alive=lambda _pid: False)
    envelope, guard = claim(adapter, run.id, "trigger")
    ScheduledTaskTriggerConsumer(
        store=store, option_service=options, commands=commands(), now=lambda: NOW
    )(envelope, guard)
    persisted = store.get_scheduled_task_run(run.id)
    assert persisted.dispatch_status == "skipped"
    assert persisted.execution_id == ""
    assert store.list_reply_tasks(channel="scheduled") == []
    assert store.list_agent_runs_for_task_generation(1, "scheduled-run-1") == []


def test_execution_uses_persisted_preflight_context_after_current_options_change(tmp_path):
    store, run, options = fixture(tmp_path)
    persisted = dispatch(store, run, options)
    task_id = int(persisted.execution_id)
    adapter = ScheduledExecutionQueueAdapter(store, owner_alive=lambda _pid: False)
    envelope, guard = claim(adapter, task_id, "execution")
    task = store.get_reply_task(task_id)
    for role in ("consumer", "audit"):
        read = build_role_server(
            role,
            task_id=task_id,
            db_path=store.path,
            execution_generation=task.execution_generation,
        )._tool_manager.get_tool("read_task_skill").fn
        managed = read("managed-check")
        operation = read("operation-check")
        assert "EXACT MANAGED BODY" in managed["content"]
        assert managed["sha256"] == hashlib.sha256(
            managed["content"].encode("utf-8")
        ).hexdigest()
        assert "EXACT OPERATION BODY" in operation["content"]
        assert operation["sha256"] == hashlib.sha256(
            operation["content"].encode("utf-8")
        ).hexdigest()
    options.operation.path.write_text("CHANGED AFTER DISPATCH")
    observed = []

    class Orchestrator:
        def process(self, task, context, *, refresh_context):
            observed.append((context.trigger_text, refresh_context().trigger_text))
            claimed = store.claim_agent_run(
                task.id, task.execution_generation, role=AgentRole.CONSUMER,
                proposal_revision=0, turn_attempt=0, parent_agent_run_id=None,
                operation_id="", owner="fake",
            ).run
            result = proposal("persisted context")
            store.complete_agent_run(claimed.id, result.model_dump(mode="json"), owner="fake")
            return SimpleNamespace(status="executed", final_run_id=claimed.id,
                summary="done", error=AgentError(code="", retryable=False),
                consumer_result=result, audit_result=None)

    consumer = ScheduledAgentConsumer(
        store=store, option_service=options,
        orchestrator_factory=lambda built: (
            observed.append(built.skill_protocol) or Orchestrator()
        ), now=lambda: NOW,
    )
    consumer(envelope, guard)
    assert "EXACT OPERATION BODY" not in observed[0]
    assert "agent_cli.read_task_skill(name)" in observed[0]
    assert "CHANGED AFTER DISPATCH" not in observed[0]
    assert observed[1] == ("Only snapshot", "Only snapshot")


def test_damaged_duplicate_frozen_material_is_not_repaired_or_replaced(tmp_path):
    store, run, options = fixture(tmp_path)
    persisted = dispatch(store, run, options)
    task_id = int(persisted.execution_id)
    task = store.get_reply_task(task_id)
    trigger = json.loads(task.trigger_message_json)
    trigger["skill_materials"].append(
        {"name": "managed-check", "content": ""}
    )
    with store._immediate_write_transaction() as db:
        db.execute(
            "update task_inputs set trigger_message_json=? "
            "where id=(select current_input_id from tasks where kind='reply' and id=?)",
            (json.dumps(trigger), task_id),
        )
    store.claim_reply_task(task_id)
    read = build_role_server(
        "consumer",
        task_id=task_id,
        db_path=store.path,
        execution_generation=task.execution_generation,
    )._tool_manager.get_tool("read_task_skill").fn

    with pytest.raises(
        ValueError, match="scheduled execution Skill context is invalid"
    ):
        read("managed-check")


def test_malformed_persisted_execution_context_is_audited_skip(tmp_path):
    store, run, options = fixture(tmp_path)
    task_id = int(dispatch(store, run, options).execution_id)
    with store._immediate_write_transaction() as db:
        db.execute(
            "update task_inputs set trigger_message_json=? "
            "where id=(select current_input_id from tasks where kind='reply' and id=?)",
            ('{"schema":"old_context"}', task_id),
        )
    adapter = ScheduledExecutionQueueAdapter(store, owner_alive=lambda _pid: False)
    envelope, guard = claim(adapter, task_id, "execution")
    ScheduledAgentConsumer(
        store=store,
        option_service=options,
        orchestrator_factory=lambda _built: pytest.fail("Agent must not start"),
        now=lambda: NOW,
    )(envelope, guard)

    task = store.get_reply_task(task_id)
    attempt = store.get_latest_reply_attempt_for_trigger(
        task.conversation_id, task.trigger_message_id
    )
    assert task.status == "done"
    assert attempt is not None
    assert attempt.send_status == "skipped"
    assert "scheduled execution context schema is invalid" in attempt.send_error
    assert store.list_agent_runs_for_task_generation(
        task_id, task.execution_generation
    ) == []


@pytest.mark.parametrize(
    "loss_kind",
    [
        "runtime_unhealthy",
        "managed_missing",
        "managed_disabled",
        "workspace_deleted",
        "operation_uninstalled",
    ],
)
def test_execution_availability_loss_is_skipped_without_agent_run(tmp_path, loss_kind):
    store, run, options = fixture(tmp_path)
    task_id = int(dispatch(store, run, options).execution_id)
    if loss_kind == "runtime_unhealthy":
        options.available = False
    elif loss_kind in {"managed_missing", "managed_disabled"}:
        options.managed_available = False
    elif loss_kind == "workspace_deleted":
        Path(store.get_scheduled_task_run(run.id).snapshot.working_directory).rmdir()
    else:
        options.operation_available = False
    adapter = ScheduledExecutionQueueAdapter(store, owner_alive=lambda _pid: False)
    envelope, guard = claim(adapter, task_id, "execution")

    ScheduledAgentConsumer(
        store=store, option_service=options,
        orchestrator_factory=lambda _built: (_ for _ in ()).throw(
            AssertionError("Agent must not start")
        ), now=lambda: NOW,
    )(envelope, guard)

    task = store.get_reply_task(task_id)
    attempt = store.get_latest_reply_attempt_for_trigger(
        task.conversation_id, task.trigger_message_id
    )
    assert task.status == "done"
    assert attempt is not None and attempt.send_status == "skipped"
    assert store.list_agent_runs_for_task_generation(
        task_id, task.execution_generation
    ) == []
    assert store.get_scheduled_task_run(run.id).dispatch_status == "dispatched"
    assert store.list_errors()
    with store._connect() as db:
        ledger = db.execute(
            f"select terminal_at from ({state_projection('dispatcher_claim_leases')}) "
            "where adapter_name='scheduled_execution' and source_id=?",
            (str(task_id),),
        ).fetchone()
    assert ledger is not None and ledger["terminal_at"]


def test_terminal_provider_failure_notifies_even_if_previously_muted(tmp_path):
    store, run, options = fixture(tmp_path, previously_muted=True)
    task_id = int(dispatch(store, run, options).execution_id)
    task = store.get_reply_task(task_id)
    claimed = store.claim_agent_run(
        task.id, task.execution_generation, role=AgentRole.AUDIT,
        proposal_revision=0, turn_attempt=0, parent_agent_run_id=None,
        operation_id="provider-failure", owner="fake",
    ).run
    error = AgentError(code="provider_failed", retryable=False)
    store.fail_agent_run(claimed.id, error.model_dump(mode="json"), owner="fake")
    result = SimpleNamespace(
        status="failed_terminal", final_run_id=claimed.id, summary="provider failed",
        error=error, audit_result=None, consumer_result=None,
    )
    adapter = ScheduledExecutionQueueAdapter(store, owner_alive=lambda _pid: False)
    envelope, guard = claim(adapter, task_id, "execution")
    notifications = []
    ScheduledAgentConsumer(
        store=store, option_service=options,
        orchestrator_factory=lambda _built: SimpleNamespace(
            process=lambda *_args, **_kwargs: result
        ), now=lambda: NOW,
        notification_sender=lambda **kwargs: notifications.append(kwargs),
    )(envelope, guard)
    assert store.get_reply_task(task_id).status == "failed"
    assert notifications == [{"title": "定时任务失败：Check", "message": "provider failed"}]
    assert store.get_scheduled_task_run(run.id).dispatch_status == "dispatched"


def test_scheduled_skip_rejects_stale_execution_claim(tmp_path):
    store, run, options = fixture(tmp_path)
    task_id = int(dispatch(store, run, options).execution_id)
    adapter = ScheduledExecutionQueueAdapter(store, owner_alive=lambda _pid: False)
    envelope, _guard = claim(adapter, task_id, "execution")
    task = store.get_reply_task(task_id)
    with pytest.raises(ValueError, match="claim is no longer current"):
        store.skip_scheduled_reply_task(
            task_id, "unavailable",
            expected_execution_generation=task.execution_generation,
            dispatcher_owner="execution",
            dispatcher_generation=envelope.generation + 1,
            now=NOW,
        )
    assert store.get_reply_task(task_id).status == "processing"


@pytest.mark.parametrize("preflight_outage", [False, True])
def test_retry_reclaims_same_execution_source(tmp_path, monkeypatch, preflight_outage):
    store, run, options = fixture(tmp_path)
    execution_id = int(dispatch(store, run, options).execution_id)
    original = store.get_reply_task(execution_id)
    original_resolve = options.resolve_runtime_route
    calls = 0

    def runtime_unavailable(*_args, **_kwargs):
        raise ScheduledRuntimeTemporarilyUnavailable("runtime route runtime: snapshot_expired")

    if preflight_outage:
        monkeypatch.setattr(options, "resolve_runtime_route", runtime_unavailable)

    class Orchestrator:
        def process(self, task, _context, *, refresh_context):
            nonlocal calls
            calls += 1
            refresh_context()
            if calls == 1 and not preflight_outage:
                return SimpleNamespace(status="failed_retryable", final_run_id=0,
                    summary="retry", error=AgentError(code="temporary", retryable=True),
                    audit_result=None, consumer_result=None, execution_result=None, retry_after_seconds=0.0)
            run_claim = store.claim_agent_run(
                task.id, task.execution_generation, role=AgentRole.CONSUMER,
                proposal_revision=0, turn_attempt=0, parent_agent_run_id=None,
                operation_id="", owner="fake",
            ).run
            result = proposal("done")
            store.complete_agent_run(run_claim.id, result.model_dump(mode="json"), owner="fake")
            return SimpleNamespace(status="executed", final_run_id=run_claim.id,
                summary="done", error=AgentError(code="", retryable=False),
                consumer_result=result, audit_result=None)
    consumer = ScheduledAgentConsumer(
        store=store, option_service=options,
        orchestrator_factory=lambda _built: Orchestrator(), now=lambda: NOW,
    )
    adapter = ScheduledExecutionQueueAdapter(store, owner_alive=lambda _pid: False)
    envelope, guard = claim(adapter, int(execution_id), "first")
    consumer(envelope, guard)
    guard.complete(NOW)
    deferred = store.get_reply_task(execution_id)
    assert deferred.status == "pending"
    assert deferred.execution_generation == original.execution_generation
    if preflight_outage:
        assert calls == 0
        assert store.list_agent_runs_for_task_generation(
            execution_id, original.execution_generation
        ) == []
        monkeypatch.setattr(options, "resolve_runtime_route", original_resolve)
    due = datetime.strptime(deferred.available_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    consumer._now = lambda: due
    envelope, guard = claim(adapter, execution_id, "second", now=due)
    consumer(envelope, guard)
    final = store.get_reply_task(execution_id)
    assert final.status == "done"
    assert final.execution_generation == original.execution_generation
    assert store.get_scheduled_task_run(run.id).execution_id == str(execution_id)


def test_real_orchestrator_preserves_feedback_revision_chain(tmp_path):
    store, run, options = fixture(tmp_path)
    execution_id = int(dispatch(store, run, options).execution_id)
    orchestrator = AgentOrchestrator(
        store=store, consumer=Consumer(store, proposal("R0"), no_action("R1")),
        audit=Audit(store, "return", "approve"),
    )
    adapter = ScheduledExecutionQueueAdapter(store, owner_alive=lambda _pid: False)
    envelope, guard = claim(adapter, execution_id, "execution")
    notifications = []
    ScheduledAgentConsumer(
        store=store, option_service=options,
        orchestrator_factory=lambda _built: orchestrator, now=lambda: NOW,
        notification_sender=lambda **kwargs: notifications.append(kwargs),
    )(envelope, guard)
    task = store.get_reply_task(execution_id)
    runs = store.list_agent_runs_for_task_generation(execution_id, task.execution_generation)
    assert [(r.role.value, r.proposal_revision) for r in runs] == [
        ("consumer", 0), ("audit", 0), ("consumer", 1), ("audit", 1)
    ]
    assert [r.parent_agent_run_id for r in runs] == [None, runs[0].id, runs[1].id, runs[2].id]
    assert json.loads(runs[0].adopted_result_json)["proposal"]["actions"][0]["action_identity"] == "stable-action"
    assert json.loads(runs[2].adopted_result_json)["outcome"] == "no_action"
    assert task.status == "done"
    assert notifications == []
    assert store.get_scheduled_task_run(run.id).dispatch_status == "dispatched"


def test_scheduled_audit_receives_exact_consumer_document_return(tmp_path, monkeypatch):
    store, scheduled_run, options = fixture(tmp_path)
    execution_id = int(dispatch(store, scheduled_run, options).execution_id)
    captured_events = {}

    class ConsumerWithDocumentReturn(Consumer):
        def run(self, task, _context, *, proposal_revision, parent_agent_run_id, feedback=None):
            claimed = self.store.claim_agent_run(
                task.id, task.execution_generation, role=AgentRole.CONSUMER,
                proposal_revision=proposal_revision, turn_attempt=0,
                parent_agent_run_id=parent_agent_run_id, operation_id="", owner="consumer",
            )
            event = {"type": "item.completed", "item": {
                "type": "mcp_tool_call", "server": "agent_cli",
                "tool": "consumer_document_write", "id": "write-1",
                "result": {"structuredContent": {
                    "ok": True, "status": "success",
                    "operation": "updated", "node_id": "document-9", "title": "Report",
                    "provider_result": {"nodeId": "document-9"},
                    "readback": None,
                }},
            }}
            captured_events[claimed.run.id] = event
            result = self.results.popleft()
            self.store.complete_agent_run(
                claimed.run.id, result.model_dump(mode="json"), owner="consumer"
            )
            return AgentTurnRunResult(claimed.run.id, result, 0, 1)

    get_agent_run = store.get_agent_run

    def get_agent_run_with_native_events(run_id, *, load_events=True):
        run = get_agent_run(run_id, load_events=load_events)
        if load_events and run_id in captured_events:
            return run.model_copy(update={"tool_events": [captured_events[run_id]]})
        return run

    monkeypatch.setattr(store, "get_agent_run", get_agent_run_with_native_events)

    class CapturingAudit(Audit):
        def __init__(self, store, *results):
            super().__init__(store, *results)
            self.contexts = []

        def run(self, task, context, *, turn_attempt, parent_agent_run_id):
            self.contexts.append(context)
            return super().run(
                task, context, turn_attempt=turn_attempt,
                parent_agent_run_id=parent_agent_run_id,
            )

    audit_runner = CapturingAudit(store, "approve")
    orchestrator = AgentOrchestrator(
        store=store, consumer=ConsumerWithDocumentReturn(store, proposal("Report")),
        audit=audit_runner,
    )
    adapter = ScheduledExecutionQueueAdapter(store, owner_alive=lambda _pid: False)
    envelope, guard = claim(adapter, execution_id, "execution")
    ScheduledAgentConsumer(
        store=store, option_service=options,
        orchestrator_factory=lambda _built: orchestrator, now=lambda: NOW,
    )(envelope, guard)

    task = store.get_reply_task(execution_id)
    consumer_run = next(
        run for run in store.list_agent_runs_for_task_generation(
            execution_id, task.execution_generation
        ) if run.role is AgentRole.CONSUMER
    )
    [receipt] = audit_runner.contexts[0].scheduled_work_receipts
    assert receipt["consumer_run_id"] == consumer_run.id
    assert receipt["document_node_id"] == "document-9"
    assert "private synthetic report body" not in audit_runner.contexts[0].render()


def test_scheduled_audit_retains_document_return_across_feedback_revision(tmp_path, monkeypatch):
    store, scheduled_run, options = fixture(tmp_path)
    execution_id = int(dispatch(store, scheduled_run, options).execution_id)
    captured_events = {}

    class ConsumerWithOneDocumentReturn(Consumer):
        def run(self, task, _context, *, proposal_revision, parent_agent_run_id, feedback=None):
            claimed = self.store.claim_agent_run(
                task.id, task.execution_generation, role=AgentRole.CONSUMER,
                proposal_revision=proposal_revision, turn_attempt=0,
                parent_agent_run_id=parent_agent_run_id, operation_id="", owner="consumer",
            )
            result = self.results.popleft()
            if proposal_revision == 0:
                captured_events[claimed.run.id] = {"type": "item.completed", "item": {
                    "type": "mcp_tool_call", "server": "agent_cli",
                    "tool": "consumer_document_write", "id": "write-1",
                    "result": {"structuredContent": {
                        "ok": True, "status": "success",
                        "operation": "updated", "node_id": "document-9", "title": "Report",
                        "provider_result": {"nodeId": "document-9"},
                        "readback": None,
                    }},
                }}
            self.store.complete_agent_run(
                claimed.run.id, result.model_dump(mode="json"), owner="consumer"
            )
            return AgentTurnRunResult(claimed.run.id, result, 0, 1)

    get_agent_run = store.get_agent_run

    def get_agent_run_with_native_events(run_id, *, load_events=True):
        run = get_agent_run(run_id, load_events=load_events)
        if load_events and run_id in captured_events:
            return run.model_copy(update={"tool_events": [captured_events[run_id]]})
        return run

    monkeypatch.setattr(store, "get_agent_run", get_agent_run_with_native_events)

    class CapturingAudit(Audit):
        def __init__(self, store, *results):
            super().__init__(store, *results)
            self.contexts = []

        def run(self, task, context, *, turn_attempt, parent_agent_run_id):
            self.contexts.append(context)
            return super().run(
                task, context, turn_attempt=turn_attempt,
                parent_agent_run_id=parent_agent_run_id,
            )

    audit_runner = CapturingAudit(store, "return", "approve")
    orchestrator = AgentOrchestrator(
        store=store,
        consumer=ConsumerWithOneDocumentReturn(store, proposal("Report v1"), proposal("Report v2")),
        audit=audit_runner,
    )
    adapter = ScheduledExecutionQueueAdapter(store, owner_alive=lambda _pid: False)
    envelope, guard = claim(adapter, execution_id, "execution")
    ScheduledAgentConsumer(
        store=store, option_service=options,
        orchestrator_factory=lambda _built: orchestrator, now=lambda: NOW,
    )(envelope, guard)

    assert len(audit_runner.contexts) == 2
    [first_receipt] = audit_runner.contexts[0].scheduled_work_receipts
    [revision_receipt] = audit_runner.contexts[1].scheduled_work_receipts
    assert revision_receipt == first_receipt
    assert revision_receipt["consumer_run_id"] != next(
        run.id for run in store.list_agent_runs_for_task_generation(
            execution_id, store.get_reply_task(execution_id).execution_generation
        ) if run.role is AgentRole.CONSUMER and run.proposal_revision == 1
    )
    assert "private synthetic report body" not in audit_runner.contexts[1].render()


class FailingAudit:
    """An Audit turn that always reports the same failure the service cannot classify."""

    def __init__(self, store):
        self.store, self.turns = store, 0

    def run(self, task, context, *, turn_attempt, parent_agent_run_id):
        claimed = self.store.claim_agent_run(
            task.id, task.execution_generation, role=AgentRole.AUDIT,
            proposal_revision=context.proposal_revision, turn_attempt=turn_attempt,
            parent_agent_run_id=parent_agent_run_id, operation_id=context.operation_id,
            owner="audit",
        )
        self.turns += 1
        error = AgentError(
            code="agent_reported_failure", retryable=True, source="agent",
            source_code="proposal_already_executed",
        )
        self.store.fail_agent_run(
            claimed.run.id, error.model_dump(mode="json"), owner="audit"
        )
        result = AuditAgentResult.model_validate({
            "outcome": "failed", "summary": "already executed",
            "proposal_revision": context.proposal_revision,
            "candidate_digest": context.candidate_digest,
            "feedback": None, "error": error.model_dump(mode="json"),
            "risk": "high", "confidence": 0.0,
            "rule_coverage": 1.0, "information_completeness": 1.0,
        })
        return AgentTurnRunResult(claimed.run.id, result, 0, 1)


def test_a_scheduled_audit_that_keeps_failing_is_spaced_then_stops_failed(tmp_path):
    """Reply task 385880 ran 310 Audit turns in one generation.

    A scheduled execution hands its attempt back when it defers, so no counter
    moved and the deferral asked for no wait: the task was due again at once.
    """
    store, run, options = fixture(tmp_path)
    execution_id = int(dispatch(store, run, options).execution_id)
    audit_agent = FailingAudit(store)
    orchestrator = AgentOrchestrator(
        store=store, consumer=Consumer(store, proposal("R0")), audit=audit_agent,
    )
    adapter = ScheduledExecutionQueueAdapter(store, owner_alive=lambda _pid: False)
    clock = {"now": NOW}
    consumer = ScheduledAgentConsumer(
        store=store, option_service=options,
        orchestrator_factory=lambda _built: orchestrator, now=lambda: clock["now"],
    )

    waits = []
    owner_number = 0
    while store.get_reply_task(execution_id).status == "pending":
        owner_number += 1
        owner = f"scheduled-pass-{owner_number}"
        envelope, guard = claim(adapter, execution_id, owner, now=clock["now"])
        consumer(envelope, guard)
        guard.complete(clock["now"])
        task = store.get_reply_task(execution_id)
        if task.status == "pending":
            due = datetime.strptime(task.available_at, "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=UTC
            )
            waits.append((due - clock["now"]).total_seconds())
            # Not claimable before the wait is over, claimable when it is.
            assert adapter.claim(
                clock["now"] + timedelta(seconds=waits[-1] - 1),
                owner="early", owner_pid=42, lease=timedelta(minutes=5),
            ) is None
            clock["now"] += timedelta(seconds=waits[-1])

    task = store.get_reply_task(execution_id)
    assert waits == [60.0]
    assert audit_agent.turns == MAX_CONSECUTIVE_FAILED_TURNS
    assert task.status == "failed"
    assert task.error == "agent_reported_failure"
    attempts = store.list_reply_attempts_for_conversation(task.conversation_id)
    runs = store.list_agent_runs_for_task_generation(
        execution_id, task.execution_generation
    )
    assert [r.status for r in runs if r.role is AgentRole.AUDIT] == [
        "failed"
    ] * MAX_CONSECUTIVE_FAILED_TURNS
    # The concrete cause the Agent gave stays readable on the Attempt.
    assert "proposal_already_executed" in attempts[0].audit_summary
    assert attempts[0].send_status == "failed"


@pytest.mark.parametrize('provider_state', ['uncertain', 'confirmed_no_effect'])
def test_scheduled_system_failures_use_configured_persisted_attempts_without_reauthoring(tmp_path, provider_state):
    from app.worker import MAX_REPLY_TASK_ATTEMPTS
    from app.system_executor import SystemExecutor, ActionOutcome
    store, scheduled_run, options = fixture(tmp_path)
    task_id = int(dispatch(store, scheduled_run, options).execution_id)
    proposed = proposal('Exact plan').model_copy(update={'proposal':proposal('Exact plan').proposal.model_copy(update={
        'actions': (proposal('Exact plan').proposal.actions[0].model_copy(update={'capability':'test', 'operation':'notify', 'target':{'id':'exact-target'}, 'payload':{'content':'exact reviewed body'}}),)})})
    class Handler:
        sends = 0
        reads = 0
        def dispatch(self, action, **kwargs):
            self.sends += 1
            return ActionOutcome(provider_state, {'reason':'provider outcome'})
        def reconcile(self, action, **kwargs):
            self.reads += 1
            return None
    handler = Handler()
    orchestrator = AgentOrchestrator(store=store, consumer=Consumer(store, proposed), audit=Audit(store, 'approve'),
        system_executor=SystemExecutor(store, {('test','notify'):handler}, owner='system'))
    clock = {'now':NOW}
    consumer = ScheduledAgentConsumer(store=store, option_service=options, orchestrator_factory=lambda built:orchestrator, now=lambda:clock['now'])
    adapter = ScheduledExecutionQueueAdapter(store, owner_alive=lambda pid:False)
    for attempt in range(1, MAX_REPLY_TASK_ATTEMPTS + 1):
        envelope, guard = claim(adapter, task_id, f'owner-{attempt}', now=clock['now'])
        consumer(envelope, guard)
        guard.complete(clock['now'])
        task = store.get_reply_task(task_id)
        assert task.attempts == attempt
        if attempt < MAX_REPLY_TASK_ATTEMPTS:
            assert task.status == 'pending'
            assert task.available_at
            clock['now'] = datetime.strptime(task.available_at,'%Y-%m-%d %H:%M:%S').replace(tzinfo=UTC)
        else:
            assert task.status == 'failed'
            assert adapter.claim(clock['now']+timedelta(days=1), owner='extra', owner_pid=42, lease=timedelta(minutes=5)) is None
    assert len(store.list_agent_runs_for_task_generation(task_id,task.execution_generation)) == 2
    candidate = store.current_reviewed_candidate(task_id,task.execution_generation)
    execution = store.get_candidate_execution(candidate['id'])
    action = store.list_candidate_action_attempts(execution['id'])[0]
    assert action['status'] == provider_state
    assert action['external_action_key']
    assert handler.sends == (1 if provider_state=='uncertain' else MAX_REPLY_TASK_ATTEMPTS)
    assert handler.reads == (MAX_REPLY_TASK_ATTEMPTS - 1 if provider_state=='uncertain' else 0)



@pytest.mark.parametrize('authorization_wait', [False, True])
def test_waiting_for_system_claim_is_spaced_without_consuming_failure_budget(tmp_path, authorization_wait):
    from app.agent_orchestrator import OrchestrationResult
    from app.agent_contracts import SystemExecutionResult
    store, run, options = fixture(tmp_path)
    task_id = int(dispatch(store, run, options).execution_id)
    error = AgentError(code='source_authorization_required' if authorization_wait else 'execution_claim_unavailable', retryable=True, authorization_required=authorization_wait)
    class Waiting:
        def process(self, *args, **kwargs):
            return OrchestrationResult(status='failed_retryable', final_run_id=0,
                final_role=AgentRole.AUDIT, summary='another owner is executing', error=error,
                feedback_cycles=0, execution_result=SystemExecutionResult(outcome='failed',summary='claim busy',error=error))
    consumer = ScheduledAgentConsumer(store=store,option_service=options,orchestrator_factory=lambda built:Waiting(),now=lambda:NOW)
    adapter = ScheduledExecutionQueueAdapter(store,owner_alive=lambda pid:False)
    envelope, guard = claim(adapter,task_id,'waiting')
    consumer(envelope,guard)
    guard.complete(NOW)
    task = store.get_reply_task(task_id)
    assert task.status == 'pending' and task.attempts == 0
    assert datetime.strptime(task.available_at,'%Y-%m-%d %H:%M:%S').replace(tzinfo=UTC) == NOW+timedelta(seconds=60)
    assert adapter.claim(NOW,owner='early',owner_pid=42,lease=timedelta(minutes=5)) is None


def test_scheduled_context_refresh_failures_stop_at_configured_attempt_budget(tmp_path):
    from app.worker import MAX_REPLY_TASK_ATTEMPTS
    store, run, options = fixture(tmp_path)
    task_id = int(dispatch(store, run, options).execution_id)
    orchestrator = AgentOrchestrator(store=store, consumer=Consumer(store, proposal('Exact plan')), audit=Audit(store, 'approve'))
    class RefreshFailure:
        def process(self, task, context, **kwargs):
            def refresh():
                raise RuntimeError('source unavailable CTX503')
            return orchestrator.process(task, context, refresh_context=refresh)
    clock = {'now':NOW}
    notifications = []
    consumer = ScheduledAgentConsumer(
        store=store, option_service=options, orchestrator_factory=lambda _built: RefreshFailure(),
        now=lambda: clock['now'], notification_sender=lambda **kwargs: notifications.append(kwargs),
    )
    adapter = ScheduledExecutionQueueAdapter(store, owner_alive=lambda pid:False)
    for attempt in range(1, MAX_REPLY_TASK_ATTEMPTS + 1):
        envelope, guard = claim(adapter, task_id, f'owner-{attempt}', now=clock['now'])
        consumer(envelope, guard)
        guard.complete(clock['now'])
        task = store.get_reply_task(task_id)
        assert task.attempts == attempt
        assert task.status == ('failed' if attempt == MAX_REPLY_TASK_ATTEMPTS else 'pending')
        if attempt < MAX_REPLY_TASK_ATTEMPTS:
            assert notifications == []
            clock['now'] = datetime.strptime(task.available_at,'%Y-%m-%d %H:%M:%S').replace(tzinfo=UTC)
    assert store.list_agent_runs_for_task_generation(task_id,task.execution_generation) == []
    assert adapter.claim(clock['now']+timedelta(days=1), owner='extra', owner_pid=42, lease=timedelta(minutes=5)) is None
    attempts = store.list_reply_attempts_for_conversation(task.conversation_id)
    assert len(notifications) == 1
    assert notifications[0]["title"] == "定时任务失败：Check"
    assert "CTX503" in notifications[0]["message"]
    assert attempts[0].send_status == 'failed'
    assert 'CTX503' in attempts[0].audit_summary


def test_new_ordinary_report_uses_configured_skill_and_generic_tools(tmp_path, monkeypatch):
    """A previously unknown report name needs no core report-category branch."""
    from app import task_artifacts

    store, run, options = fixture(tmp_path)
    persisted = dispatch(store, run, options)
    task_id = int(persisted.execution_id)
    claim(ScheduledExecutionQueueAdapter(store, owner_alive=lambda _pid: False),
          task_id, "new-report")
    task = store.get_reply_task(task_id)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(task_artifacts, "TASK_ARTIFACT_ROOT", tmp_path / "artifacts")
    scripts = tmp_path / ".agents/skills/managed-check/scripts"
    scripts.mkdir(parents=True)
    (scripts / "render.py").write_text(
        "from pathlib import Path\n"
        "Path('ordinary.md').write_text('New ordinary report\\n')\n"
        "print('ordinary.md')\n"
    )
    catalog = tmp_path / "reviewed-skills"
    catalog.mkdir()
    relative = b"scripts/render.py"
    body = (scripts / "render.py").read_bytes()
    tree_digest = hashlib.sha256(
        len(relative).to_bytes(4, "big") + relative
        + len(body).to_bytes(8, "big") + body
    ).hexdigest()
    (catalog / "managed-check.json").write_text(json.dumps({
        "version": 1,
        "entrypoints": ["scripts/render.py"],
        "script_tree_sha256": tree_digest,
    }))
    monkeypatch.setattr("app.agent_cli.CONSUMER_SCRIPT_SOURCE_ROOT", tmp_path / "reviewed-skills")
    tool_manager = build_role_server(
        "consumer", task_id=task_id, db_path=store.path,
        execution_generation=task.execution_generation,
    )._tool_manager
    context = tool_manager.get_tool("read_scheduled_context").fn()
    assert context["scheduled_task_id"] == run.scheduled_task_id
    assert context["task_artifacts"] == []
    result = tool_manager.get_tool("consumer_run_skill_script").fn(
        "managed-check", "scripts/render.py", []
    )
    assert result["exit_code"] == 0 and result["stdout"].strip() == "ordinary.md"
    assert tool_manager.get_tool("read_task_artifact").fn("ordinary.md")["content"] == "New ordinary report\n"
    submitted = []
    monkeypatch.setattr("app.agent_cli._write_document_artifact",
                        lambda **kw: submitted.append(kw) or {"node_id": "ordinary-node"})
    receipt = tool_manager.get_tool("consumer_document_write").fn(
        "ordinary.md", "An ordinary report", parent_id="folder", workspace_id="wiki"
    )
    assert receipt["node_id"] == "ordinary-node"
    assert submitted[0]["artifact_name"] == "ordinary.md"


def test_scheduled_context_lists_current_task_artifacts_without_their_contents(
    tmp_path, monkeypatch
):
    from app import task_artifacts

    store, run, options = fixture(tmp_path)
    persisted = dispatch(store, run, options)
    task_id = int(persisted.execution_id)
    task = store.get_reply_task(task_id)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(task_artifacts, "TASK_ARTIFACT_ROOT", tmp_path / "artifacts")
    root = task_artifacts.task_artifact_directory(
        task_id, task.execution_generation, create=True
    )
    body = '{"sourceOutcome":{"kind":"collected"},"private":"do not expose"}'
    prior = task_artifacts.task_artifact_directory(task_id, "previous", create=True)
    (prior / ".tool-state").mkdir()
    (prior / ".tool-state" / "private.json").write_text("not an artifact")
    (prior / "okr-member-a.json").write_text(body)
    (prior / "plan.json").write_text("old")
    (root / "plan.json").write_text('{"step":"analyze"}')

    context = build_role_server(
        "consumer", task_id=task_id, db_path=store.path,
        execution_generation=task.execution_generation,
    )._tool_manager.get_tool("read_scheduled_context").fn()

    assert context["task_artifacts"] == [
        {"name": "okr-member-a.json", "sha256": hashlib.sha256(body.encode()).hexdigest()},
        {"name": "plan.json", "sha256": hashlib.sha256(b'{"step":"analyze"}').hexdigest()},
    ]
    assert "do not expose" not in json.dumps(context)
    assert not (root / ".tool-state").exists()
    assert (prior / "plan.json").read_text() == "old"
    (prior / "linked").symlink_to(prior / ".tool-state", target_is_directory=True)
    with pytest.raises(ValueError, match="task file is invalid"):
        task_artifacts.carry_forward_task_artifacts(task_id, task.execution_generation)


def test_scheduled_roles_fall_back_on_the_service_route_health(tmp_path, monkeypatch):
    from app.agent_runtime_contracts import RuntimeCapabilitySnapshot

    store, run, options = fixture(tmp_path)
    built = ScheduledAgentContextBuilder(options).build(run, reply_task_id=7)
    monkeypatch.setenv("CEO_AGENT_RUNTIME_ROUTES", "claude_oauth,codex_oauth")
    registry = RuntimeCapabilityRegistry()
    runtime = build_production_agent_runtime(
        store=store, workspace=tmp_path, capability_registry=registry,
    )
    built = replace(
        built,
        route=next(route for route in runtime.config.routes if route.name == "codex_oauth"),
    )
    orchestrator = build_scheduled_orchestrator(store=store, built=built, runtime=runtime)
    now = datetime.now(UTC)
    health = {"claude_oauth": RuntimeCapabilitySnapshot(
        route_name="claude_oauth", healthy=True,
        capabilities=frozenset({"structured_output", "local_schema_validation"}),
        checked_at=now.isoformat(), expires_at=(now + timedelta(hours=1)).isoformat(),
    )}
    registry.refresh(health)

    for role in (orchestrator.consumer, orchestrator.audit):
        router = role.runtime_router
        decision = router.first_route_decision(
            required_capabilities=frozenset(), excluded_routes=frozenset({"codex_oauth"}),
        )
        assert decision.route is not None and decision.route.name == "claude_oauth"

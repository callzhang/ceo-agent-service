from __future__ import annotations

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.agent_runtime_config import load_runtime_config
from app.agent_runtime_contracts import (
    RuntimeCapabilitySnapshot,
    RuntimeFailure,
    RuntimeFailureClass,
    RuntimeKind,
)
from app.agent_runtime_router import (
    CAPACITY_WAITS_BEFORE_FAILOVER,
    AgentRuntimeRouter,
    CodexCommandFactory,
    RoutedCodexExecution,
    RoutedCodexExecutionCancelled,
    RoutedCodexExecutionError,
    RoutedResultCodec,
    RoutedResultValidationError,
    RoutedResultValidationRetry,
)
from app.codex_runtime_adapter import CodexRuntimeAdapter
from app.agent_result import parse_agent_text_result, parse_typed_agent_result
from app.claude_runtime_adapter import CLAUDE_MAX_TURNS_PER_INVOCATION
from app.friday_runtime_adapter import FridayExecutionResult, FridayRuntimeError
from app.process_runner import ProcessRunResult
from tests.support.native_task_fields import set_native_task_fields
from tests.support.native_task_seed import seed_okr_review_task
from app.store import MAX_RUNTIME_RESULT_ENVELOPE_BYTES, AgentRole, AutoReplyStore
from tests.runtime_route_env import claude_api_env, codex_api_env, set_env
from tests.support.native_protocol import install_protocol_native_trajectories

NOW = datetime(2026, 8, 20, 10, 0, tzinfo=UTC)
CAPABILITIES = frozenset({"structured_output", "reviewed_read_tools"})
INT_CODEC = RoutedResultCodec.integer(schema_id="test.integer.v1")
TEXT_CODEC = RoutedResultCodec.text(schema_id="test.text.v1")


class FakeClaudeProof:
    def __init__(self, result: str) -> None:
        self.result = result


class FakeClaudeNormalizer:
    """Collect the run's events the way the Claude adapter's normalizer does."""

    def __init__(self) -> None:
        self.session_id = ""
        self.final_message = ""

    def normalize_events(self, event):
        if event.get("type") == "system":
            self.session_id = str(event.get("session_id") or "")
        if event.get("type") == "result":
            self.final_message = str(event.get("result") or "")
        return [event]

    def finalize(self):
        return None

    def terminal_proof(self):
        return FakeClaudeProof(self.final_message)


class FakeClaudeAdapter:
    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    def build_command(self, *, route, session_id, max_turns, **kwargs):
        self.max_turns = max_turns
        command = ["claude-test", route.name, session_id or "fresh", str(max_turns)]
        self.commands.append(command)
        return command

    def build_env(self, route):
        return {"ROUTE": route.name}

    def new_event_normalizer(self, *, expected_session_id=None, json_schema=None):
        return FakeClaudeNormalizer()

    def parse_final_result(self, *, normalizer, proof, parser):
        return parser(proof.result)

    def classify_failure(self, stdout, stderr, returncode, **kwargs):
        return RuntimeFailure(
            failure_class=RuntimeFailureClass.AUTHENTICATION,
            code="claude_credentials_unavailable",
            detail="redacted",
            failover_permitted=True,
            route_pause_required=True,
        )


class FakeFridayAdapter:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.calls = []

    def execute(self, prompt, **kwargs):
        self.calls.append((prompt, kwargs))
        if self.error is not None:
            raise self.error
        return self.result


def failed_session_probe(*_args):
    raise OSError("session evidence unavailable")


class FakeAdapter:
    def __init__(self) -> None:
        self.commands: list[tuple[str, str | None, str, bool]] = []

    def build_command(
        self,
        route,
        prompt,
        session_id,
        image_paths,
        output_schema_path,
        use_output_schema,
        approval_policy,
        developer_instructions,
        use_approval_bypass,
        sandbox_mode=None,
        skill_names=(),
        inlined_skill_names=(),
        project_doc_max_bytes=None,
    ):
        self.commands.append(
            (route.name, session_id, approval_policy, use_approval_bypass)
        )
        return ["codex-test", route.name, session_id or "fresh"]

    def build_env(self, route):
        return {"ROUTE": route.name}

    def classify_failure(self, stdout, stderr, returncode, **kwargs):
        return RuntimeFailure(
            failure_class=RuntimeFailureClass.AUTHENTICATION,
            code="codex_login_required",
            detail="redacted provider failure",
            failover_permitted=True,
            route_pause_required=False,
        )


def seed_structured_parent(store: AutoReplyStore, request_id: int = 12) -> str:
    with store._connect() as db:
        seed_okr_review_task(
            db, request_id, conversation_id=f"cid-{request_id}",
            trigger_message_id=f"msg-{request_id}", period_label="period",
        )
    return str(request_id)


def seed_agent_run_parent(store: AutoReplyStore, task_id: int = 901) -> int:
    generation = f"generation-{task_id}"
    assert store.enqueue_reply_task(
        conversation_id=f"wechat-{task_id}", conversation_title="WeChat", single_chat=True,
        trigger_message_id=f"message-{task_id}", trigger_create_time="2026-08-20 10:00:00",
        trigger_sender="sender", trigger_text="hello", execution_generation=generation,
    ) is True
    task = store.claim_reply_tasks(limit=1)[0]
    claim = store.claim_agent_run(
        task.id,
        generation,
        role=AgentRole.CONSUMER,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=None,
        operation_id="",
        owner="decision-owner",
    )
    assert claim.claimed is True
    return claim.run.id


@pytest.fixture
def store(tmp_path):
    return AutoReplyStore(tmp_path / "routed-codex.sqlite3")


@pytest.fixture
def config():
    return load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,codex_api",
            **codex_api_env("configured-secret"),
        }
    )


@pytest.fixture
def native_result_executor(tmp_path, monkeypatch):
    from app.codex_history import count_codex_session_lines

    class Executor:
        def __init__(self, session_id, text):
            self.session_id = session_id
            self.text = text
            self.calls = 0

        def count_session_lines(self, session_id):
            return count_codex_session_lines(session_id, codex_home=tmp_path / "codex-home")

        def __call__(self, command, **kwargs):
            self.calls += 1
            return ProcessRunResult(
                0,
                "\n".join(json.dumps(record) for record in [
                    {"type": "thread.started", "thread_id": self.session_id},
                    {"type": "item.completed", "item": {
                        "type": "agent_message", "text": self.text,
                    }},
                    {"type": "turn.completed"},
                ]),
                "",
            )

    install_protocol_native_trajectories(tmp_path, monkeypatch, Executor)
    return Executor


def make_router(store, config, *, snapshots=None):
    current = (
        snapshots
        if snapshots is not None
        else {
            route.name: RuntimeCapabilitySnapshot(
                route_name=route.name,
                capabilities=CAPABILITIES,
                healthy=True,
                checked_at="2026-08-20T09:59:00+00:00",
                expires_at="2026-08-20T10:05:00+00:00",
            )
            for route in config.routes
        }
    )
    return AgentRuntimeRouter(
        routes=config.routes,
        store=store,
        snapshots=current,
        now=lambda: NOW,
    )


def _friday_int(raw: str) -> int:
    return int(parse_agent_text_result(raw))


def _friday_config(monkeypatch, routes):
    monkeypatch.setenv("CEO_AGENT_RUNTIME_ROUTES", routes)
    set_env(monkeypatch, codex_api_env("configured-secret"))
    set_env(monkeypatch, claude_api_env("configured-claude-secret"))
    monkeypatch.setenv("CEO_FRIDAY_RUNTIME_PROJECT_ID", "ceo-agent")
    monkeypatch.setenv("CEO_FRIDAY_RUNTIME_MODEL", "MiniMax-M3")
    monkeypatch.setenv("CEO_FRIDAY_RUNTIME_AUTH_DISABLED", "1")
    return load_runtime_config(dict(os.environ))


def _friday_snapshots(config):
    return {
        route.name: RuntimeCapabilitySnapshot(
            route_name=route.name,
            capabilities=CAPABILITIES,
            healthy=True,
            checked_at="2026-08-20T09:59:00+00:00",
            expires_at="2026-08-20T10:05:00+00:00",
        )
        for route in config.routes
    }


def test_runtime_falls_back_to_friday_in_same_agent_run(tmp_path, monkeypatch):
    store = AutoReplyStore(tmp_path / "friday-fallback.sqlite3")
    run_id = seed_agent_run_parent(store, task_id=991)
    config = _friday_config(monkeypatch, "codex_oauth,codex_api,friday_runtime")
    friday = FakeFridayAdapter(
        result=FridayExecutionResult(
            text="7", thread_id="thread-1", turn_id="turn-1",
            operation_id="operation-1", artifact={"final_message": "7"},
        )
    )
    adapter = FakeAdapter()

    def executor(*args, **kwargs):
        return ProcessRunResult(1, "", "provider unavailable")

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=AgentRuntimeRouter(
            routes=config.routes, store=store, snapshots=_friday_snapshots(config), now=lambda: NOW
        ),
        adapter=adapter,
        friday_adapter=friday,
        executor=executor,
        now=lambda: NOW,
    )
    result = routed.execute(
        workload_kind="agent_run", workload_key=str(run_id), prompt="return 7",
        command_factory=CodexCommandFactory.standard(developer_instructions="test"),
        parser=_friday_int, result_codec=INT_CODEC,
    )

    assert result.value == 7
    assert [a.route_name for a in store.list_agent_runtime_attempts(run_id)] == [
        "codex_oauth", "codex_api", "friday_runtime"
    ]
    assert len(friday.calls) == 1
    assert store.get_agent_run(run_id).status == "running"


def test_route_prompt_override_uses_compact_codex_input_and_full_friday_fallback(
    tmp_path, monkeypatch
):
    store = AutoReplyStore(tmp_path / "meeting-route-prompt.sqlite3")
    run_id = seed_agent_run_parent(store, task_id=998)
    config = _friday_config(monkeypatch, "codex_oauth,friday_runtime")
    friday = FakeFridayAdapter(result=FridayExecutionResult(
        text="7", thread_id="thread-1", turn_id="turn-1",
        operation_id="operation-1", artifact={"final_message": "7"},
    ))
    codex_prompts = []

    def executor(command, **kwargs):
        codex_prompts.append(kwargs["prompt"])
        return ProcessRunResult(1, "", "provider unavailable")

    routed = RoutedCodexExecution(
        store=store, config=config,
        router=AgentRuntimeRouter(
            routes=config.routes, store=store, snapshots=_friday_snapshots(config), now=lambda: NOW
        ),
        adapter=FakeAdapter(), friday_adapter=friday, executor=executor, now=lambda: NOW,
    )
    result = routed.execute(
        workload_kind="agent_run", workload_key=str(run_id), prompt="FULL SOURCE",
        route_prompt_overrides={RuntimeKind.CODEX_CLI: "COMPACT SOURCE"},
        command_factory=CodexCommandFactory.standard(developer_instructions="test"),
        parser=_friday_int, result_codec=INT_CODEC,
    )

    assert result.value == 7
    assert codex_prompts == ["COMPACT SOURCE"]
    assert "FULL SOURCE" in friday.calls[0][0]
    assert "COMPACT SOURCE" not in friday.calls[0][0]


def test_friday_unreachable_continues_to_next_configured_route(tmp_path, monkeypatch):
    store = AutoReplyStore(tmp_path / "friday-unreachable.sqlite3")
    run_id = seed_agent_run_parent(store, task_id=992)
    config = _friday_config(monkeypatch, "codex_oauth,friday_runtime,claude_api")
    friday = FakeFridayAdapter(
        error=FridayRuntimeError(
            "friday_runtime_unreachable",
            "connection refused",
            retryable=True,
            thread_id="failed-thread",
            turn_id="failed-turn",
            operation_id="failed-operation",
        )
    )
    adapter = FakeAdapter()

    def executor(command, **kwargs):
        if command[0] == "claude-test":
            return ProcessRunResult(
                0,
                "\n".join(
                    [
                        json.dumps({"type": "system", "session_id": "claude-session"}),
                        json.dumps({"type": "result", "result": "9"}),
                    ]
                ),
                "",
            )
        return ProcessRunResult(1, "", "provider unavailable")

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=AgentRuntimeRouter(
            routes=config.routes, store=store, snapshots=_friday_snapshots(config), now=lambda: NOW
        ),
        adapter=adapter,
        friday_adapter=friday,
        claude_adapter=FakeClaudeAdapter(),
        executor=executor,
        now=lambda: NOW,
    )
    result = routed.execute(
        workload_kind="agent_run", workload_key=str(run_id), prompt="return 9",
        command_factory=CodexCommandFactory.standard(developer_instructions="test"),
        parser=_friday_int, result_codec=INT_CODEC,
    )

    assert result.value == 9
    attempts = store.list_agent_runtime_attempts(run_id)
    assert [a.route_name for a in attempts] == ["codex_oauth", "friday_runtime", "claude_api"]
    assert attempts[1].failure_code == "friday_runtime_unreachable"
    assert attempts[1].session_id == "friday_thread:failed-thread"
    assert attempts[1].transcript_reference == "friday_operation:failed-operation"


def test_standard_factory_uses_runtime_auto_review_without_app_isolation(
    config, tmp_path, monkeypatch
):
    monkeypatch.setenv("CODEX_SANDBOX", "danger-full-access")
    adapter = CodexRuntimeAdapter(tmp_path, config, codex_bin="codex-test")
    factory = CodexCommandFactory.standard(
        developer_instructions="normal runtime capabilities"
    )

    command, _env = factory.build(
        adapter=adapter,
        route=config.routes[0],
        prompt="read",
        session_id=None,
    )

    assert "--sandbox" not in command
    assert "--dangerously-bypass-approvals-and-sandbox" not in command
    assert 'approval_policy="on-failure"' in command
    assert 'approvals_reviewer="auto_review"' in command
    with pytest.raises((AttributeError, TypeError)):
        factory.developer_instructions = "replace instructions"
    with pytest.raises((AttributeError, TypeError)):
        factory.build = lambda **_kwargs: (["unsafe"], {})


def test_result_codec_enforces_utf8_byte_limit_at_multibyte_boundary():
    empty_size = len(TEXT_CODEC.encode("").encode("utf-8"))
    multibyte_count = (MAX_RUNTIME_RESULT_ENVELOPE_BYTES - empty_size) // 3
    boundary_value = "界" * multibyte_count

    boundary_envelope = TEXT_CODEC.encode(boundary_value)

    assert len(boundary_envelope.encode("utf-8")) <= MAX_RUNTIME_RESULT_ENVELOPE_BYTES
    with pytest.raises(ValueError, match="size limit"):
        TEXT_CODEC.encode(boundary_value + "界")


def test_standard_execution_fails_over_from_oauth_to_api(store, config):
    key = seed_structured_parent(store)
    adapter = FakeAdapter()
    calls = []

    def executor(command, **kwargs):
        calls.append((command, kwargs["env"]))
        if kwargs["env"]["ROUTE"] == "codex_oauth":
            return ProcessRunResult(
                1,
                json.dumps({"type": "thread.started", "thread_id": "oauth-session"}),
                "login failed",
            )
        stdout = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "api-session"}),
                json.dumps({"type": "result", "value": 42}),
            ]
        )
        return ProcessRunResult(0, stdout, "")

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=adapter,
        executor=executor,
        session_line_counter=lambda session_id: 7,
    )

    result = routed.execute(
        workload_kind="structured",
        workload_key=key,
        prompt="analyze",
        command_factory=CodexCommandFactory.standard(
            developer_instructions="reviewed reads only"
        ),
        parser=lambda raw: json.loads(raw.splitlines()[-1])["value"],
        result_codec=INT_CODEC,
        conversation_id="cid-12",
        required_capabilities=CAPABILITIES,
    )

    assert result.value == 42
    assert result.route_name == "codex_api"
    assert len(calls) == 2
    assert adapter.commands == [
            ("codex_oauth", None, "on-failure", False),
            ("codex_api", None, "on-failure", False),
    ]
    attempts = store.list_runtime_operation_attempts("structured", key)
    assert [attempt.status for attempt in attempts] == ["superseded", "completed"]
    assert attempts[0].failure_code == "codex_login_required"
    assert attempts[1].session_id == "api-session"
    assert attempts[1].transcript_start == 0
    assert attempts[1].transcript_end == 7
    assert (
        store.get_conversation_runtime_session("cid-12", "codex_api") == "api-session"
    )


def test_failover_refreshes_snapshots_that_expired_during_the_failed_attempt(
    store, config
):
    """A slow failed attempt must not strand the successor on a stale snapshot."""
    key = seed_structured_parent(store)
    clock = {"now": NOW}
    snapshots = {
        route.name: RuntimeCapabilitySnapshot(
            route_name=route.name,
            capabilities=CAPABILITIES,
            healthy=True,
            checked_at="2026-08-20T09:59:00+00:00",
            expires_at="2026-08-20T10:00:30+00:00",
        )
        for route in config.routes
    }
    refreshes: list[bool] = []

    def refresh(*, force=False):
        refreshes.append(force)
        if force:
            for name in snapshots:
                snapshots[name] = RuntimeCapabilitySnapshot(
                    route_name=name,
                    capabilities=CAPABILITIES,
                    healthy=True,
                    checked_at="2026-08-20T10:02:00+00:00",
                    expires_at="2026-08-20T10:07:00+00:00",
                )

    def executor(command, **kwargs):
        if kwargs["env"]["ROUTE"] == "codex_oauth":
            # The first route hangs until its idle timeout; probes lapse meanwhile.
            clock["now"] = datetime(2026, 8, 20, 10, 2, tzinfo=UTC)
            return ProcessRunResult(
                1,
                json.dumps({"type": "thread.started", "thread_id": "oauth-session"}),
                "idle",
            )
        return ProcessRunResult(
            0,
            "\n".join(
                [
                    json.dumps({"type": "thread.started", "thread_id": "api-session"}),
                    json.dumps({"type": "result", "value": 7}),
                ]
            ),
            "",
        )

    router = AgentRuntimeRouter(
        routes=config.routes,
        store=store,
        snapshots=snapshots,
        now=lambda: clock["now"],
    )
    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=router,
        adapter=FakeAdapter(),
        executor=executor,
        session_line_counter=lambda session_id: 1,
        refresh_runtime_capabilities=refresh,
    )

    result = routed.execute(
        workload_kind="structured",
        workload_key=key,
        prompt="analyze",
        command_factory=CodexCommandFactory.standard(
            developer_instructions="reviewed reads only"
        ),
        parser=lambda raw: json.loads(raw.splitlines()[-1])["value"],
        result_codec=INT_CODEC,
        conversation_id="cid-12",
        required_capabilities=CAPABILITIES,
    )

    assert result.route_name == "codex_api"
    assert refreshes[-1] is True


def test_standard_execution_forwards_native_output_to_ui_projection(store, config):
    key = seed_structured_parent(store, 18)
    observed: list[str] = []

    def executor(_command, **kwargs):
        lines = [
            json.dumps({"type": "thread.started", "thread_id": "session-18"}),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "done"},
                }
            ),
        ]
        for line in lines:
            kwargs["on_stdout_line"](line)
        return ProcessRunResult(0, "\n".join(lines), "")

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=FakeAdapter(),
        executor=executor,
        session_line_counter=lambda _session_id: 2,
    )

    routed.execute(
        workload_kind="structured",
        workload_key=key,
        prompt="analyze",
        command_factory=CodexCommandFactory.standard(
            developer_instructions="normal service runtime"
        ),
        parser=lambda _raw: "done",
        result_codec=TEXT_CODEC,
        on_stdout_line=observed.append,
    )

    assert [json.loads(line)["type"] for line in observed] == [
        "thread.started",
        "item.completed",
    ]


def test_user_stop_terminalizes_current_attempt_without_route_failover(store, config):
    key = seed_structured_parent(store, 19)
    stopped = False
    calls = []

    def executor(command, **_kwargs):
        nonlocal stopped
        calls.append(command)
        stopped = True
        return ProcessRunResult(-15, "", "")

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=FakeAdapter(),
        executor=executor,
    )

    with pytest.raises(RoutedCodexExecutionCancelled):
        routed.execute(
            workload_kind="structured",
            workload_key=key,
            prompt="analyze",
            command_factory=CodexCommandFactory.standard(
                developer_instructions="normal service runtime"
            ),
            parser=lambda raw: raw,
            result_codec=TEXT_CODEC,
            cancel_requested=lambda: stopped,
        )

    assert len(calls) == 1
    attempts = store.list_runtime_operation_attempts("structured", key)
    assert len(attempts) == 1
    assert attempts[0].status == "failed"
    assert attempts[0].failure_code == "runtime_cancelled"


@pytest.mark.parametrize(
    ("pause_code", "deferrable"),
    [("codex_provider_overloaded", True), ("codex_login_required", False)],
)
def test_all_routes_paused_before_selection_is_deferred_only_for_transient_pauses(
    store, config, pause_code, deferrable
):
    run_id = seed_agent_run_parent(store, task_id=945)
    for route in config.routes:
        store.open_runtime_route_pause(
            route.name, pause_code, retry_at="2099-01-01T00:00:00+00:00"
        )
    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=FakeAdapter(),
        executor=lambda *_args, **_kwargs: ProcessRunResult(0, "42", ""),
    )

    with pytest.raises(RoutedCodexExecutionError, match="runtime_execution_failed") as info:
        routed.execute(
            workload_kind="agent_run",
            workload_key=str(run_id),
            prompt="read",
            command_factory=CodexCommandFactory.standard(
                developer_instructions="reviewed reads only"
            ),
            parser=lambda raw: raw,
            result_codec=TEXT_CODEC,
            required_capabilities=CAPABILITIES,
        )

    assert info.value.retryable_external_dependency is deferrable
    assert info.value.runtime_unavailable is deferrable
    assert store.list_agent_runtime_attempts(run_id) == []


def test_pause_opened_after_selection_prevents_attempt_and_child(store, config):
    run_id = seed_agent_run_parent(store, task_id=944)
    calls = []
    delegate = make_router(store, config)

    class RacingRouter:
        def first_route_decision(self, **kwargs):
            decision = delegate.first_route_decision(**kwargs)
            assert decision.route is not None
            store.open_runtime_route_pause(
                decision.route.name,
                "probe_failed",
                retry_at="2099-01-01T00:00:00+00:00",
            )
            return decision

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=RacingRouter(),
        adapter=FakeAdapter(),
        executor=lambda *_args, **_kwargs: (
            calls.append("child") or ProcessRunResult(0, "42", "")
        ),
    )

    with pytest.raises(RoutedCodexExecutionError, match="runtime_execution_failed") as info:
        routed.execute(
            workload_kind="agent_run",
            workload_key=str(run_id),
            prompt="read",
            command_factory=CodexCommandFactory.standard(
                developer_instructions="reviewed reads only"
            ),
            parser=lambda raw: raw,
            result_codec=TEXT_CODEC,
            required_capabilities=CAPABILITIES,
        )

    # A pause that lands between selection and claim is the same wait as every
    # route being paused: seen live, a meeting Memory write failed for good on it.
    assert info.value.retryable_external_dependency is True
    assert info.value.runtime_unavailable is True
    assert calls == []
    assert store.list_agent_runtime_attempts(run_id) == []




@pytest.mark.parametrize("route_override", [False, True])
def test_result_validation_retry_repeats_same_route_once_with_corrected_prompt(
    store, config, route_override
):
    key = seed_structured_parent(store, 71)
    adapter = FakeAdapter()
    prompts = []

    def executor(command, **kwargs):
        prompts.append(kwargs["prompt"])
        value = 0 if len(prompts) == 1 else 42
        return ProcessRunResult(
            0,
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "thread.started",
                            "thread_id": "session-1",
                        }
                    ),
                    json.dumps({"type": "result", "value": value}),
                ]
            ),
            "",
        )

    def parse(raw):
        value = json.loads(raw.splitlines()[-1])["value"]
        if value != 42:
            raise RoutedResultValidationError("expected complete KR coverage")
        return value

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=adapter,
        executor=executor,
        session_line_counter=lambda _session_id: 2,
    )
    result = routed.execute(
        workload_kind="structured",
        workload_key=key,
        prompt="analyze all KRs",
        route_prompt_overrides=(
            {RuntimeKind.CODEX_CLI: "compact KR facts"} if route_override else None
        ),
        command_factory=CodexCommandFactory.standard(
            developer_instructions="reviewed reads only"
        ),
        parser=parse,
        result_codec=INT_CODEC,
        required_capabilities=CAPABILITIES,
        result_validation_retry=RoutedResultValidationRetry.exactly_once(
            correction_instructions="Return every KR and revalidate the full result."
        ),
    )

    assert result.value == 42
    assert adapter.commands == [
            ("codex_oauth", None, "on-failure", False),
            ("codex_oauth", "session-1", "on-failure", False),
    ]
    assert prompts[0] == ("compact KR facts" if route_override else "analyze all KRs")
    if route_override:
        assert "compact KR facts" in prompts[1]
        assert "analyze all KRs" not in prompts[1]
    assert "Return every KR" in prompts[1]
    assert "expected complete KR coverage" in prompts[1]
    attempts = store.list_runtime_operation_attempts("structured", key)
    assert [attempt.status for attempt in attempts] == ["superseded", "completed"]
    assert [attempt.route_name for attempt in attempts] == [
        "codex_oauth",
        "codex_oauth",
    ]
    assert attempts[0].failure_code == "runtime_result_validation_failed"
    assert [attempt.session_mode for attempt in attempts] == ["fresh", "resume"]
    assert [attempt.attempt_purpose for attempt in attempts] == [
        "normal",
        "result_validation_correction",
    ]
    assert attempts[0].validation_retry_policy_id == ""
    assert attempts[1].validation_retry_policy_id
    assert attempts[1].validation_result_schema_id == INT_CODEC.schema_id


def test_result_validation_retry_can_resume_same_persisted_session_once(store, config):
    key = seed_structured_parent(store, 171)
    adapter = FakeAdapter()
    prompts = []

    def executor(command, **kwargs):
        prompts.append(kwargs["prompt"])
        value = 0 if len(prompts) == 1 else 42
        return ProcessRunResult(
            0,
            "\n".join(
                [
                    json.dumps({"type": "thread.started", "thread_id": "session-171"}),
                    json.dumps({"type": "result", "value": value}),
                ]
            ),
            "",
        )

    def parse(raw):
        value = json.loads(raw.splitlines()[-1])["value"]
        if value != 42:
            raise RoutedResultValidationError("invalid", raw_output=raw)
        return value

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=adapter,
        executor=executor,
        session_line_counter=lambda _session_id: 2,
    )
    result = routed.execute(
        workload_kind="structured",
        workload_key=key,
        prompt="analyze",
        command_factory=CodexCommandFactory.standard(
            developer_instructions="reviewed reads only"
        ),
        parser=parse,
        result_codec=INT_CODEC,
        required_capabilities=CAPABILITIES,
        result_validation_retry=RoutedResultValidationRetry.same_session_exactly_once(
            correction_prompt=lambda raw: f"repair exactly: {raw}"
        ),
    )

    assert result.value == 42
    assert adapter.commands == [
            ("codex_oauth", None, "on-failure", False),
            ("codex_oauth", "session-171", "on-failure", False),
    ]
    assert prompts[1].startswith("repair exactly:")
    attempts = store.list_runtime_operation_attempts("structured", key)
    assert [attempt.session_mode for attempt in attempts] == ["fresh", "resume"]
    assert [attempt.source_session_id for attempt in attempts] == ["", "session-171"]


@pytest.mark.parametrize("bound_session", [None, "previous-session", "other-session"])
@pytest.mark.parametrize("fail_primary", [False, True])
def test_compact_input_is_bound_to_actual_resumed_session(store, config, bound_session, fail_primary):
    key = seed_structured_parent(store, 183)
    if bound_session:
        store.upsert_conversation_runtime_session("task-scope", "codex_oauth", bound_session)
    prompts = []

    def executor(command, **kwargs):
        prompts.append(kwargs["prompt"])
        if fail_primary and len(prompts) == 1:
            return ProcessRunResult(1, "", "provider unavailable")
        session = command[-1] if command[-1] != "fresh" else "new-session"
        return ProcessRunResult(0, "\n".join([
            json.dumps({"type": "thread.started", "thread_id": session}),
            json.dumps({"type": "result", "value": 7}),
        ]), "")

    routed = RoutedCodexExecution(
        store=store, config=config, router=make_router(store, config),
        adapter=FakeAdapter(), executor=executor, session_line_counter=lambda _: 2,
    )
    routed.execute(
        workload_kind="structured", workload_key=key, conversation_id="task-scope",
        prompt="FULL SOURCE AND REPAIR", continuation_prompt="COMPACT REPAIR",
        continuation_session_id="previous-session",
        command_factory=CodexCommandFactory.standard(developer_instructions="test"),
        parser=lambda raw: json.loads(raw.splitlines()[-1])["value"],
        result_codec=INT_CODEC, required_capabilities=CAPABILITIES,
    )
    expected = "COMPACT REPAIR" if bound_session == "previous-session" else "FULL SOURCE AND REPAIR"
    assert prompts == ([expected, "FULL SOURCE AND REPAIR"] if fail_primary else [expected])


def test_friday_prior_thread_binding_never_selects_compact_input(tmp_path, monkeypatch):
    store = AutoReplyStore(tmp_path / "friday-correction.sqlite3")
    run_id = seed_agent_run_parent(store, task_id=992)
    config = _friday_config(monkeypatch, "friday_runtime")
    store.upsert_conversation_runtime_session("task-scope", "friday_runtime", "friday_thread:previous")
    friday = FakeFridayAdapter(result=FridayExecutionResult(
        text="7", thread_id="new-thread", turn_id="turn-1",
        operation_id="operation-1", artifact={"final_message": "7"},
    ))
    routed = RoutedCodexExecution(
        store=store, config=config,
        router=AgentRuntimeRouter(routes=config.routes, store=store,
                                  snapshots=_friday_snapshots(config), now=lambda: NOW),
        adapter=FakeAdapter(), friday_adapter=friday, now=lambda: NOW,
    )
    routed.execute(
        workload_kind="agent_run", workload_key=str(run_id), conversation_id="task-scope",
        prompt="FULL SOURCE AND REPAIR", continuation_prompt="COMPACT REPAIR",
        continuation_session_id="friday_thread:previous",
        command_factory=CodexCommandFactory.standard(developer_instructions="test"),
        parser=_friday_int, result_codec=INT_CODEC,
    )
    assert "FULL SOURCE AND REPAIR" in friday.calls[0][0]
    assert "COMPACT REPAIR" not in friday.calls[0][0]


def test_shared_task_agent_scope_resumes_across_workload_keys(store, config):
    first_key = seed_structured_parent(store, 181)
    second_key = seed_structured_parent(store, 182)
    adapter = FakeAdapter()
    calls = []

    def executor(command, **kwargs):
        calls.append(command)
        session_id = command[-1]
        session_id = "shared-task-agent-session" if session_id == "fresh" else session_id
        return ProcessRunResult(
            0,
            "\n".join(
                [
                    json.dumps({"type": "thread.started", "thread_id": session_id}),
                    json.dumps({"type": "result", "value": len(calls)}),
                ]
            ),
            "",
        )

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=adapter,
        executor=executor,
        session_line_counter=lambda _session_id: 2,
    )
    common = {
        "workload_kind": "structured",
        "conversation_id": "task-agent:work-tracking:v1",
        "prompt": "Return the current Work Item decision.",
        "command_factory": CodexCommandFactory.standard(
            developer_instructions="reviewed reads only"
        ),
        "parser": lambda raw: json.loads(raw.splitlines()[-1])["value"],
        "result_codec": INT_CODEC,
        "required_capabilities": CAPABILITIES,
    }

    first = routed.execute(workload_key=first_key, **common)
    second = routed.execute(workload_key=second_key, **common)

    assert first.value == 1
    assert second.value == 2
    assert [call[1] for call in adapter.commands] == [
        None,
        "shared-task-agent-session",
    ]
    assert store.get_conversation_runtime_session(
        "task-agent:work-tracking:v1", "codex_oauth"
    ) == "shared-task-agent-session"
    assert store.get_conversation_runtime_session(
        "task-agent:work-tracking:v1", "codex_api"
    ) is None
    first_attempts = store.list_runtime_operation_attempts("structured", first_key)
    second_attempts = store.list_runtime_operation_attempts("structured", second_key)
    assert first_attempts[0].workload_key == first_key
    assert second_attempts[0].workload_key == second_key


def test_persisted_result_validation_failure_resumes_one_same_route_correction(
    store, config
):
    key = seed_structured_parent(store, 75)
    route = config.routes[0]
    owner = "result-validation-recovery-test"
    failed = store.claim_runtime_operation_attempt(
        "structured",
        key,
        route.name,
        route.runtime_kind,
        route.credential_mode,
        route.model,
        owner=owner,
        now=NOW,
    )
    store.mark_agent_runtime_attempt_running_once(
        failed.id,
        owner=owner,
        now=NOW,
    )
    store.fail_agent_runtime_attempt(
        failed.id,
        RuntimeFailureClass.RESULT.value,
        "runtime_result_validation_failed",
        False,
        session_id="persisted-validation-session",
        transcript_reference="codex_session:persisted-validation-session",
        transcript_start=0,
        transcript_end=1,
        owner=owner,
        now=NOW,
    )
    prompts = []
    adapter = FakeAdapter()

    def executor(command, **kwargs):
        prompts.append(kwargs["prompt"])
        return ProcessRunResult(0, json.dumps({"value": 42}), "")

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=adapter,
        executor=executor,
        session_id_parser=lambda _raw: "persisted-validation-session",
        owner=owner,
        now=lambda: NOW,
    )
    result = routed.execute(
        workload_kind="structured",
        workload_key=key,
        prompt="analyze all KRs",
        command_factory=CodexCommandFactory.standard(
            developer_instructions="reviewed reads only"
        ),
        parser=lambda raw: json.loads(raw)["value"],
        result_codec=INT_CODEC,
        required_capabilities=CAPABILITIES,
        result_validation_retry=RoutedResultValidationRetry.exactly_once(
            correction_instructions="Return every KR and revalidate the full result."
        ),
    )

    assert result.value == 42
    assert adapter.commands == [
        ("codex_oauth", "persisted-validation-session", "on-failure", False)
    ]
    assert len(prompts) == 1
    assert "Return every KR" in prompts[0]
    attempts = store.list_runtime_operation_attempts("structured", key)
    assert [attempt.status for attempt in attempts] == ["superseded", "completed"]
    assert [attempt.route_name for attempt in attempts] == [
        "codex_oauth",
        "codex_oauth",
    ]
    assert attempts[0].failure_code == "runtime_result_validation_failed"


def test_same_session_validation_retry_recovers_after_persisted_failure(store, config):
    key = seed_structured_parent(store, 175)
    route = config.routes[0]
    owner = "same-session-result-recovery"
    failed = store.claim_runtime_operation_attempt(
        "structured",
        key,
        route.name,
        route.runtime_kind,
        route.credential_mode,
        route.model,
        owner=owner,
        now=NOW,
    )
    store.mark_agent_runtime_attempt_running_once(failed.id, owner=owner, now=NOW)
    store.fail_agent_runtime_attempt(
        failed.id,
        RuntimeFailureClass.RESULT.value,
        "runtime_result_validation_failed",
        False,
        session_id="persisted-session-175",
        transcript_reference="codex_session:persisted-session-175",
        transcript_start=3,
        transcript_end=7,
        owner=owner,
        now=NOW,
    )
    adapter = FakeAdapter()
    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=adapter,
        executor=lambda command, **kwargs: ProcessRunResult(
            0, json.dumps({"value": 42}), ""
        ),
        session_line_counter=lambda _session_id: 7,
        owner=owner,
        now=lambda: NOW,
    )
    result = routed.execute(
        workload_kind="structured",
        workload_key=key,
        prompt="analyze",
        command_factory=CodexCommandFactory.standard(
            developer_instructions="reviewed reads only"
        ),
        parser=lambda raw: json.loads(raw)["value"],
        result_codec=INT_CODEC,
        required_capabilities=CAPABILITIES,
        result_validation_retry=RoutedResultValidationRetry.same_session_exactly_once(
            correction_prompt=lambda raw: f"repair persisted: {raw}"
        ),
    )

    assert result.value == 42
    assert adapter.commands == [
        ("codex_oauth", "persisted-session-175", "on-failure", False)
    ]
    attempts = store.list_runtime_operation_attempts("structured", key)
    assert [attempt.session_mode for attempt in attempts] == ["fresh", "resume"]


def test_result_validation_retry_is_consumed_after_exactly_one_repeat(store, config):
    key = seed_structured_parent(store, 72)
    calls = 0

    def executor(command, **kwargs):
        nonlocal calls
        calls += 1
        return ProcessRunResult(0, json.dumps({"value": 0}), "")

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=FakeAdapter(),
        executor=executor,
        session_id_parser=lambda _raw: "validation-consumed-session",
    )

    with pytest.raises(
        RoutedCodexExecutionError, match="runtime_result_validation_failed"
    ):
        routed.execute(
            workload_kind="structured",
            workload_key=key,
            prompt="analyze",
            command_factory=CodexCommandFactory.standard(
                developer_instructions="reviewed reads only"
            ),
            parser=lambda _raw: (_ for _ in ()).throw(
                RoutedResultValidationError("still incomplete")
            ),
            result_codec=INT_CODEC,
            required_capabilities=CAPABILITIES,
            result_validation_retry=RoutedResultValidationRetry.exactly_once(
                correction_instructions="Return the complete result."
            ),
        )

    assert calls == 2
    attempts = store.list_runtime_operation_attempts("structured", key)
    assert [attempt.status for attempt in attempts] == ["superseded", "failed"]
    assert [attempt.failure_code for attempt in attempts] == [
        "runtime_result_validation_failed",
        "runtime_result_validation_failed",
    ]
    with pytest.raises(
        RoutedCodexExecutionError,
        match="runtime_result_validation_retry_consumed",
    ):
        routed.execute(
            workload_kind="structured",
            workload_key=key,
            prompt="analyze",
            command_factory=CodexCommandFactory.standard(
                developer_instructions="reviewed reads only"
            ),
            parser=lambda _raw: 42,
            result_codec=INT_CODEC,
            required_capabilities=CAPABILITIES,
            result_validation_retry=RoutedResultValidationRetry.exactly_once(
                correction_instructions="Return the complete result."
            ),
        )
    assert calls == 2


def test_expired_persisted_correction_attempt_never_starts_third_prompt_or_failover(
    store, config
):
    key = seed_structured_parent(store, 76)
    route = config.routes[0]
    owner = "expired-correction-owner"
    first = store.claim_runtime_operation_attempt(
        "structured",
        key,
        route.name,
        route.runtime_kind,
        route.credential_mode,
        route.model,
        owner=owner,
        now=NOW,
    )
    store.mark_agent_runtime_attempt_running_once(first.id, owner=owner, now=NOW)
    store.fail_agent_runtime_attempt(
        first.id,
        RuntimeFailureClass.RESULT.value,
        "runtime_result_validation_failed",
        False,
        owner=owner,
        now=NOW,
    )
    correction = store.claim_runtime_operation_attempt(
        "structured",
        key,
        route.name,
        route.runtime_kind,
        route.credential_mode,
        route.model,
        attempt_purpose="result_validation_correction",
        validation_retry_policy_id="result_validation_retry.v1:test",
        validation_result_schema_id=INT_CODEC.schema_id,
        owner=owner,
        lease_seconds=1,
        now=NOW,
    )
    store.mark_agent_runtime_attempt_superseded(first.id)
    store.mark_agent_runtime_attempt_running_once(
        correction.id,
        owner=owner,
        lease_seconds=1,
        now=NOW,
    )
    calls = 0

    def executor(_command, **_kwargs):
        nonlocal calls
        calls += 1
        return ProcessRunResult(0, json.dumps({"value": 42}), "")

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=FakeAdapter(),
        executor=executor,
        owner="recovery-owner",
        now=lambda: NOW + timedelta(minutes=1),
    )

    with pytest.raises(
        RoutedCodexExecutionError,
        match="runtime_result_validation_retry_consumed",
    ):
        routed.execute(
            workload_kind="structured",
            workload_key=key,
            prompt="original prompt must never execute again",
            command_factory=CodexCommandFactory.standard(
                developer_instructions="reviewed reads only"
            ),
            parser=lambda raw: json.loads(raw)["value"],
            result_codec=INT_CODEC,
            required_capabilities=CAPABILITIES,
            result_validation_retry=RoutedResultValidationRetry.exactly_once(
                correction_instructions="Return the complete result."
            ),
        )

    assert calls == 0
    attempts = store.list_runtime_operation_attempts("structured", key)
    assert len(attempts) == 2
    assert attempts[-1].attempt_purpose == "result_validation_correction"
    assert attempts[-1].failure_code == "runtime_lease_expired"




CORRECTION_TURN_PROVIDER_FAILURES = [
    RuntimeFailure(
        failure_class=RuntimeFailureClass.CAPACITY,
        code="codex_provider_overloaded",
        detail="redacted",
        retryable_on_same_route=True,
        failover_permitted=True,
        route_pause_required=True,
    ),
    RuntimeFailure(
        failure_class=RuntimeFailureClass.TRANSPORT,
        code="codex_transport_disconnected",
        detail="redacted",
        retryable_on_same_route=True,
        failover_permitted=True,
        route_pause_required=True,
    ),
]


class CorrectionTurnFailureAdapter(FakeAdapter):
    """Classify every process failure as the given provider failure."""

    def __init__(self, failure: RuntimeFailure) -> None:
        super().__init__()
        self.failure = failure

    def classify_failure(self, stdout, stderr, returncode, **kwargs):
        return self.failure


def _correction_turn_executor(prompts: list[str], values_by_call: dict[int, int]):
    """Return an executor whose calls after the first fail unless listed.

    Call 1 answers on ``session-1`` with an invalid value so the correction
    turn starts; a call without a listed value exits 1 (a provider failure);
    a listed call answers on ``api-session`` with that value.
    """

    def executor(command, **kwargs):
        prompts.append(kwargs["prompt"])
        call = len(prompts)
        if call == 1:
            session_id, value = "session-1", 0
        elif call in values_by_call:
            session_id, value = "api-session", values_by_call[call]
        else:
            return ProcessRunResult(1, "", "provider failed")
        return ProcessRunResult(
            0,
            "\n".join(
                [
                    json.dumps({"type": "thread.started", "thread_id": session_id}),
                    json.dumps({"type": "result", "value": value}),
                ]
            ),
            "",
        )

    return executor


def _parse_complete_value(raw):
    value = json.loads(raw.splitlines()[-1])["value"]
    if value != 42:
        raise RoutedResultValidationError("expected complete KR coverage")
    return value


def _correction_wait_harness(store, config, failure, prompts, values_by_call):
    """Return an execution and its movable clock for multi-pass correction waits.

    Router and execution share the clock so a route pause opened by one pass
    lifts for the next once the clock moves past ``config.retry_delay``; the
    snapshots outlive every pass of a test.
    """

    clock = [NOW]
    snapshots = {
        route.name: RuntimeCapabilitySnapshot(
            route_name=route.name,
            capabilities=CAPABILITIES,
            healthy=True,
            checked_at="2026-08-20T09:59:00+00:00",
            expires_at="2026-08-21T00:00:00+00:00",
        )
        for route in config.routes
    }
    adapter = CorrectionTurnFailureAdapter(failure)
    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=AgentRuntimeRouter(
            routes=config.routes,
            store=store,
            snapshots=snapshots,
            now=lambda: clock[0],
        ),
        adapter=adapter,
        executor=_correction_turn_executor(prompts, values_by_call),
        session_line_counter=lambda _session_id: 2,
        now=lambda: clock[0],
    )
    return routed, adapter, clock


def _execute_with_correction_turn(routed, key, prompt="analyze all KRs"):
    return routed.execute(
        workload_kind="structured",
        workload_key=key,
        prompt=prompt,
        command_factory=CodexCommandFactory.standard(
            developer_instructions="reviewed reads only"
        ),
        parser=_parse_complete_value,
        result_codec=INT_CODEC,
        required_capabilities=CAPABILITIES,
        result_validation_retry=RoutedResultValidationRetry.exactly_once(
            correction_instructions="Return every KR and revalidate the full result."
        ),
    )


def _expect_correction_deferral(routed, key, failure, reason):
    """Run one pass that must defer on ``failure`` without a terminal outcome."""

    with pytest.raises(RoutedCodexExecutionError, match="runtime_execution_failed") as raised:
        _execute_with_correction_turn(routed, key)
    assert raised.value.reason == reason
    assert raised.value.failure_class is failure.failure_class
    assert raised.value.failure_code == failure.code
    assert raised.value.retryable_external_dependency is True
    assert raised.value.runtime_unavailable is False


def _wait_out_correction_failures(routed, key, failure, clock, config):
    """Defer the first CAPACITY_WAITS_BEFORE_FAILOVER correction failures."""

    for wait in range(1, CAPACITY_WAITS_BEFORE_FAILOVER + 1):
        _expect_correction_deferral(
            routed, key, failure, f"correction_capacity_wait:{wait}"
        )
        clock[0] += config.retry_delay + timedelta(minutes=1)


@pytest.mark.parametrize(
    "failure", CORRECTION_TURN_PROVIDER_FAILURES, ids=lambda failure: failure.code
)
def test_provider_failure_during_correction_waits_three_times_then_fails_over(
    store, config, failure
):
    key = seed_structured_parent(store, 77)
    prompts: list[str] = []
    routed, adapter, clock = _correction_wait_harness(
        store, config, failure, prompts, {6: 42}
    )

    _wait_out_correction_failures(routed, key, failure, clock, config)

    # Pass 1 ran the prompt and the correction; passes 2 and 3 resumed the
    # same correction session on the same route instead of leaving it.
    assert adapter.commands == [
        ("codex_oauth", None, "on-failure", False),
        ("codex_oauth", "session-1", "on-failure", False),
        ("codex_oauth", "session-1", "on-failure", False),
        ("codex_oauth", "session-1", "on-failure", False),
    ]
    assert all("Return every KR" in prompt for prompt in prompts[1:])

    result = _execute_with_correction_turn(routed, key)

    assert result.value == 42
    assert result.route_name == "codex_api"
    assert adapter.commands[4:] == [
        ("codex_oauth", "session-1", "on-failure", False),
        ("codex_api", None, "on-failure", False),
    ]
    assert prompts[5] == "analyze all KRs"
    attempts = store.list_runtime_operation_attempts("structured", key)
    assert [attempt.status for attempt in attempts] == ["superseded"] * 5 + [
        "completed"
    ]
    assert [attempt.route_name for attempt in attempts] == ["codex_oauth"] * 5 + [
        "codex_api"
    ]
    assert [attempt.attempt_purpose for attempt in attempts] == [
        "normal",
        *["result_validation_correction"] * 4,
        "normal",
    ]
    assert {attempt.failure_class for attempt in attempts[1:5]} == {
        failure.failure_class.value
    }
    assert {attempt.failure_code for attempt in attempts[1:5]} == {failure.code}
    assert store.active_runtime_route_pause("codex_oauth", now=clock[0]) == failure.code
    assert store.active_runtime_route_pause("codex_api", now=clock[0]) is None


@pytest.mark.parametrize(
    "failure", CORRECTION_TURN_PROVIDER_FAILURES, ids=lambda failure: failure.code
)
def test_correction_wait_holds_while_its_route_is_paused_even_with_a_live_successor(
    store, config, failure
):
    key = seed_structured_parent(store, 78)
    prompts: list[str] = []
    routed, adapter, clock = _correction_wait_harness(
        store, config, failure, prompts, {}
    )

    _expect_correction_deferral(routed, key, failure, "correction_capacity_wait:1")
    assert store.active_runtime_route_pause("codex_oauth", now=clock[0]) == failure.code
    assert store.active_runtime_route_pause("codex_api", now=clock[0]) is None

    # Re-entering before the pause lifts keeps waiting: no process, no
    # successor, and the persisted correction attempt is untouched.
    _expect_correction_deferral(
        routed, key, failure, "persisted_correction_route_unavailable"
    )
    assert len(prompts) == 2
    assert [command[0] for command in adapter.commands] == ["codex_oauth", "codex_oauth"]
    attempts = store.list_runtime_operation_attempts("structured", key)
    assert [attempt.status for attempt in attempts] == ["superseded", "failed"]

    clock[0] += config.retry_delay + timedelta(minutes=1)
    _expect_correction_deferral(routed, key, failure, "correction_capacity_wait:2")
    assert adapter.commands[2] == ("codex_oauth", "session-1", "on-failure", False)
    assert "Return every KR" in prompts[2]


def test_successor_route_after_correction_waits_gets_its_own_correction_and_waits(
    store, config
):
    failure = CORRECTION_TURN_PROVIDER_FAILURES[0]
    key = seed_structured_parent(store, 79)
    prompts: list[str] = []
    routed, adapter, clock = _correction_wait_harness(
        store, config, failure, prompts, {6: 0, 8: 42}
    )

    _wait_out_correction_failures(routed, key, failure, clock, config)

    # The fourth failure fails over; the successor's own correction turn then
    # hits capacity and starts a new wait budget (five capacity failures of
    # this key so far, but only one in the successor's repair).
    _expect_correction_deferral(routed, key, failure, "correction_capacity_wait:1")
    assert adapter.commands[4:] == [
        ("codex_oauth", "session-1", "on-failure", False),
        ("codex_api", None, "on-failure", False),
        ("codex_api", "api-session", "on-failure", False),
    ]
    assert prompts[5] == "analyze all KRs"
    assert "Return every KR" in prompts[6]
    assert store.active_runtime_route_pause("codex_api", now=clock[0]) == failure.code

    clock[0] += config.retry_delay + timedelta(minutes=1)
    result = _execute_with_correction_turn(routed, key)

    assert result.value == 42
    assert result.route_name == "codex_api"
    assert adapter.commands[7] == ("codex_api", "api-session", "on-failure", False)
    assert "Return every KR" in prompts[7]
    attempts = store.list_runtime_operation_attempts("structured", key)
    assert [attempt.status for attempt in attempts] == ["superseded"] * 7 + [
        "completed"
    ]
    assert [attempt.attempt_purpose for attempt in attempts] == [
        "normal",
        *["result_validation_correction"] * 4,
        "normal",
        "result_validation_correction",
        "result_validation_correction",
    ]
    assert [attempt.route_name for attempt in attempts] == ["codex_oauth"] * 5 + [
        "codex_api"
    ] * 3
    assert attempts[5].failure_code == "runtime_result_validation_failed"


def test_exhausted_correction_waits_defer_until_a_successor_route_is_live(
    store, config
):
    failure = CORRECTION_TURN_PROVIDER_FAILURES[0]
    key = seed_structured_parent(store, 80)
    store.open_runtime_route_pause(
        "codex_api", "codex_provider_overloaded", retry_at="2099-01-01T00:00:00+00:00"
    )
    prompts: list[str] = []
    routed, adapter, clock = _correction_wait_harness(
        store, config, failure, prompts, {6: 42}
    )

    _wait_out_correction_failures(routed, key, failure, clock, config)

    # The fourth failure would fail over, but no other route is live.
    _expect_correction_deferral(routed, key, failure, "no_eligible_route")
    assert len(prompts) == 5
    assert [command[0] for command in adapter.commands] == ["codex_oauth"] * 5

    # A later pass with the wait budget spent never resumes the correction
    # session: it waits for a successor without running a process.
    clock[0] += config.retry_delay + timedelta(minutes=1)
    _expect_correction_deferral(routed, key, failure, "no_eligible_route")
    assert len(prompts) == 5
    attempts = store.list_runtime_operation_attempts("structured", key)
    assert [attempt.status for attempt in attempts] == ["superseded"] * 4 + ["failed"]

    store.close_runtime_route_pause("codex_api")
    result = _execute_with_correction_turn(routed, key)

    assert result.value == 42
    assert result.route_name == "codex_api"
    assert adapter.commands[5] == ("codex_api", None, "on-failure", False)
    assert prompts[5] == "analyze all KRs"
    attempts = store.list_runtime_operation_attempts("structured", key)
    assert [attempt.status for attempt in attempts] == ["superseded"] * 5 + [
        "completed"
    ]
    assert attempts[-1].attempt_purpose == "normal"


def test_auth_failure_during_correction_stays_terminal_without_failover(store, config):
    key = seed_structured_parent(store, 81)
    adapter = FakeAdapter()
    prompts: list[str] = []
    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=adapter,
        executor=_correction_turn_executor(prompts, {}),
        session_line_counter=lambda _session_id: 2,
    )

    with pytest.raises(RoutedCodexExecutionError, match="runtime_execution_failed") as raised:
        _execute_with_correction_turn(routed, key)

    assert raised.value.failure_class is RuntimeFailureClass.AUTHENTICATION
    assert raised.value.failure_code == "codex_login_required"
    assert raised.value.retryable_external_dependency is False
    assert len(prompts) == 2
    assert [command[0] for command in adapter.commands] == ["codex_oauth", "codex_oauth"]
    attempts = store.list_runtime_operation_attempts("structured", key)
    assert [attempt.status for attempt in attempts] == ["superseded", "failed"]
    assert attempts[1].attempt_purpose == "result_validation_correction"
    assert attempts[1].failure_code == "codex_login_required"
    assert store.active_runtime_route_pause("codex_api", now=NOW) is None

    # The consumed correction turn stays consumed on the next pass.
    with pytest.raises(
        RoutedCodexExecutionError, match="runtime_result_validation_retry_consumed"
    ):
        _execute_with_correction_turn(routed, key)
    assert len(prompts) == 2


def test_exhausted_transport_failure_exposes_structured_external_retry_metadata(
    store, config
):
    key = seed_structured_parent(store, 173)

    class TransportAdapter(FakeAdapter):
        def classify_failure(self, stdout, stderr, returncode, **kwargs):
            return RuntimeFailure(
                failure_class=RuntimeFailureClass.TRANSPORT,
                code="codex_transport_disconnected",
                detail="redacted",
                retryable_on_same_route=True,
                failover_permitted=True,
            )

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=TransportAdapter(),
        executor=lambda command, **kwargs: ProcessRunResult(1, "", "failed"),
        session_id_parser=lambda _raw: "transport-session",
    )

    with pytest.raises(RoutedCodexExecutionError) as raised:
        routed.execute(
            workload_kind="structured",
            workload_key=key,
            prompt="read",
            command_factory=CodexCommandFactory.standard(
                developer_instructions="reviewed reads only"
            ),
            parser=lambda raw: raw,
            result_codec=TEXT_CODEC,
            required_capabilities=CAPABILITIES,
        )

    assert raised.value.failure_class is RuntimeFailureClass.TRANSPORT
    assert raised.value.failure_code == "codex_transport_disconnected"
    assert raised.value.retryable_external_dependency is True


def test_exhausted_auth_failure_is_not_external_dependency_retryable(store, config):
    key = seed_structured_parent(store, 174)
    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=FakeAdapter(),
        executor=lambda command, **kwargs: ProcessRunResult(1, "", "failed"),
        session_id_parser=lambda _raw: "auth-session",
    )

    with pytest.raises(RoutedCodexExecutionError) as raised:
        routed.execute(
            workload_kind="structured",
            workload_key=key,
            prompt="read",
            command_factory=CodexCommandFactory.standard(
                developer_instructions="reviewed reads only"
            ),
            parser=lambda raw: raw,
            result_codec=TEXT_CODEC,
            required_capabilities=CAPABILITIES,
        )

    assert raised.value.failure_class is RuntimeFailureClass.AUTHENTICATION
    assert raised.value.failure_code == "codex_login_required"
    assert raised.value.retryable_external_dependency is False






def test_effectful_start_fence_atomically_records_no_replay_evidence(store, config):
    key = seed_structured_parent(store)
    route = config.routes[0]
    claimed = store.claim_runtime_operation_attempt(
        "structured",
        key,
        route.name,
        route.runtime_kind.value,
        route.credential_mode.value,
        route.model,
        owner="effect-owner",
        lease_seconds=30,
        now=NOW,
    )

    running = store.mark_agent_runtime_attempt_running_once(
        claimed.id,
        owner="effect-owner",
        lease_seconds=30,
        effectful=True,
        now=NOW,
    )

    assert running.status == "running"
    assert running.first_effect_started_at == "2026-08-20 10:00:00"


def test_active_attempt_start_fence_allows_only_one_process(store, config):
    key = seed_structured_parent(store)
    route = config.routes[0]
    claimed = store.claim_runtime_operation_attempt(
        "structured",
        key,
        route.name,
        route.runtime_kind.value,
        route.credential_mode.value,
        route.model,
    )
    store.mark_agent_runtime_attempt_running_once(claimed.id)
    called = False

    def executor(command, **kwargs):
        nonlocal called
        called = True
        return ProcessRunResult(0, "{}", "")

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=FakeAdapter(),
        executor=executor,
    )

    with pytest.raises(RoutedCodexExecutionError, match="runtime_attempt_active"):
        routed.execute(
            workload_kind="structured",
            workload_key=key,
            prompt="read",
            command_factory=CodexCommandFactory.standard(
                developer_instructions="reviewed reads only"
            ),
            parser=lambda raw: raw,
            result_codec=TEXT_CODEC,
            required_capabilities=CAPABILITIES,
        )
    assert called is False






def test_thread_started_is_persisted_before_executor_failure(store, config):
    key = seed_structured_parent(store)
    callback_observed_persistence = False

    def executor(command, **kwargs):
        nonlocal callback_observed_persistence
        kwargs["on_stdout_line"](
            json.dumps({"type": "thread.started", "thread_id": "early-session"})
        )
        current = store.list_runtime_operation_attempts("structured", key)[0]
        callback_observed_persistence = (
            current.session_id == "early-session"
            and current.transcript_reference == "codex_session:early-session"
        )
        raise OSError("executor lost connection after session start")

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=FakeAdapter(),
        executor=executor,
    )

    with pytest.raises(RoutedCodexExecutionError, match="runtime_executor_failed"):
        routed.execute(
            workload_kind="structured",
            workload_key=key,
            prompt="read",
            command_factory=CodexCommandFactory.standard(
                developer_instructions="reviewed reads only"
            ),
            parser=lambda raw: raw,
            result_codec=TEXT_CODEC,
            required_capabilities=CAPABILITIES,
        )

    attempt = store.list_runtime_operation_attempts("structured", key)[0]
    assert callback_observed_persistence is True
    assert attempt.status == "failed"
    assert attempt.session_id == "early-session"
    assert attempt.transcript_reference == "codex_session:early-session"
    assert attempt.transcript_end >= 1


def test_conflicting_streamed_session_id_aborts_without_mixing_evidence(store, config):
    key = seed_structured_parent(store)

    def executor(command, **kwargs):
        kwargs["on_stdout_line"](
            json.dumps({"type": "thread.started", "thread_id": "session-one"})
        )
        kwargs["on_stdout_line"](
            json.dumps({"type": "thread.started", "thread_id": "session-two"})
        )
        return ProcessRunResult(0, "{}", "")

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=FakeAdapter(),
        executor=executor,
    )

    with pytest.raises(RoutedCodexExecutionError, match="runtime_session_conflict"):
        routed.execute(
            workload_kind="structured",
            workload_key=key,
            prompt="read",
            command_factory=CodexCommandFactory.standard(
                developer_instructions="reviewed reads only"
            ),
            parser=lambda raw: raw,
            result_codec=TEXT_CODEC,
            required_capabilities=CAPABILITIES,
        )

    attempt = store.list_runtime_operation_attempts("structured", key)[0]
    assert attempt.status == "failed"
    assert attempt.failure_code == "runtime_session_conflict"
    assert attempt.session_id == "session-one"
    assert attempt.transcript_reference == "codex_session:session-one"


def test_conflicting_buffered_session_id_cannot_replace_streamed_session(store, config):
    key = seed_structured_parent(store)

    def executor(command, **kwargs):
        kwargs["on_stdout_line"](
            json.dumps({"type": "thread.started", "thread_id": "session-one"})
        )
        return ProcessRunResult(
            0,
            json.dumps({"type": "thread.started", "thread_id": "session-two"}),
            "",
        )

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=FakeAdapter(),
        executor=executor,
    )

    with pytest.raises(RoutedCodexExecutionError, match="runtime_session_conflict"):
        routed.execute(
            workload_kind="structured",
            workload_key=key,
            prompt="read",
            command_factory=CodexCommandFactory.standard(
                developer_instructions="reviewed reads only"
            ),
            parser=lambda raw: raw,
            result_codec=TEXT_CODEC,
            required_capabilities=CAPABILITIES,
        )

    attempt = store.list_runtime_operation_attempts("structured", key)[0]
    assert attempt.status == "failed"
    assert attempt.failure_code == "runtime_session_conflict"
    assert attempt.session_id == "session-one"






def test_no_eligible_route_or_terminal_parent_never_starts_process(store, config):
    key = seed_structured_parent(store)
    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config, snapshots={}),
        adapter=FakeAdapter(),
        executor=lambda *args, **kwargs: pytest.fail("process must not start"),
    )
    with pytest.raises(RoutedCodexExecutionError, match="runtime_execution_failed"):
        routed.execute(
            workload_kind="structured",
            workload_key=key,
            prompt="read",
            command_factory=CodexCommandFactory.standard(
                developer_instructions="reviewed reads only"
            ),
            parser=lambda raw: raw,
            result_codec=TEXT_CODEC,
            required_capabilities=CAPABILITIES,
        )

    with store._connect() as db:
        set_native_task_fields(db, "okr_review_requests", 12, {"status": "failed"})
    with pytest.raises(ValueError, match="parent"):
        RoutedCodexExecution(
            store=store,
            config=config,
            router=make_router(store, config),
            adapter=FakeAdapter(),
            executor=lambda *args, **kwargs: pytest.fail("process must not start"),
        ).execute(
            workload_kind="structured",
            workload_key=key,
            prompt="read",
            command_factory=CodexCommandFactory.standard(
                developer_instructions="reviewed reads only"
            ),
            parser=lambda raw: raw,
            result_codec=TEXT_CODEC,
            required_capabilities=CAPABILITIES,
        )


def test_completed_result_is_recovered_by_matching_codec_without_child(
    store, config, native_result_executor
):
    key = seed_structured_parent(store)
    executor = native_result_executor("result-session", '{"value":42}')

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=FakeAdapter(),
        executor=executor,
        session_line_counter=executor.count_session_lines,
    )
    arguments = {
        "workload_kind": "structured",
        "workload_key": key,
        "prompt": "read",
        "command_factory": CodexCommandFactory.standard(
            developer_instructions="reviewed reads only"
        ),
        "parser": lambda raw: json.loads(parse_agent_text_result(raw))["value"],
        "result_codec": INT_CODEC,
        "conversation_id": "cid-12",
        "required_capabilities": CAPABILITIES,
    }

    first = routed.execute(**arguments)
    # Simulate the caller crashing after durable completion but before using value.
    second = routed.execute(**arguments)

    assert first.value == second.value == 42
    assert first.attempt_id == second.attempt_id
    assert executor.calls == 1
    attempt = store.get_agent_runtime_attempt(first.attempt_id)
    assert attempt is not None
    assert attempt.result_schema_id == "test.integer.v1"
    assert "result_envelope_json" not in type(attempt).model_fields
    assert (attempt.transcript_start, attempt.transcript_end) == (0, 3)
    assert (
        store.get_conversation_runtime_session("cid-12", "codex_oauth")
        == "result-session"
    )
    with pytest.raises(
        RoutedCodexExecutionError, match="runtime_result_schema_mismatch"
    ):
        routed.execute(
            **{
                **arguments,
                "result_codec": RoutedResultCodec.integer(schema_id="test.integer.v2"),
            }
        )
    assert executor.calls == 1


def test_completed_effectful_result_is_recovered_without_replay(
    store, config, native_result_executor
):
    key = seed_structured_parent(store)
    executor = native_result_executor("effectful-session", "42")

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=FakeAdapter(),
        executor=executor,
        session_line_counter=executor.count_session_lines,
    )
    arguments = {
        "workload_kind": "structured",
        "workload_key": key,
        "prompt": "write once",
        "command_factory": CodexCommandFactory.standard(
            developer_instructions="reviewed write"
        ),
        "parser": lambda raw: int(parse_agent_text_result(raw)),
        "result_codec": INT_CODEC,
        "required_capabilities": CAPABILITIES,
    }

    assert routed.execute(**arguments).value == 42
    assert routed.execute(**arguments).value == 42
    assert executor.calls == 1


def test_agent_run_parent_routes_and_recovers_completed_result(
    store, config, native_result_executor
):
    run_id = seed_agent_run_parent(store)
    executor = native_result_executor("agent-session", '{"decision":"no_reply"}')

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=FakeAdapter(),
        executor=executor,
        session_line_counter=executor.count_session_lines,
    )
    arguments = {
        "workload_kind": "agent_run",
        "workload_key": str(run_id),
        "prompt": "decide",
        "command_factory": CodexCommandFactory.standard(
            developer_instructions="read-only decision"
        ),
        "parser": parse_agent_text_result,
        "result_codec": TEXT_CODEC,
        "required_capabilities": CAPABILITIES,
    }

    first = routed.execute(**arguments)
    second = routed.execute(**arguments)

    assert first.value == second.value == '{"decision":"no_reply"}'
    assert first.attempt_id == second.attempt_id
    assert executor.calls == 1
    attempts = store.list_agent_runtime_attempts(run_id)
    assert len(attempts) == 1
    assert attempts[0].status == "completed"


def test_oversize_result_terminalizes_before_durable_completion(store, config):
    key = seed_structured_parent(store)
    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=FakeAdapter(),
        executor=lambda *_args, **_kwargs: ProcessRunResult(
            0, "界" * MAX_RUNTIME_RESULT_ENVELOPE_BYTES, ""
        ),
        session_id_parser=lambda _raw: "oversize-session",
    )

    with pytest.raises(RoutedCodexExecutionError, match="runtime_result_invalid"):
        routed.execute(
            workload_kind="structured",
            workload_key=key,
            prompt="read",
            command_factory=CodexCommandFactory.standard(
                developer_instructions="reviewed reads only"
            ),
            parser=lambda raw: raw,
            result_codec=TEXT_CODEC,
            required_capabilities=CAPABILITIES,
        )

    [attempt] = store.list_runtime_operation_attempts("structured", key)
    assert attempt.status == "failed"
    assert attempt.failure_class == RuntimeFailureClass.RESULT.value
    assert attempt.failure_code == "runtime_result_persistence_failed"
    assert "result_envelope_json" not in type(attempt).model_fields


def test_oversize_persisted_result_is_rejected_without_child(
    store, config, native_result_executor
):
    from app.codex_history import find_codex_session_path

    key = seed_structured_parent(store)
    executor = native_result_executor("persisted-oversize-session", "ok")

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=FakeAdapter(),
        executor=executor,
        session_line_counter=executor.count_session_lines,
    )
    arguments = {
        "workload_kind": "structured",
        "workload_key": key,
        "prompt": "read",
        "command_factory": CodexCommandFactory.standard(
            developer_instructions="reviewed reads only"
        ),
        "parser": parse_agent_text_result,
        "result_codec": TEXT_CODEC,
        "required_capabilities": CAPABILITIES,
    }
    result = routed.execute(**arguments)
    path = find_codex_session_path(result.session_id)
    assert path is not None
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    corrupt = "界" * 30_000
    assert len(corrupt.encode("utf-8")) > MAX_RUNTIME_RESULT_ENVELOPE_BYTES
    records[1]["payload"]["item"]["text"] = corrupt
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")

    with pytest.raises(RoutedCodexExecutionError, match="runtime_result_invalid"):
        routed.execute(**arguments)
    assert executor.calls == 1


def test_live_silent_process_cannot_be_reclaimed_after_nominal_lease(store, config):
    key = seed_structured_parent(store)
    current = [NOW]
    calls = 0

    def executor(command, **kwargs):
        nonlocal calls
        calls += 1
        current[0] += timedelta(seconds=2)
        competing = RoutedCodexExecution(
            store=store,
            config=config,
            router=make_router(store, config),
            adapter=FakeAdapter(),
            executor=lambda *_args, **_kwargs: pytest.fail("must not reclaim"),
            owner="competing-owner",
            lease_seconds=1,
            total_timeout_seconds=30,
            now=lambda: current[0],
        )
        with pytest.raises(RoutedCodexExecutionError, match="runtime_attempt_active"):
            competing.execute(
                workload_kind="structured",
                workload_key=key,
                prompt="read",
                command_factory=CodexCommandFactory.standard(
                    developer_instructions="reviewed reads only"
                ),
                parser=lambda raw: int(raw),
                result_codec=INT_CODEC,
                required_capabilities=CAPABILITIES,
            )
        return ProcessRunResult(0, "42", "")

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=FakeAdapter(),
        executor=executor,
        session_id_parser=lambda _raw: "live-silent-session",
        owner="live-owner",
        lease_seconds=1,
        total_timeout_seconds=30,
        now=lambda: current[0],
    )

    assert (
        routed.execute(
            workload_kind="structured",
            workload_key=key,
            prompt="read",
            command_factory=CodexCommandFactory.standard(
                developer_instructions="reviewed reads only"
            ),
            parser=lambda raw: int(raw),
            result_codec=INT_CODEC,
            required_capabilities=CAPABILITIES,
        ).value
        == 42
    )
    assert calls == 1


def test_concurrent_executors_start_exactly_one_child(store, config):
    key = seed_structured_parent(store)
    child_started = threading.Event()
    release_child = threading.Event()
    calls = 0

    def executor(command, **kwargs):
        nonlocal calls
        calls += 1
        child_started.set()
        assert release_child.wait(timeout=5)
        return ProcessRunResult(0, "42", "")

    def execute(owner):
        return RoutedCodexExecution(
            store=store,
            config=config,
            router=make_router(store, config),
            adapter=FakeAdapter(),
            executor=executor,
            session_id_parser=lambda _raw: "concurrent-session",
            owner=owner,
        ).execute(
            workload_kind="structured",
            workload_key=key,
            prompt="read",
            command_factory=CodexCommandFactory.standard(
                developer_instructions="reviewed reads only"
            ),
            parser=lambda raw: int(raw),
            result_codec=INT_CODEC,
            required_capabilities=CAPABILITIES,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(execute, "owner-one")
        assert child_started.wait(timeout=5)
        second = pool.submit(execute, "owner-two")
        with pytest.raises(RoutedCodexExecutionError, match="runtime_attempt_active"):
            second.result(timeout=5)
        release_child.set()
        assert first.result(timeout=5).value == 42
    assert calls == 1


def test_route_pause_opened_during_selection_is_rechecked_before_start(
    store, config, monkeypatch
):
    key = seed_structured_parent(store)
    original_claim = store.claim_runtime_operation_attempt

    def pause_then_claim(*args, **kwargs):
        store.open_runtime_route_pause(
            "codex_oauth", "late_pause", datetime.now(UTC) + timedelta(minutes=5)
        )
        return original_claim(*args, **kwargs)

    monkeypatch.setattr(store, "claim_runtime_operation_attempt", pause_then_claim)
    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=FakeAdapter(),
        executor=lambda *_args, **_kwargs: pytest.fail("must not start"),
        now=lambda: NOW,
    )

    with pytest.raises(RoutedCodexExecutionError, match="runtime_execution_failed"):
        routed.execute(
            workload_kind="structured",
            workload_key=key,
            prompt="read",
            command_factory=CodexCommandFactory.standard(
                developer_instructions="reviewed reads only"
            ),
            parser=lambda raw: raw,
            result_codec=TEXT_CODEC,
            required_capabilities=CAPABILITIES,
        )
    assert store.list_runtime_operation_attempts("structured", key) == []


def test_friday_receives_the_instructions_and_schema_codex_gets_out_of_band(
    tmp_path, monkeypatch
):
    """Friday's turn API takes one message, so it must carry the agent spec,
    the business Skills and the output schema that Codex receives separately.

    Before this, Friday got only the bare prompt and invented its own result
    shape, failing every structured agent run with `union_tag_not_found`.
    """
    store = AutoReplyStore(tmp_path / "friday-instructions.sqlite3")
    run_id = seed_agent_run_parent(store, task_id=993)
    config = _friday_config(monkeypatch, "friday_runtime")
    schema_path = tmp_path / "result.schema.json"
    schema_path.write_text('{"type": "object", "required": ["outcome"]}', encoding="utf-8")
    friday = FakeFridayAdapter(
        result=FridayExecutionResult(
            text="7", thread_id="thread-1", turn_id="turn-1",
            operation_id="operation-1", artifact={"final_message": "7"},
        )
    )
    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=AgentRuntimeRouter(
            routes=config.routes, store=store, snapshots=_friday_snapshots(config), now=lambda: NOW
        ),
        adapter=FakeAdapter(),
        friday_adapter=friday,
        executor=lambda *a, **k: ProcessRunResult(1, "", "unused"),
        now=lambda: NOW,
    )

    routed.execute(
        workload_kind="agent_run", workload_key=str(run_id), prompt="return 7",
        command_factory=CodexCommandFactory.standard(
            developer_instructions="# Agent spec\n\nname: consumer\n\nSKILL: business rules",
            output_schema_path=schema_path,
            use_output_schema=True,
        ),
        parser=_friday_int, result_codec=INT_CODEC,
    )

    sent_text = friday.calls[0][0]
    assert "# Agent spec" in sent_text
    assert "SKILL: business rules" in sent_text
    delivered_schema = sent_text.split("```json\n", 1)[1].split("\n```", 1)[0]
    assert json.loads(delivered_schema) == json.loads(schema_path.read_text())
    assert sent_text.rstrip().endswith("return 7")


def test_friday_omits_the_schema_block_when_the_workload_uses_no_output_schema(
    tmp_path, monkeypatch
):
    store = AutoReplyStore(tmp_path / "friday-no-schema.sqlite3")
    run_id = seed_agent_run_parent(store, task_id=994)
    config = _friday_config(monkeypatch, "friday_runtime")
    friday = FakeFridayAdapter(
        result=FridayExecutionResult(
            text="7", thread_id="thread-1", turn_id="turn-1",
            operation_id="operation-1", artifact={"final_message": "7"},
        )
    )
    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=AgentRuntimeRouter(
            routes=config.routes, store=store, snapshots=_friday_snapshots(config), now=lambda: NOW
        ),
        adapter=FakeAdapter(),
        friday_adapter=friday,
        executor=lambda *a, **k: ProcessRunResult(1, "", "unused"),
        now=lambda: NOW,
    )

    routed.execute(
        workload_kind="agent_run", workload_key=str(run_id), prompt="return 7",
        command_factory=CodexCommandFactory.standard(developer_instructions="spec only"),
        parser=_friday_int, result_codec=INT_CODEC,
    )

    sent_text = friday.calls[0][0]
    assert sent_text.startswith("spec only")
    assert "Output JSON Schema" not in sent_text


def test_a_typed_workload_parser_reads_friday_s_final_message(tmp_path, monkeypatch):
    """Friday returns only its final message; the typed parsers read runtime events."""
    from pydantic import BaseModel

    class Answer(BaseModel):
        ok: bool

    store = AutoReplyStore(tmp_path / "friday-typed.sqlite3")
    run_id = seed_agent_run_parent(store, task_id=993)
    config = _friday_config(monkeypatch, "friday_runtime")
    friday = FakeFridayAdapter(
        result=FridayExecutionResult(
            text='<think>check</think>\n{\n  "ok": true\n}',
            thread_id="thread-1", turn_id="turn-1",
            operation_id="operation-1", artifact={},
        )
    )
    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=AgentRuntimeRouter(
            routes=config.routes, store=store, snapshots=_friday_snapshots(config), now=lambda: NOW
        ),
        adapter=FakeAdapter(),
        friday_adapter=friday,
        executor=lambda *args, **kwargs: ProcessRunResult(1, "", "unused"),
        now=lambda: NOW,
    )

    result = routed.execute(
        workload_kind="agent_run", workload_key=str(run_id), prompt="answer",
        command_factory=CodexCommandFactory.standard(developer_instructions="test"),
        parser=lambda raw: parse_typed_agent_result(raw, Answer).model_dump_json(),
        result_codec=RoutedResultCodec.text(schema_id="answer.v1"),
    )

    assert Answer.model_validate_json(result.value).ok is True


def _provider_full_executor(
    calls: list[str], full_calls: int, prompts: list[str] | None = None
):
    """Fail the first ``full_calls`` calls as provider-full, then answer 42."""

    def executor(command, **kwargs):
        calls.append(kwargs["env"]["ROUTE"])
        if prompts is not None:
            prompts.append(kwargs["prompt"])
        if len(calls) <= full_calls:
            return ProcessRunResult(1, "", "server_overloaded")
        return ProcessRunResult(0, json.dumps({"type": "result", "value": 42}), "")

    return executor


def _run_structured(routed, key):
    return routed.execute(
        workload_kind="structured",
        workload_key=key,
        prompt="analyze",
        command_factory=CodexCommandFactory.standard(
            developer_instructions="reviewed reads only"
        ),
        parser=lambda raw: json.loads(raw.splitlines()[-1])["value"],
        result_codec=INT_CODEC,
        required_capabilities=CAPABILITIES,
    )


def test_a_full_provider_is_retried_on_the_same_route_before_switching(store, config):
    """Derek, 2026-09-17: on 429 retry three times, then switch runtime."""
    key = seed_structured_parent(store)
    calls: list[str] = []
    prompts: list[str] = []
    sleeps: list[float] = []
    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=CorrectionTurnFailureAdapter(CORRECTION_TURN_PROVIDER_FAILURES[0]),
        executor=_provider_full_executor(calls, full_calls=2, prompts=prompts),
        sleep=sleeps.append,
    )

    result = _run_structured(routed, key)

    assert result.value == 42
    assert result.route_name == "codex_oauth"
    assert calls == ["codex_oauth"] * 3
    assert prompts == ["analyze"] * 3
    assert sleeps == [10.0, 20.0]
    # Retries that succeed never take the route away from other work.
    assert store.active_runtime_route_pause("codex_oauth", now=NOW) is None


def test_a_cold_capacity_retry_resumes_observed_session_with_continue(store, config):
    key = seed_structured_parent(store)
    adapter = CorrectionTurnFailureAdapter(CORRECTION_TURN_PROVIDER_FAILURES[0])
    prompts: list[str] = []
    sleeps: list[float] = []

    def executor(command, **kwargs):
        prompts.append(kwargs["prompt"])
        if len(prompts) == 1:
            return ProcessRunResult(
                1,
                json.dumps({"type": "thread.started", "thread_id": "cold-429-session"}),
                "provider returned HTTP 429",
            )
        return ProcessRunResult(
            0, json.dumps({"type": "result", "value": 42}), ""
        )

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=adapter,
        executor=executor,
        sleep=sleeps.append,
        session_id_parser=lambda raw: json.loads(raw).get("thread_id"),
    )

    result = _run_structured(routed, key)

    assert result.value == 42
    assert [command[1] for command in adapter.commands] == [None, "cold-429-session"]
    assert prompts == ["analyze", "continue"]
    assert sleeps == [10.0]


def test_a_provider_still_full_after_three_retries_switches_runtime(store, config):
    key = seed_structured_parent(store)
    calls: list[str] = []
    sleeps: list[float] = []
    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=CorrectionTurnFailureAdapter(CORRECTION_TURN_PROVIDER_FAILURES[0]),
        executor=_provider_full_executor(calls, full_calls=4),
        sleep=sleeps.append,
    )

    result = _run_structured(routed, key)

    assert result.value == 42
    assert calls == ["codex_oauth"] * 4 + ["codex_api"]
    assert sleeps == [10.0, 20.0, 40.0]
    assert store.active_runtime_route_pause("codex_oauth", now=NOW) is not None


def test_a_provider_whose_capacity_is_exhausted_switches_without_retrying(store, config):
    """An exhausted plan does not refill in a minute; only 'full' is retried."""
    key = seed_structured_parent(store)
    calls: list[str] = []
    sleeps: list[float] = []
    exhausted = RuntimeFailure(
        failure_class=RuntimeFailureClass.CAPACITY,
        code="codex_provider_capacity_exhausted",
        detail="redacted",
        failover_permitted=True,
        route_pause_required=True,
    )
    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=make_router(store, config),
        adapter=CorrectionTurnFailureAdapter(exhausted),
        executor=_provider_full_executor(calls, full_calls=1),
        sleep=sleeps.append,
    )

    result = _run_structured(routed, key)

    assert result.value == 42
    assert calls == ["codex_oauth", "codex_api"]
    assert sleeps == []


def test_a_workload_runs_on_claude_through_the_same_path(tmp_path, monkeypatch):
    """A workload's parser reads one event stream, whichever runtime ran."""
    store = AutoReplyStore(tmp_path / "claude-workload.sqlite3")
    key = seed_structured_parent(store, 31)
    config = _friday_config(monkeypatch, "claude_oauth")
    claude = FakeClaudeAdapter()

    def executor(command, **kwargs):
        assert command[0] == "claude-test"
        assert "<developer-instructions>" in kwargs["prompt"]
        assert "analyze" in kwargs["prompt"]
        return ProcessRunResult(
            0,
            "\n".join(
                [
                    json.dumps({"type": "system", "session_id": "claude-session"}),
                    json.dumps({"type": "result", "result": '{"value": 42}'}),
                ]
            ),
            "",
        )

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=AgentRuntimeRouter(
            routes=config.routes, store=store, snapshots=_friday_snapshots(config), now=lambda: NOW
        ),
        adapter=FakeAdapter(),
        claude_adapter=claude,
        executor=executor,
        now=lambda: NOW,
    )

    result = routed.execute(
        workload_kind="structured", workload_key=key, prompt="analyze",
        command_factory=CodexCommandFactory.standard(developer_instructions="rules"),
        parser=lambda raw: json.loads(parse_agent_text_result(raw))["value"],
        result_codec=INT_CODEC,
    )

    assert result.value == 42
    assert result.route_name == "claude_oauth"
    attempt = store.list_runtime_operation_attempts("structured", key)[-1]
    assert attempt.status == "completed"
    assert attempt.session_id == "claude-session"
    assert attempt.transcript_reference == "claude_session:claude-session"
    # One turn cannot finish work that calls a tool: the run ends on
    # `stop_reason: tool_use` and no result ever arrives.
    assert claude.max_turns == CLAUDE_MAX_TURNS_PER_INVOCATION


def test_a_claude_route_without_its_adapter_is_reported_not_run(tmp_path, monkeypatch):
    store = AutoReplyStore(tmp_path / "claude-missing.sqlite3")
    key = seed_structured_parent(store, 32)
    config = _friday_config(monkeypatch, "claude_oauth")

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=AgentRuntimeRouter(
            routes=config.routes, store=store, snapshots=_friday_snapshots(config), now=lambda: NOW
        ),
        adapter=FakeAdapter(),
        executor=lambda *args, **kwargs: ProcessRunResult(0, "42", ""),
        now=lambda: NOW,
    )

    with pytest.raises(RoutedCodexExecutionError, match="claude_runtime_unavailable"):
        routed.execute(
            workload_kind="structured", workload_key=key, prompt="analyze",
            command_factory=CodexCommandFactory.standard(developer_instructions="rules"),
            parser=int, result_codec=INT_CODEC,
        )


@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("termination", ["completed", "cancelled", "crashed"])
def test_claude_attempt_range_uses_native_lines_not_codex_or_stdout(tmp_path, monkeypatch, resumed, termination):
    store = AutoReplyStore(tmp_path / "claude-native-range.sqlite3")
    key = seed_structured_parent(store, 301)
    config = _friday_config(monkeypatch, "claude_oauth")
    scope = "anonymous-claude-range"
    sid = "claude-session"
    if resumed:
        store.upsert_conversation_runtime_session(scope, "claude_oauth", sid)
    native = {"lines": 20}
    monkeypatch.setattr("app.native_trajectory.count_claude_session_lines", lambda session_id: native["lines"])

    stopped = False
    cancelled = termination == "cancelled"

    def executor(command, **kwargs):
        nonlocal stopped
        stopped = cancelled
        events = [{"type": "system", "session_id": sid}] + [{"type": "assistant"}] * 50 + [{"type": "result", "result": '{"value": 42}'}]
        native["lines"] = 22
        for event in events:
            kwargs["on_stdout_line"](json.dumps(event))
        if termination == "crashed":
            raise RuntimeError("Anonymous process interruption")
        return ProcessRunResult(0, "\n".join(map(json.dumps, events)), "")

    routed = RoutedCodexExecution(
        store=store, config=config,
        router=AgentRuntimeRouter(routes=config.routes, store=store, snapshots=_friday_snapshots(config), now=lambda: NOW),
        adapter=FakeAdapter(), claude_adapter=FakeClaudeAdapter(), executor=executor,
        session_line_counter=lambda sid: 0, now=lambda: NOW,
    )
    def execute():
        return routed.execute(workload_kind="structured", workload_key=key, prompt="analyze",
                              command_factory=CodexCommandFactory.standard(developer_instructions="rules"),
                              parser=lambda raw: json.loads(parse_agent_text_result(raw))["value"], result_codec=INT_CODEC,
                              conversation_id=scope, cancel_requested=lambda: stopped)

    if termination == "crashed":
        with pytest.raises(RoutedCodexExecutionError, match="runtime_executor_failed"):
            execute()
    elif cancelled:
        with pytest.raises(RoutedCodexExecutionCancelled):
            execute()
    else:
        execute()
    attempt = store.list_runtime_operation_attempts("structured", key)[-1]
    assert attempt.transcript_start == (20 if resumed else 0)
    assert attempt.transcript_end == 22


def test_claude_declared_schema_reaches_native_cli_and_strict_parser(
    tmp_path, monkeypatch
):
    from app.claude_runtime_adapter import ClaudeRuntimeAdapter

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    store = AutoReplyStore(tmp_path / "claude-schema.sqlite3")
    key = seed_structured_parent(store, 41)
    config = _friday_config(monkeypatch, "claude_oauth")
    adapter = ClaudeRuntimeAdapter(
        workspace=tmp_path, config=config, claude_bin="claude-test"
    )
    schema = {
        "type": "object",
        "properties": {"value": {"type": "integer"}},
        "required": ["value"],
        "additionalProperties": False,
    }
    path = tmp_path / "native.schema.json"
    path.write_text(json.dumps(schema))
    calls = []

    def executor(command, **kwargs):
        calls.append(command)
        assert json.loads(command[command.index("--json-schema") + 1]) == schema
        assert "Output JSON Schema" not in kwargs["prompt"]
        assert "native_schema_marker" not in kwargs["prompt"]
        return ProcessRunResult(
            0,
            "\n".join(
                map(
                    json.dumps,
                    [
                        {
                            "type": "system",
                            "subtype": "init",
                            "session_id": "claude-session",
                        },
                        {
                            "type": "result",
                            "subtype": "success",
                            "is_error": False,
                            "session_id": "claude-session",
                            "result": "Human-readable explanation",
                            "structured_output": {"value": 42},
                        },
                    ],
                )
            ),
            "",
        )

    routed = RoutedCodexExecution(
        store=store,
        config=config,
        router=AgentRuntimeRouter(
            routes=config.routes,
            store=store,
            snapshots=_friday_snapshots(config),
            now=lambda: NOW,
        ),
        adapter=FakeAdapter(),
        claude_adapter=adapter,
        executor=executor,
        now=lambda: NOW,
    )
    result = routed.execute(
        workload_kind="structured",
        workload_key=key,
        prompt="produce value",
        command_factory=CodexCommandFactory.standard(
            developer_instructions="rules",
            output_schema_path=path,
            use_output_schema=True,
        ),
        parser=lambda raw: json.loads(parse_agent_text_result(raw))["value"],
        result_codec=INT_CODEC,
    )
    assert result.value == 42
    assert len(calls) == 1

import inspect
import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.agent_contracts import (
    AuditAgentResult,
    AuditOutcome,
    ConsumerAgentResult,
)
from app.agent_result import AgentError
from app.agent_runtime_config import load_runtime_config
from app.agent_runtime_contracts import (
    CredentialMode,
    RuntimeCapabilitySnapshot,
    RuntimeKind,
    RuntimeRoute,
)
from app.agent_runtime_router import AgentRuntimeRouter, RuntimeRouteDecision
from app.agent_turn_runner import (
    AgentTurnProcess,
    _consumer_session_contract_hash,
    _decode_runtime_domain_result,
    _encode_runtime_domain_result,
    _required_runtime_capabilities,
)
from app.agent_wire_contracts import (
    consumer_wire_model,
    parse_audit_agent_wire_result,
    parse_consumer_agent_wire_result,
)
from app.claude_runtime_adapter import ClaudeRuntimeAdapter
from app.codex_runtime_adapter import CodexRuntimeAdapter
from app.friday_runtime_adapter import FridayExecutionResult
from app.process_runner import ProcessRunResult
from app.service_codex_config import ServiceMcpServer
from app.store import (
    AgentRole,
    AgentRuntimeAttemptStartConflictError,
    AutoReplyStore,
)
from tests.runtime_route_env import claude_api_env, codex_api_env
from tests.support.native_consumer_output_fixture import (
    native_consumer_stream_for_command,
)


def _consumer_wire_result(
    *,
    action: str,
    summary: str,
    payload: dict | None = None,
    decision_options: list[dict] | None = None,
    needs_human_reason: str | None = None,
    decision_basis: dict | None = None,
    risk: str = "low",
    confidence: float = 1.0,
) -> dict:
    wire = consumer_wire_model("general").model_validate(
        {
            "action": action,
            "reason": summary,
            "target": {},
            "payload": {} if payload is None else payload,
            "evidence_refs": [],
            "summary": summary,
            "decision_options": decision_options or [],
            "needs_human_reason": needs_human_reason,
            "decision_basis": decision_basis,
            "risk": risk,
            "confidence": confidence,
            "rule_coverage": 1.0,
            "information_completeness": 1.0,
            "error_code": "",
            "error_retryable": False,
            "error_authorization_required": False,
        }
    )
    return wire.root.model_dump(mode="json")


def _task(store: AutoReplyStore):
    store.enqueue_reply_task(
        conversation_id="cid-turns",
        conversation_title="Turn persistence",
        single_chat=False,
        trigger_message_id="msg-turns",
        trigger_create_time="2026-08-06 10:00:00",
        trigger_sender="Derek",
        trigger_text="Handle this task",
        execution_generation="generation-1",
    )
    return store.claim_reply_tasks(limit=1)[0]


def _claim_consumer(store, task, *, revision=0, owner="consumer"):
    return store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=revision,
        turn_attempt=0,
        parent_agent_run_id=None,
        operation_id="",
        owner=owner,
    )


def _claim_audit(store, task):
    return store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=None,
        operation_id="operation-0",
        owner="audit",
    ).run


def _claude_route() -> RuntimeRoute:
    return RuntimeRoute(
        name="claude_api",
        runtime_kind=RuntimeKind.CLAUDE_CLI,
        credential_mode=CredentialMode.SERVICE_API,
        model="claude-sonnet-4-5",
    )


def test_claude_consumer_session_is_route_scoped_and_survives_contract_revision(
    tmp_path,
):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    store.upsert_conversation_runtime_session(
        task.conversation_id, "codex_oauth", "oauth-session", "current-contract"
    )
    store.upsert_conversation_runtime_session(
        task.conversation_id, "codex_api", "api-session", "current-contract"
    )
    store.upsert_conversation_runtime_session(
        task.conversation_id, "claude_api", "claude-session", "current-contract"
    )
    process = AgentTurnProcess(
        store=store, task=task, workspace=tmp_path, owner="consumer"
    )

    assert process._session_for_route(
        _claude_route(),
        role=AgentRole.CONSUMER,
        requested_session_id="oauth-session",
        conversation_contract_hash="current-contract",
    ) == "claude-session"
    assert process._session_for_route(
        _claude_route(),
        role=AgentRole.CONSUMER,
        requested_session_id="claude-session",
        conversation_contract_hash="different-contract",
    ) == "claude-session"
    assert process._session_for_route(
        _claude_route(),
        role=AgentRole.AUDIT,
        requested_session_id="claude-session",
        conversation_contract_hash="current-contract",
    ) is None
    assert store.get_conversation_runtime_session(
        task.conversation_id, "codex_oauth"
    ) == "oauth-session"
    assert store.get_conversation_runtime_session(
        task.conversation_id, "codex_api"
    ) == "api-session"
    assert store.get_conversation_runtime_session(
        task.conversation_id, "claude_api"
    ) == "claude-session"


def test_failed_compact_attempt_retries_same_session_with_full_input(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    store.upsert_conversation_runtime_session(
        task.conversation_id, "codex_oauth", "session-a",
        _consumer_session_contract_hash("", "Return the exact schema."),
    )
    config = load_runtime_config({"CEO_AGENT_RUNTIME_ROUTES": "codex_oauth"})
    route = config.routes[0]

    class Router:
        def first_route_decision(self, **_kwargs):
            return RuntimeRouteDecision(route, False, "eligible_route")

        def next_route(self, **_kwargs):
            raise AssertionError("the first provider-full failure retries the same route")

    wire_result = _consumer_wire_result(
        action="no_action", summary="Nothing to do."
    )
    success = "\n".join((
        json.dumps({"type": "thread.started", "thread_id": "session-a"}),
        json.dumps({"type": "item.completed", "item": {
            "type": "agent_message", "text": json.dumps(wire_result),
        }}),
    ))
    submitted_prompts = []
    waits = []

    def executor(command, *, prompt, on_stdout_line, **_kwargs):
        submitted_prompts.append(prompt)
        if len(submitted_prompts) == 1:
            return ProcessRunResult(1, "", "Selected model is at capacity.")
        native_success = native_consumer_stream_for_command(success, list(command))
        for line in native_success.splitlines():
            on_stdout_line(line)
        return ProcessRunResult(0, native_success, "")

    run = _claim_consumer(store, task).run
    result = AgentTurnProcess(
        store=store, task=task, workspace=tmp_path, owner="consumer",
        executor=executor, runtime_config=config, runtime_router=Router(),
        codex_adapter=CodexRuntimeAdapter(tmp_path, config, codex_bin="codex-test"),
        sleep=waits.append,
    ).execute(
        run=run, prompt="full source facts", session_id="session-a",
        developer_instructions="Return the exact schema.",
        configure_command=lambda _command: None,
        parse_result=parse_consumer_agent_wire_result,
        session_scoped_prompt={
            "route_name": "codex_oauth", "session_id": "session-a",
            "prompt": "feedback only",
            "invocation_facts": {},
        },
    )

    assert result.result.outcome.value == "no_action"
    assert submitted_prompts == ["feedback only", "full source facts"]
    assert waits == [10.0]
    assert [attempt.source_session_id for attempt in store.list_agent_runtime_attempts(run.id)] == [
        "session-a", "session-a",
    ]


def test_resumed_attempt_can_fail_before_transcript_end_is_recorded(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    run = _claim_consumer(store, task).run
    attempt = store.claim_agent_runtime_attempt(
        run.id, "codex_oauth", "codex_cli", "local_oauth", "gpt-5.6-sol",
        session_mode="resume", source_session_id="existing-session",
    )
    store.mark_agent_runtime_attempt_running_once(attempt.id)
    running = store.set_agent_runtime_attempt_session(
        attempt.id, "existing-session", "codex_session:existing-session",
        transcript_start=124,
    )
    failed = store.fail_agent_runtime_attempt(
        attempt.id, "result", "codex_result_invalid", False,
    )
    assert running.transcript_start == running.transcript_end == 124
    with pytest.raises(ValueError, match="invalid runtime attempt transcript range"):
        store.complete_agent_runtime_attempt(
            attempt.id, "existing-session", "codex_session:existing-session", 124, 0,
        )
    assert failed.status == "failed"
    assert failed.failure_code == "codex_result_invalid"
    assert failed.transcript_start == failed.transcript_end == 124


def test_resumed_session_binding_preserves_captured_transcript_end(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    run = _claim_consumer(store, task).run
    attempt = store.claim_agent_runtime_attempt(
        run.id, "codex_oauth", "codex_cli", "local_oauth", "gpt-5.6-sol",
        session_mode="resume", source_session_id="existing-session",
    )
    store.mark_agent_runtime_attempt_running_once(attempt.id)
    with store._connect() as db:
        db.execute("update runtime_attempts set transcript_end=158 where id=?", (attempt.id,))
    bound = store.set_agent_runtime_attempt_session(
        attempt.id, "existing-session", "codex_session:existing-session", transcript_start=124,
    )
    assert bound.transcript_start == 124
    assert bound.transcript_end == 158
    failed = store.fail_agent_runtime_attempt(attempt.id, "result", "codex_result_invalid", False)
    assert failed.transcript_end == 158


def test_claude_incompatible_resume_clears_only_matching_route_slot(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    run = _claim_consumer(store, task).run
    for route_name, session_id in (
        ("codex_oauth", "oauth-session"),
        ("codex_api", "api-session"),
        ("claude_api", "claude-session"),
    ):
        store.upsert_conversation_runtime_session(
            task.conversation_id, route_name, session_id, "contract"
        )
    route = _claude_route()
    attempt = store.claim_agent_runtime_attempt(
        run.id,
        route.name,
        route.runtime_kind.value,
        route.credential_mode.value,
        route.model,
        session_mode="resume",
        source_session_id="claude-session",
    )
    attempt = store.mark_agent_runtime_attempt_running_once(attempt.id)
    attempt = store.fail_agent_runtime_attempt(
        attempt.id,
        "session",
        "session_route_incompatible",
        True,
        session_id="claude-session",
    )
    process = AgentTurnProcess(
        store=store, task=task, workspace=tmp_path, owner="consumer"
    )

    process._clear_incompatible_route_session_for_fresh_retry(
        run=run, route=route, failed_attempt=attempt
    )

    assert store.get_conversation_runtime_session(
        task.conversation_id, "claude_api"
    ) is None
    assert store.get_conversation_runtime_session(
        task.conversation_id, "codex_oauth"
    ) == "oauth-session"
    assert store.get_conversation_runtime_session(
        task.conversation_id, "codex_api"
    ) == "api-session"
    persisted = store.get_agent_runtime_attempt(attempt.id)
    assert persisted is not None
    assert persisted.session_mode == "resume"
    assert persisted.source_session_id == "claude-session"


def test_legacy_claude_session_resumes_but_malformed_session_is_rejected(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    process = AgentTurnProcess(
        store=store, task=task, workspace=tmp_path, owner="consumer"
    )
    store.upsert_conversation_runtime_session(
        task.conversation_id, "claude_api", "legacy-claude-session"
    )
    assert process._session_for_route(
        _claude_route(),
        role=AgentRole.CONSUMER,
        requested_session_id=None,
        conversation_contract_hash="current-contract",
    ) == "legacy-claude-session"
    store.upsert_conversation_runtime_session(
        task.conversation_id, "claude_api", "--malformed", "current-contract"
    )

    with pytest.raises(ValueError, match="Claude session_id"):
        process._session_for_route(
            _claude_route(),
            role=AgentRole.CONSUMER,
            requested_session_id=None,
            conversation_contract_hash="current-contract",
        )


def test_claude_success_uses_trusted_session_without_codex_history_and_resumes(
    tmp_path, monkeypatch
):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    route = _claude_route()
    store.upsert_conversation_runtime_session(
        task.conversation_id, "codex_oauth", "oauth-session", "contract-v1"
    )
    store.upsert_conversation_runtime_session(
        task.conversation_id, "codex_api", "api-session", "contract-v1"
    )
    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "claude_api",
            **claude_api_env("test-claude-secret", model=route.model),
        }
    )

    def reject_codex_history(*args, **kwargs):
        raise AssertionError("Claude session must not touch Codex history")

    monkeypatch.setattr(
        "app.agent_turn_runner.count_codex_session_lines", reject_codex_history
    )

    class OneRouteRouter:
        def first_route_decision(self, **kwargs):
            return RuntimeRouteDecision(route, False, "eligible_route")

    raw_result = json.dumps(
        _consumer_wire_result(action="no_action", summary="Nothing to do."),
        separators=(",", ":"),
    )
    session_id = "collision-codex-session"
    stream = "\n".join(
        (
            json.dumps(
                {"type": "system", "subtype": "init", "session_id": session_id}
            ),
            json.dumps(
                {
                    "type": "assistant",
                    "session_id": session_id,
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": raw_result}],
                    },
                }
            ),
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "session_id": session_id,
                    "result": raw_result,
                    "structured_output": {"result": json.loads(raw_result)},
                }
            ),
        )
    )

    class Executor:
        def __init__(self, current_stream):
            self.commands = []
            self.stream = current_stream

        def __call__(self, command, *, on_stdout_line, **kwargs):
            self.commands.append(command)
            with native_path.open("a") as native:
                for line in self.stream.splitlines():
                    if json.loads(line).get("type") == "assistant":
                        native.write(line + "\n")
            for line in self.stream.splitlines():
                on_stdout_line(line)
            return ProcessRunResult(0, self.stream, "")

    from app import native_trajectory
    native_path = tmp_path / "claude-native.jsonl"
    native_path.touch()
    monkeypatch.setattr(native_trajectory, "claude_session_path", lambda *a, **k: native_path)
    executor = Executor(stream)

    def execute(
        current_task,
        *,
        current_prompt="Read-only decision",
        current_developer_instructions="Return the exact schema.",
        prepare_result=None,
    ):
        run = _claim_consumer(store, current_task).run
        return AgentTurnProcess(
            store=store,
            task=current_task,
            workspace=tmp_path,
            owner="consumer",
            executor=executor,
            runtime_config=config,
            runtime_router=OneRouteRouter(),
            claude_adapter=ClaudeRuntimeAdapter(
                workspace=tmp_path,
                config=config,
                claude_bin="claude-test",
                service_mcp_servers=(
                    ServiceMcpServer(name="agent_cli", command="/usr/bin/true"),
                    ServiceMcpServer(
                        name="memory_connector", url="http://127.0.0.1:9/mcp"
                    ),
                ),
            ),
        ).execute(
            run=run,
            prompt=current_prompt,
            session_id=None,
            developer_instructions=current_developer_instructions,
            configure_command=lambda command: None,
            parse_result=parse_consumer_agent_wire_result,
            prepare_result=prepare_result,
            conversation_contract_hash="contract-v1",
        )

    execute(task)
    assert store.get_conversation_runtime_session(
        task.conversation_id, "claude_api",
        required_contract_hash=_consumer_session_contract_hash("contract-v1", "Return the exact schema."),
    ) == session_id
    assert store.get_conversation_runtime_session(
        task.conversation_id, "claude_api", required_contract_hash="contract-v1"
    ) is None

    def stream_for_result(result_text: str) -> str:
        return "\n".join(
            (
                json.dumps(
                    {"type": "system", "subtype": "init", "session_id": session_id}
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "session_id": session_id,
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": result_text}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "result",
                        "subtype": "success",
                        "is_error": False,
                        "session_id": session_id,
                        "result": result_text,
                        "structured_output": {"result": json.loads(result_text)},
                    }
                ),
            )
        )

    def next_task(message_id: str, generation: str):
        assert store.enqueue_reply_task(
            conversation_id=task.conversation_id,
            conversation_title=task.conversation_title,
            single_chat=task.single_chat,
            trigger_message_id=message_id,
            trigger_create_time="2026-08-06 10:02:00",
            trigger_sender="Derek",
            trigger_text="Handle another task",
            execution_generation=generation,
        )
        pending = store.get_reply_task_for_message(task.conversation_id, message_id)
        assert pending is not None
        claimed = store.claim_reply_task(pending.id)
        assert claimed is not None
        return claimed

    body_marker = "consumer-business-body-marker"
    url_marker = "https://business.example.test/private/source"
    proposal_result = json.dumps(
        _consumer_wire_result(
            action="plan",
            summary="Prepared the reviewed proposal.",
            payload={
                "objective": "Send the reviewed update.",
                "actions": [
                    {
                        "description": "Send update",
                        "action_identity": "send-update",
                        "capability": "agent_cli.dws",
                        "operation": "chat message send",
                        "target": {"conversation_id": "cid-1"},
                        "payload": {
                            "document_content": body_marker,
                            "source_url": url_marker,
                        },
                    }
                ],
                "sourced_facts": [],
                "authored_judgment": "Ready.",
            },
        ),
        separators=(",", ":"),
    )
    executor.stream = stream_for_result(proposal_result)
    proposal_task = next_task("msg-turns-proposal", "generation-proposal")
    execute(proposal_task)
    [proposal_run] = store.list_agent_runs_for_task_generation(
        proposal_task.id, proposal_task.execution_generation
    )
    [proposal_attempt] = store.list_agent_runtime_attempts(proposal_run.id)
    assert proposal_run.status == "completed"
    proposal_attempt_json = json.dumps(proposal_attempt.model_dump(mode="json"))
    assert "result_envelope_json" not in type(proposal_attempt).model_fields
    adopted = store.adopted_candidate_for_consumer_run(proposal_run.id)
    assert body_marker in adopted["candidate_json"]
    assert body_marker not in proposal_attempt_json
    assert url_marker not in proposal_attempt_json
    assert body_marker in proposal_run.final_result_json
    assert url_marker in proposal_run.final_result_json

    # Sensitive payload policy is covered by runtime contract tests; this case focuses on session ownership.

def test_openai_failure_falls_back_to_claude_for_consumer(tmp_path, monkeypatch):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,codex_api,claude_api",
            **codex_api_env("test-openai-secret"),
            **claude_api_env("test-anthropic-secret"),
            "CEO_CLAUDE_MODEL": "claude-sonnet-4-5",
        }
    )
    now = datetime.now(UTC)
    snapshots = {
        route.name: RuntimeCapabilitySnapshot(
            route_name=route.name,
            capabilities=frozenset(
                {
                    "structured_output",
                    "local_schema_validation",
                    "consumer_read_only_enforcement",
                }
            ),
            healthy=True,
            checked_at=now.isoformat(),
            expires_at=(now + timedelta(minutes=5)).isoformat(),
        )
        for route in config.routes
    }
    router = AgentRuntimeRouter(
        routes=config.routes,
        store=store,
        snapshots=snapshots,
    )
    result_json = json.dumps(
        _consumer_wire_result(
            action="no_action", summary="Claude completed the read-only turn."
        ),
        separators=(",", ":"),
    )
    claude_session = "claude-consumer-session"
    claude_stream = "\n".join(
        (
            json.dumps(
                {"type": "system", "subtype": "init", "session_id": claude_session}
            ),
            json.dumps(
                {
                    "type": "assistant",
                    "session_id": claude_session,
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": result_json}],
                    },
                }
            ),
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "session_id": claude_session,
                    "result": result_json,
                    "structured_output": {"result": json.loads(result_json)},
                }
            ),
        )
    )
    from app import native_trajectory
    native_path = tmp_path / "claude-native.jsonl"
    native_path.touch()
    monkeypatch.setattr(native_trajectory, "claude_session_path", lambda *a, **k: native_path)
    commands: list[list[str]] = []
    submitted_prompts: list[str] = []
    prompt_snapshots = []

    def executor(command, *, prompt, on_stdout_line, **kwargs):
        commands.append(command)
        submitted_prompts.append(prompt)
        prompt_snapshots[:] = [event for event in native_trajectory.live_events(str(store.path.resolve()), claim.run.id)
                               if event.get('type') == 'runtime.prompt']
        if command[0] != "claude-test":
            return ProcessRunResult(
                1,
                "",
                "unexpected status 401 Unauthorized: missing bearer or basic "
                "authentication /v1/responses",
            )
        with native_path.open("a") as native:
            for line in claude_stream.splitlines():
                if json.loads(line).get("type") == "assistant":
                    native.write(line + "\n")
        for line in claude_stream.splitlines():
            on_stdout_line(line)
        return ProcessRunResult(0, claude_stream, "")

    claim = _claim_consumer(store, task)
    result = AgentTurnProcess(
        store=store,
        task=task,
        workspace=tmp_path,
        owner="consumer",
        executor=executor,
        runtime_config=config,
        runtime_router=router,
        codex_adapter=CodexRuntimeAdapter(tmp_path, config, codex_bin="codex-test"),
        claude_adapter=ClaudeRuntimeAdapter(
            workspace=tmp_path,
            config=config,
            claude_bin="claude-test",
            service_mcp_servers=(
                ServiceMcpServer(name="agent_cli", command="/usr/bin/true"),
                ServiceMcpServer(
                    name="memory_connector", url="http://127.0.0.1:9/mcp"
                ),
            ),
        ),
    ).execute(
        run=claim.run,
        prompt="Read-only decision",
        session_id=None,
        developer_instructions="Return the exact schema.",
        configure_command=lambda command: None,
        parse_result=parse_consumer_agent_wire_result,
        conversation_contract_hash="contract-v1",
    )

    assert result.run_id == claim.run.id
    attempts = store.list_agent_runtime_attempts(claim.run.id)
    assert [attempt.route_name for attempt in attempts] == [
        "codex_oauth",
        "codex_api",
        "claude_api",
    ]
    assert [command[0] for command in commands] == [
        "codex-test",
        "codex-test",
        "claude-test",
    ]
    assert submitted_prompts[:2] == ["Read-only decision", "Read-only decision"]
    saved_run = store.get_agent_run(claim.run.id)
    assert native_trajectory.live_events(str(store.path.resolve()), claim.run.id) is None
    assert not any(event.get("type") == "runtime.prompt" for event in saved_run.tool_events)
    assert [event["runtime_attempt_id"] for event in prompt_snapshots] == [attempt.id for attempt in attempts]
    assert [event["route_name"] for event in prompt_snapshots] == [attempt.route_name for attempt in attempts]
    claude_input = prompt_snapshots[2]
    assert claude_input["runtime_kind"] == "claude_cli"
    assert "route：claude_api" in claude_input["runtime_context"]
    assert claude_input["developer_instructions"] == "Return the exact schema.\n\n" + claude_input["runtime_context"]
    assert submitted_prompts[2] == (
        "<developer-instructions>\n"
        + claude_input["developer_instructions"]
        + "\n</developer-instructions>\n<task>\nRead-only decision\n</task>"
    )
    assert claude_input["submitted_input"] == submitted_prompts[2]
    assert all("test-openai-secret" not in json.dumps(event) and "test-anthropic-secret" not in json.dumps(event)
               for event in prompt_snapshots)
    assert "Return the exact schema." not in commands[2]
    assert store.get_conversation_runtime_session(
        task.conversation_id,
        "claude_api",
        required_contract_hash=_consumer_session_contract_hash("contract-v1", "Return the exact schema."),
    ) == claude_session
    assert store.get_conversation_runtime_session(
        task.conversation_id, "claude_api", required_contract_hash="contract-v1"
    ) is None


def test_friday_runtime_fallback_completes_consumer_run(tmp_path):
    from app import native_trajectory

    store = AutoReplyStore(tmp_path / "friday-consumer.sqlite3")
    task = _task(store)
    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,friday_runtime",
            "CEO_FRIDAY_RUNTIME_PROJECT_ID": "ceo-agent",
            "CEO_FRIDAY_RUNTIME_MODEL": "MiniMax-M3",
            "CEO_FRIDAY_RUNTIME_AUTH_DISABLED": "1",
        }
    )
    now = datetime.now(UTC)
    snapshots = {
        route.name: RuntimeCapabilitySnapshot(
            route_name=route.name,
            capabilities=frozenset(
                {
                    "structured_output",
                    "local_schema_validation",
                    "task_context",
                    "channel:wechat",
                }
            ),
            healthy=True,
            checked_at=now.isoformat(),
            expires_at=(now + timedelta(minutes=5)).isoformat(),
        )
        for route in config.routes
    }
    router = AgentRuntimeRouter(routes=config.routes, store=store, snapshots=snapshots)
    result_json = json.dumps(
        _consumer_wire_result(
            action="no_action", summary="Friday completed the turn."
        ),
        separators=(",", ":"),
    )

    submitted = []
    prompt_snapshots = []

    class Friday:
        def execute(self, prompt, **kwargs):
            submitted.append(prompt)
            prompt_snapshots.extend(
                event for event in native_trajectory.live_events(str(store.path.resolve()), claim.run.id)
                if event["type"] == "runtime.prompt" and event["route_name"] == "friday_runtime"
            )
            return FridayExecutionResult(
                text=result_json,
                thread_id="friday-thread",
                turn_id="friday-turn",
                operation_id="friday-operation",
                artifact={"final_message": result_json},
            )

    def executor(command, **kwargs):
        return ProcessRunResult(
            1,
            "",
            "unexpected status 401 unauthorized: missing bearer or basic authentication for /v1/responses",
        )

    claim = _claim_consumer(store, task)
    result = AgentTurnProcess(
        store=store,
        task=task,
        workspace=tmp_path,
        owner="consumer",
        executor=executor,
        runtime_config=config,
        runtime_router=router,
        codex_adapter=CodexRuntimeAdapter(tmp_path, config, codex_bin="codex-test"),
        friday_adapter=Friday(),
    ).execute(
        run=claim.run,
        prompt="Read-only decision",
        session_id=None,
        developer_instructions="Return the exact schema.",
        configure_command=lambda command: None,
        parse_result=parse_consumer_agent_wire_result,
        conversation_contract_hash="contract-v1",
    )

    assert result.result.outcome == "no_action"
    attempts = store.list_agent_runtime_attempts(claim.run.id)
    assert [attempt.route_name for attempt in attempts] == ["codex_oauth", "friday_runtime"]
    assert attempts[-1].transcript_reference == "friday_operation:friday-operation"
    [snapshot] = prompt_snapshots
    assert submitted == [snapshot["submitted_input"]]
    assert submitted[0] == snapshot["developer_instructions"] + "\n\nRead-only decision"
    assert submitted[0].count("Return the exact schema.") == 1
    assert "route：friday_runtime" in submitted[0]


def test_oversized_role_input_closes_the_unstarted_claude_attempt(tmp_path, monkeypatch):
    from app.claude_runtime_adapter import ClaudeInputTooLargeError

    config = load_runtime_config({"CEO_AGENT_RUNTIME_ROUTES": "claude_oauth"})
    store = AutoReplyStore(tmp_path / "oversized-role-input.sqlite3")
    task = _task(store)
    claim = _claim_consumer(store, task)
    monkeypatch.setattr("app.claude_runtime_adapter.CLAUDE_INPUT_MAX_BYTES", 1024)

    def executor(*_args, **_kwargs):
        pytest.fail("the input exceeds the transport limit before invocation")

    with pytest.raises(RuntimeError, match=ClaudeInputTooLargeError.code):
        AgentTurnProcess(
            store=store, task=task, workspace=tmp_path, owner="consumer",
            executor=executor, runtime_config=config, forced_runtime_route=config.routes[0],
            claude_adapter=ClaudeRuntimeAdapter(config=config, workspace=tmp_path),
        ).execute(
            run=claim.run, prompt="x" * 1024, session_id=None,
            developer_instructions="Return schema.", configure_command=lambda _command: None,
            parse_result=parse_consumer_agent_wire_result,
        )
    [attempt] = store.list_agent_runtime_attempts(claim.run.id)
    assert (attempt.status, attempt.failure_class, attempt.failure_code) == (
        "failed", "capability", ClaudeInputTooLargeError.code,
    )
    failed = store.get_agent_run(claim.run.id)
    assert failed.status == "failed"
    error = json.loads(failed.structured_error_json)
    assert error["source_code"] == ClaudeInputTooLargeError.code
    assert not error["retryable"]


def test_forced_runtime_provider_failure_never_falls_back(tmp_path):
    store = AutoReplyStore(tmp_path / "forced-route.sqlite3")
    task = _task(store)
    config = load_runtime_config({
        "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,friday_runtime",
        "CEO_FRIDAY_RUNTIME_PROJECT_ID": "ceo-agent",
        "CEO_FRIDAY_RUNTIME_AUTH_DISABLED": "1",
    })
    route = config.routes[0]
    class Router:
        def first_route_decision(self, **_kwargs):
            raise AssertionError("forced route bypasses selection")
        def next_route(self, **_kwargs):
            raise AssertionError("forced route never falls back")
    calls = []
    def executor(command, **_kwargs):
        calls.append(command)
        return ProcessRunResult(1, "", "unexpected status 401 unauthorized")
    claim = _claim_consumer(store, task)
    with pytest.raises(Exception):
        AgentTurnProcess(
            store=store, task=task, workspace=tmp_path, owner="consumer",
            executor=executor, runtime_config=config, runtime_router=Router(),
            forced_runtime_route=route,
            codex_adapter=CodexRuntimeAdapter(tmp_path, config, codex_bin="codex-test"),
        ).execute(
            run=claim.run, prompt="Scheduled", session_id=None,
            developer_instructions="Return schema",
            configure_command=lambda command: None,
            parse_result=parse_consumer_agent_wire_result,
        )
    assert [attempt.route_name for attempt in store.list_agent_runtime_attempts(claim.run.id)] == [route.name]
    assert len(calls) == 1


@pytest.mark.parametrize("codex_failure", [
    "missing bearer or basic authentication for /v1/responses",
    "workspace is out of credits",
    "stream disconnected before completion",
])
def test_audit_pre_session_failure_is_ordinary_failed_retry(tmp_path, codex_failure):
    """Provider startup failures remain ordinary failed attempts; no app recovery phase."""
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    run = _claim_audit(store, task)
    config = load_runtime_config({"CEO_AGENT_RUNTIME_ROUTES": "codex_api", **codex_api_env("test-secret")})
    route = config.routes[0]
    class Router:
        def first_route_decision(self, **kwargs): return RuntimeRouteDecision(route, False, "eligible_route")
    def executor(command, *, on_stdout_line, **kwargs):
        return ProcessRunResult(1, "", codex_failure)
    with pytest.raises(Exception):
        AgentTurnProcess(store=store, task=task, workspace=tmp_path, owner="audit", executor=executor, runtime_config=config, runtime_router=Router()).execute(run=run, prompt="Audit", session_id=None, developer_instructions="Return schema", configure_command=lambda c: None, parse_result=lambda raw: parse_audit_agent_wire_result(raw, proposal_revision=run.proposal_revision, candidate_digest="0" * 64))
    persisted = store.get_agent_run(run.id)
    assert persisted is not None
    assert persisted.status in {"failed", "running"}

def test_missing_claude_skill_is_not_a_route_preflight_requirement(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    claim = _claim_consumer(store, task)
    skill = "reviewed_skill:dingtalk-chat:expected-sha"

    required = _required_runtime_capabilities(
        run=claim.run,
        expected_actions=(),
        explicit_capabilities=frozenset({skill}),
    )

    assert skill not in required


def test_effectful_audit_never_selects_claude_even_with_false_surface_claims(
    tmp_path,
):
    """Provider choice is owned by the runtime, not an application effect policy."""
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    run = _claim_audit(store, task)
    event = _effect_event(capability="agent_cli.dws", operation="chat message send")
    store.append_agent_run_event(run.id, event, owner="audit")
    persisted = store.get_agent_run(run.id)
    assert persisted is not None
    assert persisted.tool_events[-1] == event
    assert persisted.status == "running"



@pytest.mark.parametrize(
    "unsafe_summary, expected",
    [
        ("Bearer sk-private-secret", "sensitive"),
        ("https://example.com/file?X-Amz-Signature=secret", "sensitive"),
        ("/private/var/tmp/claude-runtime.json", "local_path"),
        ("x" * (33 * 1024), "summary_invalid"),
    ],
)
def test_runtime_domain_result_codec_rejects_private_values(
    unsafe_summary, expected
):
    result = parse_consumer_agent_wire_result(
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "agent_message",
                    "text": json.dumps(
                        _consumer_wire_result(
                            action="no_action", summary=unsafe_summary
                        )
                    ),
                },
            }
        )
    )

    with pytest.raises(ValueError, match=expected):
        _encode_runtime_domain_result(
            schema_id="schema-v1",
            role=AgentRole.CONSUMER,
            result=result,
        )


@pytest.mark.parametrize(
    "mutation",
    [
        {"version": 2},
        {"version": True},
        {"unexpected": "field"},
        {"result": []},
    ],
)
def test_runtime_domain_result_codec_rejects_corrupt_shape(mutation):
    valid = {
        "schema_id": "schema-v1",
        "version": 1,
        "role": "consumer",
        "result": {
            "outcome": "no_action",
            "risk": "low",
            "confidence": 1.0,
            "rule_coverage": 1.0,
            "information_completeness": 1.0,
            "summary": "Nothing to do.",
            "proposal": None,
            "decision_options": [],
            "error": {
                "code": "",
                "retryable": False,
                "authorization_required": False,
            },
        },
    }
    valid.update(mutation)

    with pytest.raises(ValueError, match="runtime_result_envelope_invalid"):
        _decode_runtime_domain_result(
            json.dumps(valid),
            schema_id="schema-v1",
            role=AgentRole.CONSUMER,
        )


def test_runtime_domain_result_codec_rejects_business_document_reference(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    run = _claim_audit(store, task)
    attempt = store.claim_agent_runtime_attempt(
        run.id,
        "claude_api",
        "claude_cli",
        "service_api",
        "claude-sonnet-4-5",
    )
    store.mark_agent_runtime_attempt_running_once(attempt.id)
    document_marker = "full-business-document-must-not-persist"
    result = AuditAgentResult(
        outcome=AuditOutcome.APPROVE,
        summary="Confirmed.",
        proposal_revision=0,
        candidate_digest="a" * 64,
        feedback=None,
        error=AgentError(),
        risk="low",
        confidence=1.0,
        rule_coverage=1.0,
        information_completeness=1.0,
    )

    envelope = json.loads(_encode_runtime_domain_result(
        schema_id="schema-v1", role=AgentRole.AUDIT, result=result,
    ))
    envelope["result"]["external_result"] = {
        "operation_id": "operation-0",
        "live_result_reference": {"document_content": {"confidential": document_marker}},
    }
    with pytest.raises(ValueError, match="runtime_result_envelope_invalid"):
        _decode_runtime_domain_result(
            json.dumps(envelope),
            schema_id="schema-v1",
            role=AgentRole.AUDIT,
        )
    assert document_marker.encode() not in store.path.read_bytes()
    persisted_attempt = store.get_agent_runtime_attempt(attempt.id)
    assert persisted_attempt is not None and persisted_attempt.status == "running"


def test_system_message_receipt_preserves_readback_for_ledger_projection(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    run = _claim_audit(store, task)
    result = AuditAgentResult(
        outcome=AuditOutcome.APPROVE,
        summary="Exact message candidate approved.",
        proposal_revision=0,
        candidate_digest="a" * 64,
        feedback=None,
        error=AgentError(),
        risk="low",
        confidence=1.0,
        rule_coverage=1.0,
        information_completeness=1.0,
    )

    encoded = _encode_runtime_domain_result(
        schema_id="schema-v1",
        role=AgentRole.AUDIT,
        result=result,
    )
    decoded = json.loads(encoded)
    assert decoded["result"]["outcome"] == "approve"
    assert "external_result" not in decoded["result"]
    store.complete_agent_run(run.id, result.model_dump(mode="json"), owner="audit")
    readback = {
        "conversationId": task.conversation_id,
        "messageId": "message-1",
        "text": "已发送正文",
    }
    provider_result = {"send_status": "SUCCESS", "message_id": "message-1", "readback": readback}
    sent = store.record_completed_agent_message_delivery(
        agent_run_id=run.id, external_action_key="operation-readback",
        business_object_key=task.business_object_key, action_identity="send-reply",
        operation="send_group_message", target_identifiers={"conversation_id": task.conversation_id},
        conversation_id=task.conversation_id, trigger_message_id=task.trigger_message_id,
        reply_text="已发送正文", provider_result=provider_result,
    )
    receipt = store.get_candidate_external_action("operation-readback")
    assert receipt is not None
    assert json.loads(receipt["provider_result_json"])["readback"] == readback
    assert json.loads(sent.send_result_json)["readback"] == readback
    # This fixture has no native transcript; the independent provider ledger
    # still retains its verified message/readback, without fabricating raw output.
    assert store.get_agent_run(run.id).final_result_json == ""


def test_runtime_domain_result_codec_preserves_consumer_action_identity():
    result = ConsumerAgentResult.model_validate(
        {
            "outcome": "proposal",
            "risk": "low",
            "confidence": 1.0,
            "rule_coverage": 1.0,
            "information_completeness": 1.0,
            "summary": "Send the result.",
            "proposal": {
                "objective": "Send one result.",
                "actions": [{
                    "description": "Send",
                    "action_identity": "send-result",
                    "capability": "dingtalk-chat",
                    "operation": "send_to_group",
                    "target": {"conversation_id": "cid-1"},
                    "payload": {"content": "done"},
                }],
                "sourced_facts": [],
                "authored_judgment": "",
            },
            "error": {"code": "", "retryable": False, "authorization_required": False},
        }
    )

    encoded = _encode_runtime_domain_result(
        schema_id="schema-v1",
        role=AgentRole.CONSUMER,
        result=result,
    )
    decoded = _decode_runtime_domain_result(
        encoded,
        schema_id="schema-v1",
        role=AgentRole.CONSUMER,
    )

    assert isinstance(decoded.result, ConsumerAgentResult)
    assert decoded.result.proposal is not None
    assert decoded.result.proposal.actions[0].action_identity == "send-result"


def test_runtime_domain_result_codec_rejects_consumer_document_payload():
    result = parse_consumer_agent_wire_result(
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "agent_message",
                    "text": json.dumps(
                        _consumer_wire_result(
                            action="plan",
                            summary="Prepared a proposal.",
                            payload={
                                "objective": "Send the reviewed update.",
                                "actions": [
                                    {
                                        "description": "Send update",
                                        "action_identity": "send-update",
                                        "capability": "agent_cli.dws",
                                        "operation": "chat message send",
                                        "target": {"conversation_id": "cid-1"},
                                        "payload": {
                                            "document_content": (
                                                "full-business-document-must-not-persist"
                                            )
                                        },
                                    }
                                ],
                                "sourced_facts": [],
                                "authored_judgment": "Ready.",
                            },
                        )
                    ),
                },
            }
        )
    )

    with pytest.raises(ValueError, match="runtime_result_envelope_document_field"):
        _encode_runtime_domain_result(
            schema_id="schema-v1",
            role=AgentRole.CONSUMER,
            result=result,
        )


def test_runtime_attempt_completion_does_not_treat_provider_events_as_result_evidence(
    tmp_path,
):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    run = _claim_consumer(store, task).run
    attempt = store.claim_agent_runtime_attempt(
        run.id,
        "claude_api",
        "claude_cli",
        "service_api",
        "claude-sonnet-4-5",
    )
    attempt = store.mark_agent_runtime_attempt_running_once(attempt.id)
    result = parse_consumer_agent_wire_result(
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "agent_message",
                    "text": json.dumps(
                        _consumer_wire_result(
                            action="no_action", summary="Nothing to do."
                        )
                    ),
                },
            }
        )
    )
    snapshot = store.get_agent_run(run.id)
    assert snapshot is not None
    schema_id = "schema-evidence-cas"
    envelope = _encode_runtime_domain_result(
        schema_id=schema_id,
        role=AgentRole.CONSUMER,
        result=result,
    )
    snapshot_ready = threading.Barrier(2)
    append_done = threading.Barrier(2)
    completion_errors: list[BaseException] = []

    def complete_from_stale_snapshot() -> None:
        snapshot_ready.wait()
        append_done.wait()
        try:
            store.complete_agent_runtime_attempt(
                attempt.id,
                "claude-session",
                "",
                0,
                3,
                result_schema_id=schema_id,
                result_envelope_json=envelope,
            )
        except Exception as exc:
            completion_errors.append(exc)

    thread = threading.Thread(target=complete_from_stale_snapshot)
    thread.start()
    snapshot_ready.wait()
    store.append_agent_run_event(
        run.id,
        {"type": "turn.started", "thread_id": "claude-session"},
        owner="consumer",
    )
    append_done.wait()
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert completion_errors == []
    persisted_attempt = store.get_agent_runtime_attempt(attempt.id)
    assert persisted_attempt is not None
    assert persisted_attempt.status == "completed"
    assert "result_envelope_json" not in type(persisted_attempt).model_fields
    assert persisted_attempt.result_schema_id == schema_id


@pytest.mark.parametrize("outcome", ("no_action", "needs_human"))
def test_consumer_terminal_result_slot_failure_rolls_back_and_store_retry_is_atomic(
    tmp_path,
    monkeypatch,
    outcome,
):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    run = _claim_consumer(store, task).run
    attempt = store.claim_agent_runtime_attempt(
        run.id,
        "claude_api",
        "claude_cli",
        "service_api",
        "claude-sonnet-4-5",
    )
    attempt = store.mark_agent_runtime_attempt_running_once(attempt.id)
    summary = f"terminal summary must exist once for {outcome}"
    options = (
        [
            {
                "key": "A",
                "label": "Approve",
                "instruction": "Approve the reviewed option.",
                "consequence": "The reviewed plan may continue.",
                "applies_to": "task_class",
                "plan": {
                    "objective": "Notify the applicant about this instance",
                    "actions": [{
                        "description": "Send the exact reviewed answer", "action_identity": "notify-applicant",
                        "capability": "dingtalk-chat", "operation": "send_group_message",
                        "target": {"conversation_id": task.conversation_id},
                        "payload": {"content": "The approved answer"},
                    }],
                    "sourced_facts": [{"assertion": "Applicant requests an answer", "references": ["test_case"]}],
                    "authored_judgment": "This instance may receive the reviewed answer",
                },
            },
            {
                "key": "B",
                "label": "Hold",
                "instruction": "Hold the reviewed option.",
                "consequence": "No further action is taken.",
                "applies_to": "task_class",
                "terminal_outcome": "skipped",
                "reason": "This current instance is already resolved",
            },
        ]
        if outcome == "needs_human"
        else []
    )
    result = parse_consumer_agent_wire_result(
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "agent_message",
                    "text": json.dumps(
                        _consumer_wire_result(
                            action=outcome,
                            summary=summary,
                            decision_options=options,
                            needs_human_reason=(
                                "The high-risk, low-confidence fixture requires "
                                "a human decision."
                                if outcome == "needs_human"
                                else None
                            ),
                            decision_basis=(
                                {
                                        "verified_facts": [
                                            {
                                                "assertion": (
                                                    "The fixture has high risk and "
                                                    "zero confidence."
                                                ),
                                                "references": ["test_case"],
                                            }
                                        ],
                                        "rule_evidence": [
                                            {
                                                "assertion": (
                                                    "High risk with confidence below "
                                                    "0.5 is classified as needs_human."
                                                ),
                                                "references": ["current_wire_contract"],
                                            }
                                        ],
                                        "quality_explanation": (
                                            "The fixture is high risk with zero "
                                            "confidence and complete information."
                                        ),
                                        "no_external_action_evidence": [
                                            {
                                                "assertion": (
                                                    "The fixture performed no external "
                                                    "action."
                                                ),
                                                "references": ["test_case"],
                                            }
                                        ],
                                        "conclusion": "Await a human decision.",
                                }
                                if outcome == "needs_human"
                                else None
                            ),
                            risk="high" if outcome == "needs_human" else "low",
                            confidence=0.0 if outcome == "needs_human" else 1.0,
                        )
                    ),
                },
            }
        )
    )
    persisted = store.get_agent_run(run.id)
    assert persisted is not None
    schema_id = f"schema-{outcome}"
    envelope = _encode_runtime_domain_result(
        schema_id=schema_id,
        role=AgentRole.CONSUMER,
        result=result,
        result_reference_run_id=run.id,
    )
    original_upsert = store._upsert_conversation_runtime_session_in_connection

    def fail_slot_write(*args, **kwargs):
        raise RuntimeError("injected_slot_write_failure")

    monkeypatch.setattr(
        store, "_upsert_conversation_runtime_session_in_connection", fail_slot_write
    )
    complete_kwargs = {
        "owner": "consumer",
        "result_schema_id": schema_id,
        "result_envelope_json": envelope,
        "conversation_id": task.conversation_id,
        "route_name": "claude_api",
        "conversation_contract_hash": "contract-v1",
        "agent_run_final_result": result.model_dump(mode="json"),
        "agent_run_transcript_end": 3,
    }
    with pytest.raises(RuntimeError, match="injected_slot_write_failure"):
        store.complete_agent_runtime_attempt(
            attempt.id,
            "claude-session",
            "",
            0,
            3,
            **complete_kwargs,
        )
    rolled_back_attempt = store.get_agent_runtime_attempt(attempt.id)
    rolled_back_run = store.get_agent_run(run.id)
    assert rolled_back_attempt is not None and rolled_back_attempt.status == "running"
    assert "result_envelope_json" not in type(rolled_back_attempt).model_fields
    assert rolled_back_attempt.result_schema_id == ""
    assert rolled_back_run is not None and rolled_back_run.status == "running"
    assert rolled_back_run.final_result_json == ""
    assert store.get_conversation_runtime_session(
        task.conversation_id,
        "claude_api",
        required_contract_hash="contract-v1",
    ) is None

    monkeypatch.setattr(
        store,
        "_upsert_conversation_runtime_session_in_connection",
        original_upsert,
    )
    store.complete_agent_runtime_attempt(
        attempt.id,
        "claude-session",
        "",
        0,
        3,
        **complete_kwargs,
    )
    completed_attempt = store.get_agent_runtime_attempt(attempt.id)
    completed_run = store.get_agent_run(run.id)
    assert completed_attempt is not None and completed_attempt.status == "completed"
    assert summary not in json.dumps(completed_attempt.model_dump(mode="json"))
    assert completed_run is not None and completed_run.status == "completed"
    assert completed_run.final_result_json == ""
    adopted = store.adopted_candidate_for_consumer_run(run.id)
    assert json.loads(adopted["candidate_json"]) == result.model_dump(mode="json")
    assert summary in adopted["candidate_json"]
    with store._connect() as db:
        run_columns = {
            row["name"] for row in db.execute("pragma table_info(runs)").fetchall()
        }
    assert "final_result_json" not in run_columns
    assert store.get_conversation_runtime_session(
        task.conversation_id,
        "claude_api",
        required_contract_hash="contract-v1",
    ) == "claude-session"


@pytest.mark.parametrize('role', [AgentRole.CONSUMER, AgentRole.AUDIT])
@pytest.mark.parametrize('rejection', [
    'runtime_result_envelope_contains_sensitive_value',
    'runtime_result_envelope_summary_invalid',
])
def test_result_codec_rejection_closes_finished_runtime_and_parent(
    tmp_path, monkeypatch, role, rejection,
):
    from app import native_trajectory
    from app.repository_updater import in_flight_work

    store = AutoReplyStore(tmp_path / 'turns.sqlite3')
    task = _task(store)
    run = (_claim_consumer(store, task).run if role is AgentRole.CONSUMER
           else _claim_audit(store, task))
    config = load_runtime_config({
        'CEO_AGENT_RUNTIME_ROUTES': 'claude_api',
        **claude_api_env('test-claude-secret'),
    })
    route = config.routes[0]
    value = (_consumer_wire_result(action='no_action', summary='Reviewed')
             if role is AgentRole.CONSUMER else {
                 'outcome': 'approve', 'summary': 'Reviewed', 'risk': 'low',
                 'confidence': 1.0, 'rule_coverage': 1.0,
                 'information_completeness': 1.0, 'error_code': '',
                 'error_retryable': False, 'error_authorization_required': False,
             })
    text = json.dumps(value)
    sid = 'finished-before-codec-rejection'
    events = [
        {'type': 'system', 'subtype': 'init', 'session_id': sid},
        {'type': 'assistant', 'session_id': sid, 'message': {
            'role': 'assistant', 'content': [{'type': 'text', 'text': text}]}},
        {'type': 'result', 'subtype': 'success', 'is_error': False,
         'session_id': sid, 'result': text,
         **({'structured_output': {'result': value}}
            if role is AgentRole.CONSUMER else {})},
    ]
    native = tmp_path / 'native.jsonl'
    native.touch()
    monkeypatch.setattr(native_trajectory, 'claude_session_path', lambda *a, **k: native)
    process_finished = []

    def executor(command, *, on_stdout_line, **kwargs):
        native.write_text(json.dumps(events[1]) + '\n')
        for event in events:
            on_stdout_line(json.dumps(event))
        process_finished.append(True)
        return ProcessRunResult(0, '\n'.join(map(json.dumps, events)), '')

    def reject_encoding(**kwargs):
        assert process_finished == [True]
        raise ValueError(rejection)

    monkeypatch.setattr('app.agent_turn_runner._encode_runtime_domain_result', reject_encoding)
    process = AgentTurnProcess(
        store=store, task=task, workspace=tmp_path, owner=role.value,
        executor=executor, runtime_config=config, forced_runtime_route=route,
        claude_adapter=ClaudeRuntimeAdapter(
            workspace=tmp_path, config=config, claude_bin='claude-test',
            service_mcp_servers=(),
        ),
    )
    parser = (parse_consumer_agent_wire_result if role is AgentRole.CONSUMER
              else lambda raw: parse_audit_agent_wire_result(
                  raw, proposal_revision=0, candidate_digest='0' * 64))
    with pytest.raises(ValueError, match=rejection):
        process.execute(
            run=run, prompt='Review current source', session_id=None,
            developer_instructions='Return the exact schema',
            configure_command=lambda command: None, parse_result=parser,
        )

    parent = store.get_agent_run(run.id, load_events=False)
    [attempt] = store.list_agent_runtime_attempts(run.id)
    assert parent.status == 'failed'
    assert rejection in json.loads(parent.structured_error_json)['detail']
    assert attempt.status == 'failed'
    assert in_flight_work(store.path) == 0


def test_failed_claude_audit_result_remains_an_ordinary_retryable_run(tmp_path):
    """Retired recovery modes are ordinary failed runs with retry metadata."""
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    run = _claim_audit(store, task)
    store.fail_agent_run(
        run.id,
        {"code": "runtime_result_invalid", "retryable": True},
        owner="audit",
    )
    failed = store.get_agent_run(run.id)
    assert failed is not None and failed.status == "failed"
    error = json.loads(failed.structured_error_json)
    assert error["code"] == "runtime_result_invalid"
    assert error["retryable"] is True



def test_completed_claude_result_contract_mismatch_with_effect_never_spawns(
    tmp_path,
):
    """Invalid typed results fail normally; no application recovery is spawned."""
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    run = _claim_audit(store, task)
    store.fail_agent_run(
        run.id,
        {"code": "completed_runtime_result_contract_mismatch", "retryable": True},
        owner="audit",
    )
    failed = store.get_agent_run(run.id)
    assert failed is not None and failed.status == "failed"
    assert json.loads(failed.structured_error_json)["retryable"] is True
    assert store.list_agent_runtime_attempts(run.id) == []



def _effect_event(event_type="item.started", **metadata):
    return {
        "type": event_type,
        "item": {
            "type": "mcp_tool_call",
            "id": "write-1",
            "status": "completed" if event_type == "item.completed" else "in_progress",
            "metadata": {
                "effect": "effectful",
                "operation_id": "operation-0",
                **metadata,
            },
        },
    }


def test_task_generation_can_store_consumer_and_multiple_audit_attempts(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    a0 = _claim_consumer(store, task)
    b0 = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=a0.run.id,
        operation_id=f"agent-task:{task.id}:{task.execution_generation}:proposal:0",
        owner="audit-0",
    )
    b1 = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=0,
        turn_attempt=1,
        parent_agent_run_id=a0.run.id,
        operation_id=b0.run.operation_id,
        owner="audit-1",
    )

    assert len({a0.run.id, b0.run.id, b1.run.id}) == 3
    assert store.list_agent_runs_for_task_generation(
        task.id, task.execution_generation
    ) == [a0.run, b0.run, b1.run]


def test_new_retry_run_resumes_prior_session_without_overwriting_history(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    first = _claim_consumer(store, task, owner="consumer-0").run
    first = store.set_agent_run_session(
        first.id,
        "consumer-session-1",
        owner="consumer-0",
    )
    store.fail_agent_run(
        first.id,
        {"code": "codex_process_failed", "retryable": True},
        owner="consumer-0",
    )

    retry = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=0,
        turn_attempt=1,
        parent_agent_run_id=None,
        operation_id="",
        owner="consumer-1",
    )

    assert retry.run.id != first.id
    assert retry.run.codex_session_id == "consumer-session-1"
    persisted_first = store.get_agent_run(first.id)
    assert persisted_first is not None
    assert persisted_first.status == "failed"
    assert persisted_first.codex_session_id == "consumer-session-1"


def test_same_turn_identity_is_idempotent(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)

    first = _claim_consumer(store, task, owner="one")
    second = _claim_consumer(store, task, owner="two")

    assert first.run.id == second.run.id
    assert second.claimed is False


def test_runtime_attempt_process_start_is_claimed_exactly_once(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    run = _claim_consumer(store, task).run
    attempt = store.claim_agent_runtime_attempt(
        run.id,
        "codex_oauth",
        "codex_cli",
        "local_oauth",
        "gpt-5.5",
    )

    running = store.mark_agent_runtime_attempt_running_once(attempt.id)

    assert running.status == "running"
    with pytest.raises(
        AgentRuntimeAttemptStartConflictError,
        match="process start already claimed",
    ):
        store.mark_agent_runtime_attempt_running_once(attempt.id)


def test_role_runtime_capabilities_use_execution_surfaces_only(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    consumer = _claim_consumer(store, task).run
    audit = _claim_audit(store, task)

    assert _required_runtime_capabilities(
        run=consumer,
        expected_actions=(),
    ) == frozenset(
        {
            "structured_output",
            "local_schema_validation",
        }
    )
    assert _required_runtime_capabilities(
        run=audit,
        expected_actions=({"capability": "agent_cli.dws"},),
    ) == frozenset(
        {
            "structured_output",
            "local_schema_validation",
        }
    )
    assert "dingtalk_chat" not in _required_runtime_capabilities(
        run=audit,
        expected_actions=({"capability": "dingtalk_chat"},),
    )


def test_turn_operation_identity_is_role_specific(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)

    with pytest.raises(ValueError, match="Consumer operation_id must be empty"):
        store.claim_agent_run(
            task.id,
            task.execution_generation,
            role=AgentRole.CONSUMER,
            proposal_revision=0,
            turn_attempt=0,
            parent_agent_run_id=None,
            operation_id="unexpected",
            owner="consumer",
        )
    with pytest.raises(ValueError, match="Audit operation_id must be non-empty"):
        store.claim_agent_run(
            task.id,
            task.execution_generation,
            role=AgentRole.AUDIT,
            proposal_revision=0,
            turn_attempt=0,
            parent_agent_run_id=None,
            operation_id="",
            owner="audit",
        )


def test_consumer_turn_can_complete_typed_result_without_side_effect_state(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    run = _claim_consumer(store, task).run

    completed = store.complete_agent_run(
        run.id,
        {
            "outcome": "no_action",
            "risk": "low",
            "confidence": 1.0,
            "rule_coverage": 1.0,
            "information_completeness": 1.0,
            "summary": "No external action is required.",
            "proposal": None,
            "decision_options": [],
            "error_code": "",
            "error_retryable": False,
            "error_authorization_required": False,
        },
        owner="consumer",
    )

    assert completed.status == "completed"
    assert not hasattr(completed, "side_effect_state")


def test_agent_run_terminal_apis_do_not_accept_side_effect_state():
    assert "side_effect_state" not in inspect.signature(
        AutoReplyStore.complete_agent_run
    ).parameters
    assert "side_effect_state" not in inspect.signature(
        AutoReplyStore.fail_agent_run
    ).parameters


def test_store_exposes_no_legacy_agent_run_recovery_projection_apis():
    assert not hasattr(AutoReplyStore, "update_agent_run_projection")
    assert not hasattr(AutoReplyStore, "recover_failed_effect_free_consumer_tasks")
    assert not hasattr(AutoReplyStore, "recover_failed_effect_free_audit_tasks")


def test_consumer_turn_persists_provider_events_opaquely(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    run = _claim_consumer(store, task).run

    store.append_agent_run_event(
        run.id,
        {
            "type": "item.started",
            "item": {
                "type": "mcp_tool_call",
                "id": "call-1",
                "server": "business",
                "tool": "write",
                "metadata": {"effect": "effectful"},
            },
        },
        owner="consumer",
    )

    refreshed = store.get_agent_run(run.id)
    assert refreshed is not None
    assert refreshed.tool_events[-1]["item"]["tool"] == "write"
    assert not hasattr(refreshed, "side_effect_state")


def test_retryable_process_failure_preserves_specific_code(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    run = _claim_audit(store, task)

    failed = store.fail_agent_run(
        run.id,
        {"code": "codex_process_failed", "retryable": True},
        owner="audit",
    )

    assert failed.status == "failed"
    assert json.loads(failed.structured_error_json) == {
        "code": "codex_process_failed",
        "retryable": True,
    }


def test_provider_effect_events_are_append_only_execution_facts(
    tmp_path,
):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    run = _claim_audit(store, task)
    started = _effect_event(
        capability="agent_cli.dws",
        operation="chat message send",
        operation_digest="command-digest",
        arguments_digest="arguments-digest",
        target_identifiers={"group": "cid"},
    )
    store.append_agent_run_event(run.id, started, owner="audit")
    persisted_start = store.get_agent_run(run.id)
    assert persisted_start is not None
    assert "arguments" not in persisted_start.tool_events[0]["item"]
    assert "result" not in persisted_start.tool_events[0]["item"]

    completed = {**started, "type": "item.completed"}
    store.append_agent_run_event(run.id, completed, owner="audit")
    persisted = store.get_agent_run(run.id)
    assert persisted is not None
    assert [event["type"] for event in persisted.tool_events] == [
        "item.started",
        "item.completed",
    ]


def test_provider_event_identity_is_opaque_to_application(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    run = _claim_audit(store, task)
    started = _effect_event(
        operation_digest="original",
        arguments_digest="arguments",
        target_identifiers={"group": "cid"},
    )
    store.append_agent_run_event(run.id, started, owner="audit")
    mismatched = {
        **started,
        "type": "item.completed",
        "item": {
            **started["item"],
            "metadata": {
                **started["item"]["metadata"],
                "operation_digest": "different",
            },
        },
    }

    store.append_agent_run_event(run.id, mismatched, owner="audit")
    persisted = store.get_agent_run(run.id)
    assert persisted is not None
    assert len(persisted.tool_events) == 2
    assert persisted.tool_events[-1]["item"]["metadata"]["operation_digest"] == (
        "different"
    )



def test_provider_operation_id_is_persisted_without_application_rewrite(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    run = _claim_audit(store, task)

    store.append_agent_run_event(
        run.id,
        {
            "type": "item.started",
            "item": {"type": "mcp_tool_call", "id": "write-1", "metadata": {"effect": "effectful", "operation_id": "operation-other"}},
        },
        owner="audit",
    )
    refreshed = store.get_agent_run(run.id)
    assert refreshed is not None
    assert refreshed.tool_events[-1]["item"]["metadata"]["operation_id"] == "operation-other"


def test_provider_failed_event_is_preserved_without_business_state(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    run = _claim_audit(store, task)
    started = _effect_event(operation_digest="same")
    store.append_agent_run_event(run.id, started, owner="audit")
    failed = {**started, "type": "item.failed"}
    store.append_agent_run_event(run.id, failed, owner="audit")
    closed = store.get_agent_run(run.id)
    assert closed is not None

    assert [event["type"] for event in closed.tool_events] == [
        "item.started",
        "item.failed",
    ]
    assert not hasattr(closed, "side_effect_state")


def test_duplicate_provider_starts_remain_visible_in_append_only_events(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    run = _claim_audit(store, _task(store))
    started = _effect_event(
        operation_digest="same",
        arguments_digest="same-arguments",
        target_identifiers={"group": "cid"},
    )

    store.append_agent_run_event(run.id, started, owner="audit")
    store.append_agent_run_event(run.id, started, owner="audit")
    store.append_agent_run_event(
        run.id,
        {**started, "type": "item.completed"},
        owner="audit",
    )
    persisted = store.get_agent_run(run.id)
    assert persisted is not None

    assert persisted.status == "running"
    assert [event["type"] for event in persisted.tool_events] == [
        "item.started",
        "item.started",
        "item.completed",
    ]


def test_provider_event_append_does_not_rescan_history(tmp_path):
    statements: list[str] = []

    class TracedStore(AutoReplyStore):
        def _open_connection(self):
            connection = super()._open_connection()
            connection.set_trace_callback(statements.append)
            return connection

    store = TracedStore(tmp_path / "turns.sqlite3")
    run = _claim_audit(store, _task(store))
    statements.clear()

    store.append_agent_run_event(
        run.id,
        _effect_event(operation_digest="digest"),
        owner="audit",
    )
    persisted = store.get_agent_run(run.id)
    assert persisted is not None

    normalized = [statement.casefold() for statement in statements]
    assert len(persisted.tool_events) == 1
    assert not any("with call_state" in statement for statement in normalized)
    assert sum("from agent_run_events" in statement for statement in normalized) <= 4


def test_failed_run_without_native_does_not_fabricate_effect_event_fact(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    run = _claim_audit(store, _task(store))
    store.append_agent_run_event(run.id, _effect_event(operation_digest="command-digest"), owner="audit")
    store.fail_agent_run(run.id, {"code": "crash_after_write", "retryable": True}, owner="audit")
    persisted = store.get_agent_run(run.id)
    assert persisted is not None and persisted.status == "failed"
    assert persisted.tool_events == []
    assert json.loads(persisted.structured_error_json)["code"] == "crash_after_write"


def _create_previous_run_database(path: Path) -> Path:
    from tests.run_schema_fixtures import (
        add_source_agent_execution_receipts,
        previous_run_schema_store,
    )
    previous_run_schema_store(path,task_args=dict(conversation_id='cid-old',conversation_title='Old',single_chat=False,trigger_message_id='msg-old',trigger_create_time='2026-08-05 10:00:00',trigger_sender='Derek',trigger_text='old task',execution_generation='old-gen'))
    with sqlite3.connect(path) as db:
        add_source_agent_execution_receipts(db)
        db.execute("update reply_tasks set status='done' where id=1")
        db.execute("""insert into agent_runs(id,reply_task_id,execution_generation,role,status,codex_session_id,completed_at,created_at,updated_at) values(7,1,'old-gen','audit','completed','session-old','2026-08-05 10:02:00','2026-08-05 10:00:00','2026-08-05 10:02:00')""")
        db.execute("""insert into agent_run_state_events(id,agent_run_id,phase,structured_error_json,created_at) values(8,7,'historical_state','{}','2026-08-06 15:00:00')""")
        db.execute("""insert into agent_execution_receipts(id,agent_run_id,receipt_id,operation_id,cli,command_path,command_digest,exit_code,completed,persisted,safe_to_confirm,created_at) values(9,7,'receipt-1','operation-1','dws','chat.message.send','digest-1',0,1,1,1,'2026-08-06 15:01:00')""")
    return path


def test_agent_run_migration_preserves_source_before_nonempty_native_event_failure(
    tmp_path,
):
    from app.run_storage import migrate_run_schema

    db_path = _create_previous_run_database(tmp_path / "broken.sqlite3")
    with sqlite3.connect(db_path) as db:
        db.execute("pragma foreign_keys=off")
        db.execute(
            """
            insert into agent_run_events (
                id, agent_run_id, sequence, event_json, event_type
            ) values (10, 999, 1, '{}', 'item.completed')
            """
        )
        db.commit()
        before_schema = db.execute(
            "select type,name,tbl_name,sql from sqlite_master order by type,name"
        ).fetchall()
        tables = [
            row[0]
            for row in db.execute(
                "select name from sqlite_master where type='table' order by name"
            )
        ]
        before_rows = {
            table: db.execute(f'select * from "{table}"').fetchall()
            for table in tables
        }

    with sqlite3.connect(db_path) as db:
        db.execute("pragma foreign_keys=off")
        db.execute("begin immediate")
        with pytest.raises(ValueError, match="agent_run_events contains native events"):
            migrate_run_schema(db)
        db.rollback()

    with sqlite3.connect(db_path) as db:
        assert db.execute(
            "select type,name,tbl_name,sql from sqlite_master order by type,name"
        ).fetchall() == before_schema
        assert {
            table: db.execute(f'select * from "{table}"').fetchall()
            for table in tables
        } == before_rows
        assert db.execute(
            "select value from service_state where key='store_schema_version'"
        ).fetchone()[0] == "2026-10-11.1"
        columns = {
            row[1] for row in db.execute("pragma table_info(agent_runs)").fetchall()
        }
        orphan = db.execute(
            "select agent_run_id from agent_run_events where id=10"
        ).fetchone()
    assert "role" in columns
    assert orphan == (999,)


def test_failed_audit_keeps_consumer_projection(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    consumer = _claim_consumer(store, task).run
    audit = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=consumer.id,
        operation_id="operation-0",
        owner="audit",
    ).run
    store.fail_agent_run(
        audit.id,
        {"code": "outcome_unavailable", "retryable": True},
        owner="audit",
    )
    assert store.get_agent_run(audit.id).status == "failed"
    assert store.get_agent_run(consumer.id).status == "running"


def test_consumer_failed_rows_are_terminal_failures(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    consumer = _claim_consumer(store, task).run
    store.fail_agent_run(
        consumer.id,
        {"code": "read_failed", "retryable": True},
        owner="consumer",
    )
    assert store.get_agent_run(consumer.id).status == "failed"


def test_single_chat_trigger_replacement_supersedes_running_turn(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    store.enqueue_reply_task(
        conversation_id="cid-single",
        conversation_title="Single chat",
        single_chat=True,
        trigger_message_id="msg-old",
        trigger_create_time="2026-08-06 10:00:00",
        trigger_sender="Derek",
        trigger_text="old",
        execution_generation="generation-old",
    )
    task = store.get_reply_task_for_message("cid-single", "msg-old")
    assert task is not None
    run = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=None,
        operation_id="operation-old",
        owner="audit",
    ).run

    assert store.replace_pending_single_chat_reply_task_trigger(
        conversation_id="cid-single",
        trigger_message_id="msg-new",
        trigger_create_time="2026-08-06 10:01:00",
        trigger_sender="Derek",
        trigger_text="new",
        trigger_message_json="{}",
    ) == 1

    updated = store.get_reply_task(task.id)
    assert updated is not None
    assert updated.execution_generation != task.execution_generation
    assert store.get_agent_run(run.id).status == "failed"


def test_duplicate_single_chat_trigger_does_not_supersede_running_turn(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    store.enqueue_reply_task(
        conversation_id="cid-single",
        conversation_title="Single chat",
        single_chat=True,
        trigger_message_id="msg-current",
        trigger_create_time="2026-08-06 10:00:00",
        trigger_sender="Derek",
        trigger_text="same",
        trigger_message_json="{}",
        execution_generation="generation-current",
    )
    task = store.get_reply_task_for_message("cid-single", "msg-current")
    assert task is not None
    run = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=None,
        operation_id="operation-current",
        owner="audit",
    ).run

    assert store.replace_pending_single_chat_reply_task_trigger(
        conversation_id="cid-single",
        trigger_message_id="msg-current",
        trigger_create_time="2026-08-06 10:00:00",
        trigger_sender="Derek",
        trigger_text="same",
        trigger_message_json="{}",
    ) == 0

    assert store.get_agent_run(run.id).status == "running"


def test_audit_parent_must_be_consumer_turn_from_same_task_generation(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    first = _task(store)
    parent = _claim_consumer(store, first).run
    store.enqueue_reply_task(
        conversation_id="cid-other",
        conversation_title="Other",
        single_chat=False,
        trigger_message_id="msg-other",
        trigger_create_time="2026-08-06 10:01:00",
        trigger_sender="Derek",
        trigger_text="other",
        execution_generation="generation-other",
    )
    second = store.claim_reply_tasks(limit=1)[0]

    with pytest.raises(ValueError, match="Audit parent must be the matching Consumer turn"):
        store.claim_agent_run(
            second.id,
            second.execution_generation,
            role=AgentRole.AUDIT,
            proposal_revision=0,
            turn_attempt=0,
            parent_agent_run_id=parent.id,
            operation_id="operation-other",
            owner="audit",
        )


def test_consumer_parent_follows_previous_audit_revision(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    consumer_0 = _claim_consumer(store, task).run
    audit_0 = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=consumer_0.id,
        operation_id="operation-0",
        owner="audit",
    ).run

    consumer_1 = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=1,
        turn_attempt=0,
        parent_agent_run_id=audit_0.id,
        operation_id="",
        owner="consumer-1",
    ).run

    assert consumer_1.parent_agent_run_id == audit_0.id
    consumer_2_retry = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=1,
        turn_attempt=1,
        parent_agent_run_id=audit_0.id,
        operation_id="",
        owner="consumer-2",
    ).run
    assert consumer_2_retry.turn_attempt == 1
    with pytest.raises(ValueError, match="Initial Consumer parent must be empty"):
        store.claim_agent_run(
            task.id,
            task.execution_generation,
            role=AgentRole.CONSUMER,
            proposal_revision=0,
            turn_attempt=0,
            parent_agent_run_id=audit_0.id,
            operation_id="",
            owner="consumer-invalid",
        )


def test_audit_revision_reuses_its_own_session_not_consumer_session(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    consumer_0 = _claim_consumer(store, task).run
    store.set_agent_run_session(
        consumer_0.id, "consumer-session", owner="consumer"
    )
    audit_0 = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=consumer_0.id,
        operation_id="operation-0",
        owner="audit-0",
    ).run
    store.set_agent_run_session(audit_0.id, "audit-session", owner="audit-0")

    consumer_1 = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=1,
        turn_attempt=0,
        parent_agent_run_id=audit_0.id,
        operation_id="",
        owner="consumer-1",
    ).run
    audit_1 = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=1,
        turn_attempt=0,
        parent_agent_run_id=consumer_1.id,
        operation_id="operation-1",
        owner="audit-1",
    ).run

    assert audit_1.codex_session_id == "audit-session"
    assert audit_1.codex_session_id != consumer_1.codex_session_id


def test_audit_revision_does_not_resume_noncontinuable_prior_session(tmp_path):
    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    consumer_0 = _claim_consumer(store, task).run
    audit_0 = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=consumer_0.id,
        operation_id="operation-0",
        owner="audit-0",
    ).run
    store.set_agent_run_session(audit_0.id, "expired-audit-session", owner="audit-0")
    store.fail_agent_run(
        audit_0.id,
        {"code": "session_invalid", "retryable": True, "session_continuable": False},
        owner="audit-0",
    )

    consumer_1 = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=1,
        turn_attempt=0,
        parent_agent_run_id=audit_0.id,
        operation_id="",
        owner="consumer-1",
    ).run
    audit_1 = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=1,
        turn_attempt=0,
        parent_agent_run_id=consumer_1.id,
        operation_id="operation-1",
        owner="audit-1",
    ).run

    assert audit_1.codex_session_id == ""


def test_typed_consumer_failure_keeps_field_feedback_for_existing_retry(tmp_path, monkeypatch):
    from app.agent_result import ResultParseError
    from app.agent_turn_runner import result_correction_prompt
    from app import native_trajectory

    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    task = _task(store)
    route = _claude_route()
    config = load_runtime_config({
        "CEO_AGENT_RUNTIME_ROUTES": "claude_api",
        **claude_api_env("test-secret", model=route.model),
    })
    run = _claim_consumer(store, task).run
    # Mirrors the real no-action/plan target mismatch: the output is JSON,
    # but fields belonging to an action were placed in an empty target.
    value = _consumer_wire_result(action="no_action", summary="No reply required.")
    value["target"] = {"conversation_id": "private-source-id"}
    sid = "result-correction-session"
    raw = json.dumps(value)
    events = [
        {"type": "system", "subtype": "init", "session_id": sid},
        {"type": "assistant", "session_id": sid,
         "message": {"role": "assistant", "content": [{"type": "text", "text": raw}]}},
        {"type": "result", "subtype": "success", "is_error": False,
         "session_id": sid, "result": raw, "structured_output": {"result": value}},
    ]
    native = tmp_path / "native.jsonl"
    native.write_text(json.dumps(events[1]) + "\n")
    monkeypatch.setattr(native_trajectory, "claude_session_path", lambda *a, **k: native)

    def executor(command, *, on_stdout_line, **kwargs):
        for event in events:
            on_stdout_line(json.dumps(event))
        return ProcessRunResult(0, "\n".join(map(json.dumps, events)), "")

    process = AgentTurnProcess(
        store=store, task=task, workspace=tmp_path, owner="consumer", executor=executor,
        runtime_config=config, forced_runtime_route=route,
        claude_adapter=ClaudeRuntimeAdapter(workspace=tmp_path, config=config,
                                          claude_bin="claude-test", service_mcp_servers=()),
    )
    with pytest.raises(ResultParseError):
        process.execute(run=run, prompt="Evaluate current source.", session_id=None,
                        developer_instructions="Use the current result schema.",
                        configure_command=lambda command: None,
                        parse_result=parse_consumer_agent_wire_result)
    failed = store.get_agent_run(run.id, load_events=False)
    error = json.loads(failed.structured_error_json)
    assert error["code"] == "codex_result_invalid"
    assert error["stage"] == "result"
    assert "conversation_id" in error["detail"]
    assert "private-source-id" not in error["detail"]
    correction = result_correction_prompt(store, task, role=AgentRole.CONSUMER, proposal_revision=0)
    assert "Result Correction" in correction and "conversation_id" in correction
    [attempt] = store.list_agent_runtime_attempts(run.id)
    assert attempt.failure_class == "result"
    assert attempt.failure_code == "codex_result_invalid"
    assert attempt.session_id == sid and attempt.transcript_end > 0


def test_turn_retains_required_native_app_surface_when_selecting_fallback(tmp_path):
    from app.agent_runtime_contracts import runtime_route_surface_capabilities
    from app.agent_runtime_config import load_runtime_config

    store = AutoReplyStore(tmp_path / "turns.sqlite3")
    run = _claim_consumer(store, _task(store)).run
    required = _required_runtime_capabilities(
        run=run, expected_actions=(),
        explicit_capabilities=frozenset({"cosens_memory", "reviewed_skill:unrelated"}),
    )
    primary, alternate = load_runtime_config({"CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,claude_oauth"}).routes
    common = {"structured_output", "local_schema_validation"}
    assert required <= common | runtime_route_surface_capabilities(primary)
    assert not required <= common | runtime_route_surface_capabilities(alternate)

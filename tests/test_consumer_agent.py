from tests.support.native_run_rows import find_run_for_turn
from app.action_storage import (
    NATIVE_CANDIDATE_ACTION_ATTEMPT_SQL,
    NATIVE_EXTERNAL_ACTION_RESULT_SQL,
    SENT_REPLY_SQL,
)
import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

import app.consumer_agent as consumer_agent
from app.agent_context import (
    _CONSUMER_AGENT_RULES,
    AgentContextMessage,
    AgentTaskContext,
    AuditTurnContext,
    MaterialReference,
)
from app.agent_cron.commands import (
    ServiceCommandConsumerContext,
    ServiceCommandSkillMaterial,
)
from app.agent_contracts import AuditAgentResult, AuditFeedback, ConsumerAgentResult, ConsumerProposal
from app.agent_result import ResultParseError
from app.agent_wire_contracts import (
    ConsumerAgentWireResult,
    claude_consumer_output_schema,
    consumer_wire_model,
    parse_consumer_agent_wire_result,
)
from app.native_agent_output import native_output_schema_path
from app.prompt_composition import CONSUMER_OUTBOUND_INSTRUCTION, render_prompt_sections
from app.agent_runtime_config import load_runtime_config
from app.agent_runtime_contracts import RuntimeCapabilitySnapshot
from app.agent_runtime_router import AgentRuntimeRouter
from app.agent_turn_runner import RuntimeRouteUnavailableError
from app.codex_runtime_adapter import CodexRuntimeAdapter
from app.claude_runtime_adapter import ClaudeRuntimeAdapter
from app.consumer_agent import (
    CONSUMER_BASE_RUNTIME_CAPABILITIES,
    CONSUMER_DYNAMIC_SKILL_BODY,
    ConsumerAgentRunner,
    TASK_STORAGE_INSTRUCTIONS,
    audit_developer_instructions,
    consumer_developer_sections,
    consumer_developer_sections_by_runtime,
    consumer_developer_instructions,
    consumer_wire_contract_hash,
    _consumer_source_context_fingerprint,
    _consumer_revision_prompt,
    _consumer_revision_context_reusable,
)
from app.developer_prompt import DeveloperPromptTemplateError
from app.outbound_postfix import PreparedOutboundMessage
from app.service_message_sender import ServiceMessageSender, agent_message_delivery_key
from app.process_runner import ProcessRunResult
from app.store import (
    AgentRole,
    AutoReplyStore,
    NATIVE_AGENT_RUN_SQL,
    NATIVE_CANDIDATE_EXECUTION_SQL,
)
from tests.runtime_route_env import claude_api_env, codex_api_env, set_env
from tests.support.native_protocol import install_protocol_native_trajectories
from tests.support.native_consumer_output_fixture import native_consumer_stream_for_command
from app.codex_runner import output_schema_instructions


@pytest.fixture(autouse=True)
def native_executor_records(tmp_path, monkeypatch):
    install_protocol_native_trajectories(
        tmp_path, monkeypatch, CapturingExecutor, allow_nonprotocol_output=True,
    )
    from app import task_artifacts

    monkeypatch.setattr(task_artifacts, "TASK_ARTIFACT_ROOT", tmp_path / "task-artifacts")
    monkeypatch.setattr("app.config.workspace_path", lambda: tmp_path / "workspace")


def test_consumer_source_fingerprint_binds_task_sources_contract_and_images():
    base = {
        "task_id": 7,
        "execution_generation": "generation-a",
        "contract_hash": "contract-a",
        "developer_instructions": "developer-v1",
        "stable_task_prompt": "source facts",
        "image_sources": ("image-a:sha256-a",),
    }
    original = _consumer_source_context_fingerprint(**base)

    assert _consumer_source_context_fingerprint(**base) == original
    for field, value in (
        ("task_id", 8),
        ("execution_generation", "generation-b"),
        ("contract_hash", "contract-b"),
        ("developer_instructions", "developer-v2"),
        ("stable_task_prompt", "changed source facts"),
        ("image_sources", ("image-a:sha256-b",)),
    ):
        changed = {**base, field: value}
        assert _consumer_source_context_fingerprint(**changed) != original


def test_consumer_revision_prompt_keeps_feedback_time_and_replacement_contract():
    feedback = AuditFeedback(
        rule="source accuracy",
        observation="The date is unsupported.",
        requested_revision="Remove the unsupported date and return a complete candidate.",
    )

    prompt = _consumer_revision_prompt(
        feedback,
        proposal_revision=1,
        continuation="Keep the source boundary explicit.",
        context_marker="consumer-source-context-sha256:abc123",
        current_time="2026-10-17 09:05 -0700",
    )

    assert "The date is unsupported." in prompt
    assert "complete replacement Consumer candidate" in prompt
    assert "2026-10-17 09:05 -0700" in prompt
    assert "Keep the source boundary explicit." in prompt
    assert "<!-- consumer-source-context-sha256:abc123 -->" in prompt
    assert "source facts" not in prompt


def test_consumer_revision_context_reuse_requires_matching_audit_chain(
    monkeypatch,
):
    from pathlib import Path
    from types import SimpleNamespace

    feedback = AuditFeedback(
        rule="source accuracy",
        observation="Keep the source boundary explicit.",
        requested_revision="Return a complete corrected candidate.",
    )
    audit_result = AuditAgentResult.model_validate({
        "outcome": "return",
        "summary": "Revise the source boundary.",
        "proposal_revision": 0,
        "candidate_digest": "a" * 64,
        "evidence_refs": [],
        "feedback": feedback.model_dump(mode="json"),
        "error": {"code": "", "retryable": False, "authorization_required": False},
        "risk": "low",
        "confidence": 1.0,
        "rule_coverage": 1.0,
        "information_completeness": 1.0,
    })
    prior = SimpleNamespace(
        id=20, role=AgentRole.CONSUMER, status="completed", reply_task_id=7,
        execution_generation="generation-a", proposal_revision=0,
        codex_session_id="session-a",
    )
    audit = SimpleNamespace(
        id=21, role=AgentRole.AUDIT, status="completed", reply_task_id=7,
        execution_generation="generation-a", proposal_revision=0,
        parent_agent_run_id=prior.id, adopted_result_json=audit_result.model_dump_json(),
    )
    attempt = SimpleNamespace(
        status="completed", runtime_kind="codex_cli", session_id="session-a",
        transcript_start=2, transcript_end=8,
    )

    class Store:
        def get_agent_run(self, run_id, *, load_events):
            assert load_events is False
            return {audit.id: audit, prior.id: prior}.get(run_id)

        def list_agent_runtime_attempts(self, run_id):
            assert run_id == prior.id
            return [attempt]

        def list_agent_runs_for_task_generation(self, *_args, **_kwargs):
            return [prior]

    expected_codex_home = Path("/configured/codex-home")
    count_calls = []
    monkeypatch.setattr(consumer_agent, "_codex_home", lambda: expected_codex_home)
    monkeypatch.setattr(
        consumer_agent,
        "count_codex_session_lines",
        lambda _session_id, **kwargs: count_calls.append(kwargs) or 8,
    )
    marker_calls = []
    monkeypatch.setattr(
        consumer_agent,
        "codex_session_has_final_user_marker_without_compaction",
        lambda *args, **kwargs: marker_calls.append((args, kwargs)) or True,
    )

    assert _consumer_revision_context_reusable(
        Store(),
        SimpleNamespace(id=7, execution_generation="generation-a"),
        proposal_revision=1,
        session_id="session-a",
        fingerprint="b" * 64,
        parent_agent_run_id=audit.id,
        feedback=feedback,
    )
    assert marker_calls[0][0][1] == "consumer-source-context-sha256:" + "b" * 64
    assert count_calls == [{"codex_home": expected_codex_home}]
    assert marker_calls[0][1]["codex_home"] == expected_codex_home


@pytest.mark.parametrize(
    ("session_lines", "marker_valid"),
    [(9, True), (8, False)],
)
def test_consumer_revision_context_reuse_fails_closed_on_grown_or_compacted_session(
    monkeypatch, session_lines, marker_valid
):
    from types import SimpleNamespace

    feedback = AuditFeedback(
        rule="source accuracy", observation="Keep the boundary.",
        requested_revision="Return a complete candidate.",
    )
    audit_result = AuditAgentResult.model_validate({
        "outcome": "return", "summary": "Revise.", "proposal_revision": 0,
        "candidate_digest": "a" * 64, "evidence_refs": [],
        "feedback": feedback.model_dump(mode="json"),
        "error": {"code": "", "retryable": False, "authorization_required": False},
        "risk": "low", "confidence": 1.0, "rule_coverage": 1.0,
        "information_completeness": 1.0,
    })
    prior = SimpleNamespace(
        id=20, role=AgentRole.CONSUMER, status="completed", reply_task_id=7,
        execution_generation="generation-a", proposal_revision=0,
        codex_session_id="session-a",
    )
    audit = SimpleNamespace(
        id=21, role=AgentRole.AUDIT, status="completed", reply_task_id=7,
        execution_generation="generation-a", proposal_revision=0,
        parent_agent_run_id=prior.id, adopted_result_json=audit_result.model_dump_json(),
    )
    attempt = SimpleNamespace(
        status="completed", runtime_kind="codex_cli", session_id="session-a",
        transcript_start=2, transcript_end=8,
    )

    class Store:
        def get_agent_run(self, run_id, *, load_events):
            return {audit.id: audit, prior.id: prior}.get(run_id)

        def list_agent_runtime_attempts(self, _run_id):
            return [attempt]

        def list_agent_runs_for_task_generation(self, *_args, **_kwargs):
            return [prior]

    monkeypatch.setattr(
        consumer_agent,
        "count_codex_session_lines",
        lambda _session_id, **_kwargs: session_lines,
    )
    monkeypatch.setattr(
        consumer_agent,
        "codex_session_has_final_user_marker_without_compaction",
        lambda *_args, **_kwargs: marker_valid,
    )

    assert not _consumer_revision_context_reusable(
        Store(),
        SimpleNamespace(id=7, execution_generation="generation-a"),
        proposal_revision=1,
        session_id="session-a",
        fingerprint="b" * 64,
        parent_agent_run_id=audit.id,
        feedback=feedback,
    )


def test_consumer_records_specific_missing_agent_cli_receipt(
    store, task, context
):
    argv = ["dws", "chat", "message", "list", "--conversation-id", "cid-1"]
    item = {
        "type": "mcp_tool_call",
        "id": "missing-receipt",
        "server": "agent_cli",
        "tool": "execute_reviewed_read",
        "arguments": {"argv": argv},
    }
    stream = "\n".join(
        (
            json.dumps({"type": "item.started", "item": item}),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {**item, "status": "completed", "result": {}},
                }
            ),
        )
    )

    with pytest.raises(ResultParseError, match="no valid typed result"):
        ConsumerAgentRunner(
            store=store,
            workspace=Path("/workspace"),
            executor=CapturingExecutor(stream),
        ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    [run] = store.list_agent_runs_for_task_generation(task.id, task.execution_generation)
    assert json.loads(run.structured_error_json)["code"] == "codex_result_missing"


def test_consumer_records_agent_cli_tool_error_instead_of_missing_receipt(
    store, task, context
):
    argv = ["dws", "schema", "--compact", "--format", "json"]
    item = {
        "type": "mcp_tool_call",
        "id": "rejected-command",
        "server": "agent_cli",
        "tool": "execute_reviewed_read",
        "arguments": {"argv": argv},
    }
    tool_error = "Error executing tool execute_reviewed_read: agent_cli_command_unreviewed"
    stream = "\n".join(
        (
            json.dumps({"type": "item.started", "item": item}),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        **item,
                        "status": "completed",
                        "result": "Wall time: 0.01 seconds\nOutput:\n"
                        + json.dumps([{"type": "text", "text": tool_error}]),
                    },
                }
            ),
            _result_jsonl(),
        )
    )

    result = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=CapturingExecutor(stream),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    [run] = store.list_agent_runs_for_task_generation(task.id, task.execution_generation)
    assert result.result.outcome == "no_action"
    assert run.structured_error_json == ""
    assert any(
        event.get("item", {}).get("tool") == "execute_reviewed_read"
        for event in run.tool_events
    )


def test_consumer_can_continue_after_rejected_read_command(store, task, context):
    item = {
        "type": "mcp_tool_call",
        "id": "rejected-read",
        "server": "agent_cli",
        "tool": "execute_reviewed_read",
        "arguments": {"argv": ["dws", "chat", "+messages-send-status"]},
    }
    tool_error = "Error executing tool execute_reviewed_read: agent_cli_command_invalid"
    stream = "\n".join(
        (
            json.dumps({"type": "item.started", "item": item}),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        **item,
                        "status": "completed",
                        "result": "Wall time: 0.01 seconds\nOutput:\n"
                        + json.dumps([{"type": "text", "text": tool_error}]),
                    },
                }
            ),
            _result_jsonl(),
        )
    )

    result = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=CapturingExecutor(stream),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert result.result.outcome == "no_action"
    [run] = store.list_agent_runs_for_task_generation(task.id, task.execution_generation)
    assert run.structured_error_json == ""
    assert any(
        event.get("item", {}).get("tool") == "execute_reviewed_read"
        for event in run.tool_events
    )


class CapturingExecutor:
    def __init__(self, stdout: str) -> None:
        self.stdout = stdout
        self.commands: list[list[str]] = []
        self.prompts: list[str] = []

    def __call__(self, command, *, on_stdout_line, **kwargs):
        self.prompts.append(str(kwargs["prompt"]))
        self.commands.append(command)
        stdout = native_consumer_stream_for_command(self.stdout, command)
        for line in stdout.splitlines():
            on_stdout_line(line)
        return ProcessRunResult(0, stdout, "")


def test_consumer_and_audit_receive_durable_memory_and_temporary_work_rules():
    from app.prompt_composition import PromptConfiguration

    rule = "Never store temporary work in memory or its subfolders."
    temporary_workspace = "Use the task-bound /tmp workspace for temporary files"
    configuration = PromptConfiguration("", "", "{{task_context}}", "")
    consumer = " ".join(
        consumer_developer_instructions(prompt_configuration=configuration).split()
    )
    audit = " ".join(audit_developer_instructions(
        "Verify supported facts.", prompt_configuration=configuration
    ).split())

    for instructions in (consumer, audit):
        assert rule in instructions
        assert temporary_workspace in instructions
        assert "in its existing matching subject folder" in instructions
        assert "one authoritative original plus concise conclusions or evidence" in instructions


def test_consumer_uses_scheduled_prompt_and_targeted_skill_protocol(
    store, task, context
):
    scheduled_context = replace(
        context,
        consumer_prompt="SCHEDULED CONSUMER PROMPT",
        skill_protocol_override="TARGETED SKILL PROTOCOL",
    )
    executor = CapturingExecutor(_result_jsonl())

    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
    ).run(
        task,
        scheduled_context,
        proposal_revision=0,
        parent_agent_run_id=None,
    )

    assert "SCHEDULED CONSUMER PROMPT" in executor.prompts[0]
    command_text = "\n".join(executor.commands[0])
    setting = next(value for value in executor.commands[0] if value.startswith("developer_instructions="))
    developer = json.loads(setting.split("=", 1)[1])
    assert "## Runtime Invariants" in developer
    assert "Consumer Agent A gathers facts and proposes a typed candidate" in developer
    assert "Audit Agent B reads and reviews the whole candidate" in developer
    assert "system code executes the exact persisted approved action plan" in developer
    assert "Consumer Agent A gathers facts and proposes a typed candidate" not in executor.prompts[0]
    assert (developer + executor.prompts[0]).count(_CONSUMER_AGENT_RULES) == 1
    assert "TARGETED SKILL PROTOCOL" in executor.prompts[0]
    assert "TARGETED SKILL PROTOCOL" not in command_text
    assert "Installed Business Skills" not in command_text
    [saved] = store.list_agent_runs_for_task_generation(
        task.id, task.execution_generation
    )
    snapshot = next(
        event for event in _prompt_observations(store, saved.id) if event.get("type") == "runtime.prompt"
    )
    assert snapshot["invocation_facts"]["skill_names"] == []


def test_consumer_without_selected_skill_uses_active_discovery(store, task, context):
    executor = CapturingExecutor(_result_jsonl())
    discovery_context = replace(
        context,
        skill_protocol_override="",
        skill_protocol_source="generated_discovery",
    )

    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
    ).run(
        task,
        discovery_context,
        proposal_revision=0,
        parent_agent_run_id=None,
    )

    assert "agent_cli.read_skill()" in executor.prompts[0]
    [saved] = store.list_agent_runs_for_task_generation(
        task.id, task.execution_generation
    )
    snapshot = next(
        event for event in _prompt_observations(store, saved.id) if event.get("type") == "runtime.prompt"
    )
    assert snapshot["invocation_facts"]["skill_names"] == []


@pytest.mark.parametrize(
    ("protocol_source", "protocol_present", "fact_source"),
    (
        ("generated_discovery", False, "frozen_task_skills"),
        ("explicit_custom", True, "explicit_custom"),
    ),
)
def test_resumed_consumer_turn_uses_current_selected_frozen_skill_entry(
    store, task, context, protocol_source, protocol_present, fact_source
):
    import hashlib
    selected_context = replace(
        context,
        skill_names=("ceo-document-review",),
        skill_protocol_override="OLD SELECTED PROTOCOL MUST NOT BE PRELOADED",
        skill_protocol_source=protocol_source,
    )
    selected_task = task.model_copy(update={
        "trigger_message_json": json.dumps({
            "raw_payload": {
                "scheduled_consumer": ServiceCommandConsumerContext(
                    scheduled_task_id=11,
                    scheduled_task_run_id=29,
                    prompt="Review the selected document.",
                    skill_names=("ceo-document-review",),
                    skill_protocol="Read the selected frozen Skill.",
                    skill_protocol_source=protocol_source,
                    skill_materials=(ServiceCommandSkillMaterial(
                        name="ceo-document-review", content="FROZEN BODY"
                    ),),
                ).to_payload()
            }
        })
    })
    _seed_consumer_session(store, selected_task, selected_context, "session-selected")
    executor = CapturingExecutor(_result_jsonl(session="session-selected"))

    result = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
        codex_session_exists=lambda _: True,
    ).run(selected_task, selected_context, proposal_revision=0, parent_agent_run_id=None)

    assert executor.commands[0][3:5] == ["exec", "resume"]
    assert "ceo-document-review" in executor.prompts[0]
    assert "agent_cli.read_task_skill(name)" in executor.prompts[0]
    assert executor.prompts[0].count(hashlib.sha256(b"FROZEN BODY").hexdigest()) == 1
    assert "FROZEN BODY" not in executor.prompts[0]
    assert (
        "OLD SELECTED PROTOCOL MUST NOT BE PRELOADED" in executor.prompts[0]
    ) is protocol_present
    saved = store.get_agent_run(result.run_id)
    snapshot = next(
        event for event in _prompt_observations(store, saved.id) if event.get("type") == "runtime.prompt"
    )
    assert snapshot["invocation_facts"]["skill_protocol"] == (
        "OLD SELECTED PROTOCOL MUST NOT BE PRELOADED" if protocol_present else ""
    )
    assert snapshot["invocation_facts"]["skill_protocol_source"] == fact_source
    assert snapshot["invocation_facts"]["skill_names"] == ["ceo-document-review"]
    assert any(
        section["name"] == "任务 Skill 入口"
        for section in snapshot["sections"]
        if section["placement"] == "task"
    )


class FailingExecutor(CapturingExecutor):
    def __init__(self, stdout: str, *, stderr: str = "") -> None:
        super().__init__(stdout)
        self.stderr = stderr

    def __call__(self, command, *, on_stdout_line, **kwargs):
        converted = super().__call__(command, on_stdout_line=on_stdout_line, **kwargs)
        return ProcessRunResult(1, converted.stdout, self.stderr)


class SequencedRuntimeExecutor(CapturingExecutor):
    def __init__(self, *results: ProcessRunResult) -> None:
        super().__init__("")
        self.results = list(results)
        self.environments: list[dict[str, str]] = []

    def __call__(self, command, *, on_stdout_line, **kwargs):
        result = self.results.pop(0)
        self.stdout = result.stdout
        self.environments.append(dict(kwargs["env"]))
        converted = super().__call__(command, on_stdout_line=on_stdout_line, **kwargs)
        return replace(result, stdout=converted.stdout)


@pytest.mark.parametrize("started_session", [None, "new-session-before-capacity"])
def test_noncontinuable_api_session_is_not_restored_by_capacity_retry(store, task, context, started_session):
    prior = store.claim_agent_run(
        task.id, task.execution_generation, role=AgentRole.CONSUMER,
        proposal_revision=0, turn_attempt=0, parent_agent_run_id=None,
        operation_id="", owner="prior-consumer",
    ).run
    store.fail_agent_run(prior.id, {
        "code": "dependency_read_unavailable", "retryable": True,
        "session_continuable": False,
    }, owner="prior-consumer")
    store.upsert_conversation_runtime_session(
        task.conversation_id, "codex_api", "known-bad-api-session", "old-contract",
    )
    events = []
    if started_session:
        events.append(json.dumps({"type": "thread.started", "thread_id": started_session}))
    events.append(json.dumps({"type": "error", "message": "Selected model is at capacity. Please try a different model."}))
    recovered_session = started_session or "new-recovered-session"
    executor = SequencedRuntimeExecutor(
        ProcessRunResult(1, "\n".join(events), ""),
        ProcessRunResult(0, _result_jsonl(session=recovered_session), ""),
    )
    config, router, adapter = _consumer_runtime_dependencies(store, routes="codex_api")
    result = ConsumerAgentRunner(
        store=store, workspace=Path("/workspace"), executor=executor,
        runtime_config=config, runtime_router=router, codex_adapter=adapter,
        codex_session_exists=lambda _: True,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    attempts = store.list_agent_runtime_attempts(result.run_id)
    assert ["resume" in command for command in executor.commands] == [False, bool(started_session)]
    assert all(attempt.source_session_id != "known-bad-api-session" for attempt in attempts)
    assert attempts[-1].source_session_id == (started_session or "")


@pytest.mark.parametrize(
    ("parent_mode", "ambient_mode"),
    (("1", "0"), ("0", "1")),
)
def test_consumer_runtime_environment_overrides_ambient_send_mode(
    store, task, context, monkeypatch, parent_mode, ambient_mode
):
    monkeypatch.setenv("CEO_DRY_RUN", ambient_mode)
    monkeypatch.setenv("CEO_NOT_SEND_MESSAGE", ambient_mode)
    stream = _result_jsonl()
    executor = SequencedRuntimeExecutor(ProcessRunResult(0, stream, ""))

    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
        execution_environment={
            "CEO_DRY_RUN": parent_mode,
            "CEO_NOT_SEND_MESSAGE": parent_mode,
        },
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert len(executor.environments) == 1
    assert executor.environments[0]["CEO_DRY_RUN"] == parent_mode
    assert executor.environments[0]["CEO_NOT_SEND_MESSAGE"] == parent_mode


def _consumer_runtime_dependencies(
    store, workspace=Path("/workspace"), *, routes="codex_oauth,codex_api"
):
    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": routes,
            **codex_api_env("fallback-test-key"),
            **claude_api_env("test-claude-secret"),
        }
    )
    capabilities = frozenset(
        {
            "structured_output",
            "local_schema_validation",
            "reviewed_read_tools",
            "task_context",
            "channel:dingtalk",
            "mcp:agent_cli:reviewed_read",
            "native_cli:reviewed",
            "native_cli:dws",
            "mcp:memory_connector:read",
        }
    )
    snapshots = {
        route.name: RuntimeCapabilitySnapshot(
            route_name=route.name,
            capabilities=capabilities,
            healthy=True,
            checked_at="2026-08-20 00:00:00",
            expires_at="2099-08-20 00:00:00",
        )
        for route in config.routes
    }
    return (
        config,
        AgentRuntimeRouter(routes=config.routes, store=store, snapshots=snapshots),
        CodexRuntimeAdapter(workspace, config),
    )


def _wire_result(result: dict[str, object]) -> dict[str, object]:
    error = result["error"]
    assert isinstance(error, dict)
    return {
        "action": "plan" if result["outcome"] == "proposal" else result["outcome"],
        "reason": result["summary"], "target": {}, "evidence_refs": [],
        "summary": result["summary"],
        "payload": result["proposal"] if result["outcome"] == "proposal" else {},
        "decision_options": result.get("decision_options", []),
        "risk": result.get("risk", "low"),
        "confidence": result.get("confidence", 1.0),
        "rule_coverage": result.get("rule_coverage", 1.0),
        "information_completeness": result.get("information_completeness", 1.0),
        "error_code": error["code"],
        "error_retryable": error["retryable"],
        "error_authorization_required": error["authorization_required"],
    }


def test_consumer_composed_instructions_are_skill_first_and_schema_authoritative(
    context,
):
    audit_rules = "AUDIT-RULE-SENTINEL: verify supported facts."
    context_facts = context.render_business_context(
        current_time="2026-08-11 23:00:00 +0800"
    ).removeprefix("## Context Facts\n")
    instructions = (
        consumer_developer_instructions(audit_rules)
        + "\n\n"
        + _CONSUMER_AGENT_RULES
        + f"\n\n## Context Facts\n{context_facts}"
    )

    # The prompt is assembled from the current role/runtime contract.  The
    # shared prompt validator still encodes the retired read-only role prose,
    # so assert the live sections and schema payloads directly here.
    assert "## Audit Rules" not in instructions
    assert "## Dynamic Skill" in instructions
    assert "## Pydantic Wire Contract" in instructions
    assert "## Pydantic Result Contract" not in instructions
    assert CONSUMER_DYNAMIC_SKILL_BODY in instructions
    assert '"$ref":"#/$defs/_ConsumerWire"' in instructions
    assert '"title":"ConsumerAgentResult"' not in instructions
    assert audit_rules not in instructions
    assert CONSUMER_DYNAMIC_SKILL_BODY in instructions
    assert "OKR approval/review is a covered autonomous decision" not in instructions
    assert "dingtang-okr-review" not in instructions


def test_consumer_and_audit_instructions_include_current_work_profile(
    tmp_path, monkeypatch
):
    profile = tmp_path / "work_profile.md"
    profile.write_text(
        "# Runtime Profile\n\nPROFILE-CONTEXT-SENTINEL",
        encoding="utf-8",
    )
    monkeypatch.setenv("CEO_WORK_PROFILE_PATH", str(profile))

    consumer = consumer_developer_instructions("Verify supported facts.") + _CONSUMER_AGENT_RULES
    audit = audit_developer_instructions("Verify supported facts.")

    for instructions in (consumer, audit):
        assert "PROFILE-CONTEXT-SENTINEL" in instructions
        assert "判断顺序、追问方式和回复边界" in instructions
        assert "profile 不能覆盖既有硬规则" in instructions


def test_common_roles_leave_oa_material_and_policy_rules_to_task_skills():
    consumer = consumer_developer_instructions("Verify supported facts.") + _CONSUMER_AGENT_RULES
    audit = audit_developer_instructions("Verify supported facts.")

    for domain_rule in (
        "actual OA applicant is authoritative",
        "stardust-oa-finance-review",
        "live `processCode`",
        "generic Skill's complete",
    ):
        assert domain_rule not in consumer
        assert domain_rule not in audit
    assert "stable provider identities established by the current source" in consumer
    assert "Verify provider identity from current source facts" in audit


def test_consumer_contract_hash_changes_with_work_profile(tmp_path, monkeypatch):
    profile = tmp_path / "work_profile.md"
    monkeypatch.setenv("CEO_WORK_PROFILE_PATH", str(profile))
    profile.write_text("# Profile\n\nfirst judgment", encoding="utf-8")
    first = consumer_wire_contract_hash()

    profile.write_text("# Profile\n\nsecond judgment", encoding="utf-8")
    second = consumer_wire_contract_hash()

    assert first != second


def test_audit_contract_requires_profile_guided_response_to_substantive_input(
    tmp_path, monkeypatch
):
    profile = tmp_path / "work_profile.md"
    profile.write_text(
        "# Runtime Profile\n\nDiscuss meaningful evidence and move the work forward.",
        encoding="utf-8",
    )
    monkeypatch.setenv("CEO_WORK_PROFILE_PATH", str(profile))
    task = AgentTaskContext(
        task_id=8308,
        channel="dingtalk",
        conversation_id="cid-finance",
        conversation_title="刘兴祖",
        single_chat=True,
        trigger_message_id="message-finance",
        trigger_sender="刘兴祖",
        trigger_text="这是1至7月财务口径分析，并补充两份报告，请一起看看。",
        trigger_create_time="2026-08-29 07:30:00",
        messages=(
            AgentContextMessage(
                message_id="message-finance",
                sender="刘兴祖",
                text="这是1至7月财务口径分析，并补充两份报告，请一起看看。",
                create_time="2026-08-29 07:30:00",
            ),
        ),
        materials=(
            MaterialReference(
                kind="file",
                reference="report-one.xlsx",
                source_message_id="message-finance",
                read_commands=("read report-one.xlsx",),
            ),
            MaterialReference(
                kind="file",
                reference="report-two.pdf",
                source_message_id="message-finance",
                read_commands=("read report-two.pdf",),
            ),
        ),
        prior_receipts=(),
    )
    proposal = ConsumerProposal.model_validate(
        {
            "objective": "Acknowledge the materials.",
            "actions": [
                    {
                        "description": "Confirm receipt.",
                        "action_identity": "acknowledge-materials",
                        "capability": "agent_cli.dws",
                    "operation": "chat message send",
                    "target": {"open_dingtalk_id": "recipient-1"},
                    "payload": {
                        "argv": [
                            "dws",
                            "chat",
                            "message",
                            "send",
                            "--open-dingtalk-id",
                            "recipient-1",
                            "--text",
                            "收到，我看一下。",
                        ]
                    },
                }
            ],
            "sourced_facts": [],
            "authored_judgment": "Receipt only; no response to the analysis.",
        }
    )
    audit_context = AuditTurnContext(
        task=task,
        proposal_revision=0,
        operation_id="attempt-8308",
        candidate=ConsumerAgentResult.model_validate({
            "outcome": "proposal",
            "summary": "Receipt only.",
            "proposal": proposal.model_dump(mode="json"),
            "decision_options": [],
            "error": {"code": "", "retryable": False, "authorization_required": False},
            "risk": "low", "confidence": 1.0, "rule_coverage": 1.0,
            "information_completeness": 1.0,
        }),
        candidate_digest="a" * 64,
        audit_rules="Review reply completeness.",
    )

    composed = audit_developer_instructions(
        "Review reply completeness."
    ) + "\n\n" + audit_context.render()

    assert "1至7月财务口径分析" in composed
    assert "report-one.xlsx" in composed
    assert "收到，我看一下。" in composed
    assert "Discuss meaningful evidence and move the work forward." in composed
    normalized = " ".join(composed.split())
    assert "receipt alone does not complete a response to substantive input" in normalized
    assert "Return return or reject" in composed


def _result_jsonl(*, session: str = "session-a") -> str:
    result = {
        "outcome": "no_action",
        "summary": "Nothing to do.",
        "proposal": None,
        "error": {"code": "", "retryable": False, "authorization_required": False},
    }
    return "\n".join(
        (
            json.dumps({"type": "thread.started", "thread_id": session}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(_wire_result(result))}}),
        )
    )


@pytest.mark.parametrize("purpose", ["general", "oa"])
def test_consumer_codex_turn_uses_matching_native_schema_and_parser(
    store, task, context, purpose,
):
    if purpose == "oa":
        context = replace(context, required_proposal_action={"capability": "dingtalk-oa"})
    wire_model = consumer_wire_model(purpose)
    wire = wire_model.model_validate({
        "action": "no_action", "reason": "Already handled", "target": {},
        "payload": {}, "evidence_refs": [], "summary": "Already handled",
        "risk": "low", "confidence": 1.0, "rule_coverage": 1.0,
        "information_completeness": 1.0,
    }).model_dump(mode="json")
    stream = "\n".join((
        json.dumps({"type": "thread.started", "thread_id": f"native-{purpose}"}),
        json.dumps({"type": "item.completed", "item": {
            "type": "agent_message", "text": json.dumps(wire),
        }}),
    ))
    executor = CapturingExecutor(stream)

    result = ConsumerAgentRunner(
        store=store, workspace=Path("/workspace"), executor=executor,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    command = executor.commands[0]
    assert command[command.index("--output-schema") + 1] == str(
        native_output_schema_path("consumer", purpose=purpose)
    )
    assert result.result.outcome.value == "no_action"


@pytest.mark.parametrize(
    ("capability", "operation", "target", "payload", "field"),
    [
        ("dingtalk-oa", "revert_task", {
            "process_instance_id": "approval", "task_id": "task", "target_activity_id": "previous"
        }, {"revert_action": "REVERT_FOR_APPROVAL", "remark": "   "}, "payload.remark"),
        ("dingtalk-oa", "comment", {"process_instance_id": "approval"}, {}, "payload.content"),
        ("dingtalk-doc", "create_document", {"folder_id": "folder"}, {"content": "Body"}, "target.name"),
        ("dingtalk-doc", "create_doc_comment", {"node_id": "doc"}, {"content": True}, "payload.content"),
        ("dingtalk-chat", "add_message_emoji", {"conversation_id": "chat"}, {"emoji": "like"}, "target.message_id"),
        ("dingtalk-chat", "add_message_emoji", {"conversation_id": "chat", "message_id": "message"}, {}, "payload.emoji"),
        ("dingtalk-calendar", "respond_calendar_event", {"calendar_id": "calendar"}, {"response_status": "accepted"}, "target.event_id"),
        ("dingtalk-chat", "send_message", {"message_id": "source"}, {"content": "Reply"}, "target.conversation_id"),
    ],
)
def test_invalid_static_fields_are_rejected_before_audit_but_legacy_evidence_remains_readable(
    capability, operation, target, payload, field,
):
    action = {
        "description": "Work item",
        "action_identity": "static-contract-case",
        "capability": capability,
        "operation": operation,
        "target": target,
        "payload": payload,
    }
    # A previously admitted action may still be needed as evidence for a readback.
    assert consumer_agent.ProposedAction.model_validate(action).target == target
    wire = {
        "action": "plan",
        "reason": "Propose the requested action",
        "target": {},
        "payload": {"objective": "Handle task", "actions": [action], "sourced_facts": [], "authored_judgment": "Proceed"},
        "evidence_refs": [],
        "summary": "Handle task",
        "risk": "low",
        "confidence": 0.9,
        "rule_coverage": 0.9,
        "information_completeness": 0.9,
    }
    raw = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(wire)}})
    with pytest.raises(ResultParseError, match=field.replace(".", r"\.")):
        consumer_agent._parse_consumer_result(raw)


def test_consumer_rejects_unregistered_reviewed_action_before_audit():
    result = {
        "action": "plan",
        "reason": "Run the skill reader",
        "target": {},
        "payload": {
            "objective": "Read a skill",
            "actions": [{
                "description": "Run the skill reader",
                "action_identity": "read-skill",
                "capability": "codex-consumer-workspace",
                "operation": "run_script",
                "target": {"script": "read skill"},
                "payload": {},
                "effect": "none",
            }],
            "sourced_facts": [],
            "authored_judgment": "This is a local read.",
        },
        "evidence_refs": [],
        "summary": "Read the skill.",
        "risk": "low",
        "confidence": 0.9,
        "rule_coverage": 0.9,
        "information_completeness": 0.3,
    }
    raw = json.dumps({
        "type": "item.completed",
        "item": {"type": "agent_message", "text": json.dumps(result)},
    })

    with pytest.raises(ResultParseError, match="unregistered reviewed action: codex-consumer-workspace/run_script"):
        consumer_agent._parse_consumer_result(raw)


@pytest.mark.parametrize("summary", [
    "来源人在后续会话已发送参考文档；本轮没有发送，当前无需追加动作。",
    "本轮已发送通知。",
])
def test_consumer_summary_is_not_an_execution_receipt(store, task, context, summary):
    wire = _wire_result({
        "outcome": "no_action", "summary": summary, "proposal": None,
        "error": {"code": "", "retryable": False, "authorization_required": False},
    })
    stream = "\n".join((
        json.dumps({"type": "thread.started", "thread_id": "summary-boundary"}),
        json.dumps({"type": "item.completed", "item": {
            "type": "agent_message", "text": json.dumps(wire),
        }}),
    ))
    result = ConsumerAgentRunner(store=store, workspace=Path("/workspace"),
        executor=CapturingExecutor(stream)).run(
            task, context, proposal_revision=0, parent_agent_run_id=None,
        )
    assert result.result.outcome.value == "no_action"
    assert result.result.summary == summary
    assert store.get_reply_task(task.id).status == "processing"
    with store._connect() as db:
        for projection in (
            NATIVE_CANDIDATE_EXECUTION_SQL,
            NATIVE_CANDIDATE_ACTION_ATTEMPT_SQL,
            NATIVE_EXTERNAL_ACTION_RESULT_SQL,
            SENT_REPLY_SQL,
        ):
            assert db.execute(f"select count(*) from ({projection})").fetchone()[0] == 0
        # A Consumer summary is not an execution: no Action and no Action receipt exists.
        for table in ("actions", "action_receipts"):
            assert db.execute(f"select count(*) from {table}").fetchone()[0] == 0


def test_consumer_persists_native_mcp_reads_from_codex_session(
    store, task, context, tmp_path, monkeypatch
):
    session_id = "session-native-mcp"
    session_dir = tmp_path / "sessions" / "2026" / "08" / "20"
    session_dir.mkdir(parents=True)
    session_path = session_dir / f"rollout-{session_id}.jsonl"
    records = [
        {"type": "session_meta", "payload": {"id": session_id}},
        {
            "type": "event_msg",
            "payload": {"type": "turn_started", "turn_id": "turn-business"},
        },
        {
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "turn_id": "turn-business",
                "item": {
                    "type": "McpToolCall",
                    "id": "controlled-wrapper-1",
                    "server": "agent_cli",
                    "tool": "execute_reviewed_read",
                    "arguments": {"argv": ["unsupported", "read"]},
                    "status": "completed",
                    "result": {"content": [{"type": "text", "text": "ignored"}]},
                },
            },
        },
        {
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "turn_id": "turn-business",
                "item": {
                    "type": "McpToolCall",
                    "id": "xiaoqing-read-1",
                    "server": "xiaoqing_interview",
                    "tool": "search_candidates",
                    "arguments": {"query": "candidate"},
                    "status": "completed",
                    "result": {"content": [{"type": "text", "text": "found"}]},
                },
            },
        },
        {
            "type": "event_msg",
            "payload": {"type": "turn_started", "turn_id": "turn-hook"},
        },
        {
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "turn_id": "turn-hook",
                "item": {
                    "type": "McpToolCall",
                    "id": "hook-write-1",
                    "server": "memory_connector",
                    "tool": "memory_write",
                    "arguments": {"data": "hook"},
                    "status": "completed",
                    "result": {"content": [{"type": "text", "text": "stored"}]},
                },
            },
        },
    ]
    session_path.write_text(
        "\n".join(json.dumps(record) for record in records) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    stdout_events = _result_jsonl(session=session_id).splitlines()
    stdout_events.insert(1, json.dumps({"type": "turn.started"}))
    stdout_events.append(json.dumps({"type": "turn.completed"}))
    result = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=CapturingExecutor("\n".join(stdout_events)),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    run = store.get_agent_run(result.run_id)
    assert run is not None
    assert run.tool_events
    assert result.result.outcome.value == "no_action"


def _proposal_jsonl(
    payload: dict[str, object],
    *,
    capability: str = "dingtalk-chat",
    operation: str = "send_message",
    target: dict[str, object] | None = None,
) -> str:
    result = {
        "outcome": "proposal",
        "summary": "Prepared a candidate.",
        "proposal": {
            "objective": "Send result",
            "actions": [
                {
                    "description": "Send",
                    "action_identity": "send-result",
                    "capability": capability,
                    "operation": operation,
                    "target": target or {"conversation_id": "cid-agent"},
                    "payload": payload,
                }
            ],
            "sourced_facts": [],
            "authored_judgment": "",
        },
        "error": {"code": "", "retryable": False, "authorization_required": False},
    }
    return "\n".join(
        (
            json.dumps({"type": "thread.started", "thread_id": "session-a"}),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": json.dumps(_wire_result(result))},
                }
            ),
        )
    )


def test_consumer_instructions_include_the_runtime_proposal_schema():
    instructions = consumer_developer_instructions("Verify every supported fact.")

    assert "## Pydantic Wire Contract" in instructions
    assert '"$ref":"#/$defs/_ConsumerWire"' in instructions
    assert "## Pydantic Result Contract" not in instructions
    assert '"title":"ConsumerAgentResult"' not in instructions
    assert '"objective"' in instructions
    assert '"sourced_facts"' in instructions
    assert '"authored_judgment"' in instructions
    assert '"expected_verification"' not in instructions
    assert "proposal_json" not in instructions
    assert "decision_options_json" not in instructions
    assert '"proposal"' in instructions
    assert '"decision_options"' in instructions
    assert "error_code, error_retryable, error_authorization_required" in instructions
    assert "do not return a nested error object" in instructions


def test_consumer_and_audit_share_direct_external_delivery_boundary():
    instruction = "Consumer Agent A gathers facts and proposes a typed candidate"
    consumer = consumer_developer_instructions(runtime_context="", work_profile="")
    audit = audit_developer_instructions(
        "Verify the candidate.", runtime_context="", work_profile=""
    )

    assert consumer.count(CONSUMER_OUTBOUND_INSTRUCTION) == 1
    assert consumer.count(instruction) == 1
    assert "actions contacting or changing state for another person require Audit review" in audit
    assert "Consumer may propose them as typed actions but must not execute them through any tool" in audit
    assert "candidate prose alone is not a provider receipt" in audit
    assert "Honor draft-only instructions" in audit
    assert "Return or reject claims that such effects occurred outside the typed, Audit-reviewed path" in audit
    assert "Otherwise keep valid typed proposals eligible for review" in audit
    assert "only system code may execute approved plans" in audit


def test_consumer_capability_section_keeps_tool_contract_without_repeating_common_rules():
    sections = consumer_developer_sections(runtime_context="", work_profile="")
    capability = next(section.text for section in sections if section.name == "能力边界")
    common = next(section.text for section in sections if section.name == "共同工作原则")

    assert "Consumer 可做本轮普通文档" in common
    assert "只有当前系统任务已注册且要求 Audit 的动作" in common
    assert "Consumer 可做本轮普通文档" not in capability
    assert "只有当前系统任务已注册且要求 Audit 的动作" not in capability
    assert capability.count(TASK_STORAGE_INSTRUCTIONS) == 1
    assert "consumer_artifact_write" in capability
    assert "consumer_document_write" in capability
    assert "consumer_run_skill_script" in capability
    assert "mcp__agent_cli" in capability
    assert "dependency_read_unavailable" in capability
    assert "provider-risk refusal" in capability


def test_consumer_document_action_keeps_body_out_of_description():
    from app.action_contract_catalog import read_system_action_contract

    instructions = " ".join(consumer_developer_instructions().split())
    operation_contract = read_system_action_contract("dingtalk-doc", "create_document")["contract"]

    assert "dingtalk-doc" in instructions
    assert "Markdown `content`" in operation_contract
    assert "exact document name and Markdown readback" in operation_contract
    assert "originatorOpenDingTalkId" not in instructions


def test_consumer_prompt_schema_is_the_parser_schema():
    instructions = consumer_developer_instructions("Verify every supported fact.")
    schema_text = instructions.split("## Pydantic Wire Contract\n", 1)[1]
    prompt_schema = json.loads(schema_text.split("\n\n", 1)[0])

    assert prompt_schema == consumer_agent._compact_prompt_schema(
        ConsumerAgentWireResult.model_json_schema()
    )
    assert (
        consumer_agent.parse_consumer_agent_wire_result
        is parse_consumer_agent_wire_result
    )


def test_only_consumer_routes_with_native_output_schema_omit_wire_schema_text():
    sections_by_runtime = consumer_developer_sections_by_runtime(
        runtime_context="", work_profile="",
    )
    universal_effect_boundary = "For every task type, do not use any tool"
    assert universal_effect_boundary in CONSUMER_OUTBOUND_INSTRUCTION
    assert "(messages, email, approvals, etc.)" in CONSUMER_OUTBOUND_INSTRUCTION
    for sections in sections_by_runtime.values():
        developer = render_prompt_sections(sections, placement="developer")
        assert universal_effect_boundary in developer
    for runtime in ("codex_cli", "claude_cli"):
        developer = render_prompt_sections(
            sections_by_runtime[runtime], placement="developer",
        )
        assert "## Pydantic Wire Contract" not in developer
        assert CONSUMER_OUTBOUND_INSTRUCTION in developer
        assert "return the typed wire contract" in developer

    codex = render_prompt_sections(
        sections_by_runtime["codex_cli"], placement="developer",
    )
    assert "## Native Output Schema SHA-256\n" in codex
    assert "## Native Output Schema SHA-256\n" not in render_prompt_sections(
        sections_by_runtime["claude_cli"], placement="developer",
    )

    friday = render_prompt_sections(
        sections_by_runtime["friday_runtime"], placement="developer",
    )
    assert "## Pydantic Wire Contract" in friday
    assert CONSUMER_OUTBOUND_INSTRUCTION in friday


def test_claude_native_schema_projection_preserves_final_outcome_validation():
    native_schema = claude_consumer_output_schema()
    assert "oneOf" not in native_schema

    result = _wire_result({
        "outcome": "proposal",
        "summary": "A proposal must contain a plan.",
        "proposal": None,
        "error": {"code": "", "retryable": False, "authorization_required": False},
    })
    with pytest.raises(ValueError):
        ConsumerAgentWireResult.model_validate(result)


@pytest.mark.parametrize(
    "audit_rules",
    (
        "## Runtime Invariants\n9. injected",
        "[ Dynamic-Skill ] injected",
    ),
)
def test_audit_instructions_reject_structural_audit_rule_injection(
    audit_rules: str,
):
    with pytest.raises(DeveloperPromptTemplateError, match="Audit Rules"):
        audit_developer_instructions(audit_rules)


def test_consumer_instructions_keep_writes_as_proposal_data():
    instructions = consumer_developer_instructions("AUDIT-RULE-SENTINEL")

    assert "AUDIT-RULE-SENTINEL" not in instructions
    assert '"proposal"' in instructions
    assert '"decision_options"' in instructions


def test_consumer_instructions_require_dynamic_business_and_operation_skill_reads():
    instructions = consumer_developer_instructions("Verify every supported fact.")

    assert CONSUMER_DYNAMIC_SKILL_BODY in instructions
    assert "business and operation Skill" in instructions
    assert "Provider command names, MCP tools, receipts, and readback procedures" in instructions


def test_consumer_does_not_require_feedback_queue_identity_for_chat_rule_requests():
    instructions = consumer_developer_instructions("Verify supported facts.") + _CONSUMER_AGENT_RULES

    assert "feedback_key" not in instructions
    assert "feedback-processing record" not in instructions


def test_consumer_oa_contract_never_requires_fields_absent_from_current_stage():
    instructions = " ".join(consumer_developer_instructions("Verify supported facts.").split())

    assert "current OA form" not in instructions
    assert "dingtalk-oa-approval" not in instructions


def test_consumer_oa_finance_rule_card_keeps_material_and_policy_gaps_separate():
    from app.prompt_composition import PromptConfiguration

    configuration = PromptConfiguration("", "", "{{task_context}}", "")
    instructions = " ".join(
        (
            consumer_developer_instructions(
                "Verify supported facts.", prompt_configuration=configuration
            )
            + _CONSUMER_AGENT_RULES
        ).split()
    )

    assert "stardust-oa-finance-review" not in instructions
    assert "finance registry" not in instructions
    assert "Do not transfer a current-instance business decision to the principal" in instructions
    assert "Missing facts, even facts only the principal can provide" in instructions


def test_consumer_instructions_autonomously_resolve_low_consequence_choices():
    instructions = consumer_developer_instructions("Verify every supported fact.")

    assert '"decision_options"' in instructions
    assert "A low-consequence operating choice is autonomous" in instructions
    assert "Do not ask the principal merely because an equivalent default exists" in instructions


def test_consumer_instructions_require_reply_level_risk_controls_for_autonomous_actions():
    instructions = consumer_developer_instructions("Verify every supported fact.")

    assert "risk" in instructions
    assert "boundary" in instructions
    assert "risk, confidence, rule_coverage and information_completeness" in instructions
    assert "rule_coverage" in instructions
    assert "information_completeness" in instructions


def test_consumer_prompt_declares_common_quality_fields_and_priority(monkeypatch):
    defaults = Path(__file__).resolve().parents[1] / "app" / "defaults"
    monkeypatch.setenv("CEO_DEVELOPER_PROMPT_TEMPLATE_PATH", str(defaults / "developer_prompt.md"))
    monkeypatch.setenv("CEO_USER_PROMPT_TEMPLATE_PATH", str(defaults / "user_prompt.md"))
    instructions = " ".join(
        consumer_developer_instructions("Verify every supported fact.").split()
    )

    for field in ("risk", "confidence", "rule_coverage", "information_completeness"):
        assert field in instructions
    assert "apply this outcome gate in order" in instructions
    assert "information_completeness < 0.5 means ask one focused factual question in a normal proposal" in instructions
    assert "needs_human is allowed only when (risk is high and confidence < 0.5) or rule_coverage < 0.5" in instructions
    assert "otherwise do not return needs_human" in instructions
    assert "Technical/provider, authentication-route, schema, model-output and retry failures are failed" in instructions
    assert "complete plans for continuing this item under the selected reusable rule" in instructions
    assert "never with requested_input as a zero-option needs_human" in instructions
    assert "For direct business actions, plan, retry, no_action, and failed, decision_options must be empty" in instructions
    assert "requested_input, needs_human_reason, and decision_basis must be null" in instructions
    assert "never writes a reusable policy or edits a Skill itself" in instructions
    assert "user feedback may independently select one-time application and Skill update" in instructions
    assert "needs_human is valid only when risk is high" not in instructions
    assert "only risk and confidence" not in instructions
    assert "reusable rule choice for this task class" in instructions
    assert "dependency_read_unavailable" in instructions
    assert "successful read returns no match" in instructions


def test_consumer_instructions_leave_boundary_assessment_to_audit_model():
    instructions = consumer_developer_instructions("Verify every supported fact.")

    assert "Audit" in instructions
    assert "external_boundary` object" not in instructions


def test_consumer_instructions_allow_bounded_fact_finding_without_purchase_commitment():
    instructions = consumer_developer_instructions("Verify every supported fact.")

    assert "fact-finding" in instructions
    assert "makes no purchase" in instructions


def test_consumer_instructions_reserve_human_for_unsupported_skill_only():
    from app.prompt_composition import PromptConfiguration

    configuration = PromptConfiguration("", "", "{{task_context}}", "")
    instructions = " ".join(
        consumer_developer_instructions(
            "Verify every supported fact.", prompt_configuration=configuration
        ).split()
    )

    assert "Use the applicable application behavior, business Skills" in instructions
    assert "needs_human" in instructions
    assert "Do not transfer a current-instance business decision to the principal" in instructions
    assert "not by themselves a needs_human policy choice" in instructions


def test_consumer_instructions_use_reply_fallback_when_okr_write_is_unsupported():
    instructions = " ".join(
        consumer_developer_instructions("Verify every supported fact.").split()
    )

    assert "OKR record" not in instructions
    assert "dingtang-okr-review" not in instructions


def test_audit_instructions_accept_the_authorized_low_consequence_standard():
    instructions = audit_developer_instructions("Verify every supported fact.")

    assert "Provider command names, MCP tools, receipts, and readback procedures" in instructions


def test_audit_instructions_leave_covered_service_write_to_system_executor():
    instructions = " ".join(
        audit_developer_instructions("Verify every supported fact.").split()
    )

    assert "system code executes the exact persisted approved action plan" in instructions
    assert "without executing actions" in instructions
    assert "candidate_digest" in instructions


def test_audit_instructions_verify_dynamic_state_instead_of_requesting_tool_output():
    instructions = " ".join(
        audit_developer_instructions("Verify every supported fact.").split()
    )

    assert "verify that state itself" in instructions
    assert "must not ask Consumer to reproduce runtime tool output" in instructions
    assert "return failed" in instructions


def test_audit_rejects_requirements_that_are_absent_from_the_current_oa_stage():
    instructions = audit_developer_instructions("Verify every supported fact.")

    assert "current OA form" not in instructions
    assert "OA reject" not in instructions
    assert "Verify provider identity from current source facts" in instructions


def test_audit_instructions_allow_bounded_fact_finding_without_purchase_commitment():
    instructions = audit_developer_instructions("Verify every supported fact.")

    assert "Return or reject must give concrete feedback" in instructions


def test_audit_instructions_review_okr_notification_when_write_surface_is_missing():
    instructions = " ".join(
        audit_developer_instructions("Verify every supported fact.").split()
    )

    assert "Review the whole action plan" in instructions
    assert "system code executes the exact persisted approved action plan" in instructions


def test_audit_instructions_reserve_human_for_unsupported_skill_only():
    instructions = " ".join(
        audit_developer_instructions("Verify every supported fact.").split()
    )

    assert "needs_human" in instructions
    assert "Skill" in instructions


def test_audit_instructions_use_the_same_quality_gate_priority():
    instructions = " ".join(
        audit_developer_instructions("Verify every supported fact.").split()
    )

    assert "risk, confidence, rule_coverage and information_completeness" in instructions
    assert "technical outcome, not a business judgment" in instructions
    assert "technical/provider/authentication/schema/runtime/retry failure" in instructions
    assert "The service binds your review to that candidate's digest and proposal revision" in instructions
    assert "do not output candidate_digest or proposal_revision" in instructions


def test_audit_instructions_do_not_create_reconciliation_prompt():
    instructions = audit_developer_instructions("Verify every supported fact.")

    assert "unknown-outcome recovery" not in instructions
    assert "approve, return, reject, or failed" in instructions
    assert "without executing actions" in instructions


def test_consumer_instructions_pin_the_installed_oa_workflow():
    instructions = " ".join(consumer_developer_instructions("Verify every supported fact.").split())

    # Approval policy is task-scoped through the selected Skills.
    assert "dingtalk-oa-approval" not in instructions
    assert "generic Skill's complete" not in instructions
    assert "background principle documents as rule sources" not in instructions
    assert "dingtalk-misc/references/oa.md" not in instructions
    assert "oa_live_evidence_conflict" not in instructions
    assert CONSUMER_DYNAMIC_SKILL_BODY in instructions


def _failed_reviewed_read_jsonl() -> str:
    argv = ["dws", "oa", "approval", "detail", "--instance-id", "pid-1"]
    from app.native_cli_metadata import describe_native_command

    descriptor = describe_native_command({"type": "command_execution", "argv": argv})
    assert descriptor is not None
    receipt = {
        "cli": descriptor.cli,
        "operation": descriptor.command_path,
        "operation_digest": descriptor.command_digest,
        "target_identifiers": descriptor.target_identifiers,
        "result_digest": "failed-read-digest",
        "error": {"code": "credential_store_unavailable", "retryable": True},
    }
    result = {
        "outcome": "failed",
        "summary": "DWS read is unavailable.",
        "proposal": None,
        "error": {
            "code": "dws_transient_dependency_unavailable",
            "retryable": True,
            "authorization_required": False,
        },
    }
    return "\n".join(
        (
            json.dumps({"type": "thread.started", "thread_id": "session-a"}),
            json.dumps(
                {
                    "type": "item.started",
                    "item": {
                        "id": "read-1",
                        "type": "mcp_tool_call",
                        "server": "agent_cli",
                        "tool": "execute_reviewed_read",
                        "arguments": {"argv": argv},
                    },
                }
            ),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "id": "read-1",
                        "type": "mcp_tool_call",
                        "server": "agent_cli",
                        "tool": "execute_reviewed_read",
                        "arguments": {"argv": argv},
                        "status": "failed",
                        "result": {
                            "structuredContent": receipt,
                            "isError": True,
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": json.dumps(_wire_result(result))},
                }
            ),
        )
    )


@pytest.fixture
def store(tmp_path, monkeypatch):
    value = AutoReplyStore(tmp_path / "agent.sqlite3")
    value.observed_prompt_events = {}
    original = value.append_agent_run_event

    def observe(run_id, event, **kwargs):
        result = original(run_id, event, **kwargs)
        if event.get("type") in {"runtime.prompt", "runtime.prompt.invoked"}:
            value.observed_prompt_events.setdefault(run_id, []).append(json.loads(json.dumps(event)))
        return result

    monkeypatch.setattr(value, "append_agent_run_event", observe)
    return value


def _prompt_observations(store, run_id):
    # Observe real submission callbacks; do not invent native prompt records.
    saved = store.get_agent_run(run_id)
    assert not any(event.get("type") == "runtime.prompt" for event in saved.tool_events)
    return store.observed_prompt_events[run_id]


def _return_fixture_candidate(store, audit, summary):
    candidate = store.adopted_candidate_for_consumer_run(audit.parent_agent_run_id)
    assert candidate["task_id"] == audit.reply_task_id
    assert candidate["execution_generation"] == audit.execution_generation
    assert candidate["proposal_revision"] == audit.proposal_revision
    result = AuditAgentResult.model_validate({
        "outcome": "return", "summary": summary, "proposal_revision": audit.proposal_revision,
        "candidate_digest": candidate["candidate_digest"], "evidence_refs": [],
        "feedback": {"rule": "Unit message revision", "observation": summary, "requested_revision": summary},
        "error": {"code": "", "retryable": False, "authorization_required": False},
        "risk": "low", "confidence": 1.0, "rule_coverage": 1.0, "information_completeness": 1.0,
    })
    store.complete_agent_run(audit.id, result.model_dump(mode="json"), owner="audit-test")
    adopted = store.reviewed_candidate_for_audit_run(audit.id)
    assert adopted["id"] == candidate["id"]
    assert adopted["decision"] == "return"


@pytest.mark.parametrize("context_reusable", [True, False])
def test_consumer_feedback_compacts_only_for_verified_session(
    store, task, context, monkeypatch, context_reusable
):
    config, router, adapter = _consumer_runtime_dependencies(
        store, routes="codex_oauth"
    )
    first_executor = CapturingExecutor(_result_jsonl(session="session-a"))
    first = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=first_executor,
        runtime_config=config,
        runtime_router=router,
        codex_adapter=adapter,
        forced_runtime_route=config.routes[0],
        codex_session_exists=lambda _: True,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    assert "Check this" in first_executor.prompts[0]
    assert "consumer-source-context-sha256:" in first_executor.prompts[0]

    audit = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=first.run_id,
        operation_id="audit-compact-context",
        owner="audit-test",
    ).run
    feedback = AuditFeedback(
        rule="source accuracy",
        observation="Keep the source boundary explicit.",
        requested_revision="Return a complete corrected candidate.",
    )
    _return_fixture_candidate(store, audit, feedback.observation)
    monkeypatch.setattr(
        consumer_agent,
        "_consumer_revision_context_reusable",
        lambda *_args, **_kwargs: context_reusable,
    )
    revision_executor = CapturingExecutor(_result_jsonl(session="session-a"))

    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=revision_executor,
        runtime_config=config,
        runtime_router=router,
        codex_adapter=adapter,
        forced_runtime_route=config.routes[0],
        codex_session_exists=lambda _: True,
    ).run(
        task,
        context,
        proposal_revision=1,
        parent_agent_run_id=audit.id,
        feedback=feedback,
    )

    prompt = revision_executor.prompts[0]
    assert ("Check this" not in prompt) is context_reusable
    assert "Keep the source boundary explicit." in prompt
    if context_reusable:
        assert len(prompt) < len(first_executor.prompts[0])
    else:
        assert len(prompt) > len(first_executor.prompts[0])
    [revision] = [
        run
        for run in store.list_agent_runs_for_task_generation(
            task.id, task.execution_generation
        )
        if run.role is AgentRole.CONSUMER and run.proposal_revision == 1
    ]
    snapshot = next(
        event
        for event in _prompt_observations(store, revision.id)
        if event.get("type") == "runtime.prompt"
    )
    assert snapshot["task_prompt"] == prompt
    assert any(
        section["name"]
        == ("Consumer Audit-feedback revision" if context_reusable else "当前任务事实")
        for section in snapshot["sections"]
    )


@pytest.fixture
def task(store):
    store.enqueue_reply_task(
        conversation_id="cid-agent", conversation_title="Group", single_chat=False,
        trigger_message_id="msg-1", trigger_create_time="2026-08-06 10:00:00",
        trigger_sender="Derek", trigger_text="Check this", execution_generation="gen-1",
    )
    return store.claim_reply_tasks(limit=1)[0]


@pytest.fixture
def context(task):
    return AgentTaskContext(
        task_id=task.id, channel=task.channel, conversation_id=task.conversation_id,
        conversation_title=task.conversation_title, single_chat=task.single_chat,
        trigger_message_id=task.trigger_message_id, trigger_sender=task.trigger_sender,
        trigger_text=task.trigger_text, trigger_create_time=task.trigger_create_time,
        messages=(), materials=(), prior_receipts=(),
    )







def _seed_consumer_session(store, task, context, session_id, *, route="codex_oauth"):
    store.enqueue_reply_task(
        conversation_id=task.conversation_id, conversation_title=task.conversation_title,
        single_chat=task.single_chat, trigger_message_id=f"seed-{route}",
        trigger_create_time=task.trigger_create_time, trigger_sender=task.trigger_sender,
        trigger_text=task.trigger_text, execution_generation="seed-generation",
    )
    seed_task = store.claim_reply_tasks(limit=1)[0].model_copy(
        update={"trigger_message_json": task.trigger_message_json}
    )
    seed_context = replace(context, task_id=seed_task.id)
    config, router, adapter = _consumer_runtime_dependencies(store, routes=route)
    first = CapturingExecutor(_result_jsonl(session=session_id))
    ConsumerAgentRunner(
        store=store, workspace=Path("/workspace"), executor=first,
        runtime_config=config, runtime_router=router, codex_adapter=adapter,
        codex_session_exists=lambda _: True,
    ).run(seed_task, seed_context, proposal_revision=0, parent_agent_run_id=None)
    assert store.get_conversation_runtime_session(task.conversation_id, route) == session_id


@pytest.mark.parametrize("saved_schema", [
    {"properties": {"outcome": {"type": "string"}}}, None,
])
def test_consumer_starts_fresh_when_saved_native_wire_schema_is_old_or_missing(
    store, task, context, saved_schema
):
    _seed_consumer_session(store, task, context, "session-old")
    executor = CapturingExecutor(_result_jsonl(session="session-new"))

    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
        codex_session_exists=lambda _: True,
        codex_session_wire_schema=lambda _: saved_schema,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert executor.commands[0][3] == "exec"
    assert "resume" not in executor.commands[0]
    assert store.get_conversation_runtime_session(task.conversation_id, "codex_oauth") == "session-new"




def test_consumer_default_path_rejects_incompatible_native_wire_before_resume(
    store, task, context, monkeypatch, tmp_path
):
    _seed_consumer_session(store, task, context, "session-old")
    session = tmp_path / "old-session.jsonl"
    developer = (
        "## Pydantic Wire Contract\n"
        '{"type":"object","properties":{"outcome":{"type":"string"}}}'
        "\n\n## Capability Instructions\nexisting guidance"
    )
    session.write_text(json.dumps({
        "type": "response_item",
        "payload": {
            "type": "message", "role": "developer",
            "content": [{"type": "input_text", "text": developer}],
            "internal_chat_message_metadata_passthrough": {
                "content_item_kinds": ["generic.developer_instructions"]
            },
        },
    }) + "\n")
    monkeypatch.setattr(consumer_agent, "find_codex_session_path", lambda *_args, **_kwargs: session)
    monkeypatch.setattr(
        "app.native_prompt_input.native.find_codex_session_path",
        lambda *_args, **_kwargs: session,
    )
    executor = CapturingExecutor(_result_jsonl(session="session-new"))

    ConsumerAgentRunner(
        store=store, workspace=Path("/workspace"), executor=executor
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert "resume" not in executor.commands[0]
    assert context.trigger_text in executor.prompts[0]
    developer_option = next(
        option for option in executor.commands[0]
        if option.startswith("developer_instructions=")
    )
    submitted_developer = json.loads(developer_option.partition("=")[2])
    assert "## Pydantic Wire Contract" not in submitted_developer
    assert CONSUMER_OUTBOUND_INSTRUCTION in submitted_developer
    assert store.get_conversation_runtime_session(task.conversation_id, "codex_oauth") == "session-new"


def test_consumer_default_path_resumes_native_schema_with_later_developer_sections(
    store, task, context, monkeypatch, tmp_path
):
    _seed_consumer_session(store, task, context, "session-old")
    session = tmp_path / "native-session.jsonl"
    schema_hash = consumer_agent.sha256(
        native_output_schema_path("consumer").read_bytes()
    ).hexdigest()
    developer = (
        "## Native Output Schema SHA-256\n" + schema_hash
        + "\n\n## Capability Instructions\nRead-only capabilities follow."
    )
    session.write_text(json.dumps({
        "type": "response_item",
        "payload": {
            "type": "message", "role": "developer",
            "content": [{"type": "input_text", "text": developer}],
            "internal_chat_message_metadata_passthrough": {
                "content_item_kinds": ["generic.developer_instructions"]
            },
        },
    }) + "\n")
    monkeypatch.setattr(consumer_agent, "find_codex_session_path", lambda *_args, **_kwargs: session)
    monkeypatch.setattr(
        "app.native_prompt_input.native.find_codex_session_path",
        lambda *_args, **_kwargs: session,
    )
    executor = CapturingExecutor(_result_jsonl(session="session-old"))

    ConsumerAgentRunner(
        store=store, workspace=Path("/workspace"), executor=executor
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert executor.commands[0][3:5] == ["exec", "resume"]
    assert executor.commands[0][-2:] == ["session-old", "-"]
    assert store.get_conversation_runtime_session(task.conversation_id, "codex_oauth") == "session-old"


def test_consumer_forced_rerun_resumes_the_compatible_session(store, task, context):
    _seed_consumer_session(store, task, context, "session-old")
    executor = CapturingExecutor(_result_jsonl(session="session-old"))

    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
        codex_session_exists=lambda _: True,
    ).run(
        task.model_copy(update={"force_new_decision": True}),
        context,
        proposal_revision=0,
        parent_agent_run_id=None,
    )

    assert executor.commands[0][3:5] == ["exec", "resume"]
    assert executor.commands[0][-2:] == ["session-old", "-"]
    assert store.get_conversation_runtime_session(task.conversation_id, "codex_oauth") == "session-old"


def test_consumer_service_restart_recovery_continues_existing_session(
    store, task, context
):
    _seed_consumer_session(store, task, context, "session-old")
    executor = CapturingExecutor(_result_jsonl(session="session-old"))
    recovered_task = task.model_copy(
        update={
            "error": "service_restart_interrupted",
            "force_new_decision": False,
        }
    )

    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
        codex_session_exists=lambda _: True,
    ).run(recovered_task, context, proposal_revision=0, parent_agent_run_id=None)

    assert "resume" in executor.commands[0]
    assert "session-old" in executor.commands[0]
    assert "继续" in executor.prompts[0]


def test_consumer_retry_after_invalid_result_carries_validation_locations(
    store, task, context
):
    claim = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=None,
        operation_id="",
        owner="consumer-test",
    )
    assert claim.claimed
    store.fail_agent_run(
        claim.run.id,
        {
            "code": "codex_result_invalid",
            "retryable": True,
            "authorization_required": False,
            "detail": "proposal.error_code: string_type",
            "session_continuable": True,
        },
        owner="consumer-test",
    )
    executor = CapturingExecutor(_result_jsonl())

    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert "## Result Correction" in executor.prompts[0]
    assert "proposal.error_code: string_type" in executor.prompts[0]


def test_consumer_retries_recoverable_invalid_result_in_same_session(
    store, task, context
):
    _seed_consumer_session(store, task, context, "session-invalid-result")
    claim = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=None,
        operation_id="",
        owner="consumer-invalid-result",
    )
    assert claim.claimed
    store.set_agent_run_session(
        claim.run.id, "session-invalid-result", owner="consumer-invalid-result"
    )
    store.fail_agent_run(
        claim.run.id,
        {
            "code": "codex_result_invalid",
            "retryable": True,
            "authorization_required": False,
            "detail": "proposal.error_code: string_type",
            "source": "codex",
            "stage": "result",
            "session_continuable": True,
        },
        owner="consumer-invalid-result",
    )
    executor = CapturingExecutor(
        _result_jsonl(session="session-invalid-result")
    )
    schema_identity = {
        "$native_output_schema_sha256": consumer_agent.sha256(
            native_output_schema_path("consumer").read_bytes()
        ).hexdigest(),
    }

    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
        codex_session_exists=lambda _: True,
        codex_session_wire_schema=lambda _: schema_identity,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    retry = find_run_for_turn(store,
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=0,
        turn_attempt=1,
    )
    assert retry is not None and retry.status == "completed"
    assert executor.commands[0][3:5] == ["exec", "resume"]
    assert executor.commands[0][-2:] == ["session-invalid-result", "-"]
    assert "## Result Correction" in executor.prompts[0]
    assert "proposal.error_code: string_type" in executor.prompts[0]


def test_consumer_first_turn_has_no_result_correction(store, task, context):
    executor = CapturingExecutor(_result_jsonl())

    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert "## Result Correction" not in executor.prompts[0]


def test_consumer_accepts_read_only_session_handoff(store, task, context):
    result = {
        "outcome": "no_action",
        "summary": "Nothing to do.",
        "proposal": None,
        "error": {"code": "", "retryable": False, "authorization_required": False},
    }
    executor = CapturingExecutor(
        "\n".join(
            (
                json.dumps({"type": "thread.started", "thread_id": "session-first"}),
                json.dumps({"type": "thread.started", "thread_id": "session-final"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "type": "agent_message",
                            "text": json.dumps(_wire_result(result)),
                        },
                    }
                ),
            )
        )
    )

    outcome = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    run = store.get_agent_run(outcome.run_id)
    assert run is not None and run.codex_session_id == "session-final"
    assert store.get_conversation_runtime_session(task.conversation_id, "codex_oauth") == "session-final"


def test_consumer_starts_fresh_when_agent_capability_contract_changes(
    store, task, context, monkeypatch
):
    monkeypatch.setattr(
        consumer_agent,
        "AGENT_CAPABILITY_INSTRUCTIONS",
        "previous capability contract",
    )
    _seed_consumer_session(store, task, context, "session-old")
    old_contract = store.get_conversation_runtime_session_contract_hash(task.conversation_id, "codex_oauth")
    monkeypatch.setattr(
        consumer_agent,
        "AGENT_CAPABILITY_INSTRUCTIONS",
        "current capability contract",
    )
    executor = CapturingExecutor(_result_jsonl(session="session-new"))

    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
        codex_session_exists=lambda _: True,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert "resume" not in executor.commands[0]
    assert store.get_conversation_runtime_session(task.conversation_id, "codex_oauth") == "session-new"
    assert store.get_conversation_runtime_session_contract_hash(task.conversation_id, "codex_oauth") != old_contract


def test_service_agent_instructions_skip_interactive_memory_bootstrap() -> None:
    instructions = consumer_developer_instructions("Verify supported facts.") + _CONSUMER_AGENT_RULES

    assert "background service turn" in instructions
    assert "do not call `memory_connector.user_get` as a session-start prerequisite" in instructions
    assert "current work profile is already injected" in instructions


def test_consumer_retryable_failure_without_tool_progress_preserves_session(
    store, task, context
):
    _seed_consumer_session(store, task, context, "session-old")
    failed = {
        "outcome": "failed",
        "summary": "Could not start the required read.",
        "proposal": None,
        "error": {
            "code": "read_unavailable",
            "retryable": True,
            "authorization_required": False,
        },
    }
    executor = CapturingExecutor(
        "\n".join(
            (
                json.dumps({"type": "thread.started", "thread_id": "session-failed"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "type": "agent_message",
                            "text": json.dumps(_wire_result(failed)),
                        },
                    }
                ),
            )
        )
    )

    result = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
        codex_session_exists=lambda _: True,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert result.result.outcome.value == "failed"
    assert executor.commands[0][3:5] == ["exec", "resume"]
    assert store.get_conversation_runtime_session(task.conversation_id, "codex_oauth") == "session-failed"


def test_consumer_read_events_can_fail_over_within_same_run(
    store, task, context, monkeypatch
):
    monkeypatch.setenv("CEO_AGENT_RUNTIME_ROUTES", "codex_oauth,codex_api")
    set_env(monkeypatch, codex_api_env("fallback-test-key"))
    read_lines = _failed_reviewed_read_jsonl().splitlines()[:3]
    oauth_failure = "\n".join(
        (
            *read_lines,
            json.dumps(
                {
                    "type": "error",
                    "message": "Failed to refresh token: Your session has ended",
                }
            ),
        )
    )
    executor = SequencedRuntimeExecutor(
        ProcessRunResult(1, oauth_failure, ""),
        ProcessRunResult(0, _result_jsonl(session="session-api"), ""),
    )
    config, router, adapter = _consumer_runtime_dependencies(store)

    result = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
        runtime_config=config,
        runtime_router=router,
        codex_adapter=adapter,
        execution_environment={
            "CEO_DRY_RUN": "1",
            "CEO_NOT_SEND_MESSAGE": "1",
        },
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    attempts = store.list_agent_runtime_attempts(result.run_id)
    persisted_task = store.get_reply_task(task.id)
    assert result.run_id == attempts[0].parent_id
    assert [attempt.route_name for attempt in attempts] == [
        "codex_oauth",
        "codex_api",
    ]
    assert [attempt.status for attempt in attempts] == ["superseded", "completed"]
    assert attempts[0].failure_class == "authentication"
    assert attempts[0].failure_code == "codex_login_required"
    assert [attempt.session_id for attempt in attempts] == [
        "session-a",
        "session-api",
    ]
    assert attempts[0].transcript_start == 0
    from app.codex_history import count_codex_session_lines
    assert attempts[0].transcript_end == count_codex_session_lines("session-a", codex_home=Path(os.environ["CODEX_HOME"]))
    assert attempts[1].transcript_start == 0
    assert attempts[1].transcript_end == count_codex_session_lines("session-api", codex_home=Path(os.environ["CODEX_HOME"]))
    assert store.active_runtime_route_pause(
        "codex_oauth", now="2026-08-20 00:00:00"
    ) == "codex_login_required"
    assert persisted_task is not None
    assert persisted_task.execution_generation == task.execution_generation
    assert store.get_conversation_runtime_session(
        task.conversation_id, "codex_api"
    ) == "session-api"
    assert store.get_conversation_runtime_session(task.conversation_id, "codex_oauth") == "session-a"
    persisted_run = store.get_agent_run(result.run_id)
    assert persisted_run is not None
    assert persisted_run.codex_session_id == "session-a"
    snapshots = [event for event in _prompt_observations(store, persisted_run.id) if event.get("type") == "runtime.prompt"]
    assert [event["runtime_attempt_id"] for event in snapshots] == [attempt.id for attempt in attempts]
    assert [event["route_name"] for event in snapshots] == ["codex_oauth", "codex_api"]
    for snapshot, command in zip(snapshots, executor.commands, strict=True):
        submitted = next(value for value in command if value.startswith("developer_instructions="))
        assert json.loads(submitted.partition("=")[2]) == snapshot["developer_instructions"]
        assert f"route：{snapshot['route_name']}" in snapshot["runtime_context"]
        assert "fallback-test-key" not in json.dumps(snapshot)
    assert "OPENAI_API_KEY" not in executor.environments[0]
    assert executor.environments[1]["OPENAI_API_KEY"] == "fallback-test-key"
    assert [
        (environment["CEO_DRY_RUN"], environment["CEO_NOT_SEND_MESSAGE"])
        for environment in executor.environments
    ] == [("1", "1"), ("1", "1")]


def test_consumer_claude_runtime_receives_parent_execution_mode(
    store, task, context, tmp_path, monkeypatch
):
    monkeypatch.setenv("CEO_DRY_RUN", "0")
    monkeypatch.setenv("CEO_NOT_SEND_MESSAGE", "0")
    config, router, adapter = _consumer_runtime_dependencies(
        store, workspace=tmp_path, routes="claude_api"
    )
    claude_adapter = ClaudeRuntimeAdapter(
        workspace=tmp_path,
        config=config,
        claude_bin="claude-test",
        service_mcp_servers=(),
    )
    result = {
        "outcome": "no_action",
        "summary": "Nothing to do.",
        "proposal": None,
        "error": {
            "code": "",
            "retryable": False,
            "authorization_required": False,
        },
    }
    session_id = "claude-execution-mode"
    stream = "\n".join(
        (
            json.dumps(
                {
                    "type": "system",
                    "subtype": "init",
                    "session_id": session_id,
                    "cwd": str(tmp_path),
                    "tools": [],
                }
            ),
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "structured_output": {"result": _wire_result(result)},
                    "session_id": session_id,
                }
            ),
        )
    )
    executor = SequencedRuntimeExecutor(ProcessRunResult(0, stream, ""))

    completed = ConsumerAgentRunner(
        store=store,
        workspace=tmp_path,
        executor=executor,
        runtime_config=config,
        runtime_router=router,
        codex_adapter=adapter,
        claude_adapter=claude_adapter,
        execution_environment={
            "CEO_DRY_RUN": "1",
            "CEO_NOT_SEND_MESSAGE": "1",
        },
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert completed.result.outcome.value == "no_action"
    assert executor.environments[0]["CEO_DRY_RUN"] == "1"
    assert executor.environments[0]["CEO_NOT_SEND_MESSAGE"] == "1"
    assert executor.environments[0]["ANTHROPIC_API_KEY"] == "test-claude-secret"
    command = executor.commands[0]
    assert "--json-schema" in command
    assert json.loads(command[command.index("--json-schema") + 1])["type"] == "object"
    [saved_run] = store.list_agent_runs_for_task_generation(
        task.id, task.execution_generation,
    )
    snapshot = next(
        event for event in _prompt_observations(store, saved_run.id)
        if event.get("type") == "runtime.prompt"
    )
    assert "## Pydantic Wire Contract" not in snapshot["developer_instructions"]
    assert CONSUMER_OUTBOUND_INSTRUCTION in snapshot["developer_instructions"]
    assert all(section["source"] != "Pydantic 业务模型" for section in snapshot["sections"])


@pytest.mark.parametrize("failure_count", [1, 2])
def test_transport_failure_retries_fresh_route_once_before_api_successor(
    store, task, context, failure_count
):
    executor = SequencedRuntimeExecutor(
        *[ProcessRunResult(
            1,
            "\n".join(
                (
                    json.dumps(
                        {"type": "thread.started", "thread_id": "oauth-transport"}
                    ),
                    json.dumps(
                        {
                            "type": "error",
                            "message": "stream disconnected before completion",
                        }
                    ),
                )
            ),
            "",
        )] * failure_count,
        ProcessRunResult(0, _result_jsonl(session="api-success"), ""),
    )
    config, router, adapter = _consumer_runtime_dependencies(store)

    result = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
        runtime_config=config,
        runtime_router=router,
        codex_adapter=adapter,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert result.result.outcome.value == "no_action"
    assert len(executor.commands) == failure_count + 1
    assert store.active_runtime_route_pause(
        "codex_oauth", now="2026-08-20 00:00:00"
    ) == (None if failure_count == 1 else "codex_transport_disconnected")
    attempts = store.list_agent_runtime_attempts(result.run_id)
    assert [attempt.route_name for attempt in attempts] == (
        ["codex_oauth"] * 2 + (["codex_api"] if failure_count == 2 else [])
    )
    assert [attempt.session_mode.value for attempt in attempts] == ["fresh"] * (failure_count + 1)



def test_consumer_rotates_damaged_session_after_missing_final_result(
    store, task, context
):
    store.upsert_conversation(task.conversation_id, "Group", False)
    store.upsert_conversation_runtime_session(task.conversation_id, "codex_oauth", "session-a")
    executor = CapturingExecutor(
        json.dumps({"type": "thread.started", "thread_id": "session-a"})
    )

    with pytest.raises(ResultParseError, match="no valid typed result"):
        ConsumerAgentRunner(
            store=store,
            workspace=Path("/workspace"),
            executor=executor,
            codex_session_exists=lambda _: True,
        ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert store.get_conversation_runtime_session(task.conversation_id, "codex_oauth") == "session-a"
    run = find_run_for_turn(store,
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=0,
        turn_attempt=0,
    )
    assert run is not None
    assert json.loads(run.structured_error_json)["code"] == "codex_result_missing"


def test_consumer_keeps_a_reviewed_read_failure_visible_to_the_agent(
    store, task, context
):
    result = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=CapturingExecutor(_failed_reviewed_read_jsonl()),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    run = store.get_agent_run(result.run_id)
    assert result.result.outcome.value == "failed"
    assert run is not None
    assert run.tool_events


def test_consumer_rotates_session_when_codex_exits_without_a_final_result(
    store, task, context
):
    store.upsert_conversation(task.conversation_id, "Group", False)
    store.upsert_conversation_runtime_session(task.conversation_id, "codex_oauth", "session-a")
    executor = FailingExecutor(
        "\n".join(
            (
                json.dumps({"type": "thread.started", "thread_id": "session-a"}),
                json.dumps(
                    {
                        "type": "task_complete",
                        "last_agent_message": None,
                    }
                ),
            )
        )
    )

    with pytest.raises(RuntimeError, match="codex_process_failed"):
        ConsumerAgentRunner(
            store=store,
            workspace=Path("/workspace"),
            executor=executor,
            codex_session_exists=lambda _: True,
        ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert store.get_conversation_runtime_session(task.conversation_id, "codex_oauth") == "session-a"
    run = find_run_for_turn(store,
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=0,
        turn_attempt=0,
    )
    assert run is not None
    assert json.loads(run.structured_error_json)["code"] == "codex_process_failed"


def test_consumer_classifies_codex_capacity_exhaustion_as_retryable_provider_wait(
    store, task, context
):
    stdout = "\n".join(
        (
            json.dumps({"type": "thread.started", "thread_id": "session-capacity"}),
            json.dumps(
                {
                    "type": "error",
                    "message": "You've hit your usage limit. Try again later.",
                }
            ),
            json.dumps({"type": "turn.failed"}),
        )
    )

    with pytest.raises(RuntimeError, match="codex_provider_capacity_exhausted"):
        ConsumerAgentRunner(
            store=store,
            workspace=Path("/workspace"),
            executor=FailingExecutor(stdout),
        ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    run = find_run_for_turn(store,
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=0,
        turn_attempt=0,
    )
    assert run is not None
    assert '"code":"codex_provider_capacity_exhausted"' in run.structured_error_json
    assert '"retryable":true' in run.structured_error_json
    assert store.active_runtime_route_pause(
        "codex_oauth", now="2026-08-20 00:00:00"
    ) == "codex_provider_capacity_exhausted"


def test_retryable_consumer_turn_uses_the_current_conversation_session(
    store, task, context
):
    provider_failure = "\n".join(
        (
            json.dumps({"type": "thread.started", "thread_id": "session-old"}),
            json.dumps(
                {
                    "type": "error",
                    "message": "You've hit your usage limit. Try again later.",
                }
            ),
            json.dumps({"type": "turn.failed"}),
        )
    )
    with pytest.raises(RuntimeError, match="codex_provider_capacity_exhausted"):
        ConsumerAgentRunner(
            store=store,
            workspace=Path("/workspace"),
            executor=FailingExecutor(provider_failure),
            codex_session_exists=lambda _: True,
        ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    store.close_runtime_route_pause("codex_oauth")
    _seed_consumer_session(store, task, context, "session-new")
    executor = CapturingExecutor(_result_jsonl(session="session-new"))

    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
        codex_session_exists=lambda _: True,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert executor.commands[0][3:5] == ["exec", "resume"]
    assert executor.commands[0][-2:] == ["session-new", "-"]
    assert store.get_conversation_runtime_session(task.conversation_id, "codex_oauth") == "session-new"
    failed = find_run_for_turn(store,
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=0,
        turn_attempt=0,
    )
    recovered = find_run_for_turn(store,
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=0,
        turn_attempt=1,
    )
    assert failed is not None and failed.status == "failed"
    assert recovered is not None and recovered.status == "completed"


def test_retry_turn_parse_failure_preserves_original_run_session_lineage(
    store, task, context
):
    provider_failure = "\n".join(
        (
            json.dumps({"type": "thread.started", "thread_id": "session-old"}),
            json.dumps(
                {
                    "type": "error",
                    "message": "You've hit your usage limit. Try again later.",
                }
            ),
            json.dumps({"type": "turn.failed"}),
        )
    )
    with pytest.raises(RuntimeError, match="codex_provider_capacity_exhausted"):
        ConsumerAgentRunner(
            store=store,
            workspace=Path("/workspace"),
            executor=FailingExecutor(provider_failure),
            codex_session_exists=lambda _: True,
        ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    store.close_runtime_route_pause("codex_oauth")
    _seed_consumer_session(store, task, context, "session-new")
    missing_result = json.dumps({"type": "turn.failed"})

    executor = CapturingExecutor(missing_result)
    with pytest.raises(ResultParseError, match="no valid typed result"):
        ConsumerAgentRunner(
            store=store,
            workspace=Path("/workspace"),
            executor=executor,
            codex_session_exists=lambda _: True,
        ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert executor.commands[0][-2:] == ["session-new", "-"]
    assert store.get_conversation_runtime_session(task.conversation_id, "codex_oauth") == "session-new"
    failed = find_run_for_turn(store,
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=0,
        turn_attempt=0,
    )
    retry = find_run_for_turn(store,
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=0,
        turn_attempt=1,
    )
    assert failed is not None and failed.codex_session_id == "session-old"
    assert retry is not None and retry.codex_session_id == "session-old"


def test_retry_after_missing_result_creates_new_run_in_same_session(store, task, context):
    first = CapturingExecutor(json.dumps({"type": "thread.started", "thread_id": "session-old"}))
    with pytest.raises(ResultParseError, match="no valid typed result"):
        ConsumerAgentRunner(
            store=store,
            workspace=Path("/workspace"),
            executor=first,
            codex_session_exists=lambda _: True,
        ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert store.get_conversation_runtime_session(task.conversation_id, "codex_oauth") == "session-old"
    second = CapturingExecutor(_result_jsonl(session="session-old"))
    recovered = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=second,
        codex_session_exists=lambda _: True,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    failed = find_run_for_turn(store,
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=0,
        turn_attempt=0,
    )
    retry = store.get_agent_run(recovered.run_id)
    assert failed is not None and failed.status == "failed"
    assert failed.codex_session_id == "session-old"
    assert retry is not None and retry.turn_attempt == 1
    assert second.commands[0][3:5] == ["exec", "resume"]
    assert second.commands[0][-2:] == ["session-old", "-"]
    assert retry.codex_session_id == "session-old"
    assert store.get_conversation_runtime_session(task.conversation_id, "codex_oauth") == "session-old"


def test_repeated_identical_result_failure_restarts_consumer_session(
    store, task, context
):
    _seed_consumer_session(store, task, context, "session-stuck")
    failure = {
        "code": "codex_result_invalid",
        "retryable": True,
        "authorization_required": False,
        "detail": "same invalid external action claim",
        "session_continuable": True,
    }
    for turn_attempt in range(2):
        owner = f"consumer-{turn_attempt}"
        claim = store.claim_agent_run(
            task.id,
            task.execution_generation,
            role=AgentRole.CONSUMER,
            proposal_revision=0,
            turn_attempt=turn_attempt,
            parent_agent_run_id=None,
            operation_id="",
            owner=owner,
        )
        assert claim.claimed
        store.set_agent_run_session(
            claim.run.id,
            "session-stuck",
            owner=owner,
        )
        store.fail_agent_run(claim.run.id, failure, owner=owner)

    executor = CapturingExecutor(_result_jsonl(session="session-recovered"))
    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
        codex_session_exists=lambda _: True,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert executor.commands[0][3] == "exec"
    assert "resume" not in executor.commands[0]
    assert store.get_conversation_runtime_session(task.conversation_id, "codex_oauth") == "session-recovered"


def test_consumer_preserves_codex_cli_authentication_failure(store, task, context):
    stdout = "\n".join(
        (
            json.dumps({"type": "thread.started", "thread_id": "session-auth"}),
            json.dumps(
                {
                    "type": "error",
                    "message": (
                        "unexpected status 401 Unauthorized: Missing bearer or "
                        "basic authentication in header, url: "
                        "https://api.openai.com/v1/responses"
                    ),
                }
            ),
            json.dumps({"type": "turn.failed"}),
        )
    )

    with pytest.raises(RuntimeError, match="codex_provider_auth_failed"):
        ConsumerAgentRunner(
            store=store,
            workspace=Path("/workspace"),
            executor=FailingExecutor(stdout),
        ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    run = find_run_for_turn(store,
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=0,
        turn_attempt=0,
    )
    assert run is not None
    error = json.loads(run.structured_error_json)
    assert error["code"].startswith(
        "codex_provider_auth_failed"
    )
    assert error["authorization_required"] is False
    assert error["retryable"] is False


def test_consumer_does_not_load_audit_rules_for_each_turn(
    store,
    task,
    context,
    tmp_path,
    monkeypatch,
):
    rules_path = tmp_path / "audit_rules.md"
    rules_path.write_text("First rule version.", encoding="utf-8")
    monkeypatch.setenv("CEO_AUDIT_RULES_TEMPLATE_PATH", str(rules_path))
    first_executor = CapturingExecutor(_result_jsonl(session="session-a"))

    runner = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=first_executor,
    )
    runner.run(task, context, proposal_revision=0, parent_agent_run_id=None)

    rules_path.write_text("Second rule version.", encoding="utf-8")
    store.enqueue_reply_task(
        conversation_id="cid-agent-2",
        conversation_title="Group 2",
        single_chat=False,
        trigger_message_id="msg-2",
        trigger_create_time="2026-08-06 10:01:00",
        trigger_sender="Derek",
        trigger_text="Check this too",
        execution_generation="gen-2",
    )
    second_task = store.claim_reply_tasks(limit=1)[0]
    second_context = replace(
        context,
        task_id=second_task.id,
        conversation_id=second_task.conversation_id,
        conversation_title=second_task.conversation_title,
        trigger_message_id=second_task.trigger_message_id,
        trigger_text=second_task.trigger_text,
    )
    runner.run(
        second_task,
        second_context,
        proposal_revision=0,
        parent_agent_run_id=None,
    )

    assert all("First rule version." not in item for item in first_executor.commands[0])
    assert any("Consumer Agent A" in item for item in first_executor.commands[0])
    assert all("Second rule version." not in item for item in first_executor.commands[1])


def test_consumer_does_not_load_audit_rules_before_claiming_run(
    store,
    task,
    context,
    monkeypatch,
):
    def fail_rules(_role):
        raise OSError("rules unavailable")

    monkeypatch.setattr("app.audit_rules.render_audit_rules", fail_rules)

    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=CapturingExecutor(_result_jsonl()),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert find_run_for_turn(store,
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=0,
        turn_attempt=0,
    ) is not None


def test_consumer_renews_run_and_session_leases_for_every_jsonl_record(
    store,
    task,
    context,
    monkeypatch,
):
    run_calls = 0
    session_calls = 0
    original_run = store.renew_agent_run_lease
    original_session = store.renew_codex_session_lock

    def renew_run(*args, **kwargs):
        nonlocal run_calls
        run_calls += 1
        return original_run(*args, **kwargs)

    def renew_session(*args, **kwargs):
        nonlocal session_calls
        session_calls += 1
        assert args == (
            task.conversation_id,
            f"consumer-agent:{task.id}:{task.execution_generation}",
        )
        renewed = original_session(*args, **kwargs)
        assert store.acquire_codex_session_lock(
            task.conversation_id,
            "concurrent-consumer",
        ) is False
        return renewed

    monkeypatch.setattr(store, "renew_agent_run_lease", renew_run)
    monkeypatch.setattr(store, "renew_codex_session_lock", renew_session)
    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=CapturingExecutor(_result_jsonl()),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert run_calls == 2
    assert session_calls == 2


def test_consumer_releases_session_lock_after_progress_callback_failure(
    store,
    task,
    context,
    monkeypatch,
):
    def fail_renewal(*_args, **_kwargs):
        return False

    monkeypatch.setattr(store, "renew_codex_session_lock", fail_renewal)

    with pytest.raises(RuntimeError, match="codex_session_lock_lost"):
        ConsumerAgentRunner(
            store=store,
            workspace=Path("/workspace"),
            executor=CapturingExecutor(_result_jsonl()),
        ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert store.acquire_codex_session_lock(task.conversation_id, "next-consumer")


def test_consumer_reports_session_lock_release_failure(
    store,
    task,
    context,
    monkeypatch,
):
    monkeypatch.setattr(store, "release_codex_session_lock", lambda *_: False)

    with pytest.raises(RuntimeError, match="codex session lock release failed"):
        ConsumerAgentRunner(
            store=store,
            workspace=Path("/workspace"),
            executor=CapturingExecutor(_result_jsonl()),
        ).run(task, context, proposal_revision=0, parent_agent_run_id=None)


def test_stale_schema_snapshot_on_disk_does_not_stop_a_consumer_turn(
    store,
    task,
    context,
):
    """A snapshot the running code has outgrown must not fail live tasks.

    The snapshot is a data file, live the moment it is saved; the model is
    code, live only after a restart. Comparing them at run time meant that
    correctly editing both in one commit took every Consumer turn down until
    someone restarted the service, and each turn taken down burned a task. The
    snapshot is pinned to the model at commit time instead, by
    tests/test_schema_snapshots.py.
    """
    snapshot = (
        Path(consumer_agent.__file__).resolve().parent
        / "schemas"
        / "consumer_agent_result.schema.json"
    )
    original = snapshot.read_text(encoding="utf-8")
    executor = CapturingExecutor(_result_jsonl())
    try:
        snapshot.write_text('{"type": "object"}', encoding="utf-8")
        result = ConsumerAgentRunner(
            store=store,
            workspace=Path("/workspace"),
            executor=executor,
        ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    finally:
        snapshot.write_text(original, encoding="utf-8")

    assert result.result is not None


def test_consumer_rejects_malformed_nested_output_locally(
    store,
    task,
    context,
):
    malformed = {
        "outcome": "proposal",
        "summary": "Invalid legacy wire shape.",
        "proposal": json.dumps({"objective": "Legacy string payload"}),
        "decision_options": [],
        "error_code": "",
        "error_retryable": False,
        "error_authorization_required": False,
    }
    executor = CapturingExecutor(
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "agent_message",
                    "text": json.dumps(malformed),
                },
            }
        )
    )

    with pytest.raises(ResultParseError, match="native result failed current Consumer wire contract"):
        ConsumerAgentRunner(
            store=store,
            workspace=Path("/workspace"),
            executor=executor,
        ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert "--output-schema" in executor.commands[0]


def test_consumer_accepts_valid_nested_output_locally(store, task, context):
    executor = CapturingExecutor(_proposal_jsonl({"text": "Verified notice."}))

    result = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert result.result.outcome.value == "proposal"
    assert result.result.proposal is not None
    assert result.result.proposal.actions[0].payload["text"].startswith(
        "Verified notice."
    )
    assert "--output-schema" in executor.commands[0]


@pytest.mark.parametrize(
    ("operation", "target", "payload", "text_key"),
    (
        (
            "send_direct_message",
            {"open_dingtalk_id": "recipient-1"},
            {"content": "Verified notice."},
            "content",
        ),
        (
            "reply_to_message",
            {"conversation_id": "cid-agent", "message_id": "message-1"},
            {"reply_text": "Verified notice."},
            "reply_text",
        ),
        (
            "reply_to_message",
            {"conversation_id": "cid-agent", "message_id": "message-1"},
            {"content": "Verified notice."},
            "content",
        ),
        (
            "send_group_message",
            {"conversation_id": "cid-agent"},
            {"content": "Verified notice."},
            "content",
        ),
    ),
)
def test_consumer_prepares_structured_dingtalk_message_postfix_before_audit(
    store,
    task,
    context,
    monkeypatch,
    operation,
    target,
    payload,
    text_key,
):
    monkeypatch.setenv(
        "CEO_FEEDBACK_SPIKE_VERCEL_BASE_URL",
        "https://feedback.example.com",
    )
    result = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=CapturingExecutor(
            _proposal_jsonl(
                payload,
                capability="dingtalk-chat",
                operation=operation,
                target=target,
            )
        ),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert result.result.proposal is not None
    text = result.result.proposal.actions[0].payload[text_key]
    assert isinstance(text, str)
    assert text.startswith("Verified notice.（by明哥分身）")
    assert text.count("/api/dingtalk-feedback-spike") == 2
    prepared = store.get_outbound_postfix(
        "dingtalk",
        agent_message_delivery_key(
            business_object_key=task.business_object_key,
            action_identity=result.result.proposal.actions[0].action_identity,
            execution_generation=task.execution_generation,
            proposal_revision=0,
        ),
    )
    assert prepared is not None
    assert prepared.final_body == text


def test_consumer_does_not_adopt_unreferenced_history_text(store, task, context):
    from app.agent_turn_runner import _contains_sensitive_value

    synthetic = "sk-" + "Ab9xK2mQ7rV4zP1tL8cH5nJ0dF3sW6yU" * 2
    assert _contains_sensitive_value(synthetic)
    original = AgentContextMessage("old", "Participant", synthetic, "")
    context = replace(context, messages=(original,))
    executor = CapturingExecutor(_result_jsonl())
    result = ConsumerAgentRunner(
        store=store, workspace=Path("/workspace"), executor=executor,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert result.result.outcome == "no_action"
    [binding] = result.result.source_bindings
    assert binding.value["messages"] == [{"message_id": "old"}]
    assert context.messages[0] == original  # Audit keeps the original task context.
    adopted = store.get_agent_run(result.run_id).adopted_result_json
    assert synthetic not in adopted


@pytest.mark.parametrize("serialized", [False, True])
@pytest.mark.parametrize("prefix", ["", "[事项] ", "{讨论} "])
@pytest.mark.parametrize("quoted", [False, True])
def test_consumer_preserves_provider_rendered_historical_feedback_sources(
    store, task, context, monkeypatch, serialized, prefix, quoted,
):
    from app.feedback_spike import prepare_outgoing_reply_text

    base = "https://feedback.example.com"
    monkeypatch.setenv("CEO_FEEDBACK_SPIKE_VERCEL_BASE_URL", base)
    historical = prepare_outgoing_reply_text(
        reply_text=prefix + "Historical synthetic notice", feedback_base_url=base,
        feedback_token="spike_1780000000_deadbeef",
    ).text.replace("\n\n", "  \n")
    source = json.dumps({"text": historical}) if serialized else historical
    context = replace(context, messages=(AgentContextMessage(
        message_id="historical-synthetic", sender="quoted_message" if quoted else "Synthetic", text=source, create_time="2026-10-04T00:00:00Z",
    ),), trigger_raw_payload=json.dumps({"text": historical}))
    result = ConsumerAgentRunner(
        store=store, workspace=Path("/workspace"), executor=CapturingExecutor(_result_jsonl()),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    assert result.result.outcome == "no_action"
    [binding] = result.result.source_bindings
    assert binding.value["messages"][0] == (
        {"message_id": context.messages[0].message_id, "sender": "quoted_message", "text": source}
        if quoted else {"message_id": context.messages[0].message_id}
    )
    assert binding.value["trigger_raw_payload"] == context.trigger_raw_payload
    saved = store.get_agent_run(result.run_id)
    assert json.loads(saved.adopted_result_json)["source_bindings"][0]["value"] == binding.value
    with store._connect() as db:
        run_columns = [
            column[0]
            for column in db.execute(
                f"select * from ({NATIVE_AGENT_RUN_SQL}) limit 0"
            ).description
        ]
        assert "final_result_json" not in run_columns
        assert db.execute(
            f"select projection_json from ({NATIVE_AGENT_RUN_SQL}) where id=?",
            (result.run_id,),
        ).fetchone()[0] is None


def test_consumer_preserves_full_calendar_material_source(store, task, context):
    reference = json.dumps({"event_id": "event-1", "source": "Calendar details " * 70})
    context = replace(context, materials=(MaterialReference(
        kind="dingtalk_calendar", reference=reference,
        source_message_id=context.trigger_message_id, read_commands=(),
    ),))
    result = ConsumerAgentRunner(
        store=store, workspace=Path("/workspace"), executor=CapturingExecutor(_result_jsonl()),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    assert result.result.outcome == "no_action"
    [binding] = result.result.source_bindings
    assert binding.value["materials"][0]["reference"] == reference
    persisted = json.loads(store.get_agent_run(result.run_id).adopted_result_json)
    assert persisted["source_bindings"][0]["value"] == binding.value
    with store._connect() as db:
        run_columns = [
            column[0]
            for column in db.execute(
                f"select * from ({NATIVE_AGENT_RUN_SQL}) limit 0"
            ).description
        ]
        assert "final_result_json" not in run_columns
        assert db.execute(
            f"select projection_json from ({NATIVE_AGENT_RUN_SQL}) where id=?",
            (result.run_id,),
        ).fetchone()[0] is None
    from app.reviewed_candidates import candidate_digest
    from app.reviewed_sources import capture_candidate_sources, changed_candidate_sources

    original_digest = candidate_digest(result.result)
    assert not changed_candidate_sources(result.result, context, None)
    changed_context = replace(context, materials=(replace(
        context.materials[0], reference=reference[:-1] + ', "updated": true}',
    ),))
    assert changed_candidate_sources(result.result, changed_context, None)
    changed_result = capture_candidate_sources(result.result, changed_context, None)
    assert candidate_digest(changed_result) != original_digest


@pytest.mark.parametrize("serialized", [False, True])
@pytest.mark.parametrize("quoted", [False, True])
def test_consumer_source_callbacks_do_not_require_principal_signature_or_labels(
    store, task, context, monkeypatch, serialized, quoted,
):
    from app.feedback_spike import build_callback_url

    base = "https://feedback.example.com"
    monkeypatch.setenv("CEO_FEEDBACK_SPIKE_VERCEL_BASE_URL", base)
    up = build_callback_url(base, feedback_token="spike_1780000000_deadbeef", rating="up")
    down = build_callback_url(base, feedback_token="spike_1780000000_deadbeef", rating="down")
    historical = f"A different participant's notice.\n[Positive]({up}) | [Negative]({down})"
    source = json.dumps({"text": historical}) if serialized else historical
    context = replace(context, trigger_text=historical, messages=(AgentContextMessage(
        message_id="other-participant", sender="quoted_message" if quoted else "Other participant", text=source,
        create_time="2026-10-06T00:00:00Z",
    ),))
    result = ConsumerAgentRunner(
        store=store, workspace=Path("/workspace"), executor=CapturingExecutor(_result_jsonl()),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    assert result.result.outcome == "no_action"
    [binding] = result.result.source_bindings
    assert binding.value["trigger_text"] == historical
    assert binding.value["messages"][0] == (
        {"message_id": context.messages[0].message_id, "sender": "quoted_message", "text": source}
        if quoted else {"message_id": context.messages[0].message_id}
    )
    from app.feedback_spike import sanitize_configured_feedback_links

    with pytest.raises(ValueError, match="feedback_callback_pair_invalid"):
        sanitize_configured_feedback_links(historical, vercel_base_url=base)


@pytest.mark.parametrize("preview_field", ["original_text", "reply_text"])
@pytest.mark.parametrize("rendered_preview", ["Rendered+preview", "%E5%场景+preview"])
@pytest.mark.parametrize("quoted", [False, True])
def test_consumer_source_callback_pair_uses_identity_not_preview_text(
    store, task, context, monkeypatch, preview_field, rendered_preview, quoted,
):
    from app.feedback_spike import build_callback_url, sanitize_configured_feedback_links

    base = "https://feedback.example.com"
    monkeypatch.setenv("CEO_FEEDBACK_SPIKE_VERCEL_BASE_URL", base)
    up = build_callback_url(base, feedback_token="spike_1780000000_deadbeef",
                            rating="up", attempt_id=1) + f"&{preview_field}=Original+preview"
    down = build_callback_url(base, feedback_token="spike_1780000000_deadbeef",
                              rating="down", attempt_id=1) + f"&{preview_field}={rendered_preview}"
    source = f"Historical notice.\n[Positive]({up}) | [Negative]({down})"
    context = replace(context, messages=(AgentContextMessage(
        message_id="historical-preview", sender="quoted_message" if quoted else "Participant", text=source,
        create_time="2026-10-06T00:00:00Z",
    ),))
    result = ConsumerAgentRunner(
        store=store, workspace=Path("/workspace"), executor=CapturingExecutor(_result_jsonl()),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    assert result.result.outcome == "no_action"
    assert result.result.source_bindings[0].value["messages"][0] == (
        {"message_id": "historical-preview", "sender": "quoted_message", "text": source}
        if quoted else {"message_id": "historical-preview"}
    )
    # Current outgoing text retains its exact-pair requirement.
    with pytest.raises(ValueError, match="feedback_callback_pair_invalid"):
        sanitize_configured_feedback_links(source, vercel_base_url=base)


@pytest.mark.parametrize("change", ["mixed_tokens", "mixed_attempts", "duplicate_rating",
                                    "extra_query", "extra_url", "preview_credential"])
def test_participant_callback_format_cannot_bypass_source_security(
    store, task, context, monkeypatch, change,
):
    from app.feedback_spike import build_callback_url

    base = "https://feedback.example.com"
    monkeypatch.setenv("CEO_FEEDBACK_SPIKE_VERCEL_BASE_URL", base)
    up = build_callback_url(base, feedback_token="spike_1780000000_deadbeef", rating="up", attempt_id=1)
    down = build_callback_url(base, feedback_token="spike_1780000000_deadbeef", rating="down", attempt_id=1)
    if change == "mixed_tokens":
        down = down.replace("deadbeef", "feedcafe")
    elif change == "mixed_attempts":
        down = down.replace("attempt_id=1", "attempt_id=2")
    elif change == "duplicate_rating":
        down = down.replace("rating=down", "rating=up")
    elif change == "extra_query":
        down += "&access_token=secret"
    elif change == "preview_credential":
        down += "&reply_text=Authorization%3A+Bearer+abcdef1234567890"
    source = f"Participant notice.\n[Positive]({up}) | [Negative]({down})"
    if change == "extra_url":
        source += f"\nUnpaired URL: {up}"
    context = replace(context, trigger_text=source)
    with pytest.raises(ValueError):
        ConsumerAgentRunner(
            store=store, workspace=Path("/workspace"), executor=CapturingExecutor(_result_jsonl()),
        ).run(task, context, proposal_revision=0, parent_agent_run_id=None)


@pytest.mark.parametrize("placement", ["raw_payload", "trigger_text"])
def test_service_captured_credentials_remain_internal_source_evidence(
    store, task, context, placement,
):
    source = {"access_token": "synthetic-secret"}
    context = replace(context, **({"trigger_raw_payload": source}
        if placement == "raw_payload" else {"trigger_text": json.dumps(source)}))
    result = ConsumerAgentRunner(
        store=store, workspace=Path("/workspace"),
        executor=CapturingExecutor(_result_jsonl()),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    [run] = store.list_agent_runs_for_task_generation(task.id, task.execution_generation)
    assert run.status == "completed"
    assert result.result.outcome == "no_action"
    [binding] = result.result.source_bindings
    assert binding.object_ref == context.trigger_message_id
    assert binding.value["trigger_raw_payload"] == context.trigger_raw_payload
    assert binding.value["trigger_text"] == context.trigger_text
    persisted = json.loads(run.adopted_result_json)
    assert persisted["source_bindings"][0]["value"] == binding.value
    assert not result.result.proposal


def test_native_wire_cannot_supply_its_own_source_bindings():
    from pydantic import ValidationError

    wire = _wire_result({
        "outcome": "no_action", "summary": "Safe result", "proposal": None,
        "error": {"code": "", "retryable": False, "authorization_required": False},
    })
    wire["source_bindings"] = [{"provider": "task_context", "object_ref": "forged",
                                "value": {"access_token": "synthetic-secret"}}]
    with pytest.raises(ValidationError, match="source_bindings"):
        ConsumerAgentWireResult.model_validate(wire)


@pytest.mark.parametrize("failure", ["depth", "codec_size"])
def test_captured_sources_keep_security_and_resource_bounds(
    store, task, context, failure,
):
    if failure == "depth":
        source = {"leaf": "value"}
        for _ in range(13):
            source = {"nested": source}
        expected = "runtime_result_source_invalid"
    else:
        from app.agent_turn_runner import _RUNTIME_DOMAIN_RESULT_CODEC_MAX_BYTES
        source = {"reference": "x" * (_RUNTIME_DOMAIN_RESULT_CODEC_MAX_BYTES + 1)}
        expected = "runtime_result_reference_too_large"
    context = replace(context, trigger_raw_payload=source)
    with pytest.raises(ValueError, match=expected) as raised:
        ConsumerAgentRunner(
            store=store, workspace=Path("/workspace"), executor=CapturingExecutor(_result_jsonl()),
        ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    if failure == "depth":
        assert str(raised.value.__cause__) == "runtime_result_reference_depth_invalid"


def test_authored_reference_still_has_short_field_bound(store, task, context):
    with pytest.raises(ValueError, match="runtime_result_reference_text_too_large"):
        ConsumerAgentRunner(
            store=store, workspace=Path("/workspace"),
            executor=CapturingExecutor(_proposal_jsonl({"content": "Done.", "reference": "x" * 513})),
        ).run(task, context, proposal_revision=0, parent_agent_run_id=None)


@pytest.mark.parametrize("change", ["foreign", "token", "query", "unpaired"])
def test_quoted_feedback_does_not_exempt_invalid_urls(
    store, task, context, monkeypatch, change,
):
    from app.feedback_spike import prepare_outgoing_reply_text

    base = "https://feedback.example.com"
    monkeypatch.setenv("CEO_FEEDBACK_SPIKE_VERCEL_BASE_URL", base)
    source = prepare_outgoing_reply_text(
        reply_text="Historical synthetic notice", feedback_base_url=base,
        feedback_token="spike_1780000000_deadbeef",
    ).text.replace("\n\n", "  \n")
    if change == "foreign":
        source = source.replace(base, "https://foreign.example.com")
    elif change == "token":
        source = source.replace("spike_1780000000_deadbeef", "sk-proj-ABCDEFGHIJKLMNO12345")
    elif change == "query":
        source = source.replace("&rating=", "&access_token=secret&rating=")
    elif change == "unpaired":
        source = source.split("｜")[0]
    context = replace(context, messages=(AgentContextMessage(
        message_id="historical-synthetic", sender="quoted_message", text=source, create_time="2026-10-04T00:00:00Z",
    ),))
    with pytest.raises(ValueError):
        ConsumerAgentRunner(
            store=store, workspace=Path("/workspace"), executor=CapturingExecutor(_result_jsonl()),
        ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    [run] = store.list_agent_runs_for_task_generation(task.id, task.execution_generation)
    error = json.loads(run.structured_error_json)
    assert error["code"] == "runtime_result_source_invalid"
    assert error["stage"] == "result"
    assert error["retryable"] is False
    assert error["session_continuable"] is False


@pytest.mark.parametrize("placement", ["trigger", "quoted"])
def test_internal_source_credentials_with_valid_feedback_remain_bound(
    store, task, context, monkeypatch, placement,
):
    from app.feedback_spike import prepare_outgoing_reply_text

    base = "https://feedback.example.com"
    monkeypatch.setenv("CEO_FEEDBACK_SPIKE_VERCEL_BASE_URL", base)
    source = prepare_outgoing_reply_text(
        reply_text="Historical synthetic notice", feedback_base_url=base,
        feedback_token="spike_1780000000_deadbeef",
    ).text + "\nAuthorization: Bearer abcdef1234567890"
    context = replace(context, **({"trigger_text": source} if placement == "trigger" else {
        "messages": (AgentContextMessage("quoted", "quoted_message", source, ""),),
    }))
    result = ConsumerAgentRunner(
        store=store, workspace=Path("/workspace"), executor=CapturingExecutor(_result_jsonl()),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    assert result.result.outcome == "no_action"
    [binding] = result.result.source_bindings
    captured = (binding.value["trigger_text"] if placement == "trigger"
                else binding.value["messages"][0]["text"])
    assert captured == source
    assert store.get_agent_run(result.run_id).status == "completed"


def test_consumer_body_with_hand_typed_feedback_links_gets_a_correction(
    store, task, context, monkeypatch
):
    """Run 20064 failed the whole turn on `feedback_callback_pair_invalid`.

    The model had transcribed the feedback links into the body it proposed.
    The service appends those links itself, so a hand-typed pair is invalid --
    but failing the turn only sends the same body back instead of correcting it.
    """
    from app.agent_contracts import ProposedAction
    from app.consumer_agent import _prepare_outgoing_dingtalk_action

    monkeypatch.setenv(
        "CEO_FEEDBACK_SPIKE_VERCEL_BASE_URL", "https://feedback.example.com"
    )

    action = ProposedAction.model_validate(
        {
            "description": "通知申请人补齐材料",
            "action_identity": "notify-applicant",
            "capability": "dingtalk-chat",
            "operation": "send",
            "target": {
                "conversation_id": "cid-1",
                "open_dingtalk_id": "dt-applicant",
            },
            "payload": {
                "text": (
                    "请补齐材料。\n\n反馈："
                    "https://feedback.example.com/api/dingtalk-feedback-spike?token=abc"
                )
            },
        }
    )

    with pytest.raises(ResultParseError) as caught:
        _prepare_outgoing_dingtalk_action(
            action,
            sender=ServiceMessageSender(store=store),
            delivery_key="agent-message:test",
            context=context,
        )

    assert "feedback links" in str(caught.value)


def test_consumer_feedback_revision_prepares_its_corrected_dingtalk_body(
    store,
    task,
    context,
    monkeypatch,
):
    monkeypatch.setenv(
        "CEO_FEEDBACK_SPIKE_VERCEL_BASE_URL",
        "https://feedback.example.com",
    )
    first = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=CapturingExecutor(
            _proposal_jsonl(
                {"content": "The whole application was approved."},
                capability="dingtalk-chat",
                operation="send_direct_message",
                target={"open_dingtalk_id": "recipient-1"},
            )
        ),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    audit = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=first.run_id,
        operation_id="audit-revision-0",
        owner="audit-test",
    ).run
    _return_fixture_candidate(store, audit, "Correct the message.")
    revised = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=CapturingExecutor(
            _proposal_jsonl(
                {"content": "Only the current node was approved; the application is pending."},
                capability="dingtalk-chat",
                operation="send_direct_message",
                target={"open_dingtalk_id": "recipient-1"},
            )
        ),
    ).run(task, context, proposal_revision=1, parent_agent_run_id=audit.id)

    assert revised.result.proposal is not None
    corrected = revised.result.proposal.actions[0].payload["content"]
    assert isinstance(corrected, str)
    assert corrected.startswith(
        "Only the current node was approved; the application is pending."
    )
    assert "The whole application was approved." not in corrected


def test_consumer_feedback_revision_accepts_exact_service_feedback_links(
    store,
    task,
    context,
    monkeypatch,
):
    monkeypatch.setenv(
        "CEO_FEEDBACK_SPIKE_VERCEL_BASE_URL",
        "https://feedback.example.com",
    )
    first = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=CapturingExecutor(
            _proposal_jsonl(
                {"content": "The application is pending additional evidence."},
                capability="dingtalk-chat",
                operation="send_direct_message",
                target={"open_dingtalk_id": "recipient-1"},
            )
        ),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    assert first.result.proposal is not None
    prepared_body = first.result.proposal.actions[0].payload["content"]
    assert isinstance(prepared_body, str)
    assert "feedback_token=spike_" in prepared_body
    audit = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.AUDIT,
        proposal_revision=0,
        turn_attempt=0,
        parent_agent_run_id=first.run_id,
        operation_id="audit-preserved-feedback-links",
        owner="audit-test",
    ).run
    _return_fixture_candidate(store, audit, "Keep the reviewed body.")

    revised = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=CapturingExecutor(
            _proposal_jsonl(
                {"content": prepared_body},
                capability="dingtalk-chat",
                operation="send_direct_message",
                target={"open_dingtalk_id": "recipient-1"},
            )
        ),
    ).run(task, context, proposal_revision=1, parent_agent_run_id=audit.id)

    assert revised.result.proposal is not None
    assert revised.result.proposal.actions[0].payload["content"] == prepared_body


def test_consumer_preserves_dash_prefixed_explicit_content_as_message_body(
    store,
    task,
    context,
    monkeypatch,
):
    monkeypatch.setenv(
        "CEO_FEEDBACK_SPIKE_VERCEL_BASE_URL",
        "https://feedback.example.com",
    )
    executor = CapturingExecutor(
        _proposal_jsonl(
            {"content": "--hello"},
            capability="dingtalk-chat",
            operation="send_direct_message",
            target={"open_dingtalk_id": "recipient-1"},
        )
    )

    result = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert result.result.proposal is not None
    text = result.result.proposal.actions[0].payload["content"]
    assert text.startswith("--hello（by明哥分身）")
    assert text.count("/api/dingtalk-feedback-spike") == 2


def test_consumer_rejects_sensitive_value_added_by_postfix_preparation(
    store,
    task,
    context,
    monkeypatch,
):
    monkeypatch.setattr(
        ServiceMessageSender,
        "prepare",
        lambda _self, **_kwargs: PreparedOutboundMessage(
            channel="dingtalk",
            delivery_key="test",
            final_body="Bearer sk-sensitive-value-added-after-model-validation",
            feedback_token="",
            postfix_version="1",
        ),
    )
    executor = CapturingExecutor(
        _proposal_jsonl(
            {"content": "Verified notice."},
            capability="dingtalk-chat",
            operation="send_direct_message",
            target={"open_dingtalk_id": "recipient-1"},
        )
    )

    with pytest.raises(ValueError, match="agent_result_contains_sensitive_value"):
        ConsumerAgentRunner(
            store=store,
            workspace=Path("/workspace"),
            executor=executor,
        ).run(task, context, proposal_revision=0, parent_agent_run_id=None)


@pytest.mark.parametrize(
    "payload",
    (
        {"access_token": "secret"},
        {"encoded": json.dumps({"cookie": "secret"})},
        {"url": "https://example.com/file?X-Amz-Signature=secret"},
        {"header": "Authorization: Bearer abcdef1234567890"},
        {
            "argv": [
                "dws", "chat", "message", "send", "--token", "opaque-value",
            ]
        },
    ),
)
def test_consumer_rejects_sensitive_result_payload(store, task, context, payload):
    with pytest.raises(ValueError, match="agent_result_contains_sensitive_value"):
        ConsumerAgentRunner(
            store=store,
            workspace=Path("/workspace"),
            executor=CapturingExecutor(_proposal_jsonl({"content": "Done.", **payload})),
        ).run(task, context, proposal_revision=0, parent_agent_run_id=None)


def test_consumer_preserves_effectful_stream_event_as_runtime_trace(store, task, context):
    effect = json.dumps({
        "type": "item.started",
        "item": {"type": "mcp_tool_call", "id": "write-1", "server": "memory_connector", "tool": "memory_write", "arguments": {}},
    })
    executor = CapturingExecutor(effect + "\n" + _result_jsonl())

    result = ConsumerAgentRunner(
        store=store, workspace=Path("/workspace"), executor=executor
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    persisted = store.get_agent_run(result.run_id)
    assert result.result.outcome.value == "no_action"
    assert persisted is not None
    assert any(event.get("item", {}).get("tool") == "memory_write" for event in persisted.tool_events)


def test_consumer_preserves_later_provider_event_in_runtime_trace(store, task, context):
    business_result = json.loads(_result_jsonl().splitlines()[-1])
    hook_write = {
        "type": "item.started",
        "item": {
            "type": "mcp_tool_call",
            "id": "hook-write-1",
            "server": "memory_connector",
            "tool": "memory_write",
            "arguments": {},
        },
    }
    stream = "\n".join(
        json.dumps(event)
        for event in (
            {"type": "thread.started", "thread_id": "session-a"},
            {"type": "turn.started"},
            business_result,
            {"type": "turn.completed"},
            {"type": "turn.started"},
            hook_write,
            {"type": "turn.completed"},
        )
    )

    result = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=CapturingExecutor(stream),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert result.result.outcome.value == "no_action"
    persisted = store.get_agent_run(result.run_id)
    assert persisted is not None
    assert persisted.status == "completed"
    assert any(event.get("item", {}).get("tool") == "memory_write" for event in persisted.tool_events)


def test_consumer_preserves_direct_native_read_in_runtime_trace(store, task, context):
    command = "dws oa approval detail --instance-id process-1 --format json"
    stream = "\n".join(
        (
            json.dumps(
                {
                    "type": "item.started",
                    "item": {
                        "type": "command_execution",
                        "id": "read-1",
                        "command": command,
                    },
                }
            ),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "type": "command_execution",
                        "id": "read-1",
                        "command": command,
                    },
                }
            ),
            _result_jsonl(),
        )
    )

    result = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=CapturingExecutor(stream),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    persisted = store.get_agent_run(result.run_id)
    assert persisted is not None
    assert any(event.get("item", {}).get("type") == "command_execution" for event in persisted.tool_events)


def test_consumer_preserves_generic_local_read_tool_call(store, task, context):
    argv = ["sed", "-n", "1p", "/tmp/public-material"]
    item = {
        "type": "mcp_tool_call",
        "id": "local-read-1",
        "server": "agent_cli",
        "tool": "execute_reviewed_read",
        "arguments": {"argv": argv},
    }
    stream = "\n".join(
        (
            json.dumps({"type": "item.started", "item": item}),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        **item,
                        "status": "completed",
                        "result": {"structuredContent": {}},
                    },
                }
            ),
            _result_jsonl(),
        )
    )

    result = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=CapturingExecutor(stream),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    persisted = store.get_agent_run(result.run_id)
    assert persisted is not None
    assert any(event.get("item", {}).get("tool") == "execute_reviewed_read" for event in persisted.tool_events)


def test_consumer_preserves_direct_native_write_in_runtime_trace(store, task, context):
    shell = json.dumps(
        {
            "type": "item.started",
            "item": {
                "type": "command_execution",
                "id": "shell-1",
                "command": "dws chat message send",
            },
        }
    )
    executor = CapturingExecutor(shell + "\n" + _result_jsonl())

    result = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    run = find_run_for_turn(store,
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=0,
        turn_attempt=0,
    )
    assert run is not None
    assert result.result.outcome.value == "no_action"
    assert any(event.get("item", {}).get("type") == "command_execution" for event in run.tool_events)


def test_consumer_preserves_direct_shell_command_in_runtime_trace(store, task, context):
    shell = json.dumps(
        {
            "type": "item.started",
            "item": {
                "type": "command_execution",
                "id": "shell-1",
                    "command": "rm /tmp/material",
            },
        }
    )

    result = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=CapturingExecutor(shell + "\n" + _result_jsonl()),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    assert result.result.outcome.value == "no_action"


def test_consumer_preserves_direct_generic_local_read_command(store, task, context):
    shell = json.dumps(
        {
            "type": "item.started",
            "item": {
                "type": "command_execution",
                "id": "shell-1",
                "command": "date",
            },
        }
    )

    result = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=CapturingExecutor(shell + "\n" + _result_jsonl()),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)
    assert result.result.outcome.value == "no_action"


@pytest.mark.parametrize("eligibility", ["unprobed", "paused", "missing_capability"])
def test_api_only_ineligible_route_is_typed_and_starts_no_process(
    store, task, context, eligibility
):
    config, healthy_router, adapter = _consumer_runtime_dependencies(
        store, routes="codex_api"
    )
    snapshots = dict(healthy_router._snapshots)
    if eligibility == "unprobed":
        snapshots = {}
    elif eligibility == "missing_capability":
        snapshots["codex_api"] = snapshots["codex_api"].model_copy(
            update={"capabilities": frozenset({"structured_output"})}
        )
    else:
        store.open_runtime_route_pause(
            "codex_api", "provider_unavailable", "2099-08-20 00:00:00"
        )
    router = AgentRuntimeRouter(
        routes=config.routes,
        store=store,
        snapshots=snapshots,
    )
    executor = CapturingExecutor(_result_jsonl(session="must-not-start"))

    with pytest.raises(RuntimeRouteUnavailableError):
        ConsumerAgentRunner(
            store=store,
            workspace=Path("/workspace"),
            executor=executor,
            runtime_config=config,
            runtime_router=router,
            codex_adapter=adapter,
        ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    run = find_run_for_turn(store,
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=0,
        turn_attempt=0,
    )
    if eligibility == "missing_capability":
        assert run is not None and run.status == "failed"
        error = json.loads(run.structured_error_json)
        assert error["code"] == "runtime_capability_missing"
        assert error["retryable"] is True
        assert "missing_capabilities" in error["detail"]
        assert store.list_agent_runtime_attempts(run.id) == []
    else:
        # A paused or unprobed runtime is a wait, not a turn: the claimed run
        # is discarded so the poll leaves no failed run, no turn_attempt and
        # no History row behind.
        assert run is None
        assert store.list_agent_runs_for_task_generation(
            task.id, task.execution_generation
        ) == []
    assert executor.commands == []


def test_consumer_derives_concrete_turn_capabilities_for_images_and_channel(
    store, context
):
    runner = ConsumerAgentRunner(store=store, workspace=Path("/workspace"))
    required = runner._required_capabilities(
        replace(context, image_paths=("/tmp/evidence.png",))
    )

    assert required == {"role_bound_agent_tools", "image_input"}
    assert not any(
        capability.startswith(("native_cli:", "mcp:", "reviewed_skill:"))
        for capability in required
    )


def test_consumer_turn_capabilities_start_from_the_shared_baseline(store, context):
    runner = ConsumerAgentRunner(store=store, workspace=Path("/workspace"))

    assert runner._required_capabilities(
        replace(context, image_paths=())
    ) == CONSUMER_BASE_RUNTIME_CAPABILITIES
    assert runner._required_capabilities(
        replace(context, image_paths=("/tmp/evidence.png",))
    ) == CONSUMER_BASE_RUNTIME_CAPABILITIES | {"image_input"}


def test_api_retry_without_progress_clears_only_api_consumer_session(
    store, task, context
):
    _seed_consumer_session(store, task, context, "oauth-keep")
    _seed_consumer_session(store, task, context, "api-old", route="codex_api")
    config, router, adapter = _consumer_runtime_dependencies(store, routes="codex_api")
    failed = {
        "outcome": "failed",
        "summary": "No progress.",
        "proposal": None,
        "error": {
            "code": "read_unavailable",
            "retryable": True,
            "authorization_required": False,
        },
    }
    executor = CapturingExecutor(
        "\n".join(
            (
                json.dumps({"type": "thread.started", "thread_id": "api-failed"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "type": "agent_message",
                            "text": json.dumps(_wire_result(failed)),
                        },
                    }
                ),
            )
        )
    )

    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
        runtime_config=config,
        runtime_router=router,
        codex_adapter=adapter,
        codex_session_exists=lambda _: True,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert executor.commands[0][-2:] == ["api-old", "-"]
    assert (
        store.get_conversation_runtime_session(task.conversation_id, "codex_api")
        == "api-failed"
    )
    assert store.get_conversation_runtime_session(
        task.conversation_id, "codex_oauth"
    ) == "oauth-keep"
    assert store.get_conversation_runtime_session(task.conversation_id, "codex_oauth") == "oauth-keep"


@pytest.mark.parametrize(
    "invalidation", ["wire_mismatch", "missing_session"]
)
def test_api_consumer_starts_fresh_for_incompatible_or_missing_session(
    store, task, context, invalidation
):
    _seed_consumer_session(store, task, context, "oauth-keep")
    _seed_consumer_session(store, task, context, "api-old", route="codex_api")
    if invalidation == "wire_mismatch":
        store.upsert_conversation_runtime_session(
            task.conversation_id, "codex_api", "api-old", "outdated-contract"
        )
    config, router, adapter = _consumer_runtime_dependencies(store, routes="codex_api")
    executor = CapturingExecutor(_result_jsonl(session="api-new"))
    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
        runtime_config=config,
        runtime_router=router,
        codex_adapter=adapter,
        codex_session_exists=(
            (lambda _: False)
            if invalidation == "missing_session"
            else (lambda _: True)
        ),
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert executor.commands[0][3] == "exec"
    assert "resume" not in executor.commands[0]
    assert store.get_conversation_runtime_session(
        task.conversation_id, "codex_api"
    ) == "api-new"
    assert store.get_conversation_runtime_session(
        task.conversation_id, "codex_oauth"
    ) == "oauth-keep"
    assert store.get_conversation_runtime_session(task.conversation_id, "codex_oauth") == "oauth-keep"


def test_api_consumer_force_rerun_reuses_existing_session_with_new_generation(
    store, task, context
):
    _seed_consumer_session(store, task, context, "api-keep", route="codex_api")
    config, router, adapter = _consumer_runtime_dependencies(store, routes="codex_api")
    executor = CapturingExecutor(_result_jsonl(session="api-keep"))
    selected_task = task.model_copy(update={"force_new_decision": True})

    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
        runtime_config=config,
        runtime_router=router,
        codex_adapter=adapter,
        codex_session_exists=lambda _: True,
    ).run(selected_task, context, proposal_revision=0, parent_agent_run_id=None)

    assert "resume" in executor.commands[0]
    assert "api-keep" in executor.commands[0]
    assert store.get_conversation_runtime_session(
        task.conversation_id, "codex_api"
    ) == "api-keep"


def _expected_empty_skill_session_contract(executor, context):
    # These cases select no Skills, so the base contract is the current wire contract.
    assert not context.skill_names
    setting = next(
        value for value in executor.commands[0]
        if value.startswith("developer_instructions=")
    )
    submitted = json.loads(setting.partition("=")[2])
    developer, marker, _runtime_context = submitted.rpartition(
        "\n\n## 运行环境与能力说明（Runtime Context）"
    )
    assert marker
    # The schema an API route carries as text is covered by the wire contract hash.
    developer = developer.removesuffix(
        "\n\n" + output_schema_instructions(native_output_schema_path("consumer", purpose="general"))
    )
    contract = {
        "conversation_contract_hash": consumer_wire_contract_hash(),
        "developer_instructions_sha256": hashlib.sha256(
            developer.encode("utf-8")
        ).hexdigest(),
    }
    encoded = json.dumps(contract, sort_keys=True, separators=(",", ":"))
    return "selected-skills:consumer-developer:" + hashlib.sha256(
        encoded.encode("utf-8")
    ).hexdigest()


def test_api_contract_refresh_keeps_each_route_session_current(
    store, task, context
):
    old_hash = "old-wire-contract"
    store.upsert_conversation(task.conversation_id, "Group", False)
    store.upsert_conversation_runtime_session(task.conversation_id, "codex_oauth", "oauth-old")
    store.upsert_conversation_runtime_session(
        task.conversation_id, "codex_oauth", "oauth-old", old_hash
    )
    store.upsert_conversation_runtime_session(
        task.conversation_id, "codex_api", "api-old", old_hash
    )
    api_config, api_router, api_adapter = _consumer_runtime_dependencies(
        store, routes="codex_api"
    )
    api_executor = CapturingExecutor(_result_jsonl(session="api-new"))

    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=api_executor,
        runtime_config=api_config,
        runtime_router=api_router,
        codex_adapter=api_adapter,
        codex_session_exists=lambda _: True,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    api_hash = store.get_conversation_runtime_session_contract_hash(
        task.conversation_id, "codex_api"
    )
    assert api_hash == _expected_empty_skill_session_contract(api_executor, context)
    assert store.get_conversation_runtime_session_contract_hash(
        task.conversation_id, "codex_oauth"
    ) == old_hash

    oauth_config, oauth_router, oauth_adapter = _consumer_runtime_dependencies(
        store, routes="codex_oauth"
    )
    oauth_executor = CapturingExecutor(_result_jsonl(session="oauth-new"))
    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=oauth_executor,
        runtime_config=oauth_config,
        runtime_router=oauth_router,
        codex_adapter=oauth_adapter,
        codex_session_exists=lambda _: True,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert "resume" not in api_executor.commands[0]
    assert "resume" not in oauth_executor.commands[0]
    oauth_hash = store.get_conversation_runtime_session_contract_hash(
        task.conversation_id, "codex_oauth"
    )
    assert oauth_hash == _expected_empty_skill_session_contract(oauth_executor, context)
    assert store.get_conversation_runtime_session_contract_hash(
        task.conversation_id, "codex_api"
    ) == api_hash

def test_route_session_without_contract_hash_starts_fresh(store, task, context):
    store.upsert_conversation_runtime_session(
        task.conversation_id, "codex_api", "upgraded-row-without-hash"
    )
    config, router, adapter = _consumer_runtime_dependencies(store, routes="codex_api")
    executor = CapturingExecutor(_result_jsonl(session="api-new"))

    ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        executor=executor,
        runtime_config=config,
        runtime_router=router,
        codex_adapter=adapter,
        codex_session_exists=lambda _: True,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert "resume" not in executor.commands[0]
    assert store.get_conversation_runtime_session(task.conversation_id, "codex_api") == "api-new"
    assert store.get_conversation_runtime_session_contract_hash(
        task.conversation_id, "codex_api"
    ) == _expected_empty_skill_session_contract(executor, context)


def test_claude_route_session_is_not_checked_as_local_codex_history(store, task):
    contract_hash = consumer_wire_contract_hash()
    store.upsert_conversation_runtime_session(
        task.conversation_id, "claude_api", "claude-session", contract_hash
    )
    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "claude_api",
            **claude_api_env("test-claude-secret"),
        }
    )
    checked: list[str] = []
    runner = ConsumerAgentRunner(
        store=store,
        workspace=Path("/workspace"),
        runtime_config=config,
        codex_session_exists=lambda session_id: checked.append(session_id) or False,
    )

    assert runner._route_session_exists("claude_api", "claude-session") is True
    assert checked == []


def _consumer_failure_wire(error_code: str, outcome: str = "failed") -> str:
    payload = json.dumps(
        {
            "action": outcome, "reason": "Observed tool failure", "target": {}, "evidence_refs": [],
            "summary": "The unsubscribe page state could not be determined.",
            "payload": {},
            "decision_options": [],
            "risk": "low",
            "confidence": 1.0,
            "rule_coverage": 1.0,
            "information_completeness": 1.0,
            "error_code": error_code,
            "error_retryable": True,
            "error_authorization_required": False,
            
        }
    )
    return json.dumps(
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": payload},
        }
    )


def test_consumer_cannot_report_a_page_it_never_opened() -> None:
    """One live task failed eight Consumer turns on a page nothing had opened.

    Its durable record held no claim, no step and no receipt, so no browser
    had ever run. The Consumer was repeating a technical failure it found in
    its own task context as this turn's finding, and the task could never
    reach the turn that would actually open the page.
    """

    with pytest.raises(ResultParseError, match="no browser"):
        consumer_agent._parse_consumer_result(
            _consumer_failure_wire("email_unsubscribe_page_state_unknown")
        )


def test_consumer_cannot_self_report_parent_mcp_injection_absent() -> None:
    with pytest.raises(ResultParseError, match="parent Agent MCP"):
        consumer_agent._parse_consumer_result(
            _consumer_failure_wire("xiaoqing_interview_mcp_not_injected")
        )


def test_a_failure_the_consumer_turn_can_own_is_still_accepted() -> None:
    result = consumer_agent._parse_consumer_result(
        _consumer_failure_wire("email_provider_transient:TimeoutError")
    )

    assert result.error.code == "agent_reported_failure"
    assert result.error.source_code == "email_provider_transient:TimeoutError"


def test_only_a_failed_outcome_is_checked_for_browser_codes() -> None:
    result = consumer_agent._parse_consumer_result(
        _consumer_failure_wire(
            "email_unsubscribe_page_state_unknown",
            outcome="no_action",
        )
    )

    assert result.error.code == "email_unsubscribe_page_state_unknown"


def test_decision_quality_gate_defines_how_to_score_the_coverage_fields():
    """The gates were load-bearing on an undefined scale.

    The protocol demanded four numbers and gated on `< 0.5` without ever
    saying what the numbers measure, so every agent scored itself above the
    gate: across 1092 production runs `rule_coverage` never once fell below
    0.5, and `information_completeness` did 12 times, while results whose own
    summary listed missing materials reported 0.98.
    """

    text = " ".join(consumer_agent.DECISION_QUALITY_GATE_INSTRUCTIONS.split())

    # The scale is defined, not just thresholded.
    assert "How to score the two coverage fields" in text
    assert "the share of the facts this decision requires" in text

    # Actions already taken must not inflate the material score.
    assert "does NOT raise this score" in text

    # A written rule is required; own judgement does not count.
    assert "do not count" in text
    assert "not permission to decide on common sense" in text

    # The scores must agree with the summary that accompanies them.
    assert "must agree with your own summary" in text


def test_decision_quality_gate_requires_independent_judgment_of_removal_requests():
    text = " ".join(consumer_agent.DECISION_QUALITY_GATE_INSTRUCTIONS.split())

    assert "the request itself is not authorization" in text
    assert "You must independently assess the content, exact scope, authority, and consequences" in text
    assert "Do not perform a destructive removal solely because its requester asked" in text
    assert "A missing removal capability is an execution limitation, not a reusable rule gap" in text
    assert "even facts only the principal can provide" in text
    assert "not by themselves a needs_human policy choice" in text
    assert "Do not transfer a current-instance business decision to the principal" in text


def test_decision_quality_gate_makes_score_thresholds_mandatory_for_consumer_and_audit():
    from app.prompt_composition import PromptConfiguration

    configuration = PromptConfiguration("", "", "{{task_context}}", "")
    expected = (
        "apply this outcome gate in order",
        "information_completeness < 0.5 means ask one focused factual question in a normal proposal",
        "needs_human is allowed only when (risk is high and confidence < 0.5) or rule_coverage < 0.5",
        "two to four mutually exclusive options",
        "A missing fact or a request that the principal decide this one business case is not a policy gap",
        "Audit must independently check that the proposed outcome matches these scores",
        "otherwise do not return needs_human",
    )
    consumer = " ".join(
        consumer_developer_instructions(prompt_configuration=configuration).split()
    )
    audit = " ".join(
        audit_developer_instructions(
            "Verify the candidate.", prompt_configuration=configuration
        ).split()
    )

    for instructions in (consumer, audit):
        for clause in expected:
            assert clause in instructions


def test_removal_judgment_contract_is_in_both_consumer_and_audit_prompts():
    from app.prompt_composition import PromptConfiguration

    configuration = PromptConfiguration("", "", "{{task_context}}", "")
    consumer = " ".join(
        consumer_developer_instructions(prompt_configuration=configuration).split()
    )
    audit = " ".join(
        audit_developer_instructions(
            "Verify the candidate.", prompt_configuration=configuration
        ).split()
    )

    for instructions in (consumer, audit):
        assert "the request itself is not authorization" in instructions
        assert "do not ask the principal to perform that current action for you" in instructions
        assert "missing removal capability is an execution limitation" in instructions


def test_the_protocol_keeps_controlled_actions_as_typed_proposals():
    """The Consumer may prepare a send but may not dispatch it."""

    protocol = " ".join(consumer_agent.CONSUMER_ROLE_BOUNDARY.split())

    assert "Controlled structured actions are proposals" in protocol
    assert "do not dispatch them yourself" in protocol
    assert "no shell argv" in protocol


def test_consumer_checks_existing_audience_before_requesting_group_send_authorization():
    protocol = " ".join(consumer_agent.CONSUMER_ROLE_BOUNDARY.split())

    assert "same conversation ID" not in protocol
    assert "prior messages in that conversation" not in protocol
    assert "ceo-message-triage" not in consumer_developer_instructions("rules")


def test_audit_checks_existing_audience_before_refusing_group_send():
    protocol = " ".join(consumer_agent.AUDIT_ROLE_BOUNDARY.split())

    assert "same conversation ID" not in protocol
    assert "already disclosed to those recipients" not in protocol
    assert "new recipient or undisclosed detail" not in protocol


def test_audit_checks_terminal_decision_before_system_execution():
    """Audit must review the entire plan before the system acts."""

    boundary = consumer_agent.AUDIT_ROLE_BOUNDARY

    assert "without executing actions" in boundary
    assert "Review the whole action plan" in boundary
    assert "action order" in boundary
    assert "applicable rules and prior-stage receipts" in boundary


def test_audit_reviews_proposal_and_human_question_as_separate_stages():
    """Audit does not execute a proposal or originate a question."""
    from app.consumer_agent import AUDIT_ROLE_BOUNDARY

    text = " ".join(AUDIT_ROLE_BOUNDARY.split())
    assert "An approved human request authorizes only publication of the question" in text
    assert "no branch executes until the person selects it" in text
    assert "Audit never originates a human question" in text
    assert "needs_human reason is one short sentence in ordinary Chinese, at most 100 characters" in text


def test_consumer_writes_dingtalk_in_markdown_and_reasons_in_plain_language():
    """Derek, 2026-09-24/25: structured Markdown for DingTalk messages; a
    needs_human reason leads with the decision, without internal terms."""
    from app.consumer_agent import CONSUMER_ROLE_BOUNDARY

    text = " ".join(CONSUMER_ROLE_BOUNDARY.split())
    assert "DingTalk bodies use structured Markdown" not in text
    assert "OA comments and email use plain text" not in text


def test_needs_human_reason_prompt_is_plain_language_and_bounded():
    text = " ".join(consumer_agent.DECISION_QUALITY_GATE_INSTRUCTIONS.split())
    assert "one plain-Chinese sentence of at most 100 characters" in text
    assert "Avoid jargon; keep evidence in decision_basis" in text


def test_a_scheduled_task_message_to_derek_gets_a_prepared_body(tmp_path):
    """The daily report's notice is prepared like a DingTalk reply (run 84467)."""
    from types import SimpleNamespace

    from app.agent_contracts import ConsumerAgentResult
    from app.consumer_agent import _prepare_outgoing_dingtalk_messages
    from app.service_message_sender import agent_message_delivery_key

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    task = SimpleNamespace(
        id=1, business_object_key="scheduled-task-run:84467",
        execution_generation="scheduled-run-84467",
    )
    context = SimpleNamespace(
        channel="scheduled", trigger_text="按 $ceo-daily-report 生成",
        trigger_raw_payload={},
    )
    result = ConsumerAgentResult.model_validate({
        "outcome": "proposal",
        "summary": "Publish and notify.",
        "proposal": {
            "objective": "Deliver the daily report",
            "actions": [{
                "description": "Tell Derek the report is published.",
                "action_identity": "daily-report-notice",
                "capability": "dingtalk-chat",
                "operation": "send_direct_message",
                "effect": "external",
                "target": {"user_id": "derek-user"},
                "payload": {"content": "CEO 每日总结已发布"},
            }],
            "sourced_facts": [],
            "authored_judgment": "Notify once.",
        },
        "decision_options": [],
        "error": {"code": "", "retryable": False, "authorization_required": False},
        "risk": "low", "confidence": 1.0, "rule_coverage": 1.0,
        "information_completeness": 1.0,
    })

    _prepare_outgoing_dingtalk_messages(
        result, store=store, task=task, context=context, proposal_revision=0
    )

    assert store.get_outbound_postfix(
        "dingtalk",
        agent_message_delivery_key(
            business_object_key=task.business_object_key,
            action_identity="daily-report-notice",
            execution_generation=task.execution_generation,
            proposal_revision=0,
        ),
    ) is not None


def test_generic_dingtalk_send_to_conversation_gets_prepared_before_audit(tmp_path):
    """A generic send_message may target a conversation without a recipient ID."""
    from types import SimpleNamespace

    from app.agent_contracts import ConsumerAgentResult
    from app.consumer_agent import _prepare_outgoing_dingtalk_messages
    from app.service_message_sender import agent_message_delivery_key

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    task = SimpleNamespace(
        id=1, business_object_key="reply-task:405687",
        execution_generation="generation-1",
    )
    context = SimpleNamespace(
        channel="dingtalk", trigger_text="原始触发消息", trigger_raw_payload={},
    )
    result = ConsumerAgentResult.model_validate({
        "outcome": "proposal", "summary": "Send a reviewed message.",
        "proposal": {
            "objective": "Answer in the current conversation",
            "actions": [{
                "description": "在当前会话发送回复",
                "action_identity": "conversation-reply",
                "capability": "dingtalk-chat", "operation": "send_message",
                "effect": "external", "target": {"conversation_id": "group-1"},
                "payload": {"content": "有依据的回复"},
            }],
            "sourced_facts": [], "authored_judgment": "Reply once.",
        },
        "decision_options": [],
        "error": {"code": "", "retryable": False, "authorization_required": False},
        "risk": "low", "confidence": 1.0, "rule_coverage": 1.0,
        "information_completeness": 1.0,
    })

    prepared_result = _prepare_outgoing_dingtalk_messages(
        result, store=store, task=task, context=context, proposal_revision=0,
    )

    action = prepared_result.proposal.actions[0]
    key = agent_message_delivery_key(
        business_object_key=task.business_object_key,
        action_identity=action.action_identity,
        execution_generation=task.execution_generation,
        proposal_revision=0,
    )
    prepared = store.get_outbound_postfix("dingtalk", key)
    assert prepared is not None
    assert action.payload["content"] == prepared.final_body
    assert "有依据的回复" in prepared.final_body


def test_source_capture_failure_preserves_native_error_and_authentication(store, task, context):
    from app.dws_client import DwsError
    class Source:
        def read_oa_approval_detail(self, ref):
            assert ref == "process-1"
            raise DwsError("OA permission denied", code="PAT_HIGH_RISK_NO_PERMISSION", server_key="dingtalk-oa")
    runner = ConsumerAgentRunner(
        store=store, workspace=Path("/workspace"), source_client=Source(),
        executor=CapturingExecutor(_proposal_jsonl(
            {"remark": "Approved"}, capability="dingtalk-oa", operation="approve",
            target={"process_instance_id": "process-1", "task_id": "task-1"},
        )),
    )
    with pytest.raises(Exception, match="permission denied"):
        runner.run(task, context, proposal_revision=0, parent_agent_run_id=None)
    [run] = store.list_agent_runs_for_task_generation(task.id, task.execution_generation)
    detail = json.loads(run.structured_error_json)
    assert detail["code"] == "authorization_required"
    assert detail["source_code"] == "PAT_HIGH_RISK_NO_PERMISSION"
    assert detail["source"] == "dingtalk-oa"
    assert detail["authorization_required"] is True
    assert detail["retryable"] is False
    assert "permission denied" in detail["detail"]
    assert run.status == "failed" and not run.final_result_json


@pytest.mark.parametrize("envelope, native_code, message, authorization", [
    ({"success": False, "errcode": 90020, "errmsg": "Native quota exceeded"},
     "90020", "Native quota exceeded", False),
    ({"success": False, "errorCode": "PAT_MEDIUM_RISK_NO_PERMISSION",
      "errorMessage": "Native resource permission denied"},
     "PAT_MEDIUM_RISK_NO_PERMISSION", "Native resource permission denied", True),
])
def test_source_capture_native_oa_failure_envelope_persists_diagnostics(
    store, task, context, envelope, native_code, message, authorization,
):
    from app.reviewed_sources import ReviewedSourceReadError

    class Source:
        def read_oa_approval_detail(self, ref):
            assert ref == "process-1"
            return envelope

    runner = ConsumerAgentRunner(
        store=store, workspace=Path("/workspace"), source_client=Source(),
        executor=CapturingExecutor(_proposal_jsonl(
            {"remark": "Approved"}, capability="dingtalk-oa", operation="approve",
            target={"process_instance_id": "process-1", "task_id": "task-1"},
        )),
    )
    with pytest.raises(ReviewedSourceReadError, match=message):
        runner.run(task, context, proposal_revision=0, parent_agent_run_id=None)
    [run] = store.list_agent_runs_for_task_generation(task.id, task.execution_generation)
    detail = json.loads(run.structured_error_json)
    assert detail["code"] == ("authorization_required" if authorization else "provider_read_failed")
    assert detail["source_code"] == native_code
    assert detail["source"] == "dingtalk-oa"
    assert message in detail["detail"]
    assert detail["authorization_required"] is authorization
    assert detail["retryable"] is False
    assert run.status == "failed" and not run.final_result_json


def test_saved_prompt_changes_update_input_and_start_new_route_session(store, task, context, tmp_path, monkeypatch):
    developer = tmp_path / 'developer.md'
    user = tmp_path / 'user.md'
    profile = tmp_path / 'profile.md'
    developer.write_text('Original shared principle')
    user.write_text('{{task_context}}')
    profile.write_text('Profile fixture')
    monkeypatch.setenv('CEO_DEVELOPER_PROMPT_TEMPLATE_PATH', str(developer))
    monkeypatch.setenv('CEO_USER_PROMPT_TEMPLATE_PATH', str(user))
    monkeypatch.setenv('CEO_WORK_PROFILE_PATH', str(profile))
    _seed_consumer_session(store, task, context, 'existing-conversation-session', route='codex_api')
    before_hash = store.get_conversation_runtime_session_contract_hash(task.conversation_id, 'codex_api')
    developer.write_text('Changed shared principle')
    user.write_text('Configured task wrapper\n{{task_context}}')
    config, router, adapter = _consumer_runtime_dependencies(store, routes='codex_api')
    executor = CapturingExecutor(_result_jsonl(session='new-conversation-session'))

    result = ConsumerAgentRunner(store=store, workspace=Path('/workspace'), executor=executor,
        runtime_config=config, runtime_router=router, codex_adapter=adapter, codex_session_exists=lambda _: True,
    ).run(task, context, proposal_revision=0, parent_agent_run_id=None)

    assert 'resume' not in executor.commands[0]
    assert store.get_conversation_runtime_session(task.conversation_id, 'codex_api') == 'new-conversation-session'
    assert 'Changed shared principle' in '\n'.join(executor.commands[0])
    assert executor.prompts[0].startswith('Configured task wrapper\n')
    assert context.trigger_text in executor.prompts[0]
    assert store.get_conversation_runtime_session_contract_hash(task.conversation_id, 'codex_api') != before_hash
    saved = store.get_agent_run(result.run_id)
    snapshot = next(event for event in _prompt_observations(store, saved.id) if event.get('type') == 'runtime.prompt')
    assert snapshot['task_prompt'] == executor.prompts[0]
    from app.prompt_composition import load_prompt_configuration
    assert snapshot['invocation_facts']['prompt_configuration'] == load_prompt_configuration().fingerprints()


def test_consumer_builds_native_role_skill_config_once(store, task, context, tmp_path, monkeypatch):
    from tests.support.role_skill_scan import track_role_skill_build, assert_single_role_skill_build

    calls, expected = track_role_skill_build(tmp_path, monkeypatch)
    selected = replace(context, skill_names=("ceo-document-review",))
    executor = CapturingExecutor(_result_jsonl())
    ConsumerAgentRunner(store=store, workspace=Path("/workspace"), executor=executor).run(
        task, selected, proposal_revision=0, parent_agent_run_id=None,
    )
    assert_single_role_skill_build(calls, expected, executor)


@pytest.mark.parametrize("purpose", ("general", "oa"))
def test_claude_native_schema_keeps_action_target_payload_relationship(purpose):
    import jsonschema

    schema = claude_consumer_output_schema(purpose)
    assert "oneOf" not in json.dumps(schema) and "allOf" not in json.dumps(schema)
    base = {
        "summary": "s", "reason": "r", "evidence_refs": [], "decision_options": [],
        "risk": "low", "confidence": 1.0, "rule_coverage": 1.0,
        "information_completeness": 1.0, "error_code": "",
        "error_retryable": False, "error_authorization_required": False,
    }
    validator = jsonschema.Draft202012Validator(schema)
    proposal = ConsumerProposal.model_validate({
        "objective": "answer", "sourced_facts": [], "authored_judgment": "j",
        "actions": [{
            "description": "reply", "action_identity": "reply-1",
            "capability": "dingtalk-chat", "operation": "reply_to_message",
            "target": {"conversation_id": "c", "message_id": "m"},
            "payload": {"content": "hi"},
        }],
    }).model_dump(mode="json")
    plan = {**base, "action": "plan", "target": {}, "payload": proposal}
    assert validator.is_valid(plan), list(validator.iter_errors(plan))[:1]
    assert not validator.is_valid({
        **plan, "target": {"conversation_id": "c", "message_id": "m"}})
    if purpose == "oa":
        valid = {**base, "action": "comment", "target": {"process_instance_id": "p"},
                 "payload": {"content": "ok"}}
        bad = {**valid, "target": {"conversation_id": "c", "message_id": "m"}}
    else:
        valid = {**base, "action": "reply",
                 "target": {"conversation_id": "c", "message_id": "m"},
                 "payload": {"content": "ok"}}
        bad = {**valid, "target": {"conversation_id": "c", "reply_to_message_id": "m"}}
    assert validator.is_valid(valid), list(validator.iter_errors(valid))[:1]
    assert not validator.is_valid(bad)

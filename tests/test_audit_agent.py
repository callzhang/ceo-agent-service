"""Audit reviews the whole typed candidate without provider writes.

The former Audit-executes tests were removed with that obsolete responsibility;
system execution and receipts are covered by test_system_executor.py.
"""
from tests.support.native_run_rows import find_run_for_turn

import json
import tomllib

from app.codex_runner import output_schema_instructions
from app.native_agent_output import native_output_schema_path
from dataclasses import replace
from pathlib import Path

import pytest

from app.store import AGENT_RUN_SQL
from app.agent_context import AgentTaskContext, AuditTurnContext
from app.agent_cron.commands import (
    ServiceCommandConsumerContext,
    ServiceCommandSkillMaterial,
)
from app.agent_contracts import AuditAgentResult, AuditOutcome, ConsumerAgentResult
from app.agent_result import ResultParseError
from app.agent_runtime_config import load_runtime_config
from app.agent_runtime_contracts import RuntimeCapabilitySnapshot
from app.agent_runtime_router import AgentRuntimeRouter
from app.audit_agent import (
    AuditAgentRunner,
    validate_audit_candidate_decision_quality,
    validate_audit_candidate_fields,
)
from app.codex_runtime_adapter import CodexRuntimeAdapter
from app.process_runner import ProcessRunResult
from app.reviewed_candidates import candidate_digest
from app.store import AgentRole, AutoReplyStore
from tests.runtime_route_env import codex_api_env


def _candidate() -> ConsumerAgentResult:
    return ConsumerAgentResult.model_validate({
        "outcome": "proposal", "summary": "Notify applicant", "proposal": {
            "objective": "Send exact notice", "actions": [{
                "description": "Notify applicant", "action_identity": "notice",
                "capability": "dingtalk-chat", "operation": "send_direct_message",
                "target": {"open_dingtalk_id": "applicant"},
                "payload": {"content": "Exact prepared notice"},
            }], "sourced_facts": [], "authored_judgment": "Applicant needs status",
        }, "decision_options": [], "error": {"code": "", "retryable": False,
            "authorization_required": False}, "risk": "low", "confidence": 0.9,
        "rule_coverage": 1.0, "information_completeness": 1.0,
        "needs_human_reason": None, "decision_basis": None,
        "requested_input": None, "stage_index": 0,
        "predecessor_review_id": None, "continue_after_execution": False,
        
    })


def test_audit_rejects_low_risk_principal_purpose_handoff():
    candidate = _candidate().model_copy(update={
        "purpose_output": {
            "purpose": "general",
            "action": "handoff_principal",
            "reason": "Need principal to add a meeting attendee",
            "target": {"conversation_id": "c", "message_id": "m"},
            "payload": {},
            "evidence_refs": ["message:m"],
        },
    })
    audit_result = AuditAgentResult.model_validate({
        "outcome": "approve", "summary": "Reviewed candidate",
        "proposal_revision": 0, "candidate_digest": "a" * 64,
        "evidence_refs": ["source:1"], "feedback": None,
        "error": {"code": "", "retryable": False, "authorization_required": False},
        "risk": "low", "confidence": 0.9, "rule_coverage": 1.0,
        "information_completeness": 1.0,
    })
    with pytest.raises(ResultParseError, match="low-risk purpose handoff"):
        validate_audit_candidate_fields(audit_result, candidate)


def test_audit_rechecks_needs_human_candidate_against_quality_scores():
    candidate = ConsumerAgentResult.model_validate({
        "outcome": "needs_human", "summary": "Choose a policy",
        "proposal": None, "decision_options": [
            {"key": "A", "label": "Adopt rule A", "instruction": "Use rule A for this task class.",
             "consequence": "Future matching tasks use rule A.", "applies_to": "task_class",
             "plan": _candidate().proposal.model_dump(mode="json")},
            {"key": "B", "label": "Adopt rule B", "instruction": "Use rule B for this task class.",
             "consequence": "Future matching tasks use rule B.", "applies_to": "task_class",
             "terminal_outcome": "skipped", "reason": "Do not proceed without a rule choice."},
        ],
        "requested_input": None,
        "needs_human_reason": "The rule coverage is incomplete",
        "decision_basis": {
            "verified_facts": [{
                "assertion": "The current decision depends on a specific unresolved policy.",
                "references": ["source:1"],
            }],
            "rule_evidence": [{
                "assertion": "No applicable rule covers this decision.",
                "references": ["skill:current"],
            }],
            "quality_explanation": "Information is complete but the applicable rule is missing.",
            "no_external_action_evidence": [{
                "assertion": "No external action has been taken.",
                "references": ["audit:no-action"],
            }],
            "conclusion": "A rule decision is required.",
        },
        "risk": "low", "confidence": 1.0, "rule_coverage": 0.49,
        "information_completeness": 1.0,
        "error": {"code": "", "retryable": False, "authorization_required": False},
    }).model_copy(update={
        "rule_coverage": 1.0,
        "risk": "low",
        "confidence": 0.99,
    })
    audit_result = AuditAgentResult.model_validate({
        "outcome": "approve", "summary": "Reviewed candidate",
        "proposal_revision": 0, "candidate_digest": "a" * 64,
        "evidence_refs": ["source:1"], "feedback": None,
        "error": {"code": "", "retryable": False, "authorization_required": False},
        "risk": "low", "confidence": 0.9, "rule_coverage": 1.0,
        "information_completeness": 1.0,
    })

    with pytest.raises(ResultParseError, match="trigger quotes a verified agent-authored message"):
        from app.audit_agent import validate_audit_candidate_decision_quality

        validate_audit_candidate_decision_quality(
            candidate, trigger_quotes_agent_message=True,
        )

    with pytest.raises(ResultParseError, match="does not satisfy decision quality gate"):
        validate_audit_candidate_fields(audit_result, candidate)


def test_audit_rejects_legacy_current_instance_question_as_needs_human():
    from app.agent_contracts import parse_persisted_consumer_result

    candidate = parse_persisted_consumer_result({
        "outcome": "needs_human", "summary": "Need a current salary boundary",
        "proposal": None, "decision_options": [],
        "requested_input": "What salary ceiling should I use for this candidate?",
        "needs_human_reason": "This current business choice is consequential",
        "decision_basis": {
            "verified_facts": [{"assertion": "Known current facts were reviewed.", "references": ["source:1"]}],
            "rule_evidence": [{"assertion": "No missing reusable rule was identified.", "references": ["skill:1"]}],
            "quality_explanation": "A current-instance answer is being requested.",
            "no_external_action_evidence": [{"assertion": "No action has been taken.", "references": ["audit:1"]}],
            "conclusion": "This is a fact or business question, not a reusable rule decision.",
        },
        "risk": "high", "confidence": 0.42, "rule_coverage": 1.0,
        "information_completeness": 0.62,
        "error": {"code": "", "retryable": False, "authorization_required": False},
    })
    with pytest.raises(ResultParseError, match="current-instance questions must be ordinary proposals"):
        validate_audit_candidate_decision_quality(candidate)


def _decoded_instructions(command):
    return [tomllib.loads(part)["developer_instructions"]
            for part in command if part.startswith("developer_instructions=")]


def _wire(*, outcome: str = "approve") -> str:
    result = {
        "outcome": outcome, "summary": "Reviewed whole candidate",
        "evidence_refs": ["source:1"],
        "feedback": ({"rule": "Missing source", "observation": "Unverified fact",
                     "requested_revision": "Read the source", "observation_basis": "business",
                     "candidate_field_assertions": []} if outcome in ("return", "reject") else None),
        "error_code": "", "error_retryable": False,
        "error_authorization_required": False, "risk": "low", "confidence": 0.9,
        "rule_coverage": 1.0, "information_completeness": 1.0,
    }
    return "\n".join((
        json.dumps({"type": "thread.started", "thread_id": "audit-session"}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(result)}}),
    ))


class CapturingExecutor:
    def __init__(self, stdout: str):
        self.stdout = stdout
        self.commands: list[list[str]] = []
        self.prompts: list[str] = []
        self.environments: list[dict[str, str]] = []
        self.outputs: list[str] = []

    def __call__(self, command, *, on_stdout_line, **kwargs):
        if getattr(self, 'capture_active_events', None):
            self.active_events = self.capture_active_events()
        self.commands.append(command)
        self.prompts.append(kwargs["prompt"])
        self.environments.append(dict(kwargs["env"]))
        stdout = self.stdout
        if any("audit_agent_native_output.schema.json" in str(part)
               or "# Output JSON Schema" in str(part) for part in command):
            lines = stdout.splitlines()
            for index, line in enumerate(lines):
                event = json.loads(line)
                item = event.get("item", {})
                if item.get("type") != "agent_message":
                    continue
                output = json.loads(item["text"])
                if "outcome" in output:
                    output["decision"] = {
                        "outcome": output.pop("outcome"),
                        "feedback": output.pop("feedback", None),
                    }
                item["text"] = json.dumps(output)
                lines[index] = json.dumps(event)
            stdout = "\n".join(lines)
        self.outputs.append(stdout)
        for line in stdout.splitlines():
            on_stdout_line(line)
        return ProcessRunResult(0, stdout, "")


@pytest.fixture
def setup(tmp_path: Path):
    store = AutoReplyStore(tmp_path / "audit.sqlite3")
    store.enqueue_reply_task(
        conversation_id="cid-audit", conversation_title="Review", single_chat=True,
        trigger_message_id="msg-audit", trigger_create_time="2026-10-04 10:00:00",
        trigger_sender="Derek", trigger_text="Notify applicant",
    )
    task = store.claim_reply_tasks(limit=1)[0]
    candidate = _candidate()
    parent = store.claim_agent_run(
        task.id, task.execution_generation, role=AgentRole.CONSUMER,
        proposal_revision=0, turn_attempt=0, parent_agent_run_id=None,
        operation_id="", owner="consumer",
    ).run
    store.complete_agent_run(parent.id, candidate.model_dump(mode="json"), owner="consumer")
    context = AuditTurnContext(
        task=AgentTaskContext(
            task_id=task.id, channel=task.channel, conversation_id=task.conversation_id,
            conversation_title=task.conversation_title, single_chat=task.single_chat,
            trigger_message_id=task.trigger_message_id, trigger_sender=task.trigger_sender,
            trigger_text=task.trigger_text, trigger_create_time=task.trigger_create_time,
            messages=(), materials=(), prior_receipts=(),
        ),
        proposal_revision=0, operation_id="audit-operation",
        candidate=candidate, candidate_digest=candidate_digest(candidate),
        audit_rules="Check exact audience and content.",
    )
    config = load_runtime_config({
        "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,codex_api",
        **codex_api_env("fallback-test-key"),
    })
    capabilities = frozenset({
        "structured_output", "local_schema_validation", "audit_effect_visibility",
        "reviewed_read_tools", "agent_cli.dws", "task_context",
        "channel:dingtalk", "mcp:agent_cli:reviewed_read",
        "native_cli:reviewed", "native_cli:dws", "mcp:memory_connector:read",
        "role_bound_agent_tools",
    })
    snapshots = {
        route.name: RuntimeCapabilitySnapshot(
            route_name=route.name, capabilities=capabilities, healthy=True,
            checked_at="2026-08-20 00:00:00", expires_at="2099-08-20 00:00:00",
        ) for route in config.routes
    }
    router = AgentRuntimeRouter(routes=config.routes, store=store, snapshots=snapshots)
    return store, task, parent, context, config, router


def _runner(setup, executor):
    store, _task, _parent, _context, config, router = setup
    if isinstance(executor, CapturingExecutor):
        from app.native_trajectory import live_events
        def capture_active_events():
            with store._connect() as db:
                run_id = db.execute(f"select id from ({AGENT_RUN_SQL}) where status='running' order by id desc limit 1").fetchone()[0]
            return live_events(str(store.path.resolve()), run_id) or []
        executor.capture_active_events = capture_active_events
    return AuditAgentRunner(
        store=store, workspace=Path("/workspace"), executor=executor,
        runtime_config=config, runtime_router=router,
        codex_adapter=CodexRuntimeAdapter(Path("/workspace"), config),
    )


@pytest.mark.parametrize("continuable", [False, True, None, "false"])
def test_audit_retry_does_not_resume_explicit_noncontinuable_session(setup, monkeypatch, continuable):
    from app.agent_turn_runner import AgentTurnProcess

    store, task, parent, context, _config, _router = setup
    prior = store.claim_agent_run(
        task.id, task.execution_generation, role=AgentRole.AUDIT,
        proposal_revision=0, turn_attempt=0, parent_agent_run_id=parent.id,
        operation_id=context.operation_id, owner="prior-audit",
    ).run
    store.set_agent_run_session(prior.id, "unusable-session", owner="prior-audit")
    store.fail_agent_run(prior.id, {
        "code": "dependency_read_unavailable", "retryable": True,
        "session_continuable": continuable,
    }, owner="prior-audit")
    captured = {}

    def execute(_self, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(AgentTurnProcess, "execute", execute)
    _runner(setup, None).run(task, context, turn_attempt=1, parent_agent_run_id=parent.id)
    assert captured.get("force_new_session") is (continuable is False)
    assert captured["run"].codex_session_id == ("" if continuable is False else "unusable-session")
    assert store.get_agent_run(prior.id).codex_session_id == "unusable-session"


def test_audit_repeated_result_failure_starts_and_binds_fresh_session(setup):
    store, task, parent, context, _config, _router = setup
    old_ids = []
    for attempt in range(2):
        prior = store.claim_agent_run(
            task.id, task.execution_generation, role=AgentRole.AUDIT,
            proposal_revision=0, turn_attempt=attempt, parent_agent_run_id=parent.id,
            operation_id=context.operation_id, owner="prior-audit",
        ).run
        old_ids.append(prior.id)
        store.set_agent_run_session(prior.id, "old-audit-session", owner="prior-audit")
        store.fail_agent_run(prior.id, {
            "code": "codex_result_invalid", "detail": "same invalid result",
            "retryable": True, "session_continuable": True,
        }, owner="prior-audit")
    executor = CapturingExecutor(_wire())
    result = _runner(setup, executor).run(
        task, context, turn_attempt=2, parent_agent_run_id=parent.id,
    )
    assert result.result.outcome is AuditOutcome.APPROVE
    assert "resume" not in executor.commands[0]
    assert all(store.get_agent_run(i).codex_session_id == "old-audit-session" for i in old_ids)


def test_audit_context_contains_exact_candidate_and_all_review_checks(setup):
    _store, _task, _parent, context, _config, _router = setup
    from app.consumer_agent import audit_developer_instructions
    rendered = audit_developer_instructions(context.audit_rules) + context.render()
    assert context.candidate_digest in rendered
    assert "Exact prepared notice" in rendered
    assert "Check exact audience and content" in rendered
    for phrase in ("business Skill", "applicant or source owner", "technical/provider",
                   "mutually exclusive reusable rule choices", "directly executable option"):
        assert phrase in rendered


def test_human_question_renders_only_reusable_task_class_rule_choices(setup):
    _store, _task, _parent, context, _config, _router = setup
    fact = {"assertion": "Applicant confirmed the current status", "references": ["source:1"]}
    basis = {"verified_facts": [fact], "rule_evidence": [fact],
             "quality_explanation": "No supported reusable rule covers this task class",
             "no_external_action_evidence": [fact], "conclusion": "Ask for a reusable rule"}
    action_plan = context.candidate.proposal.model_dump(mode="json")
    question = ConsumerAgentResult.model_validate({
        **context.candidate.model_dump(mode="json"),
        "outcome": "needs_human", "proposal": None,
        "needs_human_reason": "No current rule covers this class of applicant response",
        "decision_basis": basis,
        "risk": "high", "confidence": 0.49, "rule_coverage": 1.0,
        "information_completeness": 1.0,
        "decision_options": [
            {"key": "send", "label": "Send", "instruction": "Send notice",
             "consequence": "Matching future cases use the reviewed notice", "applies_to": "task_class",
             "plan": action_plan},
            {"key": "stop", "label": "Stop", "instruction": "Do nothing",
             "consequence": "Matching future cases are held for facts", "applies_to": "task_class",
             "terminal_outcome": "skipped",
             "reason": "Applicant already has the information"},
        ],
    })
    rendered = replace(context, candidate=question, candidate_digest=candidate_digest(question)).render()
    document, _ = json.JSONDecoder().raw_decode(rendered.split("Candidate revision\n", 1)[1])
    assert [option["key"] for option in document["candidate"]["decision_options"]] == ["send", "stop"]
    assert all(option["applies_to"] == "task_class" for option in document["candidate"]["decision_options"])
    assert "Exact prepared notice" in rendered
    assert "Applicant already has the information" in rendered
    assert question.requested_input is None


def test_audit_route_requires_role_boundary_and_image_capability(setup):
    _store, _task, _parent, context, _config, _router = setup
    assert AuditAgentRunner._required_capabilities(context) == frozenset({"role_bound_agent_tools"})
    with_image = replace(context, task=replace(context.task, image_paths=("/tmp/audit-image.png",)))
    assert AuditAgentRunner._required_capabilities(with_image) == frozenset({
        "role_bound_agent_tools", "image_input",
    })


def test_review_only_run_preserves_session_and_uses_bound_read_cli(setup):
    store, task, parent, context, _config, _router = setup
    executor = CapturingExecutor(_wire())
    result = _runner(setup, executor).run(
        task, context, turn_attempt=0, parent_agent_run_id=parent.id,
    )
    assert result.result.outcome is AuditOutcome.APPROVE
    saved = store.get_agent_run(result.run_id)
    assert saved.status == "completed" and saved.codex_session_id == "audit-session"
    command = executor.commands[0]
    args_setting = next(value for value in command if value.startswith("mcp_servers.agent_cli.args="))
    assert json.loads(args_setting.split("=", 1)[1]) == [
        "-m", "app.agent_cli", "--role", "audit", "--task-id", str(task.id),
        "--db", str(store.path), "--execution-generation", task.execution_generation,
    ]
    assert "send_approved_dingtalk_message" not in json.dumps(command)
    assert "unsubscribe_email" not in json.dumps(command)
    assert "Execute only the accepted candidate" not in executor.prompts[0]
    assert "agent_cli.read_skill()" in executor.prompts[0]
    snapshot = next(
        event for event in executor.active_events
        if event.get("type") == "runtime.prompt"
    )
    assert snapshot["invocation_facts"]["skill_names"] == []


def test_audit_revision_resumes_audit_owned_session_without_replacing_consumer_session(setup):
    store, task, consumer_0, context_0, _config, _router = setup
    store.upsert_conversation_runtime_session(
        task.conversation_id, "codex_oauth", "consumer-owned-session", "consumer-contract"
    )
    audit_0 = _runner(setup, CapturingExecutor(_wire(outcome="return"))).run(
        task, context_0, turn_attempt=0, parent_agent_run_id=consumer_0.id,
    )

    candidate = context_0.candidate
    consumer_1 = store.claim_agent_run(
        task.id,
        task.execution_generation,
        role=AgentRole.CONSUMER,
        proposal_revision=1,
        turn_attempt=0,
        parent_agent_run_id=audit_0.run_id,
        operation_id="",
        owner="consumer-revision-1",
    ).run
    store.complete_agent_run(
        consumer_1.id, candidate.model_dump(mode="json"), owner="consumer-revision-1"
    )
    context_1 = replace(
        context_0, proposal_revision=1, operation_id="audit-operation-1"
    )
    executor_1 = CapturingExecutor(_wire(outcome="approve"))
    audit_1 = _runner(setup, executor_1).run(
        task, context_1, turn_attempt=0, parent_agent_run_id=consumer_1.id,
    )

    assert audit_1.result.outcome is AuditOutcome.APPROVE
    assert store.get_agent_run(audit_1.run_id).codex_session_id == "audit-session"
    assert "resume" in executor_1.commands[0]
    assert "audit-session" in executor_1.commands[0]
    assert store.get_conversation_runtime_session(
        task.conversation_id, "codex_oauth"
    ) == "consumer-owned-session"


@pytest.mark.parametrize("outcome", ["return", "reject"])
def test_audit_feedback_is_business_review_without_external_result(setup, outcome):
    _store, task, parent, context, _config, _router = setup
    executor = CapturingExecutor(_wire(outcome=outcome))
    result = _runner(setup, executor).run(task, context, turn_attempt=0, parent_agent_run_id=parent.id)
    assert result.result.outcome.value == outcome
    assert result.result.feedback.requested_revision == "Read the source"
    assert "external_result" not in type(result.result).model_fields


def test_candidate_digest_is_checked_before_claim(setup):
    store, task, parent, context, _config, _router = setup
    changed = replace(context, candidate_digest="0" * 64)
    with pytest.raises(ValueError, match="digest mismatch"):
        _runner(setup, CapturingExecutor("")).run(task, changed, turn_attempt=0, parent_agent_run_id=parent.id)
    assert find_run_for_turn(store, task.id, task.execution_generation, role=AgentRole.AUDIT, proposal_revision=0, turn_attempt=0) is None


def test_audit_wire_binding_is_service_owned_and_unexpected_echo_is_rejected(setup):
    _store, task, parent, context, _config, _router = setup
    result = _runner(setup, CapturingExecutor(_wire())).run(
        task, context, turn_attempt=0, parent_agent_run_id=parent.id)
    assert result.result.candidate_digest == context.candidate_digest
    assert result.result.proposal_revision == context.proposal_revision

    raw_lines = _wire().splitlines()
    event = json.loads(raw_lines[-1])
    output = json.loads(event["item"]["text"])
    output["candidate_digest"] = "0" * 64
    output["proposal_revision"] = 17
    event["item"]["text"] = json.dumps(output)
    raw_lines[-1] = json.dumps(event)
    with pytest.raises(ResultParseError):
        _runner(setup, CapturingExecutor("\n".join(raw_lines))).run(
            task, context, turn_attempt=1, parent_agent_run_id=parent.id)


def test_completed_audit_recovery_uses_the_candidate_bound_parser(setup, monkeypatch):
    from types import SimpleNamespace

    import app.agent_turn_runner as turn_runner
    from app.agent_wire_contracts import parse_audit_agent_wire_result

    _store, _task, _parent, context, _config, _router = setup
    attempt = SimpleNamespace(
        result_schema_id="audit-schema", runtime_kind="codex_cli",
        session_id="audit-session", transcript_start=0, transcript_end=1,
    )
    run = SimpleNamespace(role=AgentRole.AUDIT, proposal_revision=context.proposal_revision)
    monkeypatch.setattr(turn_runner, "read_native_result_stream", lambda *_args: _wire())

    recovered = turn_runner.recover_completed_runtime_domain_result(
        attempt, run, schema_id="audit-schema",
        parse_result=lambda raw: parse_audit_agent_wire_result(
            raw, proposal_revision=context.proposal_revision,
            candidate_digest=context.candidate_digest,
        ),
    )

    assert recovered.proposal_revision == context.proposal_revision
    assert recovered.candidate_digest == context.candidate_digest


def test_false_field_feedback_corrects_audit_without_revising_or_approving_candidate(setup):
    store, task, parent, context, _config, _router = setup
    lines = _wire(outcome="return").splitlines()
    event = json.loads(lines[-1])
    output = json.loads(event["item"]["text"])
    output["feedback"].update(observation_basis="candidate_fields", candidate_field_assertions=[{
        "path": ["proposal", "actions", 0, "target", "open_dingtalk_id"],
        "value": 123, "json_type": "number",
    }])
    event["item"]["text"] = json.dumps(output)
    lines[-1] = json.dumps(event)
    with pytest.raises(ResultParseError, match="Audit candidate field assertion"):
        _runner(setup, CapturingExecutor("\n".join(lines))).run(
            task, context, turn_attempt=0, parent_agent_run_id=parent.id)
    failed = find_run_for_turn(store, task.id, task.execution_generation,
        role=AgentRole.AUDIT, proposal_revision=0, turn_attempt=0)
    assert failed.status == "failed"
    assert json.loads(failed.structured_error_json)["code"] == "codex_result_invalid"
    assert json.loads(store.adopted_candidate_for_consumer_run(parent.id)["candidate_json"]) == context.candidate.model_dump(mode="json")
    executor = CapturingExecutor(_wire(outcome="return"))
    result = _runner(setup, executor).run(task, context, turn_attempt=1,
        parent_agent_run_id=parent.id)
    assert result.result.outcome is AuditOutcome.RETURN
    assert "Audit candidate field assertion" in executor.prompts[0]
    assert context.candidate_digest == result.result.candidate_digest


def test_missing_candidate_field_path_error_names_path_and_parent_fields(setup):
    store, task, parent, context, _config, _router = setup
    lines = _wire(outcome="return").splitlines()
    event = json.loads(lines[-1])
    output = json.loads(event["item"]["text"])
    output["feedback"].update(
        observation_basis="candidate_fields",
        candidate_field_assertions=[{
            "path": ["proposal", "summary"],
            "value": "private-candidate-value",
            "json_type": "string",
        }],
    )
    event["item"]["text"] = json.dumps(output)
    lines[-1] = json.dumps(event)
    with pytest.raises(ResultParseError, match="candidate field assertion"):
        _runner(setup, CapturingExecutor("\n".join(lines))).run(
            task, context, turn_attempt=0, parent_agent_run_id=parent.id)

    failed = find_run_for_turn(store, task.id, task.execution_generation,
        role=AgentRole.AUDIT, proposal_revision=0, turn_attempt=0)
    detail = json.loads(failed.structured_error_json)["detail"]
    assert '["proposal", "summary"]' in detail
    assert '"objective"' in detail
    assert '"actions"' in detail
    assert "private-candidate-value" not in detail

    executor = CapturingExecutor(_wire(outcome="return"))
    _runner(setup, executor).run(
        task, context, turn_attempt=1, parent_agent_run_id=parent.id)
    assert '["proposal", "summary"]' in executor.prompts[0]
    assert '"objective"' in executor.prompts[0]


def test_sensitive_audit_output_is_a_result_failure_not_a_process_outage(setup):
    store, task, parent, context, _config, _router = setup
    lines = _wire(outcome="return").splitlines()
    event = json.loads(lines[-1])
    output = json.loads(event["item"]["text"])
    output["feedback"]["observation"] = "access_token=synthetic-test-secret"
    event["item"]["text"] = json.dumps(output)
    lines[-1] = json.dumps(event)
    executor = CapturingExecutor("\n".join(lines))

    with pytest.raises(ResultParseError, match="agent_result_contains_sensitive_value"):
        _runner(setup, executor).run(
            task, context, turn_attempt=0, parent_agent_run_id=parent.id,
        )

    run = find_run_for_turn(store,
        task.id, task.execution_generation, role=AgentRole.AUDIT,
        proposal_revision=0, turn_attempt=0,
    )
    assert run.status == "failed"
    assert run.final_result_json == ""
    error = json.loads(run.structured_error_json)
    assert error["code"] == "codex_result_invalid"
    assert error["stage"] == "result"
    assert error["detail"] == "agent_result_contains_sensitive_value"


def test_sensitive_recovered_audit_result_is_a_result_failure_not_a_process_outage(
    setup, monkeypatch,
):
    from types import SimpleNamespace

    import app.agent_turn_runner as agent_turn_runner
    from app.audit_agent import parse_audit_agent_wire_result

    store, task, parent, context, config, _router = setup
    route = config.routes[0]
    completed_attempt = SimpleNamespace(
        id=901, status="completed", result_schema_id="stable-schema",
        route_name=route.name, runtime_kind=route.runtime_kind.value,
        session_id="", transcript_start=0, transcript_end=0,
    )
    store.list_agent_runtime_attempts = lambda _run_id: [completed_attempt]
    monkeypatch.setattr(
        agent_turn_runner,
        "hashlib",
        SimpleNamespace(sha256=lambda _value: SimpleNamespace(
            hexdigest=lambda: "stable-schema",
        )),
    )
    recovered = parse_audit_agent_wire_result(
        _wire(outcome="return"), proposal_revision=context.proposal_revision,
        candidate_digest=context.candidate_digest,
    )
    unsafe = recovered.model_copy(update={
        "feedback": recovered.feedback.model_copy(update={
            "observation": "access_token=synthetic-test-secret",
        }),
    })
    monkeypatch.setattr(
        agent_turn_runner,
        "recover_completed_runtime_domain_result",
        lambda *_args, **_kwargs: unsafe,
    )

    with pytest.raises(ResultParseError, match="agent_result_contains_sensitive_value"):
        _runner(setup, CapturingExecutor("")).run(
            task, context, turn_attempt=0, parent_agent_run_id=parent.id,
        )

    failed = find_run_for_turn(store,
        task.id, task.execution_generation, role=AgentRole.AUDIT,
        proposal_revision=0, turn_attempt=0,
    )
    assert failed.status == "failed"
    error = json.loads(failed.structured_error_json)
    assert error["code"] == "codex_result_invalid"
    assert error["stage"] == "result"
    assert error["detail"] == "agent_result_contains_sensitive_value"


def test_audit_parent_must_be_completed_exact_consumer_candidate(setup):
    store, task, _parent, context, _config, _router = setup
    other = store.claim_agent_run(task.id, task.execution_generation, role=AgentRole.CONSUMER,
                                  proposal_revision=0, turn_attempt=1, parent_agent_run_id=None,
                                  operation_id="", owner="other").run
    store.complete_agent_run(other.id, {"outcome": "no_action"}, owner="other")
    with pytest.raises(ValueError, match="parent candidate mismatch"):
        _runner(setup, CapturingExecutor("")).run(task, context, turn_attempt=0, parent_agent_run_id=other.id)


def test_actual_audit_runner_uses_production_review_instructions(setup, monkeypatch):
    import app.audit_agent as audit_agent
    from app.agent_context import _AUDIT_AGENT_RULES
    from app.audit_rules import SEED_AUDIT_RULES_TEMPLATE, render_audit_rules
    from app.consumer_agent import audit_developer_instructions

    instructions_dir = Path(setup[0].path).parent / "agent-instructions"
    instructions_dir.mkdir()
    shared_instructions = instructions_dir / "shared.md"
    project_instructions = instructions_dir / "project.md"
    shared_instructions.write_text("Shared trusted agent instruction.", encoding="utf-8")
    project_instructions.write_text("Project trusted agent instruction.", encoding="utf-8")
    monkeypatch.setattr(audit_agent, "SHARED_AGENT_INSTRUCTIONS_PATH", shared_instructions)
    monkeypatch.setattr(audit_agent, "PROJECT_AGENT_INSTRUCTIONS_PATH", project_instructions)
    monkeypatch.setenv("CEO_AUDIT_RULES_TEMPLATE_PATH", str(SEED_AUDIT_RULES_TEMPLATE))
    _store, task, parent, _context, _config, _router = setup
    context = replace(_context, audit_rules="")
    executor = CapturingExecutor(_wire())
    _runner(setup, executor).run(task, context, turn_attempt=0, parent_agent_run_id=parent.id)
    command = executor.commands[0]
    setting = next(value for value in command if value.startswith("developer_instructions="))
    actual = json.loads(setting.split("=", 1)[1])
    [snapshot] = [event for event in executor.active_events
                  if event.get("type") == "runtime.prompt"]
    rendered_rules = render_audit_rules(AgentRole.AUDIT)
    expected = audit_developer_instructions(rendered_rules, runtime_context="")
    expected += "\n\n## 共享 Agent 指令\n\nShared trusted agent instruction."
    expected += "\n\n## 项目 Agent 指令\n\nProject trusted agent instruction."
    expected += "\n\n" + snapshot["runtime_context"]
    assert "Shared trusted agent instruction." in actual, actual[-3000:]
    assert actual == expected
    assert actual == snapshot["developer_instructions"]
    assert (actual + executor.prompts[0]).count(_AUDIT_AGENT_RULES) == 1
    assert f"## Audit Rules\n{rendered_rules}" in actual
    assert "For every proposed message, email, or other externally visible action" in actual
    assert "applicable task-bound business Skill for criteria" in rendered_rules
    assert "common OA Skill for evidence handling, scoring, staged outcomes and actions" in rendered_rules
    assert "Preserve real material, policy and authorization gaps" in rendered_rules
    assert "Respect read-only scope and current/terminal task ownership" in rendered_rules
    task_rules = executor.prompts[0].partition("## Audit Rules\n")[2].partition(
        "\n\n## Context Facts"
    )[0]
    assert task_rules == ""
    assert rendered_rules not in executor.prompts[0]
    assert "只读审核" in snapshot["runtime_context"]


def test_audit_runner_fails_when_required_trusted_instructions_are_missing(setup, monkeypatch):
    import app.audit_agent as audit_agent

    missing = Path(setup[0].path).parent / "missing-agent-instructions.md"
    monkeypatch.setattr(audit_agent, "SHARED_AGENT_INSTRUCTIONS_PATH", missing)
    with pytest.raises(RuntimeError, match="required 共享 Agent 指令 could not be loaded"):
        audit_agent._trusted_agent_instruction_sections()


def test_oa_audit_runner_selects_read_only_ocr_handoff_from_task_skill(
    setup, tmp_path, monkeypatch
):
    from app import consumer_agent
    from app.business_skills import installed_runtime_skills

    skill_root = tmp_path / "skills"
    skill_path = skill_root / "dingtalk-oa-approval" / "SKILL.md"
    skill_path.parent.mkdir(parents=True)
    skill_path.write_text(
        (
            Path(__file__).parents[1]
            / "ci/shared-skills/dingtalk-oa-approval/SKILL.md"
        ).read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        consumer_agent,
        "default_task_skill_catalog",
        lambda names=(): installed_runtime_skills(skill_root, names=names),
    )
    _store, task, parent, context, _config, _router = setup
    context = replace(context, task=replace(
        context.task, skill_names=("dingtalk-oa-approval",),
    ))
    executor = CapturingExecutor(_wire())

    _runner(setup, executor).run(
        task, context, turn_attempt=0, parent_agent_run_id=parent.id,
    )

    command = executor.commands[0]
    assert 'sandbox_mode="read-only"' in command
    assert 'features.code_mode.excluded_tool_namespaces=["functions", "image_gen", "multi_agent_v1", "web"]' in command
    direct_only = next(option for option in command if option.startswith(
        "features.code_mode.direct_only_tool_namespaces="
    ))
    assert "mcp__agent_cli" not in direct_only
    assert "mcp__ai_services" not in direct_only
    developer = json.loads(next(option for option in command if option.startswith(
        "developer_instructions="
    )).split("=", 1)[1])
    assert "same JS cell" in developer
    assert "mcp__ai_services__ocr_document" in developer
    assert "Use only the configured `ai_services.ocr_document`" in developer
    assert "A similarly named ChatGPT app tool is not the configured connector" in developer
    assert "already authorized for its work" in developer
    assert "standalone OA comment" in developer
    assert "contact the configured principal" in developer
    assert "attachment contents are not needed to verify this notice" in developer
    [snapshot] = [event for event in executor.active_events if event.get("type") == "runtime.prompt"]
    assert snapshot["invocation_facts"]["audit_purpose"] == "oa"


@pytest.mark.parametrize(
    ("protocol_source", "protocol_present", "fact_source"),
    (
        ("generated_discovery", False, "frozen_task_skills"),
        ("explicit_custom", True, "explicit_custom"),
    ),
)
def test_audit_task_carries_selected_frozen_skill_discovery_on_every_turn(
    setup, protocol_source, protocol_present, fact_source
):
    import hashlib
    store, task, parent, context, _config, _router = setup
    saved_task_instruction = "Apply this task's exact private review requirement."
    context = replace(
        context,
        task=replace(
            context.task,
            consumer_prompt=saved_task_instruction + "\n\nOLD SELECTED PROTOCOL MUST NOT BE PRELOADED",
            skill_names=("ceo-document-review",),
            skill_protocol_override="OLD SELECTED PROTOCOL MUST NOT BE PRELOADED",
            skill_protocol_source=protocol_source,
        ),
    )
    executor = CapturingExecutor(_wire())
    runner = _runner(setup, executor)
    runner.skill_protocol_override = "OLD SELECTED PROTOCOL MUST NOT BE PRELOADED"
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

    runner.run(selected_task, context, turn_attempt=0, parent_agent_run_id=parent.id)

    assert executor.prompts[0].count(saved_task_instruction) == 1
    assert "ceo-document-review" in executor.prompts[0]
    assert "agent_cli.read_task_skill(name)" in executor.prompts[0]
    assert executor.prompts[0].count(hashlib.sha256(b"FROZEN BODY").hexdigest()) == 1
    assert "FROZEN BODY" not in executor.prompts[0]
    assert (
        "OLD SELECTED PROTOCOL MUST NOT BE PRELOADED" in executor.prompts[0]
    ) is protocol_present
    developer_setting = next(
        value for value in executor.commands[0] if value.startswith("developer_instructions=")
    )
    assert "ceo-document-review" not in json.loads(developer_setting.split("=", 1)[1])
    [snapshot] = [
        event for event in executor.active_events
        if event.get("type") == "runtime.prompt"
    ]
    task_sections = [
        section for section in snapshot["sections"] if section["placement"] == "task"
    ]
    task_instruction_sections = [section for section in task_sections if section["name"] == "任务专项指令"]
    assert len(task_instruction_sections) == 1
    assert task_instruction_sections[0]["source"] == "已保存任务配置"
    saved_section = "## Scheduled Consumer Prompt\n" + saved_task_instruction
    assert saved_section in executor.prompts[0]
    assert task_instruction_sections[0]["characters"] == len(saved_section)
    assert any(section["name"] == "任务 Skill 入口" for section in task_sections)
    assert snapshot["invocation_facts"]["skill_protocol_source"] == fact_source
    assert snapshot["invocation_facts"]["skill_names"] == ["ceo-document-review"]
    assert snapshot["invocation_facts"]["skill_protocol"] == (
        "OLD SELECTED PROTOCOL MUST NOT BE PRELOADED" if protocol_present else ""
    )


def test_audit_reads_frozen_prepared_parent_when_native_proposal_differs(setup, tmp_path, monkeypatch):
    from app import native_trajectory
    from app.agent_turn_runner import AgentTurnProcess

    store, task, parent, context, _config, _router = setup
    raw = context.candidate.model_copy(deep=True)
    raw.proposal.actions[0].payload['content'] = 'Raw message before service preparation'
    path = tmp_path / 'raw-consumer.jsonl'
    path.write_text(json.dumps({'type': 'response_item', 'payload': {
        'type': 'message', 'role': 'assistant', 'content': [
            {'type': 'output_text', 'text': raw.model_dump_json()}
        ]}}) + '\n')
    monkeypatch.setattr(native_trajectory, 'find_codex_session_path', lambda *a, **k: path)
    with store._connect() as db:
        updated = db.execute(
            "update runs set session_id='native-consumer',transcript_end=1 where id=?",
            (parent.id,),
        )
        assert updated.rowcount == 1
    assert json.loads(store.get_agent_run(parent.id).final_result_json) != context.candidate.model_dump(mode='json')
    captured = {}
    monkeypatch.setattr(AgentTurnProcess, 'execute', lambda _self, **kwargs: captured.update(kwargs))
    _runner(setup, None).run(task, context, turn_attempt=0, parent_agent_run_id=parent.id)
    assert 'Exact prepared notice' in captured['prompt']
    assert 'Raw message before service preparation' not in captured['prompt']


def test_audit_builds_native_role_skill_config_once(setup, tmp_path, monkeypatch):
    from tests.support.role_skill_scan import track_role_skill_build, assert_single_role_skill_build

    calls, expected = track_role_skill_build(tmp_path, monkeypatch)
    _store, task, parent, context, _config, _router = setup
    context = replace(context, task=replace(context.task, skill_names=("ceo-document-review",)))
    executor = CapturingExecutor(_wire())
    _runner(setup, executor).run(task, context, turn_attempt=0, parent_agent_run_id=parent.id)
    assert_single_role_skill_build(calls, expected, executor)


@pytest.mark.parametrize("outcome", ["approve", "return"])
def test_service_api_audit_uses_native_schema_and_bound_decoder(setup, outcome):
    store, task, parent, context, config, _router = setup
    executor = CapturingExecutor(_wire(outcome=outcome))
    runner = _runner(setup, executor)
    runner.forced_runtime_route = next(route for route in config.routes if route.name == "codex_api")
    result = runner.run(task, context, turn_attempt=0, parent_agent_run_id=parent.id)
    command = executor.commands[0]
    # An OpenAI-compatible route carries the native schema in its instructions.
    assert "--output-schema" not in command
    assert any(output_schema_instructions(native_output_schema_path("audit")) in part
               for part in _decoded_instructions(command))
    assert result.result.outcome.value == outcome
    assert result.result.proposal_revision == context.proposal_revision
    assert result.result.candidate_digest == context.candidate_digest
    assert store.get_agent_run(result.run_id).status == "completed"


def test_completed_api_native_audit_recovers_without_running_executor(setup, monkeypatch):
    import app.agent_turn_runner as turn_runner

    store, task, parent, context, config, _router = setup
    executor = CapturingExecutor(_wire())
    runner = _runner(setup, executor)
    runner.forced_runtime_route = next(route for route in config.routes if route.name == "codex_api")
    complete = store.complete_agent_run
    execute = turn_runner.AgentTurnProcess.execute
    invocation = {}

    def capture_execute(process, **kwargs):
        invocation.update(process=process, kwargs=kwargs)
        return execute(process, **kwargs)

    monkeypatch.setattr(turn_runner.AgentTurnProcess, "execute", capture_execute)

    class InterruptedAfterCompletedAttempt(RuntimeError):
        pass

    def interrupt(*_args, **_kwargs):
        raise InterruptedAfterCompletedAttempt

    monkeypatch.setattr(store, "complete_agent_run", interrupt)
    with pytest.raises(InterruptedAfterCompletedAttempt):
        runner.run(task, context, turn_attempt=0, parent_agent_run_id=parent.id)
    run = find_run_for_turn(store, task.id, task.execution_generation,
        role=AgentRole.AUDIT, proposal_revision=0, turn_attempt=0)
    attempts = store.list_agent_runtime_attempts(run.id)
    assert len(attempts) == 1 and attempts[0].status == "completed"
    assert attempts[0].route_name == "codex_api"
    assert "decision" in json.loads(json.loads(executor.outputs[0].splitlines()[-1])["item"]["text"])

    monkeypatch.setattr(store, "complete_agent_run", complete)

    def saved_native(kind, session_id, start, end):
        assert kind == attempts[0].runtime_kind
        assert session_id == attempts[0].session_id
        assert (start, end) == (attempts[0].transcript_start, attempts[0].transcript_end)
        return executor.outputs[0]

    monkeypatch.setattr(turn_runner, "read_native_result_stream", saved_native)

    def forbidden_executor(*_args, **_kwargs):
        pytest.fail("completed native Audit must recover without another model invocation")

    # Recovery must use the identical submitted contract, rather than assemble
    # a new prompt after the first attempt has changed the stored context.
    invocation["process"].executor = forbidden_executor
    recovered = execute(invocation["process"], **invocation["kwargs"])
    assert recovered.result.outcome is AuditOutcome.APPROVE
    assert recovered.result.proposal_revision == context.proposal_revision
    assert recovered.result.candidate_digest == context.candidate_digest
    assert store.get_agent_run(run.id).status == "completed"
    assert len(store.list_agent_runtime_attempts(run.id)) == 1


@pytest.mark.parametrize("phase", ["retry", "revision"])
def test_non_oauth_audit_continues_native_attempt_without_consumer_session(setup, phase):
    store, task, parent, context, config, _router = setup
    route = next(route for route in config.routes if route.name == "codex_api")
    store.upsert_conversation_runtime_session(
        task.conversation_id, route.name, "consumer-owned-session", "consumer-contract",
    )
    first_output = _wire(outcome="return") if phase == "revision" else "\n".join((
        json.dumps({"type": "thread.started", "thread_id": "audit-session"}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}}),
    ))
    first = _runner(setup, CapturingExecutor(first_output))
    first.forced_runtime_route = route
    if phase == "retry":
        with pytest.raises(ResultParseError):
            first.run(task, context, turn_attempt=0, parent_agent_run_id=parent.id)
        prior = find_run_for_turn(store,
            task.id, task.execution_generation, role=AgentRole.AUDIT,
            proposal_revision=0, turn_attempt=0,
        )
        turn_attempt = 1
    else:
        completed = first.run(task, context, turn_attempt=0, parent_agent_run_id=parent.id)
        prior = store.get_agent_run(completed.run_id)
        parent = store.claim_agent_run(
            task.id, task.execution_generation, role=AgentRole.CONSUMER,
            proposal_revision=1, turn_attempt=0, parent_agent_run_id=prior.id,
            operation_id="", owner="consumer-revision-1",
        ).run
        store.complete_agent_run(parent.id, context.candidate.model_dump(mode="json"), owner="consumer-revision-1")
        context = replace(context, proposal_revision=1, operation_id="audit-operation-1")
        turn_attempt = 0
    prior_attempt = store.list_agent_runtime_attempts(prior.id)[-1]
    assert prior_attempt.session_id == "audit-session"
    assert prior.codex_session_id == "audit-session"
    second_output = CapturingExecutor(_wire())
    second = _runner(setup, second_output)
    second.forced_runtime_route = route
    result = second.run(task, context, turn_attempt=turn_attempt, parent_agent_run_id=parent.id)
    assert "resume" in second_output.commands[0]
    assert "audit-session" in second_output.commands[0]
    attempt = store.list_agent_runtime_attempts(result.run_id)[-1]
    assert attempt.session_mode == "resume" and attempt.source_session_id == "audit-session"
    assert result.result.proposal_revision == context.proposal_revision
    assert result.result.candidate_digest == context.candidate_digest
    assert store.get_agent_runtime_attempt(prior_attempt.id) == prior_attempt
    assert store.get_conversation_runtime_session(task.conversation_id, route.name) == "consumer-owned-session"


def test_audit_native_session_selection_requires_same_owner_and_honors_fresh(setup, monkeypatch):
    from app.agent_runtime_contracts import CredentialMode, RuntimeKind
    from app.agent_turn_runner import AgentTurnProcess

    store, task, parent, context, config, _router = setup
    route = next(route for route in config.routes if route.name == "codex_api")
    first = _runner(setup, CapturingExecutor(_wire()))
    first.forced_runtime_route = route
    completed = first.run(task, context, turn_attempt=0, parent_agent_run_id=parent.id)
    run = store.claim_agent_run(
        task.id, task.execution_generation, role=AgentRole.AUDIT,
        proposal_revision=0, turn_attempt=1, parent_agent_run_id=parent.id,
        operation_id=context.operation_id, owner="audit-next",
    ).run
    process = AgentTurnProcess(store=store, task=task, workspace=Path("/workspace"), owner="audit-next")
    selection = dict(role=AgentRole.AUDIT, requested_session_id="consumer-or-untrusted-session", run=run)
    assert process._session_for_route(route, **selection) == "audit-session"
    # Already persisted non-OAuth history can have an empty Run projection;
    # its native attempt still proves session ownership.
    list_runs = store.list_agent_runs_for_task_generation
    empty_projection = [item.model_copy(update={"codex_session_id": ""}) for item in
                        list_runs(task.id, task.execution_generation, load_events=False)]
    with monkeypatch.context() as patch:
        patch.setattr(store, "list_agent_runs_for_task_generation", lambda *_args, **_kwargs: empty_projection)
        assert process._session_for_route(route, **selection) == "audit-session"
    for change in (
        {"name": "another-provider"},
        {"model": "another-model"},
        {"runtime_kind": RuntimeKind.CLAUDE_CLI},
        {"credential_mode": CredentialMode.LOCAL_OAUTH},
    ):
        assert process._session_for_route(route.model_copy(update=change), **selection) is None
    assert process._session_for_route(route, **selection, force_new_session=True) is None
    for change in (
        {"execution_generation": "another-generation"},
        {"reply_task_id": task.id + 1000},
        {"id": completed.run_id - 1},
    ):
        assert process._session_for_route(route, **{**selection, "run": run.model_copy(update=change)}) is None
    noncontinuable = store.get_agent_run(completed.run_id).model_copy(update={
        "status": "failed", "structured_error_json": json.dumps({"session_continuable": False}),
    })
    revised = run.model_copy(update={"proposal_revision": 1})
    monkeypatch.setattr(store, "list_agent_runs_for_task_generation", lambda *_args, **_kwargs: [noncontinuable, revised])
    assert process._session_for_route(route, **{**selection, "run": revised}) is None


def test_non_oauth_audit_repeated_invalid_result_keeps_existing_fresh_session_rule(setup):
    store, task, parent, context, config, _router = setup
    route = next(route for route in config.routes if route.name == "codex_api")
    invalid = "\n".join((
        json.dumps({"type": "thread.started", "thread_id": "audit-session"}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}}),
    ))
    for turn_attempt in range(2):
        runner = _runner(setup, CapturingExecutor(invalid))
        runner.forced_runtime_route = route
        with pytest.raises(ResultParseError):
            runner.run(task, context, turn_attempt=turn_attempt, parent_agent_run_id=parent.id)
    output = CapturingExecutor(_wire())
    runner = _runner(setup, output)
    runner.forced_runtime_route = route
    result = runner.run(task, context, turn_attempt=2, parent_agent_run_id=parent.id)
    assert "resume" not in output.commands[0]
    assert store.list_agent_runtime_attempts(result.run_id)[-1].session_mode == "fresh"


@pytest.mark.parametrize("outcome", ["return", "reject"])
@pytest.mark.parametrize("risk", ["low", "high"])
def test_handoff_defect_can_be_returned_without_approving_it(outcome, risk):
    from app.agent_contracts import RiskLevel
    from app.agent_wire_contracts import parse_audit_agent_wire_result

    candidate = _candidate().model_copy(update={
        "risk": RiskLevel(risk),
        "purpose_output": {"action": "handoff_authentication"},
    })
    def review(decision):
        return parse_audit_agent_wire_result(
            _wire(outcome=decision), proposal_revision=0, candidate_digest="a" * 64,
        )

    validate_audit_candidate_fields(review(outcome), candidate)
    with pytest.raises(ResultParseError, match="low-risk purpose handoff|operator handoff requires"):
        validate_audit_candidate_fields(review("approve"), candidate)

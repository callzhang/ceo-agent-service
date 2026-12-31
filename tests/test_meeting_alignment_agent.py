import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.audit_rules import MESSAGE_AUDIENCE_CONTRACT
from pydantic import ValidationError

from app.meeting_alignment_agent import (
    MeetingAlignmentAgent,
    MeetingAlignmentCodexRunner,
    MeetingAlignmentTargetError,
    MeetingOrganizerIdentityError,
    _meeting_decision_skill_protocol,
    build_meeting_alignment_prompt,
    parse_meeting_alignment_decision,
)
from app.meeting_alignment_models import (
    MEETING_ALIGNMENT_CROSS_FIELD_RULES,
    MeetingAlignmentAuditResult,
    MeetingParticipant,
    MeetingSource,
    meeting_alignment_decision_digest,
    MeetingAlignmentDecision,
)
from tests.test_meeting_alignment_models import (
    cross_field_rule_payloads,
    valid_send_decision,
)
from tests.runtime_route_env import codex_api_env


class FakeRoutedMeetingExecution:
    def __init__(self, raw, *, session_id="meeting-session", transcript_end=9):
        self.raw = raw
        self.session_id = session_id
        self.transcript_end = transcript_end
        self.calls = []

    def execute(self, **kwargs):
        self.calls.append(kwargs)
        raw = self.raw() if callable(self.raw) else self.raw
        value = kwargs["parser"](raw)
        value = kwargs["result_codec"].decode(kwargs["result_codec"].encode(value))
        return SimpleNamespace(
            value=value,
            route_name="codex_oauth",
            attempt_id=1,
            session_id=self.session_id,
            transcript_start=0,
            transcript_end=self.transcript_end,
        )


def test_meeting_runner_translates_exhausted_capacity_for_attempt_limit_retry():
    from app.agent_runtime_contracts import RuntimeFailureClass
    from app.agent_runtime_router import RoutedCodexExecutionError
    from app.external_retry import ExternalDependencyError

    class FailingRoutedExecution:
        def execute(self, **kwargs):
            raise RoutedCodexExecutionError(
                "runtime_execution_failed",
                failure_class=RuntimeFailureClass.CAPACITY,
                failure_code="codex_provider_unavailable",
                retryable_external_dependency=True,
            )

    runner = MeetingAlignmentCodexRunner(
        routed_execution=FailingRoutedExecution()
    )
    with pytest.raises(ExternalDependencyError) as raised:
        runner.decide(prompt="decide", run_id=9)
    assert raised.value.dependency == "codex"


def test_meeting_runner_keeps_auth_failure_terminal():
    from app.agent_runtime_contracts import RuntimeFailureClass
    from app.agent_runtime_router import RoutedCodexExecutionError

    class FailingRoutedExecution:
        def execute(self, **kwargs):
            raise RoutedCodexExecutionError(
                "runtime_execution_failed",
                failure_class=RuntimeFailureClass.AUTHENTICATION,
                failure_code="codex_login_required",
                retryable_external_dependency=False,
            )

    runner = MeetingAlignmentCodexRunner(
        routed_execution=FailingRoutedExecution()
    )
    with pytest.raises(RoutedCodexExecutionError) as raised:
        runner.decide(prompt="decide", run_id=9)
    assert raised.value.failure_code == "codex_login_required"


@pytest.fixture(autouse=True)
def _use_canonical_developer_prompt(monkeypatch):
    monkeypatch.setenv(
        "CEO_DEVELOPER_PROMPT_TEMPLATE_PATH",
        str(
            Path(__file__).resolve().parents[1]
            / "app"
            / "defaults"
            / "developer_prompt.md"
        ),
    )


def source(*, participant_count: int = 3) -> MeetingSource:
    participants = [
        {"name": "Derek", "user_id": "derek"},
        {"name": "Alex", "user_id": "alex"},
        {"name": "Avery", "user_id": "mina"},
    ][:participant_count]
    return MeetingSource.model_validate(
        {
            "meeting_id": "minutes-1",
            "title": "上线范围评审",
            "status": "ended",
            "started_at": "2026-07-14T10:00:00+08:00",
            "ended_at": "2026-07-14T11:00:00+08:00",
            "participants": participants,
            "attendee_evidence": "calendar",
            "attendee_roster_complete": True,
            "creator": participants[1] if participant_count > 2 else None,
            "current_user_id": "derek",
            "summary": "Alex 主张全量，Avery 主张灰度。",
            "transcript": [
                {
                    "speaker_name": "Alex",
                    "text": "我建议全量上线以验证收入。",
                },
                {
                    "speaker_name": "Avery",
                    "text": "我建议先灰度以控制故障面。",
                },
                {
                    "speaker_name": "Derek",
                    "text": "先定义可接受的故障面，再倒推范围。",
                },
            ],
            "source_url": "https://example.test/minutes-1",
        }
    )


def test_meeting_decision_keeps_only_frozen_managed_skill():
    from app.agent_cron.commands import ServiceCommandSkillMaterial

    managed = ServiceCommandSkillMaterial(
        name="ceo-meeting-work",
        content="## Managed Skill: ceo-meeting-work\nrevision_id: 4\nsha256: frozen\n\nMeeting judgment",
    )
    operation = ServiceCommandSkillMaterial(
        name="dingtalk-calendar",
        content="## Operation Skill: dingtalk-calendar\nsha256: frozen\n\nCalendar procedure",
    )

    assert _meeting_decision_skill_protocol((managed, operation)) == managed.content
    assert _meeting_decision_skill_protocol((operation,)) is None


def test_meeting_runner_routes_compact_prompt_only_to_codex():
    from app.agent_runtime_contracts import RuntimeKind

    routed = FakeRoutedMeetingExecution(json.dumps(summary_payload(), ensure_ascii=False))
    runner = MeetingAlignmentCodexRunner(routed_execution=routed)

    runner.decide(prompt="FULL FROZEN PROTOCOL", compact_prompt="MEETING RULE", run_id=9)

    call = routed.calls[0]
    assert call["prompt"] == "FULL FROZEN PROTOCOL"
    assert call["route_prompt_overrides"] == {RuntimeKind.CODEX_CLI: "MEETING RULE"}
    assert call["command_factory"].skill_names == ("dingtalk-chat",)
    assert call["command_factory"].project_doc_max_bytes == 0
    instructions = call["command_factory"].developer_instructions
    assert "DWS 只用于群与身份的只读取证。" in instructions
    assert instructions.count("For every task type, do not use any tool") == 1
    assert "不要直接发消息、邮件" not in instructions


def test_meeting_audit_uses_separate_read_only_bound_runtime_call():
    audit_result = json.dumps({
        "outcome": "approve",
        "summary": "candidate is supported",
        "feedback": None,
    })
    routed = FakeRoutedMeetingExecution("\n".join((
        json.dumps({"type": "thread.started", "thread_id": "meeting-session"}),
        json.dumps({
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": audit_result}],
            },
        }),
        json.dumps({"type": "turn.completed"}),
    )))
    runner = MeetingAlignmentCodexRunner(routed_execution=routed)

    result = runner.audit(prompt="Review exact candidate", run_id=9)

    assert result == MeetingAlignmentAuditResult(
        outcome="approve",
        summary="candidate is supported", feedback=None,
    )
    call = routed.calls[0]
    assert call["workload_kind"] == "meeting_audit"
    assert call["workload_key"] == "9"
    assert call["conversation_id"] is None
    assert call["command_factory"].output_schema_path.name == "meeting_alignment_audit.schema.json"
    assert call["command_factory"].skill_names is None
    assert call["command_factory"].project_doc_max_bytes == 0
    assert call["command_factory"].model_only is True
    assert "independent, read-only Audit role" in call["command_factory"].developer_instructions


def _audit_result_json() -> str:
    return json.dumps({
        "outcome": "approve",
        "summary": "candidate is supported",
        "feedback": None,
    })


def test_audit_parser_marks_schema_failure_as_validation_failure():
    """A typed failure is what lets the router run its one correction turn."""
    from app.agent_runtime_router import RoutedResultValidationError
    from app.meeting_alignment_agent import _encode_meeting_alignment_audit_result

    stale_digest_field = json.dumps({**json.loads(_audit_result_json()), "candidate_sha256": "a" * 64})
    for raw in ("not json", json.dumps({"outcome": "approve"}), stale_digest_field):
        with pytest.raises(RoutedResultValidationError) as raised:
            _encode_meeting_alignment_audit_result(raw)
        assert raised.value.raw_output == raw

    assert json.loads(_encode_meeting_alignment_audit_result(_audit_result_json())) == {
        "outcome": "approve", "summary": "candidate is supported", "feedback": None,
    }


def _run_audit_with_replies(tmp_path, replies):
    """Drive MeetingAlignmentCodexRunner.audit through the real router; return (result|error, attempts)."""
    from app.agent_runtime_config import load_runtime_config
    from app.agent_runtime_contracts import RuntimeCapabilitySnapshot
    from app.agent_runtime_router import RoutedCodexExecution, RoutedCodexExecutionError
    from app.meeting_alignment_agent import MEETING_RUNTIME_CAPABILITIES
    from app.process_runner import ProcessRunResult
    from app.store import AutoReplyStore
    from tests.test_routed_codex_execution import NOW, FakeAdapter, make_router

    store = AutoReplyStore(tmp_path / "meeting-audit-correction.sqlite3")
    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,codex_api",
            **codex_api_env("configured-secret"),
        }
    )
    store.upsert_meeting_alignment_job(
        meeting_id="minutes-1", title="上线范围评审", source_json="{}",
        participants_json="[]", ended_at=NOW.isoformat(),
        eligible_at=NOW.isoformat(), status="pending",
    )
    [job] = store.claim_meeting_alignment_jobs(limit=1, now=NOW.isoformat())
    run_id = store.claim_professional_run(job.id)
    snapshots = {
        route.name: RuntimeCapabilitySnapshot(
            route_name=route.name,
            capabilities=MEETING_RUNTIME_CAPABILITIES,
            healthy=True,
            checked_at="2026-08-20T09:59:00+00:00",
            expires_at="2026-08-20T10:05:00+00:00",
        )
        for route in config.routes
    }
    prompts = []

    def executor(command, **kwargs):
        prompts.append(kwargs["prompt"])
        reply = replies[min(len(prompts), len(replies)) - 1]
        return ProcessRunResult(
            0,
            "\n".join([
                json.dumps({"type": "thread.started", "thread_id": "audit-session-1"}),
                agent_message_jsonl_text(reply),
            ]),
            "",
        )

    class AuditAdapter(FakeAdapter):
        def build_command(self, *, model_only, **kwargs):
            assert model_only is True
            assert kwargs.pop("project_doc_max_bytes") == 0
            return super().build_command(**kwargs)

    runner = MeetingAlignmentCodexRunner(
        routed_execution=RoutedCodexExecution(
            store=store, config=config,
            router=make_router(store, config, snapshots=snapshots),
            adapter=AuditAdapter(), executor=executor,
            session_line_counter=lambda _session_id: 2,
        )
    )
    try:
        outcome = runner.audit(prompt="Review exact candidate", run_id=run_id)
    except RoutedCodexExecutionError as exc:
        outcome = exc
    attempts = store.list_runtime_operation_attempts("meeting_audit", str(run_id))
    return outcome, attempts, prompts


def agent_message_jsonl_text(text: str) -> str:
    return json.dumps({
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text}],
        },
    })


def test_audit_schema_failure_gets_one_correction_turn_that_can_pass(tmp_path):
    outcome, attempts, prompts = _run_audit_with_replies(
        tmp_path, [json.dumps({"outcome": "approve"}), _audit_result_json()],
    )

    assert outcome.outcome == "approve"
    assert "candidate_sha256" not in prompts[1]
    assert [a.attempt_purpose for a in attempts] == ["normal", "result_validation_correction"]
    assert [a.status for a in attempts] == ["superseded", "completed"]
    assert attempts[0].failure_code == "runtime_result_validation_failed"


def test_audit_second_schema_failure_still_fails_terminally(tmp_path):
    wrong = json.dumps({"outcome": "approve"})
    outcome, attempts, prompts = _run_audit_with_replies(tmp_path, [wrong, wrong])

    assert getattr(outcome, "failure_code", None) == "runtime_result_validation_failed"
    assert len(prompts) == 2
    assert [a.attempt_purpose for a in attempts] == ["normal", "result_validation_correction"]
    assert attempts[-1].status == "failed"


def test_audit_prompt_carries_no_digest_for_the_model_to_copy():
    decision = MeetingAlignmentDecision.model_validate(valid_send_decision())
    routed = FakeRoutedMeetingExecution(_audit_result_json())

    MeetingAlignmentAgent(MeetingAlignmentCodexRunner(routed_execution=routed)).audit(
        source(), decision, run_id=9,
    )

    prompt = routed.calls[0]["prompt"]
    assert "candidate_sha256" not in prompt
    assert meeting_alignment_decision_digest(decision) not in prompt


def test_audit_prompt_accepts_same_project_group_and_asks_for_a_better_candidate():
    decision = MeetingAlignmentDecision.model_validate(valid_send_decision())
    routed = FakeRoutedMeetingExecution(_audit_result_json())

    MeetingAlignmentAgent(MeetingAlignmentCodexRunner(routed_execution=routed)).audit(
        source(), decision, run_id=9,
    )

    prompt = routed.calls[0]["prompt"]
    assert "need not repeat this meeting's topic" in prompt
    assert "name the better candidate from the supplied candidates" in prompt
    assert "any source-identified attendee other than the principal" in prompt
    assert "do not require an explicit owner assignment" in prompt
    assert "responsible for the relevant decision or follow-up" not in prompt


def test_meeting_audit_treats_explicit_followup_assignment_as_limited_share_evidence():
    payload = valid_send_decision()
    payload["ordinary_follow_up_messages"] = [{
        "target": {
            "kind": "direct", "direct_user_id": "mina", "title": "Avery",
            "conversation_id": "", "candidates": [],
        },
        "message": "请在下周带回方案。",
        "assignment_evidence": "Avery，下周继续梳理方案并带回讨论。",
    }]
    decision = MeetingAlignmentDecision.model_validate(payload)
    meeting_source_payload = source().model_dump(mode="json")
    meeting_source_payload["transcript"].append({
        "speaker_name": "Derek",
        "text": "Avery，下周继续梳理方案并带回讨论。",
    })
    meeting_source = MeetingSource.model_validate(meeting_source_payload)

    class AuditCodex:
        prompt = ""

        def audit(self, *, prompt, run_id):
            self.prompt = prompt
            return MeetingAlignmentAuditResult(
                outcome="approve",
                summary="The assigned recipient may receive the limited follow-up.",
                feedback=None,
            )

    codex = AuditCodex()
    MeetingAlignmentAgent(codex).audit(
        meeting_source, decision, run_id=9,
    )

    assert "会议原文明确把后续工作分配给精确收件人" in codex.prompt
    assert "该分配本身是分享完成该任务所需信息的依据" in codex.prompt
    assert "不能据此扩大到与该工作无关的内容" in codex.prompt
    assert "Avery，下周继续梳理方案并带回讨论。" in codex.prompt
    assert "逐条核对 ordinary_follow_up_messages" in codex.prompt
    assert '"direct_user_id":"mina"' in codex.prompt
    assert "请在下周带回方案。" in codex.prompt


def source_with_unresolved_one_to_one_counterpart() -> MeetingSource:
    payload = source(participant_count=2).model_dump(mode="json")
    payload["participants"][1].update(
        user_id="",
        open_dingtalk_id="open-alex-evidence",
    )
    return MeetingSource.model_validate(payload)


def summary_payload() -> dict:
    return {
        "action": "send",
        "audience_scope": "business",
        "trigger_reasons": ["meeting_summary"],
        "topics": [],
        "derek_viewpoint": None,
        "key_questions": [],
        "mention_names": [],
        "target": {
            "kind": "group",
            "conversation_id": "cid-summary",
            "direct_user_id": "",
            "title": "业务群",
            "candidates": [
                {
                    "conversation_id": "cid-summary",
                    "title": "业务群",
                    "evidence": ["承接本次会议主题"],
                }
            ],
        },
        "final_message": "会议总结｜已确认事项与下一步请以本次会议结论执行。",
        "audit_summary": "会议没有实质分歧，仍发送简短总结。",
        "confidence": 0.9,
    }


def test_meeting_runner_routes_persisted_run_fresh_with_exact_capabilities(tmp_path):
    routed = FakeRoutedMeetingExecution(
        json.dumps(summary_payload(), ensure_ascii=False)
    )
    runner = MeetingAlignmentCodexRunner(routed_execution=routed)

    decision = runner.decide(prompt="decide", run_id=52)

    call = routed.calls[0]
    assert call["workload_kind"] == "meeting"
    assert call["workload_key"] == "52"
    assert call["conversation_id"] is None
    assert call["required_capabilities"] == frozenset(
        {
            "structured_output",
            "local_schema_validation",
        }
    )
    instructions = call["command_factory"].developer_instructions
    assert "Use only reviewed read tools." not in instructions
    assert "does not reinterpret provider-specific commands or tools" in instructions
    assert decision.action == "send"
    assert runner.last_session_id == "meeting-session"


def derek_view_payload(*, historical_sources: list[str]) -> dict:
    return {
        "action": "send",
        "audience_scope": "business",
        "trigger_reasons": ["derek_viewpoint"],
        "topics": [],
        "derek_viewpoint": {
            "expressed_view": "先定义可接受的故障面，再倒推范围。",
            "meeting_evidence": ["Derek 在会议中明确说出该句"],
            "omitted_layer": "风险预算决定发布范围",
            "plain_explanation": (
                "先定最多能损失什么，再决定一次放多少量。"
            ),
            "analogy": "像先确定船能承受多大的浪，再决定航线。",
            "example": (
                "若最多允许 1% 用户受影响，就按监控和回滚能力定灰度量。"
            ),
            "historical_sources": historical_sources,
        },
        "key_questions": [],
        "mention_names": ["Alex", "Avery"],
        "target": {
            "kind": "group",
            "conversation_id": "cid-1",
            "direct_user_id": "",
            "title": "上线项目群",
            "candidates": [
                {
                    "conversation_id": "cid-1",
                    "title": "上线项目群",
                    "evidence": ["会前讨论了同一上线范围"],
                }
            ],
        },
        "final_message": (
            "Derek 的观点输出解读\n\n先定风险预算，再倒推上线范围。"
        ),
        "audit_summary": "Derek 的观点在后续讨论中没有被完整还原。",
        "confidence": 0.85,
    }


class FakeMeetingCodex:
    last_session_id = "meeting-session"
    last_transcript_start_line = 0
    last_transcript_end_line = 10
    last_audit_tool_events = []

    def __init__(self, payload: dict):
        self.payload = payload

    def decide(self, *, prompt: str):
        from app.meeting_alignment_models import MeetingAlignmentDecision

        return MeetingAlignmentDecision.model_validate(self.payload)


def test_prompt_uses_shared_audience_contract_without_private_fallback():
    prompt = build_meeting_alignment_prompt(
        source(), work_profile="", work_profile_source="profile"
    )
    assert MESSAGE_AUDIENCE_CONTRACT in prompt
    assert "没有可确认的 HR/人员负责人时发给当前用户本人" not in prompt
    assert "使用日历中已确认的会议组织者作为 direct fallback" not in prompt
    assert "一律是业务内容，必须返回 audience_scope=business" not in prompt


def test_prompt_asks_member_authorization_only_for_personnel_sensitive_content():
    prompt = build_meeting_alignment_prompt(
        source(), work_profile="", work_profile_source="profile"
    )
    assert "普通业务内容不要求逐一证明群成员的披露授权" in prompt
    assert "必须从 final_message 和 message_title 中移除全部敏感详情及间接暗示" in prompt
    assert "普通业务群选群不逐一核实成员披露授权" in prompt
    assert "完整群成员中每一位是否拥有本条消息实际内容的披露权限" not in prompt
    assert "仍须核验本次完整群成员、实际内容及每位成员的授权" not in prompt


def test_prompt_does_not_make_timestamps_or_send_status_a_group_selection_condition():
    prompt = build_meeting_alignment_prompt(
        source(), work_profile="", work_profile_source="profile"
    )
    assert "讨论摘录没有时间戳、群是否可发送（服务在投递时核验）都不是选群条件" in prompt
    assert "完整群成员名单是否可读，以及群当前是否可发送" not in prompt


def test_prompt_schema_does_not_override_generic_audience_policy():
    from app.meeting_alignment_models import MeetingAlignmentDecision

    schema = MeetingAlignmentDecision.model_json_schema()
    properties = schema["properties"]
    assert "普通业务群选群无需逐一核验成员披露授权" in properties["final_message"]["description"]
    assert "只要存在人员敏感内容就必须独立私聊" in properties["sensitive_private_messages"]["description"]
    assert "业务私信必须非空" in properties["target"]["description"]
    assert "业务私信必须非空" in schema["$defs"]["DeliveryTarget"]["properties"]["direct_user_id"]["description"]


def test_business_summary_accepts_relevant_meeting_attendee_direct_recipient():
    payload = summary_payload()
    payload["target"] = {
        "kind": "direct", "conversation_id": "", "direct_user_id": "mina",
        "title": "Avery", "candidates": [],
    }
    payload["audit_summary"] = "No suitable business group; Avery owns the follow-up."
    decision = MeetingAlignmentAgent(FakeMeetingCodex(payload)).decide(
        source(), group_candidates=[{"verified_recurring_group": True, "title": "Old group"}]
    )
    assert decision.action == "send"
    assert decision.audience_scope == "business"
    assert decision.target is not None and decision.target.direct_user_id == "mina"


def test_business_summary_can_use_relevant_meeting_attendee_when_no_group_fits():
    payload = summary_payload()
    payload["target"] = {
        "kind": "direct", "conversation_id": "", "direct_user_id": "mina",
        "title": "Avery", "candidates": [],
    }
    payload["audit_summary"] = "No suitable business group was found; Avery attended the meeting."

    decision = MeetingAlignmentAgent(FakeMeetingCodex(payload)).decide(source())

    assert decision.action == "send"
    assert decision.audience_scope == "business"
    assert decision.target is not None and decision.target.direct_user_id == "mina"


def test_agent_rejects_principal_as_ordinary_business_dm():
    private = False
    payload = summary_payload()
    target = {
        "kind": "direct", "conversation_id": "", "direct_user_id": "derek",
        "title": "Derek", "candidates": [],
    }
    if private:
        payload["sensitive_private_message"] = {
            "target": target, "message": "Sensitive content", "reason": "Separate audience",
            "recipient_evidence": ["Current responsibility evidence"],
        }
    else:
        payload["target"] = target
    meeting = source().model_copy(update={"creator": source().participants[0]})
    with pytest.raises(
        MeetingAlignmentTargetError,
        match="principal",
    ):
        MeetingAlignmentAgent(FakeMeetingCodex(payload)).decide(meeting)


@pytest.mark.parametrize("problem", ["empty", "duplicate", "inferred_creator", "missing_evidence"])
def test_business_dm_requires_stable_source_identity_and_evidence(problem):
    payload = summary_payload()
    payload["target"] = {
        "kind": "direct", "conversation_id": "", "direct_user_id": "alex",
        "title": "Alex", "candidates": [],
    }
    meeting = source()
    if problem == "empty":
        payload["target"]["direct_user_id"] = ""
    elif problem == "duplicate":
        meeting = meeting.model_copy(update={"participants": [*meeting.participants, meeting.participants[1]]})
    elif problem == "inferred_creator":
        meeting = meeting.model_copy(update={"participants": [meeting.participants[0], meeting.participants[2]], "attendee_evidence": "transcript"})
    else:
        payload["audit_summary"] = "   "
    with pytest.raises(MeetingAlignmentTargetError):
        MeetingAlignmentAgent(FakeMeetingCodex(payload)).decide(meeting)


class SequencedMeetingCodex:
    last_session_id = "meeting-session"
    last_transcript_start_line = 0
    last_transcript_end_line = 10
    last_audit_tool_events = []

    def __init__(self, payloads: list[dict]):
        self.payloads = list(payloads)
        self.prompts: list[str] = []

    def decide(self, *, prompt: str):
        from app.meeting_alignment_models import MeetingAlignmentDecision

        self.prompts.append(prompt)
        return MeetingAlignmentDecision.model_validate(self.payloads.pop(0))


def send_payload_with_target(target) -> dict:
    payload = derek_view_payload(historical_sources=[])
    payload["target"] = target
    return payload


def test_prompt_contains_full_transcript_and_behavioral_contracts():
    prompt = build_meeting_alignment_prompt(
        source(),
        work_profile="重视端到端结果",
        work_profile_source="/configured/work_profile.md",
    )

    assert "我建议全量上线以验证收入" in prompt
    assert "均须发送一条总结" in prompt
    assert "不要发一条空话" in prompt
    assert "后来明确对齐也仍然触发发布" in prompt
    assert "沉默不算对齐" in prompt
    assert "明确同意、承诺或复述一致" in prompt
    assert "trigger_reasons" not in prompt
    assert "可以提出多个问题" in prompt
    assert "完成对齐所需的最小集合" in prompt
    assert "的观点输出解读" in prompt
    assert "只能解释" in prompt and "在会议中明确表达的观点" in prompt
    assert "不能用历史信息发明或替换" in prompt and "的立场" in prompt
    assert "能只靠会议证据解释时，historical_sources 必须为空数组" in prompt
    assert "必须逐字填写 `/configured/work_profile.md`" in prompt
    assert "不得改写、加标题或写成说明性文字" in prompt
    assert "业务总结" in prompt and "敏感私聊消息" in prompt
    assert "人员评价、绩效、薪酬、晋升、去留、候选人结论" in prompt
    assert "An unresolved recipient is an unresolved delivery" in prompt
    assert "必须从 final_message 和 message_title 中移除全部敏感详情及间接暗示" in prompt
    assert "sensitive_private_message" in prompt
    assert "每场会议最多生成一条合并消息" not in prompt
    assert "群内所有人员都必须属于本次会议参会人" not in prompt
    assert "业务承接证据" in prompt
    assert "内容优先于参会人数" in prompt
    assert "final_message 只写正文" in prompt
    assert "不要重复标题或时间" in prompt
    assert "发送层只加 message_title 和时间" in prompt
    assert "用 Markdown 把正文结构化" in prompt
    assert "`- ` 列表" in prompt


def test_prompt_always_splits_personnel_sensitive_content_from_business_group():
    prompt = build_meeting_alignment_prompt(
        source(),
        work_profile="重视端到端结果",
        work_profile_source="/configured/work_profile.md",
    )

    assert "A title alone" in prompt
    assert "必须从 final_message 和 message_title 中移除全部敏感详情及间接暗示" in prompt
    assert "即使群是 HR 群或群成员与会人员高度匹配，也不得把敏感详情放入群消息" in prompt
    assert "Select a source-identified individual for the specific sensitive content" in prompt


def test_meeting_audit_prompt_overrides_shared_sensitive_group_rule():
    decision = MeetingAlignmentDecision.model_validate(valid_send_decision())
    routed = FakeRoutedMeetingExecution(_audit_result_json())
    runner = MeetingAlignmentCodexRunner(routed_execution=routed)

    MeetingAlignmentAgent(runner).audit(source(), decision, run_id=9)

    prompt = routed.calls[0]["prompt"]
    assert "会议总结中的人员敏感内容必须始终从业务群正文和标题中拆出" in prompt
    assert "不逐一核实成员对普通业务内容的披露授权" in prompt
    assert prompt.rfind("即使目标群是 HR 群或参会人匹配度高") > prompt.rfind("every member")


def test_loaded_meeting_skill_keeps_no_self_audience_contract():
    from pathlib import Path

    skill = (Path(__file__).resolve().parents[1] / "ci/shared-skills/ceo-meeting-work/SKILL.md").read_text()
    prompt = build_meeting_alignment_prompt(
        source(), work_profile="", work_profile_source="",
        consumer_prompt="Use $ceo-meeting-work", skill_protocol=skill,
    )
    assert "The principal can be explicitly" in prompt
    assert "Ordinary business direct-message fallback still goes to another attendee" in prompt
    assert "direct it to the current principal" not in prompt
    assert "and private chat alone are not authorization" in prompt


def test_prompt_contains_scheduled_consumer_prompt_and_targeted_skills():
    prompt = build_meeting_alignment_prompt(
        source(),
        work_profile="重视端到端结果",
        work_profile_source="/configured/work_profile.md",
        consumer_prompt="使用 $ceo-meeting-work 处理真实会议。",
        skill_protocol="# Targeted Meeting Skill",
    )

    assert "## Scheduled Consumer Prompt" in prompt
    assert "使用 $ceo-meeting-work 处理真实会议。" in prompt
    assert "# Targeted Meeting Skill" in prompt
    assert "audience_scope=business" in prompt
    assert "没有合适业务群" in prompt
    assert "发送单聊" in prompt
    assert "target.kind=group" in prompt
    assert "audience_scope=personal" in prompt
    assert "完整日历 1:1" in prompt
    assert "缺少实质受众证据时明确记录缺口" in prompt
    assert "群不可发送时按参会人规则重新选择" in prompt
    assert "用原始通话标题和完整上下文识别对方" in prompt
    assert "该办法只用于普通总结" in prompt
    assert "只保留 audit_summary 与 confidence" not in prompt
    assert "真实 @" in prompt
    assert "放在对应的任务、问题或信息所在句子中" in prompt
    assert "禁止在消息开头集中列一排 @ 人员" in prompt


def test_prompt_keeps_each_participant_mention_adjacent_to_concrete_content():
    prompt = build_meeting_alignment_prompt(
        source(), work_profile="", work_profile_source="profile"
    )

    assert "每个真实 @ 都必须放在对应的任务、问题或信息所在句子中" in prompt
    assert "禁止在消息开头集中列一排 @ 人员" in prompt


def test_prompt_decides_business_audience_by_content_even_for_one_to_one():
    prompt = build_meeting_alignment_prompt(
        source(participant_count=2), work_profile="", work_profile_source="profile"
    )
    assert "内容优先于参会人数" in prompt
    assert "实际内容、业务目的和披露范围" in prompt
    assert "audience_scope=business" in prompt
    assert "DWS 做群发现" in prompt
    assert "target.kind=group" in prompt
    assert "人数和群名称不决定群受众" in prompt
    assert "群不可发送时按参会人规则重新选择" in prompt


def test_prompt_directs_group_discussion_reads_to_a_bounded_dws_window():
    prompt = build_meeting_alignment_prompt(
        source(), work_profile="", work_profile_source="profile",
        group_candidates=[{"conversation_id": "cid-project"}],
    )

    assert (
        "dws chat +chat-messages --group <会话ID> --start <开始> --end <结束>"
        " --order asc --page-all --no-reactions --format json"
    ) in prompt
    assert "按会议和工作线选择明确的 RFC3339 时间范围" in prompt
    assert "`complete=true` 且 `hasMore=false`" in prompt


def test_prompt_requires_content_based_group_discovery_before_direct_fallback():
    prompt = build_meeting_alignment_prompt(
        source(participant_count=2), work_profile="", work_profile_source="profile",
        group_candidates=[],
    )

    assert "会议标题只是线索" in prompt
    assert "优先核对会议材料中明确提及或分享的讨论群" in prompt
    assert "从会议结论、行动项和负责人提炼业务主题" in prompt
    assert "结合预置候选和实际业务用语检索相关讨论" in prompt
    assert "完整核对相关候选后没有合适业务群" in prompt
    assert "核对群内讨论是否涉及同一工作线" in prompt
    assert "写清候选群的来源、业务承接关系、成员匹配和受众证据" in prompt
    assert "排除仅名称相似、成员重合但业务不符的群" in prompt
    assert "没有预置候选或首次搜索零命中，不等于业务群发现失败" in prompt
    assert "不得为完成发送而选择宽泛群" in prompt
    assert "普通业务群选群不逐一核实成员披露授权" in prompt
    assert "候选群中含非授权受众时" not in prompt


def test_candidate_audience_instruction_is_shared_once_without_changing_empty_case():
    candidates = [
        {"conversation_id": "cid-project", "member_open_dingtalk_ids": ["open-a"]},
        {"conversation_id": "cid-other", "member_open_dingtalk_ids": ["open-b"]},
    ]
    prompt = build_meeting_alignment_prompt(
        source(), work_profile="", work_profile_source="profile",
        group_candidates=candidates,
    )
    empty_prompt = build_meeting_alignment_prompt(
        source(), work_profile="", work_profile_source="profile",
        group_candidates=[],
    )

    assert prompt.count("Before selecting effects, verify live full relevant discussion") == 1
    assert '"conversation_id":"cid-project"' in prompt
    assert '"conversation_id":"cid-other"' in prompt
    assert '"member_open_dingtalk_ids":["open-a"]' in prompt
    assert '"member_open_dingtalk_ids":["open-b"]' in prompt
    assert "Before selecting effects, verify live full relevant discussion" not in empty_prompt


def test_prompt_sends_by_default_and_skips_interviews_and_empty_meetings():
    prompt = build_meeting_alignment_prompt(
        source(participant_count=2), work_profile="", work_profile_source="profile"
    )

    assert "会议默认须生成并发送一条会议总结（action=send）" in prompt
    assert "action=skip_interview" in prompt
    assert "action=skip_no_content" in prompt
    assert "候选人结论" in prompt
    assert "敏感私聊" in prompt


def test_prompt_allows_personal_direct_only_for_complete_calendar_one_to_one():
    prompt = build_meeting_alignment_prompt(
        source(participant_count=2),
        work_profile="",
        work_profile_source="profile",
    )
    assert "audience_scope=personal" in prompt
    assert "attendee_evidence=calendar" in prompt
    assert "attendee_roster_complete=true" in prompt
    assert "恰好两名参会人" in prompt
    assert "target.kind=direct" in prompt


def test_agent_accepts_business_direct_target_when_no_group_candidates_exist():
    target = {
        "kind": "direct",
        "conversation_id": "",
        "direct_user_id": "alex",
        "title": "Alex",
        "candidates": [],
    }
    codex = SequencedMeetingCodex([send_payload_with_target(target)])
    decision = MeetingAlignmentAgent(codex).decide(source())
    assert decision.target is not None
    assert decision.target.kind == "direct"
    assert len(codex.prompts) == 1


def test_prompt_allows_any_source_identified_attendee_when_no_group_fits():
    prompt = build_meeting_alignment_prompt(
        source(), work_profile="", work_profile_source="profile"
    )
    assert "从来源明确的参会人中选择一人" in prompt
    assert "不要求会议明确指派其负责决定或行动" in prompt
    assert "最直接承接相关决定或后续行动的参会人" not in prompt


def test_agent_does_not_force_recurring_group_over_explicit_verified_recipient():
    direct = {
        "kind": "direct",
        "conversation_id": "",
        "direct_user_id": "alex",
        "title": "Alex",
        "candidates": [],
    }
    codex = SequencedMeetingCodex([send_payload_with_target(direct)])
    decision = MeetingAlignmentAgent(codex).decide(
        source(),
        group_candidates=[
            {
                "conversation_id": "cid-project",
                "title": "项目群",
                "verified_recurring_group": True,
                "prior_sent_count": 3,
                "member_precision": "2/2",
            }
        ],
    )
    assert decision.target is not None
    assert decision.target.kind == "direct"
    assert len(codex.prompts) == 1


def test_agent_accepts_business_direct_when_group_attendee_match_is_low():
    direct = {
        "kind": "direct", "conversation_id": "", "direct_user_id": "alex",
        "title": "Alex", "candidates": [],
    }
    decision = MeetingAlignmentAgent(FakeMeetingCodex(send_payload_with_target(direct))).decide(
        source(),
        group_candidates=[{
            "conversation_id": "cid-project", "title": "项目群",
            "member_precision": "3/4",
            "member_count": 4,
        }],
    )
    assert decision.target is not None and decision.target.kind == "direct"


def test_agent_accepts_business_direct_when_candidate_groups_do_not_match():
    direct = {
        "kind": "direct", "conversation_id": "", "direct_user_id": "alex",
        "title": "Alex", "candidates": [],
    }
    decision = MeetingAlignmentAgent(FakeMeetingCodex(send_payload_with_target(direct))).decide(
        source(),
        group_candidates=[{
            "conversation_id": "cid-unrelated", "title": "项目群",
            "member_precision": "1/8", "member_count": 8,
        }],
    )
    assert decision.target is not None and decision.target.kind == "direct"


@pytest.mark.parametrize("sensitive", [False, True])
def test_consumer_copies_source_recipient_title_when_only_punctuation_differs(sensitive):
    meeting = source()
    roster_name = "Alex (Lee"
    meeting.participants[1].name = roster_name
    payload = summary_payload()
    target = {
        "kind": "direct", "conversation_id": "", "direct_user_id": "alex",
        "title": "Alex (Lee)", "candidates": [],
    }
    if sensitive:
        payload["sensitive_private_message"] = {
            "target": target, "message": "Sensitive discussion", "reason": "Owns follow-up",
            "recipient_evidence": ["Named participant and follow-up owner"],
        }
    else:
        payload["target"] = target
    decision = MeetingAlignmentAgent(FakeMeetingCodex(payload)).decide(meeting)
    actual = decision.sensitive_private_messages[0].target if sensitive else decision.target
    assert actual.title == roster_name
    assert actual.direct_user_id == "alex"


@pytest.mark.parametrize("other_name", ["Someone Else", "Alex (Lee)"])
def test_consumer_uses_stable_identity_with_a_different_display_title(other_name):
    meeting = source()
    meeting.participants[1].name = "Alex (Lee"
    meeting.participants[2].name = other_name
    payload = summary_payload()
    payload["target"] = {
        "kind": "direct", "conversation_id": "", "direct_user_id": "alex",
        "title": other_name, "candidates": [],
    }
    decision = MeetingAlignmentAgent(FakeMeetingCodex(payload)).decide(meeting)

    assert decision.target.direct_user_id == "alex"
    assert decision.target.title == "Alex (Lee"


def test_business_direct_identity_error_is_typed_and_preserves_decision():
    target = {
        "kind": "direct",
        "conversation_id": "",
        "direct_user_id": "guessed-user",
        "title": "Alex",
        "candidates": [],
    }
    source_without_identity = source().model_copy(
        update={
            "creator": MeetingParticipant(
                name="Alex",
                user_id="",
                open_dingtalk_id="",
            ),
        }
    )

    with pytest.raises(MeetingAlignmentTargetError) as raised:
        MeetingAlignmentAgent(
            FakeMeetingCodex(send_payload_with_target(target))
        ).decide(source_without_identity)

    assert raised.value.decision is not None
    assert raised.value.decision.target is not None
    assert raised.value.decision.target.direct_user_id == "guessed-user"
    assert not isinstance(raised.value, MeetingOrganizerIdentityError)


def test_ordinary_transcript_summary_resolves_an_agent_selected_name_through_directory():
    target = {"kind": "direct", "conversation_id": "", "direct_user_id": "", "title": "Kaiqiang", "candidates": []}
    meeting = source().model_copy(update={
        "title": "与朱凯强的语音通话",
        "attendee_evidence": "transcript", "attendee_roster_complete": False,
        "participants": [source().participants[0], MeetingParticipant(name="发言人", user_id="")],
    })
    from app.dws_client import DwsUserProfile
    profile = DwsUserProfile(user_id="member-1", name="朱凯强", open_dingtalk_id="open-1")
    queries = []

    def search(query):
        queries.append(query)
        return [profile]

    class CapturingCodex(FakeMeetingCodex):
        def audit(self, *, prompt, run_id):
            self.audit_input = json.loads(prompt.split("## Read-only source and candidate\n", 1)[1])
            return MeetingAlignmentAuditResult(outcome="approve", summary="Supported", feedback=None)

    directory = SimpleNamespace(search_user_profiles=search, get_user_profile=lambda user_id: profile)
    codex = CapturingCodex(send_payload_with_target(target))
    agent = MeetingAlignmentAgent(codex)
    decision = agent.decide(meeting, assignee_directory=directory)
    agent.audit(meeting, decision, run_id=1)
    assert queries == ["Kaiqiang"]
    assert decision.target.direct_user_id == "member-1"
    assert decision.target.title == "朱凯强"

    assert codex.audit_input["verified_summary_recipient"] == {
        "directory_name": "朱凯强", "user_id": "member-1",
    }
    assert codex.audit_input["meeting_source"]["title"] == meeting.title
    agent.audit(meeting, decision.model_copy(update={"final_message": "Changed"}), run_id=2)
    assert "verified_summary_recipient" not in codex.audit_input

@pytest.mark.parametrize("problem", ["unverified", "missing", "duplicate", "principal"])
def test_invalid_business_recipient_is_target_failure_not_human_organizer_gap(problem):
    payload = summary_payload()
    payload["target"] = {
        "kind": "direct", "conversation_id": "", "direct_user_id": "alex",
        "title": "Alex", "candidates": [],
    }
    meeting = source()
    if problem == "unverified":
        payload["target"]["direct_user_id"] = "u-unverified"
    elif problem == "missing":
        payload["target"]["direct_user_id"] = ""
    elif problem == "duplicate":
        meeting = meeting.model_copy(
            update={"participants": [*meeting.participants, meeting.participants[1]]}
        )
    else:
        payload["target"].update(direct_user_id="derek", title="Derek")
    with pytest.raises(MeetingAlignmentTargetError) as raised:
        MeetingAlignmentAgent(FakeMeetingCodex(payload)).decide(meeting)
    assert not isinstance(raised.value, MeetingOrganizerIdentityError)
    assert raised.value.decision is not None
    assert raised.value.decision.target.direct_user_id == payload["target"]["direct_user_id"]


def test_business_direct_rejects_empty_id_without_delivery_name_search():
    target = {
        "kind": "direct",
        "conversation_id": "",
        "direct_user_id": "",
        "title": "Alex",
        "candidates": [],
    }
    source_without_identity = source().model_copy(
        update={
            "creator": MeetingParticipant(
                name="Alex",
                user_id="",
                open_dingtalk_id="",
            ),
        }
    )

    with pytest.raises(MeetingAlignmentTargetError, match="stable user_id"):
        MeetingAlignmentAgent(
            FakeMeetingCodex(send_payload_with_target(target))
        ).decide(source_without_identity)


def test_target_error_preserves_the_generated_decision():
    target = {
        "kind": "direct",
        "conversation_id": "",
        "direct_user_id": "guessed-id",
        "title": "Alex",
        "candidates": [],
    }
    agent = MeetingAlignmentAgent(
        FakeMeetingCodex(send_payload_with_target(target))
    )

    with pytest.raises(MeetingAlignmentTargetError) as raised:
        agent.decide(source(participant_count=2))

    assert raised.value.decision is not None
    assert raised.value.decision.action == "send"


def test_agent_retries_source_aware_target_error_before_failing():
    invalid_direct = {
        "kind": "direct",
        "conversation_id": "",
        "direct_user_id": "guessed-id",
        "title": "Alex",
        "candidates": [],
    }
    valid_group = {
        "kind": "group",
        "conversation_id": "cid-project",
        "direct_user_id": "",
        "title": "项目群",
        "candidates": [
            {
                "conversation_id": "cid-project",
                "title": "项目群",
                "evidence": ["会议内容明确是业务总结"],
            }
        ],
    }
    codex = SequencedMeetingCodex(
        [
            send_payload_with_target(invalid_direct),
            send_payload_with_target(valid_group),
        ]
    )

    decision = MeetingAlignmentAgent(codex).decide(source(participant_count=2))

    assert decision.target is not None
    assert decision.target.kind == "group"
    assert len(codex.prompts) == 2
    assert "上一次目标选择没有通过实时会议来源校验" in codex.prompts[1]
    assert "private target must identify one meeting participant" in codex.prompts[1]


def test_agent_accepts_business_direct_meeting_participant_without_calendar_organizer():
    target = {
        "kind": "direct",
        "conversation_id": "",
        "direct_user_id": "alex",
        "title": "Alex",
        "candidates": [],
    }
    agent = MeetingAlignmentAgent(FakeMeetingCodex(send_payload_with_target(target)))
    decision = agent.decide(source(participant_count=2))
    assert decision.target is not None and decision.target.direct_user_id == "alex"


def test_agent_accepts_business_group_target_for_incomplete_transcript_roster():
    target = {
        "kind": "group",
        "conversation_id": "cid-1",
        "direct_user_id": "",
        "title": "上线项目群",
        "candidates": [
            {
                "conversation_id": "cid-1",
                "title": "上线项目群",
                "evidence": ["承接上线范围的项目群"],
            }
        ],
    }
    transcript_source = source(participant_count=2).model_copy(
        update={"attendee_evidence": "transcript", "attendee_roster_complete": False}
    )
    decision = MeetingAlignmentAgent(
        FakeMeetingCodex(send_payload_with_target(target))
    ).decide(transcript_source)
    assert decision.target is not None
    assert decision.target.kind == "group"


def test_agent_rejects_sensitive_private_target_outside_meeting_roster():
    target = {
        "kind": "group",
        "conversation_id": "cid-1",
        "direct_user_id": "",
        "title": "产品招聘群",
        "candidates": [
            {
                "conversation_id": "cid-1",
                "title": "产品招聘群",
                "evidence": ["承接招聘安排的业务群"],
            }
        ],
    }
    payload = send_payload_with_target(target)
    payload["sensitive_private_message"] = {
        "target": {
            "kind": "direct",
            "conversation_id": "",
            "direct_user_id": "not-a-participant",
            "title": "非参会人员",
            "candidates": [],
        },
        "message": "人员评价仅私下同步。",
        "reason": "不得发送到招聘业务群。",
        "recipient_evidence": ["未经会议参会证据确认"],
    }

    with pytest.raises(
        MeetingAlignmentTargetError, match="one meeting participant"
    ):
        MeetingAlignmentAgent(FakeMeetingCodex(payload)).decide(source())


@pytest.mark.parametrize(
    ("attendee_evidence", "attendee_roster_complete"),
    [("transcript", True), ("calendar", False)],
)
def test_agent_rejects_personal_direct_without_complete_calendar_roster(
    attendee_evidence, attendee_roster_complete
):
    target = {
        "kind": "direct",
        "conversation_id": "",
        "direct_user_id": "alex",
        "title": "Alex",
        "candidates": [],
    }
    payload = send_payload_with_target(target)
    payload["audience_scope"] = "personal"
    incomplete_source = source(participant_count=2).model_copy(
        update={
            "attendee_evidence": attendee_evidence,
            "attendee_roster_complete": attendee_roster_complete,
        }
    )
    agent = MeetingAlignmentAgent(FakeMeetingCodex(payload))
    with pytest.raises(MeetingAlignmentTargetError, match="complete calendar"):
        agent.decide(incomplete_source)


def test_agent_accepts_personal_direct_for_complete_calendar_one_to_one():
    target = {
        "kind": "direct",
        "conversation_id": "",
        "direct_user_id": "alex",
        "title": "Alex",
        "candidates": [],
    }
    payload = send_payload_with_target(target)
    payload["audience_scope"] = "personal"
    decision = MeetingAlignmentAgent(
        FakeMeetingCodex(payload)
    ).decide(source(participant_count=2))
    assert decision.target is not None
    assert decision.target.direct_user_id == "alex"


def test_personal_direct_guidance_matches_the_source_aware_target_rule():
    """Emptying direct_user_id on a resolvable 1:1 is terminal, not a repairable schema miss.

    Pydantic has no rule about the top-level direct_user_id, so the decision
    validates, no correction turn fires, and the roster check then fails the job
    with kind=meeting_target. Guidance that pointed the model at "" therefore had
    to be dropped from every description the prompts and the schema file carry.
    """
    from app.meeting_alignment_models import MeetingAlignmentDecision

    target = {
        "kind": "direct",
        "conversation_id": "",
        "direct_user_id": "",
        "title": "Alex",
        "candidates": [],
    }
    payload = send_payload_with_target(target)
    payload["audience_scope"] = "personal"
    MeetingAlignmentDecision.model_validate(payload)

    agent = MeetingAlignmentAgent(FakeMeetingCodex(payload))
    with pytest.raises(
        MeetingAlignmentTargetError, match="must target the other participant"
    ):
        agent.decide(source(participant_count=2))

    schema = MeetingAlignmentDecision.model_json_schema()
    direct_user_id_description = schema["$defs"]["DeliveryTarget"]["properties"][
        "direct_user_id"
    ]["description"]
    assert "真实 user_id" in direct_user_id_description


def test_agent_rejects_null_target_for_multi_party_meeting():
    with pytest.raises(ValidationError, match="explicit delivery target"):
        MeetingAlignmentAgent(
            FakeMeetingCodex(send_payload_with_target(None))
        ).decide(source())


def test_parser_rejects_extra_fields():
    payload = summary_payload()
    payload["unexpected"] = True
    with pytest.raises(
        ValueError, match="unexpected: Extra inputs are not permitted"
    ):
        parse_meeting_alignment_decision(json.dumps(payload))


def test_parser_rejects_no_action_without_required_audience_scope():
    payload = summary_payload()
    payload["action"] = "no_action"
    del payload["audience_scope"]

    with pytest.raises(ValueError, match="audience_scope: Field required"):
        parse_meeting_alignment_decision(json.dumps(payload))


def test_runner_always_starts_fresh_and_uses_schema(tmp_path: Path):
    routed = FakeRoutedMeetingExecution(
        json.dumps(summary_payload(), ensure_ascii=False)
    )
    runner = MeetingAlignmentCodexRunner(routed_execution=routed)
    decision = runner.decide(prompt="decide", run_id=8)

    assert decision.action == "send"
    assert routed.calls[0]["conversation_id"] is None
    assert routed.calls[0]["workload_key"] == "8"
    assert routed.calls[0]["command_factory"].output_schema_path.name == (
        "meeting_alignment_decision.schema.json"
    )
    assert runner.last_transcript_start_line == 0


def test_runner_normalizes_mechanical_trigger_mismatch(tmp_path: Path):
    payload = derek_view_payload(historical_sources=[])
    payload["topics"] = [
        {
            "title": "发布范围",
            "state": "aligned",
            "views": [
                {"speaker": "Alex", "view": "全量", "reason": "收入"},
                {"speaker": "Avery", "view": "灰度", "reason": "风险"},
            ],
            "conclusion": "先 10% 后扩量",
            "alignment_reason": "双方明确同意并承诺执行",
        }
    ]
    runner = MeetingAlignmentCodexRunner(
        routed_execution=FakeRoutedMeetingExecution(
            json.dumps(payload, ensure_ascii=False)
        ),
    )

    decision = runner.decide(prompt="decide", run_id=1)

    assert "aligned_disagreement" in decision.trigger_reasons
    assert decision.topics[0].state == "aligned"


def test_runner_clears_prior_audit_metadata_before_executor_failure(tmp_path: Path):
    calls = 0

    def executor():
        nonlocal calls
        calls += 1
        if calls == 1:
            return "\n".join(
                [
                    json.dumps(
                        {"type": "thread.started", "thread_id": "session-old"}
                    ),
                    json.dumps(
                        {
                            "type": "item.completed",
                            "item": {
                                "type": "tool_call",
                                "tool_name": "dws",
                                "arguments": {"cmd": "dws chat search"},
                            },
                        }
                    ),
                    json.dumps(summary_payload(), ensure_ascii=False),
                ]
            )
        raise RuntimeError("executor failed")

    runner = MeetingAlignmentCodexRunner(
        routed_execution=FakeRoutedMeetingExecution(
            executor, session_id="session-old", transcript_end=17
        )
    )
    runner.decide(prompt="first", run_id=1)
    assert runner.last_session_id == "session-old"
    assert runner.last_transcript_end_line == 17
    assert runner.last_audit_tool_events

    with pytest.raises(RuntimeError, match="executor failed"):
        runner.decide(prompt="second", run_id=2)

    assert runner.last_session_id is None
    assert runner.last_transcript_start_line == 0
    assert runner.last_transcript_end_line == 0
    assert runner.last_audit_tool_events == []


def test_runner_accepts_historical_sources_from_typed_result(tmp_path: Path):
    payload = derek_view_payload(historical_sources=["历史上线案例"])

    def executor(command, prompt):
        return "\n".join(
            [
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "type": "tool_call",
                            "tool_name": "memory_recall",
                            "arguments": {"query": "历史上线案例"},
                        },
                    },
                    ensure_ascii=False,
                ),
                json.dumps(payload, ensure_ascii=False),
            ]
        )

    runner = MeetingAlignmentCodexRunner(
        routed_execution=FakeRoutedMeetingExecution(executor([], ""))
    )
    assert runner.decide(prompt="decide", run_id=1).action == "send"
    assert any(
        "memory_recall" in event.get("tool", "")
        for event in runner.last_audit_tool_events
    )


def test_runner_accepts_configured_profile_as_unqueried_history(tmp_path: Path):
    configured = "/configured/work_profile.md"
    runner = MeetingAlignmentCodexRunner(
        routed_execution=FakeRoutedMeetingExecution(
            json.dumps(
                derek_view_payload(historical_sources=[configured]),
                ensure_ascii=False,
            )
        ),
    )
    assert runner.decide(prompt="decide", run_id=1).action == "send"


def test_meeting_profile_source_is_traceable_without_persisting_local_path(monkeypatch):
    monkeypatch.setenv("CEO_FORBIDDEN_PATH_PREFIXES", "/Users/derek/")
    configured = "/Users/derek/Services/ceo-agent-service/data/work-profile/work_profile.md"
    profile = "服务端注入的工作人格正文"
    reference = "work_profile:sha256:" + hashlib.sha256(profile.encode()).hexdigest()
    monkeypatch.setattr("app.meeting_alignment_agent.work_profile_instruction", lambda: profile)

    class CapturingCodex(FakeMeetingCodex):
        prompt = ""

        def decide(self, *, prompt):
            self.prompt = prompt
            return super().decide(prompt=prompt)

    payload = derek_view_payload(historical_sources=[reference])
    codex = CapturingCodex(payload)
    MeetingAlignmentAgent(codex).decide(source())
    assert reference in codex.prompt
    assert profile in codex.prompt
    assert configured not in codex.prompt

    runner = MeetingAlignmentCodexRunner(
        routed_execution=FakeRoutedMeetingExecution(
            json.dumps(payload, ensure_ascii=False)
        ),
    )
    assert runner.decide(prompt="decide", run_id=1).derek_viewpoint.historical_sources == [
        reference
    ]

    payload["final_message"] = f"原始文件：{configured}"
    leaking_runner = MeetingAlignmentCodexRunner(
        routed_execution=FakeRoutedMeetingExecution(
            json.dumps(payload, ensure_ascii=False)
        ),
    )
    with pytest.raises(ValueError, match="result envelope contains sensitive runtime data"):
        leaking_runner.decide(prompt="decide", run_id=2)


def test_runner_does_not_require_tool_receipt_for_historical_sources(tmp_path: Path):
    runner = MeetingAlignmentCodexRunner(
        routed_execution=FakeRoutedMeetingExecution(
            json.dumps(
                derek_view_payload(historical_sources=["某个未核验案例"]),
                ensure_ascii=False,
            )
        ),
    )
    assert runner.decide(prompt="decide", run_id=1).action == "send"


def _fixture_cases() -> list[dict]:
    path = Path(__file__).parent / "fixtures" / "meeting_alignment_cases.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _source_for_case(case: dict) -> MeetingSource:
    return MeetingSource.model_validate(
        {
            **source().model_dump(mode="json"),
            "meeting_id": case["id"],
            "summary": case["summary"],
            "transcript": [
                {"speaker_name": speaker, "text": text}
                for speaker, text in case["transcript"]
            ],
        }
    )


def _deterministic_payload(case: dict) -> dict:
    if case["expected_action"] == "send_summary":
        return summary_payload()
    state = case.get("expected_state", "unresolved")
    triggers = [
        "aligned_disagreement" if state == "aligned" else "unresolved_disagreement"
    ]
    viewpoint = None
    if case.get("expected_trigger") == "derek_viewpoint":
        triggers.append("derek_viewpoint")
        viewpoint = derek_view_payload(historical_sources=[])["derek_viewpoint"]
    topic = {
        "title": "上线范围",
        "state": state,
        "views": [
            {"speaker": "Alex", "view": "全量", "reason": "验证收入"},
            {"speaker": "Avery", "view": "灰度", "reason": "控制风险"},
        ],
        "conclusion": "先 10% 后扩量" if state == "aligned" else "",
        "alignment_reason": (
            "双方明确同意并复述执行方案" if state == "aligned" else ""
        ),
    }
    questions = []
    if state == "unresolved":
        count = case.get("expected_question_count", 1)
        questions = [
            {
                "question": (
                    f"取舍问题 {index + 1}："
                    "选择收益时最多接受什么代价？"
                ),
                "answer_owner_names": ["Alex", "Avery"],
            }
            for index in range(count)
        ]
    return {
        "action": "send",
        "audience_scope": "business",
        "trigger_reasons": triggers,
        "topics": [topic],
        "derek_viewpoint": viewpoint,
        "key_questions": questions,
        "mention_names": ["Alex", "Avery"],
        "target": (
            None
            if case.get("expected_target") is None
            and "expected_target" in case
            else {
                "kind": "group",
                "conversation_id": "cid-best",
                "direct_user_id": "",
                "title": "上线项目群",
                "candidates": [
                    {
                        "conversation_id": "cid-best",
                        "title": "上线项目群",
                        "evidence": ["会议标题和近期讨论匹配"],
                    }
                ],
            }
        ),
        "final_message": (
            "Derek 的观点输出解读\n\n合并后的单条消息。"
            if viewpoint is not None
            else "会后对齐\n\n合并后的单条消息。"
        ),
        "audit_summary": f"语义夹具 {case['id']} 的确定性结果。",
        "confidence": 0.9,
    }


@pytest.mark.parametrize("case", _fixture_cases(), ids=lambda case: case["id"])
def test_semantic_fixtures_with_deterministic_executor(tmp_path: Path, case: dict):
    payload = _deterministic_payload(case)
    runner = MeetingAlignmentCodexRunner(
        routed_execution=FakeRoutedMeetingExecution(
            json.dumps(payload, ensure_ascii=False)
        ),
    )
    decision = runner.decide(
        prompt=build_meeting_alignment_prompt(
            _source_for_case(case), work_profile="", work_profile_source="profile"
        ),
        run_id=1,
    )

    fixture_id = case["id"]
    expected_action = (
        "send" if case["expected_action"] == "send_summary" else case["expected_action"]
    )
    assert decision.action == expected_action, fixture_id
    if expected_state := case.get("expected_state"):
        assert any(
            topic.state == expected_state for topic in decision.topics
        ), fixture_id
    if expected_count := case.get("expected_question_count"):
        assert len(decision.key_questions) == expected_count, fixture_id
    if expected_trigger := case.get("expected_trigger"):
        assert expected_trigger in decision.trigger_reasons, fixture_id
    if forbidden_trigger := case.get("forbidden_trigger"):
        assert forbidden_trigger not in decision.trigger_reasons, fixture_id
    if "expected_target" in case:
        assert decision.target == case["expected_target"], fixture_id


def test_parser_finds_decision_embedded_in_prose_and_fences():
    payload = summary_payload()
    text = (
        "I reviewed the transcript. {not json}\n\n```json\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
        + "\n```\nDone."
    )
    raw = json.dumps(
        {"type": "item.completed", "item": {"type": "agent_message", "text": text}}
    )

    assert parse_meeting_alignment_decision(raw) == parse_meeting_alignment_decision(
        json.dumps(payload)
    )
    assert parse_meeting_alignment_decision(text) == parse_meeting_alignment_decision(
        json.dumps(payload)
    )


def test_meeting_repair_prompt_names_schema_errors_of_last_candidate():
    from app.meeting_alignment_agent import _meeting_alignment_repair_prompt

    bad = {"action": "send", "trigger_reasons": ["aligned_disagreement"], "topics": [{"type": "aligned"}]}
    raw = json.dumps(
        {"type": "item.completed", "item": {"type": "agent_message", "text": "```json\n" + json.dumps(bad) + "\n```"}}
    )

    prompt = _meeting_alignment_repair_prompt(raw)

    assert "MeetingAlignmentDecision" in prompt
    assert "topics[].title: Field required" in prompt
    assert "上一次输出的问题" in prompt


def test_meeting_repair_prompt_reports_missing_decision():
    from app.meeting_alignment_agent import _meeting_alignment_repair_prompt

    prompt = _meeting_alignment_repair_prompt("I could not decide.")

    assert "did not contain a MeetingAlignmentDecision" in prompt


def invalid_shape_payload() -> dict:
    # The shape MiniMax produced on the failing runs: topic and target
    # objects invented by the model, top-level fields missing.
    return {
        "action": "send",
        "audience_scope": "business",
        "trigger_reasons": ["aligned_disagreement"],
        "topics": [{"topic": "发布范围"}, {"topic": "排期"}],
        "key_questions": [],
        "mention_names": [],
        "target": {
            "kind": "group",
            "conversation_id": "cid-1",
            "direct_user_id": "",
            "title": "上线项目群",
        },
        "final_message": "会议总结",
    }


def agent_message_jsonl(payload: dict) -> str:
    return json.dumps(
        {
            "type": "item.completed",
            "item": {
                "type": "agent_message",
                "text": json.dumps(payload, ensure_ascii=False),
            },
        },
        ensure_ascii=False,
    )


def test_parser_marks_missing_decision_as_validation_failure():
    from app.agent_runtime_router import RoutedResultValidationError

    raw = agent_message_jsonl(invalid_shape_payload())

    with pytest.raises(RoutedResultValidationError) as raised:
        parse_meeting_alignment_decision(raw)

    assert raised.value.raw_output == raw
    assert "topics[].title: Field required" in str(raised.value)
    assert "上线项目群" not in str(raised.value)

    with pytest.raises(RoutedResultValidationError) as raised:
        parse_meeting_alignment_decision("I could not decide.")

    assert raised.value.raw_output == "I could not decide."
    assert str(raised.value) == "No MeetingAlignmentDecision JSON found"


def test_meeting_repair_prompt_collapses_topic_indices_and_keeps_top_level_errors():
    from app.meeting_alignment_agent import _meeting_alignment_repair_prompt

    prompt = _meeting_alignment_repair_prompt(
        agent_message_jsonl(invalid_shape_payload())
    )
    problems = prompt.split("上一次输出的问题：\n", 1)[1].split("\n\n", 1)[0]

    assert "- topics[].title: Field required" in problems
    assert "topics.0" not in problems and "topics.1" not in problems
    assert "- derek_viewpoint: Field required" in problems
    assert "- target.candidates: Field required" in problems
    assert "- audit_summary: Field required" in problems
    assert "- confidence: Field required" in problems


def embedded_prompt_schema():
    """The derived schema as the prompts embed it: everything but the root rules.

    Both prompts print the rendered rule block just above the schema, so the copy
    inside the schema's root description would be the same instruction twice.
    """
    from app.meeting_alignment_models import MeetingAlignmentDecision

    schema = MeetingAlignmentDecision.model_json_schema()
    schema.pop("description")
    return schema


def test_meeting_repair_prompt_includes_derived_schema():
    from app.meeting_alignment_agent import _meeting_alignment_repair_prompt

    prompt = _meeting_alignment_repair_prompt("I could not decide.")
    prompt_schema = json.loads(
        prompt.split("MeetingAlignmentDecision Pydantic JSON schema:\n", 1)[1]
    )

    assert prompt_schema == embedded_prompt_schema()


def test_prompt_embeds_decision_schema():
    prompt = build_meeting_alignment_prompt(
        source(),
        work_profile="重视端到端结果",
        work_profile_source="/configured/work_profile.md",
    )
    prompt_schema, _ = json.JSONDecoder().raw_decode(
        prompt.split("MeetingAlignmentDecision Pydantic JSON schema:\n", 1)[1]
    )

    assert prompt_schema == embedded_prompt_schema()
    assert "严格遵守下方 schema" in prompt


def test_prompts_state_the_cross_field_rules_exactly_once():
    """Two copies of one instruction are their own drift risk, and cost ~2.2KB."""
    from app.meeting_alignment_agent import _meeting_alignment_repair_prompt
    from app.meeting_alignment_models import (
        MeetingAlignmentDecision,
        render_meeting_alignment_cross_field_rules,
    )

    block = render_meeting_alignment_cross_field_rules()
    prompts = (
        build_meeting_alignment_prompt(
            source(),
            work_profile="重视端到端结果",
            work_profile_source="/configured/work_profile.md",
        ),
        _meeting_alignment_repair_prompt("I could not decide."),
    )

    for prompt in prompts:
        assert prompt.count(block) == 1
    # The routes that honor --output-schema read the block from the schema file,
    # so it has to stay on the model even though the prompts drop it.
    assert MeetingAlignmentDecision.model_json_schema()["description"] == block


def test_runner_correction_turn_uses_repair_prompt_with_field_errors(tmp_path):
    from app.agent_runtime_config import load_runtime_config
    from app.agent_runtime_contracts import RuntimeCapabilitySnapshot
    from app.agent_runtime_router import RoutedCodexExecution
    from app.meeting_alignment_agent import MEETING_RUNTIME_CAPABILITIES
    from app.process_runner import ProcessRunResult
    from app.store import AutoReplyStore
    from tests.test_routed_codex_execution import NOW, FakeAdapter, make_router

    store = AutoReplyStore(tmp_path / "meeting-correction.sqlite3")
    config = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,codex_api",
            **codex_api_env("configured-secret"),
        }
    )
    store.upsert_meeting_alignment_job(
        meeting_id="minutes-1",
        title="上线范围评审",
        source_json="{}",
        participants_json="[]",
        ended_at=NOW.isoformat(),
        eligible_at=NOW.isoformat(),
        status="pending",
    )
    [job] = store.claim_meeting_alignment_jobs(limit=1, now=NOW.isoformat())
    run_id = store.claim_professional_run(job.id)
    snapshots = {
        route.name: RuntimeCapabilitySnapshot(
            route_name=route.name,
            capabilities=MEETING_RUNTIME_CAPABILITIES,
            healthy=True,
            checked_at="2026-08-20T09:59:00+00:00",
            expires_at="2026-08-20T10:05:00+00:00",
        )
        for route in config.routes
    }
    prompts = []

    def executor(command, **kwargs):
        prompts.append(kwargs["prompt"])
        payload = invalid_shape_payload() if len(prompts) == 1 else summary_payload()
        return ProcessRunResult(
            0,
            "\n".join(
                [
                    json.dumps(
                        {"type": "thread.started", "thread_id": "meeting-session-1"}
                    ),
                    agent_message_jsonl(payload),
                ]
            ),
            "",
        )

    class MeetingAdapter(FakeAdapter):
        def build_command(self, **kwargs):
            assert kwargs.pop("project_doc_max_bytes") == 0
            return super().build_command(**kwargs)

    adapter = MeetingAdapter()
    runner = MeetingAlignmentCodexRunner(
        routed_execution=RoutedCodexExecution(
            store=store,
            config=config,
            router=make_router(store, config, snapshots=snapshots),
            adapter=adapter,
            executor=executor,
            session_line_counter=lambda _session_id: 2,
        )
    )

    decision = runner.decide(prompt="decide", run_id=run_id)

    assert decision.action == "send"
    assert runner.last_session_id == "meeting-session-1"
    assert prompts[0] == "decide"
    assert "topics[].title: Field required" in prompts[1]
    assert "derek_viewpoint: Field required" in prompts[1]
    assert "MeetingAlignmentDecision Pydantic JSON schema:" in prompts[1]
    assert adapter.commands == [
        ("codex_oauth", None, "on-failure", False),
        ("codex_oauth", "meeting-session-1", "on-failure", False),
    ]
    attempts = store.list_runtime_operation_attempts("meeting", str(run_id))
    assert [attempt.attempt_purpose for attempt in attempts] == [
        "normal",
        "result_validation_correction",
    ]
    assert [attempt.status for attempt in attempts] == ["superseded", "completed"]
    assert attempts[0].failure_code == "runtime_result_validation_failed"
    assert [attempt.session_mode for attempt in attempts] == ["fresh", "resume"]


@pytest.mark.parametrize(
    "rule",
    MEETING_ALIGNMENT_CROSS_FIELD_RULES,
    ids=[rule.message for rule in MEETING_ALIGNMENT_CROSS_FIELD_RULES],
)
def test_repair_prompt_names_the_required_combination_for_each_validator_message(rule):
    from app.meeting_alignment_agent import _meeting_alignment_repair_prompt

    payload = cross_field_rule_payloads()[rule.message]

    prompt = _meeting_alignment_repair_prompt(agent_message_jsonl(payload))
    problems = prompt.split("上一次输出的问题：\n", 1)[1].split("\n\n", 1)[0]

    assert rule.message in problems
    assert f"（需要：{rule.requirement}）" in problems


def test_repair_prompt_lists_every_cross_field_rule_even_when_one_fired():
    """Live job 2770: one rule is reported, the next two are the ones it then broke."""
    from app.meeting_alignment_agent import _meeting_alignment_repair_prompt
    from app.meeting_alignment_models import (
        GROUP_TARGET_CANDIDATE_RULE,
        DIRECT_TARGET_NO_GROUP_FIELDS_RULE,
    )

    payload = valid_send_decision()
    payload["audience_scope"] = "personal"
    payload["target"] = {"kind": "direct", "title": "张三"}

    prompt = _meeting_alignment_repair_prompt(agent_message_jsonl(payload))
    problems = prompt.split("上一次输出的问题：\n", 1)[1].split("\n\n", 1)[0]

    assert "- target.direct_user_id: Field required" in problems
    for unreported in (
        DIRECT_TARGET_NO_GROUP_FIELDS_RULE,
        GROUP_TARGET_CANDIDATE_RULE,
    ):
        assert unreported.requirement not in problems
        assert unreported.message in prompt
        assert unreported.requirement in prompt


def test_main_prompt_states_every_cross_field_rule():
    prompt = build_meeting_alignment_prompt(
        source(),
        work_profile="重视端到端结果",
        work_profile_source="/configured/work_profile.md",
    )

    for rule in MEETING_ALIGNMENT_CROSS_FIELD_RULES:
        assert rule.message in prompt, rule.message
        assert rule.requirement in prompt, rule.message


def test_audit_prompt_explains_how_to_review_a_decision_not_to_send():
    decision = MeetingAlignmentDecision.model_validate({
        **valid_send_decision(), "action": "skip_no_content", "trigger_reasons": [],
        "topics": [], "derek_viewpoint": None, "key_questions": [], "mention_names": [],
        "target": None, "final_message": "", "sensitive_private_message": None,
    })
    routed = FakeRoutedMeetingExecution(_audit_result_json())

    MeetingAlignmentAgent(MeetingAlignmentCodexRunner(routed_execution=routed)).audit(
        source(), decision, run_id=9,
    )

    assert "候选是“不发送”的决定" in routed.calls[0]["prompt"]


def test_date_only_todo_deadline_survives_planning_audit_and_correction():
    from app.dws_client import DwsClient
    from app.meeting_alignment_agent import _meeting_alignment_repair_prompt

    todo = {
        "kind": "delivery",
        "title": "争取周一上班时交付测算初稿",
        "executor_user_id": "mina",
        "executor_name": "Avery",
        "source_excerpt": "Avery，争取周一上班时交付测算初稿。",
        "due": "",
    }
    payload = valid_send_decision() | {"follow_up_todos": [todo]}
    decision = parse_meeting_alignment_decision(json.dumps(payload))
    routed = FakeRoutedMeetingExecution(_audit_result_json())
    agent = MeetingAlignmentAgent(MeetingAlignmentCodexRunner(routed_execution=routed))
    agent.audit(source(), decision, run_id=9)
    planner_prompt = build_meeting_alignment_prompt(source(), work_profile="", work_profile_source="test")
    invalid = payload | {"follow_up_todos": [todo | {"due": "2026-12-14"}]}
    repair_prompt = _meeting_alignment_repair_prompt(json.dumps(invalid))
    for prompt in (planner_prompt, repair_prompt):
        assert "把有依据的期限写入待办标题，due 填空字符串" in prompt
        assert "不得编造钟点" in prompt
    assert "原文没有明确钟点时，标题保留期限，due 留空即可" in routed.calls[0]["prompt"]

    args = DwsClient().build_todo_create_command(
        title=decision.follow_up_todos[0].title, executor_user_id="mina",
        due=decision.follow_up_todos[0].due, priority=20,
    )
    assert args[args.index("--title") + 1] == todo["title"]
    assert "--due" not in args


@pytest.mark.parametrize("provided_name", [None, "Different display name"])
def test_todo_executor_name_is_filled_from_the_verified_id(provided_name):
    todo = {"kind": "delivery", "title": "提交测算初稿", "executor_user_id": "mina"}
    if provided_name is not None:
        todo["executor_name"] = provided_name
    payload = summary_payload() | {"follow_up_todos": [todo]}

    decision = MeetingAlignmentAgent(FakeMeetingCodex(payload)).decide(source())

    assert decision.follow_up_todos[0].executor_name == "Avery"


@pytest.mark.parametrize("source_excerpt", [None, "Avery 负责测算。……争取周一上班时完成。"])
def test_meeting_todo_reaches_audit_with_assignment_and_deadline_in_different_paragraphs(source_excerpt):
    from app.meeting_alignment_models import TranscriptLine

    meeting = source()

    meeting.transcript.extend([
        TranscriptLine(speaker_name="Derek", text="Avery 负责测算。"),
        TranscriptLine(speaker_name="Avery", text="争取周一上班时完成。"),
    ])
    todo = {
        "kind": "delivery",
        "title": "争取周一开始上班时交付测算初稿",
        "executor_user_id": "mina",
        "executor_name": "Avery",
        "due": "",
    }
    if source_excerpt is not None:
        todo["source_excerpt"] = source_excerpt
    payload = summary_payload() | {"follow_up_todos": [todo]}

    decision = MeetingAlignmentAgent(FakeMeetingCodex(payload)).decide(meeting)
    routed = FakeRoutedMeetingExecution(_audit_result_json())
    auditor = MeetingAlignmentAgent(MeetingAlignmentCodexRunner(routed_execution=routed))
    auditor.audit(meeting, decision, run_id=9)

    assert decision.follow_up_todos[0].title == todo["title"]
    prompt = routed.calls[0]["prompt"]
    assert "核对负责人、行动和实际期限" in prompt
    assert "已核实的参会负责人直接从完整逐字稿核对，不要求填写 assignment_paragraphs 或 source_excerpt" in prompt
    assert "措辞不同或时区表示等价时无需修订" in prompt
    assert "实际期限缺失、写错或无原文依据时，要求修订" in prompt
    assert "同一段逐字稿内的连续原文" not in prompt


@pytest.mark.parametrize("unusable_due", [
    "周一", "2026-12-14", "2026-12-14（Asia/Shanghai）",
    "2026-12-14T09:30:00", "2026-12-14T26:00:00+08:00",
])
def test_planner_keeps_the_title_and_clears_an_unusable_optional_due(unusable_due):
    todo = {
        "kind": "delivery",
        "title": "争取周一交付测算初稿",
        "executor_user_id": "mina",
        "executor_name": "Avery",
        "source_excerpt": "争取周一交付测算初稿。",
        "due": unusable_due,
    }
    payload = valid_send_decision() | {"follow_up_todos": [todo]}

    decision = parse_meeting_alignment_decision(json.dumps(payload))

    assert decision.follow_up_todos[0].model_dump() == (todo | {"due": ""})


@pytest.mark.parametrize("candidate_fields", [
    {}, {"title": "评审", "start_time": "2026-07-17T02:00:00Z"},
])
def test_meeting_calendar_reference_uses_the_provider_title_and_time(candidate_fields):
    event = {
        "event_id": "review",
        "title": "范围评审",
        "start_time": "2026-07-17T10:00:00+08:00",
    }
    meeting = source()
    meeting.follow_up_calendar = [event]
    payload = summary_payload() | {
        "follow_up_calendar_references": [{"event_id": "review", **candidate_fields}],
    }

    decision = MeetingAlignmentAgent(FakeMeetingCodex(payload)).decide(meeting)

    assert [item.model_dump() for item in decision.follow_up_calendar_references] == [event]


def test_meeting_calendar_reference_still_requires_a_known_event_id():
    meeting = source()
    meeting.follow_up_calendar = [
        {"event_id": "review", "title": "范围评审", "start_time": "2026-07-17T10:00:00+08:00"},
    ]
    payload = summary_payload() | {
        "follow_up_calendar_references": [
            {"event_id": "unknown", "title": "范围评审", "start_time": "2026-07-17T10:00:00+08:00"},
        ],
    }

    with pytest.raises(MeetingAlignmentTargetError, match="must match a current DingTalk event"):
        MeetingAlignmentAgent(FakeMeetingCodex(payload)).decide(meeting)


@pytest.mark.parametrize("invalid_due", ["周一", "2026-12-14", "2026-12-14T09:30:00", "2026-12-14T26:00:00+08:00"])
def test_todo_due_rejects_non_timestamp_values(invalid_due):
    from app.meeting_alignment_models import MeetingFollowUpTodo

    with pytest.raises(ValidationError, match="ISO 8601.*timezone"):
        MeetingFollowUpTodo(
            kind="delivery", title="提交测算初稿", executor_user_id="mina",
            executor_name="Avery", source_excerpt="请提交测算初稿。", due=invalid_due,
        )


def test_todo_due_preserves_the_verified_zoned_timestamp():
    from app.dws_client import DwsClient
    from app.meeting_alignment_models import MeetingFollowUpTodo

    due = "2026-12-14T09:30:00+08:00"
    todo = MeetingFollowUpTodo(
        kind="delivery", title="提交测算初稿", executor_user_id="mina",
        executor_name="Avery", source_excerpt="周一上午九点半提交测算初稿。", due=due,
    )
    args = DwsClient().build_todo_create_command(
        title=todo.title, executor_user_id=todo.executor_user_id, due=todo.due, priority=20,
    )
    assert args[args.index("--due") + 1] == due


def test_planner_keeps_current_transcript_and_only_an_excerpt_of_similar_history():
    from app.meeting_alignment_models import TranscriptLine
    from app.store import CodexSessionSearchResult

    past = CodexSessionSearchResult(
        session_id="past-meeting", title="Earlier project review", source_type="meeting",
        source_id="42", summary_text="Decision from past meeting. " + "历史正文" * 15000 + "unrelated tail",
        fts_text="",
    )
    current = "Current decision. " + "本次逐字稿" * 15000 + "current tail"
    meeting = source().model_copy(update={"transcript": [TranscriptLine(speaker_name="Alex", text=current)]})
    prompt = build_meeting_alignment_prompt(
        meeting, work_profile="", work_profile_source="test", similar_sessions=[past],
    )

    assert "Decision from past meeting." in prompt
    assert "/codex/past-meeting" in prompt
    assert "unrelated tail" not in prompt
    assert current in prompt


def test_planner_and_audit_compare_group_purpose_with_whole_meeting_summary():
    decision = MeetingAlignmentDecision.model_validate(valid_send_decision())
    routed = FakeRoutedMeetingExecution(_audit_result_json())
    agent = MeetingAlignmentAgent(MeetingAlignmentCodexRunner(routed_execution=routed))
    planner_prompt = build_meeting_alignment_prompt(
        source(), work_profile="", work_profile_source="test"
    )
    agent.audit(source(), decision, run_id=9)
    for prompt in (planner_prompt, routed.calls[0]["prompt"]):
        assert "actual purpose and concrete work" in prompt
        assert "whole ordinary summary" in prompt
        assert "Do not drop supported meeting conclusions to fit a narrower group" in prompt
        assert "previously selected group" in prompt
        assert "exact attendee/group equality is not required" in prompt


def test_planner_and_audit_treat_group_coverage_as_sufficient_for_ordinary_actions():
    decision = MeetingAlignmentDecision.model_validate({
        **valid_send_decision(),
        "final_message": "普通行动：Alex 完成灰度验证，Avery 提交结果。",
        "ordinary_follow_up_messages": [],
    })
    routed = FakeRoutedMeetingExecution(_audit_result_json())
    planner_prompt = build_meeting_alignment_prompt(
        source(), work_profile="", work_profile_source="test"
    )
    MeetingAlignmentAgent(MeetingAlignmentCodexRunner(routed_execution=routed)).audit(
        source(), decision, run_id=9,
    )
    for prompt in (planner_prompt, routed.calls[0]["prompt"]):
        assert "群总结能送达负责人且已写清负责人和行动时，一条群消息就够了" in prompt
        assert "明确分工的交付负责人不在总结受众内时，给实际负责人创建钉钉待办" in prompt
        assert "仅在有独立提醒需要的具体证据时才单独私信" in prompt
        assert "同一负责人的多项独立提醒合成一条" in prompt
        assert "普通跟进不能私发给当前用户" in prompt
        assert "保留会议原文指定的直接联系责任" in prompt

    audit_prompt = routed.calls[0]["prompt"]
    assert "不因缺少私信而退回已覆盖的普通行动" in audit_prompt
    assert "有重复私信时要求移除" in audit_prompt


@pytest.mark.parametrize("summary_kind", ["group", "direct"])
def test_audit_gets_verified_non_attendee_evidence_only_for_exact_candidate(summary_kind):
    from app.dws_client import DwsUserProfile
    from app.meeting_alignment_models import MeetingAlignmentAuditResult, TranscriptLine

    class CapturingCodex(FakeMeetingCodex):
        def audit(self, *, prompt, run_id):
            self.audit_input = json.loads(prompt.split("## Read-only source and candidate\n", 1)[1])
            return MeetingAlignmentAuditResult(outcome="approve", summary="Supported", feedback=None)

    class Directory:
        def get_user_profile(self, user_id):
            assert user_id == "user-c"
            return DwsUserProfile(name="C", user_id="user-c", open_dingtalk_id="open-c")

        def list_group_member_open_dingtalk_ids(self, group):
            assert summary_kind == "group"
            return {"open-a"}

    paragraph = "C owns the device account maintenance."
    meeting = source().model_copy(update={"transcript": [TranscriptLine(speaker_name="Alex", text=paragraph)]})
    payload = valid_send_decision()
    if summary_kind == "direct":
        payload["target"] = {"kind": "direct", "direct_user_id": "alex", "title": "Alex", "conversation_id": "", "candidates": []}
    payload["ordinary_follow_up_messages"] = [{
        "target": {"kind": "direct", "conversation_id": "", "direct_user_id": "user-c", "title": "Former display name", "candidates": []},
        "message": "Please take over device account maintenance.", "assignment_paragraphs": [1],
    }]
    codex = CapturingCodex(payload)
    agent = MeetingAlignmentAgent(codex)
    decision = agent.decide(meeting, assignee_directory=Directory())
    agent.audit(meeting, decision, run_id=1)
    expected = {
        "user_id": "user-c", "open_dingtalk_id": "open-c", "directory_name": "C",
        "summary_target_kind": summary_kind,
    }
    if summary_kind == "group":
        expected.update(group_conversation_id=decision.target.conversation_id, group_roster_complete=True, group_member=False)
    assert codex.audit_input["verified_ordinary_assignees"] == [expected]
    assert "similar_sessions" not in codex.audit_input
    assert codex.audit_input["meeting_source"]["transcript"][0]["paragraph"] == 1
    followup = codex.audit_input["candidate"]["ordinary_follow_up_messages"][0]
    assert followup["assignment_evidence"] == paragraph
    assert followup["assignment_paragraphs"] == [1]
    assert followup["target"]["title"] == "C"
    agent.audit(meeting, decision.model_copy(update={"final_message": "Changed"}), run_id=2)
    assert "verified_ordinary_assignees" not in codex.audit_input


def test_sensitive_private_summary_can_address_source_identified_principal():
    payload = summary_payload()
    payload['sensitive_private_message'] = {
        'target': {'kind': 'direct', 'conversation_id': '', 'direct_user_id': 'derek',
                   'title': 'Derek', 'candidates': []},
        'message': 'Restricted conclusions discussed with Derek.',
        'reason': 'Separate from the ordinary business group.',
        'recipient_evidence': ['Derek participated in this sensitive discussion and owns its follow-up.'],
    }
    decision = MeetingAlignmentAgent(FakeMeetingCodex(payload)).decide(source())
    assert decision.sensitive_private_messages[0].target.direct_user_id == 'derek'


def test_sensitive_private_is_required_in_planner_and_audit_instead_of_omission():
    decision = MeetingAlignmentDecision.model_validate(valid_send_decision())
    routed = FakeRoutedMeetingExecution(_audit_result_json())
    planner = build_meeting_alignment_prompt(source(), work_profile='', work_profile_source='test')
    MeetingAlignmentAgent(MeetingAlignmentCodexRunner(routed_execution=routed)).audit(source(), decision, run_id=9)
    for prompt in (planner, routed.calls[0]['prompt']):
        assert 'Do not omit sensitive conclusions or actions' in prompt
        assert 'The principal may be the explicitly selected sensitive recipient' in prompt
        assert 'return the candidate for a separate private summary' in prompt
        assert 'approve only when the gap is explicitly recorded' not in prompt


def test_direct_summary_gives_model_a_correction_when_assignee_identity_is_unverified():
    ordinary_summary = "Alex will coordinate the device maintenance assigned to Casey."
    payload = {
        **valid_send_decision(),
        "target": {"kind": "direct", "conversation_id": "", "direct_user_id": "alex",
                   "title": "Alex", "candidates": []},
        "final_message": ordinary_summary,
        "audit_summary": "Alex owns coordination and is the verified attendee.",
    }
    unsupported = {
        "target": {"kind": "direct", "conversation_id": "", "direct_user_id": "casey",
                   "title": "Casey", "candidates": []},
        "message": "Please handle device maintenance.",
        "assignment_evidence": "Casey will handle device maintenance.",
    }

    class CorrectingModel:
        def __init__(self):
            self.prompts = []

        def decide(self, *, prompt):
            self.prompts.append(prompt)
            followups = [unsupported] if len(self.prompts) == 1 else []
            return MeetingAlignmentDecision.model_validate(
                {**payload, "ordinary_follow_up_messages": followups}
            )

    model = CorrectingModel()
    decision = MeetingAlignmentAgent(model).decide(source())
    planning, correction = model.prompts
    assert decision.target.direct_user_id == "alex"
    assert decision.final_message == ordinary_summary
    assert decision.ordinary_follow_up_messages == []
    assert "若没有合适业务群且总结单聊发给已核验参会人" in planning
    assert "ordinary_follow_up_messages[0].target" in correction
    assert "通讯录唯一匹配" in correction.split("上一次输出：", 1)[0]


@pytest.mark.parametrize("member", [True, False, None])
def test_native_todo_for_assigned_non_attendee_uses_directory_and_original_paragraph(member):
    from app.dws_client import DwsUserProfile
    from app.meeting_alignment_models import TranscriptLine

    class Directory:
        def get_user_profile(self, user_id):
            assert user_id == "casey"
            return DwsUserProfile(name="Casey", user_id="casey", open_dingtalk_id="open-casey")

        def list_group_member_open_dingtalk_ids(self, group):
            assert group == payload["target"]["conversation_id"]
            if member is None:
                return set()
            return {"open-casey"} if member else {"open-alex"}

    paragraph = "Casey will check the device by Monday."
    meeting = source().model_copy(update={
        "transcript": [TranscriptLine(speaker_name="Alex", text=paragraph)],
    })
    payload = valid_send_decision() | {"follow_up_todos": [{
        "kind": "delivery", "executor_user_id": "casey", "title": "Check the device by Monday",
        "assignment_paragraphs": [1], "source_excerpt": "A planner-provided paraphrase",
    }]}
    agent = MeetingAlignmentAgent(FakeMeetingCodex(payload))
    decision = agent.decide(meeting, assignee_directory=Directory())
    routed = FakeRoutedMeetingExecution(_audit_result_json())
    agent.codex = MeetingAlignmentCodexRunner(routed_execution=routed)
    agent.audit(meeting, decision, run_id=9)

    todo, = decision.follow_up_todos
    assert todo.executor_user_id == "casey"
    assert todo.executor_name == "Casey"
    assert todo.executor_open_dingtalk_id == "open-casey"
    assert todo.source_excerpt == paragraph
    assert decision.ordinary_follow_up_messages == []
    audit_input = json.loads(routed.calls[0]["prompt"].split("## Read-only source and candidate\n", 1)[1])
    assert audit_input["candidate"]["follow_up_todos"] == [todo.model_dump()]

    [person] = audit_input["verified_ordinary_assignees"]
    assert person["user_id"] == "casey"
    assert person["directory_name"] == "Casey"
    assert person["open_dingtalk_id"] == "open-casey"
    assert person["group_roster_complete"] is (member is not None)
    assert person.get("group_member") is member
    agent.audit(meeting, decision.model_copy(update={"final_message": "Changed"}), run_id=10)
    changed = json.loads(routed.calls[-1]["prompt"].split("## Read-only source and candidate\n", 1)[1])
    assert "verified_ordinary_assignees" not in changed


def test_principal_followup_validation_names_the_action_and_overrides_conflicting_audit():
    class CorrectionCodex(FakeMeetingCodex):
        def __init__(self):
            self.prompts = []

        def decide(self, *, prompt):
            self.prompts.append(prompt)
            payload = valid_send_decision()
            if len(self.prompts) == 1:
                payload["ordinary_follow_up_messages"] = [{
                    "target": {"kind": "direct", "conversation_id": "", "direct_user_id": "derek",
                               "title": "Derek", "candidates": []},
                    "message": "Please check the device.", "assignment_evidence": "Avery will contact Derek.",
                }]
            return MeetingAlignmentDecision.model_validate(payload)

    codex = CorrectionCodex()
    decision = MeetingAlignmentAgent(codex).decide(source())
    assert not decision.ordinary_follow_up_messages
    assert "普通跟进不能私发给当前用户" in codex.prompts[0]
    correction = codex.prompts[1]
    assert "ordinary_follow_up_messages[0].target" in correction
    assert "保留会议原文指定的直接联系责任" in correction
    assert "校验约束优先于与它冲突的历史审核意见" in correction


def test_planner_passes_stable_mention_identity_with_complete_transcript_to_audit():
    from app.dws_client import DwsUserProfile
    from app.meeting_alignment_models import MeetingAlignmentAuditResult, TranscriptLine

    class CapturingCodex(FakeMeetingCodex):
        def audit(self, *, prompt, run_id):
            self.audit_input = json.loads(prompt.split("## Read-only source and candidate\n", 1)[1])
            return MeetingAlignmentAuditResult(outcome="approve", summary="Supported", feedback=None)

    class Directory:
        def get_user_profile(self, user_id):
            assert user_id == "casey-2"
            return DwsUserProfile(name="Casey Xu", user_id=user_id, open_dingtalk_id="open-casey")

    payload = valid_send_decision()
    payload.pop("mention_names", None)
    payload["final_message"] = "Please have <@casey-2> demo the integration. Avery will attend."
    paragraph = "Can we have C. Xu demo the integration for the next review? Yes, let's do that."
    meeting = source().model_copy(update={"transcript": [TranscriptLine(speaker_name="Alex", text=paragraph)]})
    codex = CapturingCodex(payload)
    agent = MeetingAlignmentAgent(codex)
    decision = agent.decide(meeting, assignee_directory=Directory())

    agent.audit(meeting, decision, run_id=1)

    assert codex.audit_input["meeting_source"]["transcript"][0]["text"] == paragraph
    assert codex.audit_input["candidate"]["mention_targets"] == [
        {"name": "Casey Xu", "user_id": "casey-2", "open_dingtalk_id": "open-casey"}
    ]
    assert decision.mention_names == []
    assert decision.follow_up_todos == []


def test_planner_and_audit_resolve_low_risk_spoken_alias_without_duplicate_assignment():
    routed = FakeRoutedMeetingExecution(_audit_result_json())
    meeting = source()
    decision = MeetingAlignmentDecision.model_validate(valid_send_decision())
    MeetingAlignmentAgent(MeetingAlignmentCodexRunner(routed_execution=routed)).audit(
        meeting, decision, run_id=9,
    )
    for prompt in (build_meeting_alignment_prompt(meeting, work_profile="", work_profile_source="test"),
                   routed.calls[0]["prompt"]):
        assert "会议原文就是分工依据" in prompt
        assert "不要求其他系统重复记录这次指派" in prompt
        assert "多个合理人选" in prompt
        assert "仅凭同音" in prompt
        assert "新任务无需已有同类履历" in prompt
        assert "群内负责人也可有交付待办" in prompt
        assert "不扩大敏感私聊的收件范围" in prompt
        assert "不要求遍历无关群" in prompt
    assert "具体冲突或会改变决定的缺口" in routed.calls[0]["prompt"]

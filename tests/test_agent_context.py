import json
from dataclasses import replace

import pytest

from app.agent_context import (
    AgentContextMessage,
    AgentTaskContext,
    AuditTurnContext,
    ManualRerunInstruction,
    MaterialReference,
    PriorReceipt,
    _AUDIT_AGENT_RULES,
    _CONSUMER_AGENT_RULES,
    email_attachment_metadata_materials,
)
from app.email_classifier_contracts import EmailAttachmentMetadata
from app.agent_contracts import ConsumerAgentResult, ConsumerProposal
from app.feedback_spike import prepare_outgoing_reply_text
from app.consumer_agent import (
    audit_developer_instructions,
    consumer_developer_instructions,
    AUDIT_DYNAMIC_SKILL_BODY,
    CONSUMER_DYNAMIC_SKILL_BODY,
)
from app.developer_prompt import (
    SEED_DEVELOPER_PROMPT_TEMPLATE,
    DeveloperPromptTemplateError,
)
from tests.prompt_structure import validate_prompt_structure


def _has_json_field(rendered, key, expected):
    decoder = json.JSONDecoder()
    for index, char in enumerate(rendered):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(rendered[index:])
        except json.JSONDecodeError:
            continue
        if (isinstance(value, dict) and key in value
                and type(value[key]) is type(expected) and value[key] == expected):
            return True
    return False


def _candidate(proposal: ConsumerProposal) -> ConsumerAgentResult:
    return ConsumerAgentResult.model_validate({
        "outcome": "proposal",
        "summary": "Prepared a complete candidate.",
        "proposal": proposal.model_dump(mode="json"),
        "decision_options": [],
        "error": {"code": "", "retryable": False, "authorization_required": False},
        "risk": "low",
        "confidence": 1.0,
        "rule_coverage": 1.0,
        "information_completeness": 1.0,
    })


def test_role_boundary_invariant_is_complete_across_all_core_prompts():
    assert "Consumer Agent A forms the candidate; Audit Agent B reviews it" in _CONSUMER_AGENT_RULES
    assert "Audit reads and judges it without executing actions" in _AUDIT_AGENT_RULES
    assert "Verify provider identity from current source facts" in _AUDIT_AGENT_RULES
    assert "Review complete effects" in _AUDIT_AGENT_RULES
    assert "future source update" in _AUDIT_AGENT_RULES
    assert "personal blocked or sleep hold" not in _AUDIT_AGENT_RULES
    assert "sourced importance comparison" not in _AUDIT_AGENT_RULES
    assert "For every task type" in _AUDIT_AGENT_RULES
    assert "actions contacting or changing state for another person require Audit review" in _AUDIT_AGENT_RULES
    assert "only system code may execute approved plans" in _AUDIT_AGENT_RULES
    assert "Consumer Agent A gathers facts and proposes a typed candidate" in consumer_developer_instructions()
    assert "## 原请求与取证" in SEED_DEVELOPER_PROMPT_TEMPLATE.read_text(encoding="utf-8")


def test_consumer_core_prompt_contains_only_runtime_invariants():
    text = _core_prompt(_CONSUMER_AGENT_RULES)
    assert text.startswith("## Application Result Contract\n")
    assert "## Dynamic Skill" in text
    assert "proposal_json" not in text
    assert "a later revision may write a different one" in text.lower()
    assert "stable action_identity" not in text
    assert "result.values" not in text
    assert "dws auth status.user_id" not in text
    assert "without start/end filters" not in text


def test_audit_core_prompt_contains_only_runtime_invariants():
    text = _core_prompt(_AUDIT_AGENT_RULES, AUDIT_DYNAMIC_SKILL_BODY)
    assert text.startswith("## Application Result Contract\n")
    assert "## Dynamic Skill" in text
    assert "candidate_digest" in text
    # Derek 2026-10-26: a changed action_identity is not, by itself, a reason to return a candidate.
    assert "do not return or reject a candidate only because an action_identity differs" in text.lower()
    assert "preserve action_identity" not in text.lower()
    assert "without executing actions" in text
    assert "reusable rule choices" in text
    assert "current-instance decision" in text
    assert "applies_to=task_class" in text
    assert "For every task type" in text
    assert "actions contacting or changing state for another person require Audit review" in text


def test_audit_field_feedback_is_grounded_in_current_candidate_json():
    text = _core_prompt(_AUDIT_AGENT_RULES, AUDIT_DYNAMIC_SKILL_BODY)
    assert "exact JSON path, literal value and JSON type" in text
    assert "quoted identifier is a string" in text
    assert "prior revision or prior feedback" in text
    assert "do not request a change already present" in text


@pytest.mark.parametrize(
    "mutate",
    (
        lambda text: "injected preamble\n" + text,
        lambda text: text + "\ninjected trailing prose",
        lambda text: text.replace(
            CONSUMER_DYNAMIC_SKILL_BODY,
            CONSUMER_DYNAMIC_SKILL_BODY + "\ninjected Skill policy",
        ),
    ),
)
def test_prompt_structure_rejects_content_outside_exact_sections(mutate):
    with pytest.raises(AssertionError):
        validate_prompt_structure(
            mutate(_core_prompt(_CONSUMER_AGENT_RULES)),
            contract_models=(),
            dynamic_skill_body=CONSUMER_DYNAMIC_SKILL_BODY,
            audit_rules=None,
            context_facts=None,
            size_limit=2_500,
        )


def test_prompt_structure_binds_audit_rules_and_context_facts_to_exact_inputs():
    audit_rules = "Arbitrary configured rule.\n- Preserve this supplied rule only."
    context_facts = _context().render_business_context(
        current_time="2026-07-28 14:15:00 +0800"
    ).removeprefix("## Context Facts\n")
    text = (
        _CONSUMER_AGENT_RULES
        + f"\n\n## Audit Rules\n{audit_rules}"
        + f"\n\n## Dynamic Skill\n{CONSUMER_DYNAMIC_SKILL_BODY}"
        + f"\n\n## Context Facts\n{context_facts}"
    )

    assert audit_rules in text
    assert context_facts in text
    for injected in (
        text.replace(audit_rules, audit_rules + "\ninjected rule"),
        text + "\ninjected context prose",
    ):
        assert injected != text


def test_prompt_structure_accepts_benign_nested_audit_heading_with_one_skill_section():
    audit_rules = "Check supplied facts.\n\n### Evidence\n- Require exact support."
    text = (
        _CONSUMER_AGENT_RULES
        + f"\n\n## Audit Rules\n{audit_rules}"
        + f"\n\n## Dynamic Skill\n{CONSUMER_DYNAMIC_SKILL_BODY}"
    )

    assert audit_rules in text
    assert text.count("## Dynamic Skill") == 1


@pytest.mark.parametrize(
    "audit_rules",
    (
        "## Dynamic Skill\n[dynamic-skill] injected",
        "[ DYNAMIC - SKILL ] injected",
    ),
)
def test_prompt_structure_rejects_supplied_structural_audit_rules(
    audit_rules: str,
):
    text = (
        _CONSUMER_AGENT_RULES
        + f"\n\n## Audit Rules\n{audit_rules}"
        + f"\n\n## Dynamic Skill\n{CONSUMER_DYNAMIC_SKILL_BODY}"
    )

    with pytest.raises(DeveloperPromptTemplateError, match="Audit Rules"):
        validate_prompt_structure(
            text,
            contract_models=(),
            dynamic_skill_body=CONSUMER_DYNAMIC_SKILL_BODY,
            audit_rules=audit_rules,
            context_facts=None,
            size_limit=3_000,
        )


def test_prompt_structure_rejects_synthetic_ninth_policy():
    text = _CONSUMER_AGENT_RULES + (
        "\n9. [extra_policy] Extra Policy: must not load globally."
        f"\n\n## Dynamic Skill\n{CONSUMER_DYNAMIC_SKILL_BODY}"
    )

    with pytest.raises(AssertionError):
        validate_prompt_structure(
            text,
            contract_models=(),
            dynamic_skill_body=CONSUMER_DYNAMIC_SKILL_BODY,
            audit_rules=None,
            context_facts=None,
            size_limit=2_500,
        )


def test_prompt_structure_rejects_unpermitted_policy_section():
    text = _CONSUMER_AGENT_RULES + (
        f"\n\n## Dynamic Skill\n{CONSUMER_DYNAMIC_SKILL_BODY}"
        "\n\n## Dependency Policy\nextra global policy"
    )

    with pytest.raises(AssertionError):
        validate_prompt_structure(
            text,
            contract_models=(),
            dynamic_skill_body=CONSUMER_DYNAMIC_SKILL_BODY,
            audit_rules=None,
            context_facts=None,
            size_limit=2_500,
        )


@pytest.mark.parametrize(
    "extra_line",
    (
        "Policy nine: preserve an extra global rule.",
        "- Preserve an extra global rule.",
        "This prose does not belong in the invariant section.",
    ),
)
def test_prompt_structure_rejects_unnumbered_invariant_content(extra_line: str):
    text = _CONSUMER_AGENT_RULES.replace(
        "\n8. [dependency_auth]",
        f"\n{extra_line}\n8. [dependency_auth]",
    ) + f"\n\n## Dynamic Skill\n{CONSUMER_DYNAMIC_SKILL_BODY}"

    with pytest.raises(AssertionError):
        validate_prompt_structure(
            text,
            contract_models=(),
            dynamic_skill_body=CONSUMER_DYNAMIC_SKILL_BODY,
            audit_rules=None,
            context_facts=None,
            size_limit=2_500,
        )


def test_prompt_structure_rejects_blank_line_inside_invariants():
    text = _CONSUMER_AGENT_RULES.replace(
        "\n8. [dependency_auth]",
        "\n\n8. [dependency_auth]",
    ) + f"\n\n## Dynamic Skill\n{CONSUMER_DYNAMIC_SKILL_BODY}"

    with pytest.raises(AssertionError):
        validate_prompt_structure(
            text,
            contract_models=(),
            dynamic_skill_body=CONSUMER_DYNAMIC_SKILL_BODY,
            audit_rules=None,
            context_facts=None,
            size_limit=2_500,
        )


@pytest.mark.parametrize("boundary", ("leading", "trailing"))
def test_prompt_structure_rejects_boundary_blank_line_in_invariants(boundary: str):
    text = _core_prompt(_CONSUMER_AGENT_RULES)
    if boundary == "leading":
        text = text.replace("## Runtime Invariants\n1.", "## Runtime Invariants\n\n1.")
    else:
        text = text.replace("\n\n## Dynamic Skill", "\n\n\n## Dynamic Skill")

    with pytest.raises(AssertionError):
        validate_prompt_structure(
            text,
            contract_models=(),
            dynamic_skill_body=CONSUMER_DYNAMIC_SKILL_BODY,
            audit_rules=None,
            context_facts=None,
            size_limit=2_500,
        )


def _core_prompt(
    invariants: str,
    dynamic_skill_body: str = CONSUMER_DYNAMIC_SKILL_BODY,
) -> str:
    return invariants + f"\n\n## Dynamic Skill\n{dynamic_skill_body}"


def _context(
    *,
    materials: tuple[MaterialReference, ...] = (),
    trigger_text: str = "请审核这个材料",
) -> AgentTaskContext:
    return AgentTaskContext(
        task_id=7,
        channel="dingtalk",
        conversation_id="cid",
        conversation_title="产品群",
        single_chat=False,
        trigger_message_id="mid",
        trigger_sender="ET",
        trigger_text=trigger_text,
        trigger_create_time="2026-07-28 12:00:00",
        messages=(
            AgentContextMessage(
                message_id="earlier",
                sender="ET",
                text="预算已经确认。",
                create_time="2026-07-28 11:58:00",
            ),
        ),
        materials=materials,
        prior_receipts=(
            PriorReceipt(
                receipt_id="receipt-1",
                operation="comment",
                summary="评论已提交",
                completed=True,
            ),
        ),
    )


def test_context_carries_verified_agent_quote_as_structured_provenance():
    context = replace(_context(), trigger_quotes_agent_message=True)

    rendered = context.render_business_context()

    assert '"quoted_agent_authored_message":true' in rendered


def test_context_renders_reference_and_command_without_resolved_body():
    context = _context(
        materials=(
            MaterialReference(
                kind="dingtalk_doc",
                reference="https://alidocs.dingtalk.com/i/nodes/abc",
                source_message_id="mid",
                read_commands=(
                    "dws doc info --node https://alidocs.dingtalk.com/i/nodes/abc --format json",
                ),
            ),
        )
    )

    rendered = context.render()

    assert "dws doc info" in rendered
    assert "resolved_content" not in rendered
    assert "Trusted" not in rendered
    assert "Safe prior execution receipts" in rendered
    assert "评论已提交" in rendered


def test_context_renders_prior_human_answer_as_evidence_without_reauthorizing():
    context = AgentTaskContext(**{
        **_context().__dict__,
        "prior_human_decisions": ({
            "kind": "selection", "candidate_id": 14, "review_id": 25,
            "candidate_digest": "abc", "option_key": "stop",
            "selected_branch": {"terminal_outcome": "skipped", "reason": "Already resolved"},
            "invalidation_reason": "business_state_changed",
        },),
    })

    rendered = context.render()
    assert "Prior human answers and new facts" in rendered
    assert _has_json_field(rendered, 'option_key', 'stop')
    assert _has_json_field(rendered, 'invalidation_reason', 'business_state_changed')
    assert "historical evidence, not current execution authorization" in rendered


def test_context_renders_deterministic_business_state_change_as_new_fact():
    context = AgentTaskContext(**{
        **_context().__dict__,
        "business_state_changes": ({
            "source_candidate_id": 14,
            "code": "business_state_changed",
            "live_result_reference": {"evidence": ["oa:task:updated"]},
        },),
    })

    rendered = context.render()
    assert "Current deterministic business-state changes" in rendered
    assert _has_json_field(rendered, 'source_candidate_id', 14)
    assert '"oa:task:updated"' in rendered
    assert "new complete candidate" in rendered


def test_context_marks_trigger_as_authoritative_over_recent_context():
    rendered = _context(trigger_text="我今天需要休息一天").render()

    assert "Task trigger authority" in rendered
    assert _has_json_field(rendered, 'authoritative_message_id', 'mid')
    assert "this original request has already been resolved" in rendered
    assert _has_json_field(rendered, 'text', '我今天需要休息一天')
    assert _has_json_field(rendered, 'text', '预算已经确认。')


def test_email_attachment_materials_expose_metadata_without_read_capability():
    materials = email_attachment_metadata_materials(
        (
            EmailAttachmentMetadata(
                filename="invoice.pdf",
                mime_type="application/pdf",
                size_bytes=987,
                inline=False,
            ),
            EmailAttachmentMetadata(
                filename="logo.png",
                mime_type="image/png",
                size_bytes=123,
                inline=True,
            ),
        ),
        source_message_id="account:message-id:<message@example.com>",
    )

    assert len(materials) == 2
    assert all(material.kind == "attachment_metadata" for material in materials)
    assert all(material.read_commands == () for material in materials)
    decoded = [json.loads(material.reference) for material in materials]
    assert decoded == [
        {
            "filename": "invoice.pdf",
            "inline": False,
            "mime_type": "application/pdf",
            "size_bytes": 987,
        },
        {
            "filename": "logo.png",
            "inline": True,
            "mime_type": "image/png",
            "size_bytes": 123,
        },
    ]
    assert all("path" not in item and "content" not in item for item in decoded)


def test_context_renders_one_canonical_instant_for_naive_dingtalk_times():
    rendered = _context().render_business_context(
        current_time="2026-07-28T04:15:00-07:00"
    )

    assert "Canonical time facts" in rendered
    assert _has_json_field(rendered, 'assumed_timezone', 'Asia/Shanghai')
    assert _has_json_field(rendered, 'utc', '2026-07-28T04:00:00+00:00')
    assert "Compare only the UTC values" in rendered


def test_context_contains_runtime_invariants_without_business_rules():
    rendered = _context().render()

    assert "## Application Result Contract" not in rendered
    assert _CONSUMER_AGENT_RULES in consumer_developer_instructions()
    assert "do not invent a `--task-id` argument" not in rendered
    assert "internal_personnel" not in rendered
    assert "HR conversation may skip counterpart identity matching" not in rendered
    assert "For every current OA task" not in rendered
    assert "When a factual evidence gap prevents approval" not in rendered
    assert "same OA process as idempotency evidence" not in rendered
    assert "Credentials and runtime internals never enter external messages" not in rendered
    assert "confidence" not in rendered
    assert "trusted target" not in rendered.casefold()


def test_context_reuses_confirmed_facts_without_reasking():
    rendered = _context().render()

    assert "预算已经确认" in rendered


def test_context_gives_each_agent_turn_an_explicit_execution_time():
    context = _context(trigger_text="现在出发吃饭吗？")

    consumer = context.render(current_time="2026-07-28 14:15:00 +0800")
    audit = AuditTurnContext(
        task=context,
        proposal_revision=0,
        operation_id="op-time-sensitive",
        candidate=_candidate(ConsumerProposal.model_validate(
            {
                "objective": "Clarify whether the immediate plan is still active.",
                "actions": [
                    {
                        "description": "Ask whether to leave now.",
                        "action_identity": "clarify-departure-time",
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
                                "现在出发吗？",
                            ]
                        },
                    }
                ],
                "sourced_facts": [
                    {
                        "assertion": "The trigger proposed leaving now.",
                        "references": ["message:mid"],
                    }
                ],
                "authored_judgment": "Ask a timing clarification.",
            }
        )),
        candidate_digest="a" * 64,
        audit_rules="Reject stale time-sensitive actions.",
    ).render(current_time="2026-07-28 14:16:00 +0800")

    assert "Current turn execution time" in consumer
    assert "2026-07-28 14:15:00 +0800" in consumer
    assert "2026-07-28 14:16:00 +0800" in audit
    assert _has_json_field(audit, 'create_time', '2026-07-28 12:00:00')


def test_agent_rules_leave_time_sensitive_policy_to_business_skills():
    rendered = _context(trigger_text="现在出发吗？").render(
        current_time="2026-07-28 14:15:00 +0800"
    )

    assert "elapsed time" not in rendered
    assert "time-sensitive" not in rendered
    assert "Current turn execution time" in rendered


def test_context_renders_only_minimal_manual_review_instruction():
    original = _context()
    context = AgentTaskContext(
        **{
            **original.__dict__,
            "manual_rerun": ManualRerunInstruction(
                source_attempt_id=42,
                reviewer_feedback="需要先核对材料，再执行。",
                suggested_reply_text="请按材料中的最新数字回复。",
            ),
        }
    )

    rendered = context.render()
    manual_section = rendered.split("Manual rerun instruction", 1)[1]

    assert _has_json_field(manual_section, 'source_attempt_id', 42)
    assert "需要先核对材料，再执行。" in manual_section
    assert "请按材料中的最新数字回复。" in manual_section
    assert "trigger_sender_user_id" not in manual_section


def _oa_context(
    *,
    reference: str,
    read_commands: tuple[str, ...],
    trigger_text: str = "请审核这个审批",
) -> AgentTaskContext:
    return _context(
        trigger_text=trigger_text,
        materials=(
            MaterialReference(
                kind="dingtalk_oa",
                reference=reference,
                source_message_id="mid",
                read_commands=read_commands,
            ),
        )
    )


def _assert_no_service_oa_resolution_fields(rendered: str) -> None:
    for field in (
        "resolved_content",
        "trusted_target",
        "applicant_match",
        "title_match",
        "form_body",
        "target_user_id",
    ):
        assert field not in rendered


def test_oa_complete_form_fields_still_require_live_detail_read():
    context = _oa_context(
        reference="process_instance_id=pid-1; task_id=tid-1",
        read_commands=(
            "dws oa approval detail --instance-id pid-1 --format json",
            "dws oa approval tasks --instance-id pid-1 --format json",
        ),
        trigger_text="申请人 ET；金额 1000；理由 已完整填写；请审核",
    )

    rendered = context.render()

    assert "process_instance_id=pid-1" in rendered
    assert "task_id=tid-1" in rendered
    assert "dws oa approval detail" in rendered
    assert "dws oa approval tasks --instance-id pid-1 --format json" in rendered
    assert "Raw material references and exact read commands" in rendered
    normalized = " ".join(rendered.replace("`", "").split()).lower()
    assert "consumer should prefer declared agent_cli mcp read tools" in normalized
    assert "may use local dws commands through shell for source reads" in normalized
    assert "never use dws through shell to send dingtalk messages or email" in normalized
    assert "approve, reject, return, or comment on oa" in normalized
    assert "audit must use declared read tools only" in normalized
    assert "must not use shell or local dws commands" in normalized
    assert "never execute local dws commands through shell" not in normalized
    assert "do not select by applicant or title similarity" not in rendered
    _assert_no_service_oa_resolution_fields(rendered)


def test_oa_instance_id_only_still_requires_agent_live_detail_read():
    command = "dws oa approval detail --instance-id pid-only --format json"
    rendered = _oa_context(
        reference="process_instance_id=pid-only",
        read_commands=(command,),
    ).render()

    assert "process_instance_id=pid-only" in rendered
    assert command in rendered
    assert "Raw material references and exact read commands" in rendered
    assert "agent_cli.execute_reviewed_read" not in rendered
    assert "local CLI credential store" not in rendered
    assert "proposed_actions" not in rendered
    assert "execute the provided live DWS commands" not in rendered
    _assert_no_service_oa_resolution_fields(rendered)


def test_oa_ambiguity_policy_is_not_duplicated_in_agent_context():
    rendered = _oa_context(
        reference="pending OA candidates",
        read_commands=("dws oa approval tasks --instance-id pid-ambiguous --format json",),
    ).render()

    assert "multiple OA candidates remain" not in rendered
    assert "dws oa approval tasks --instance-id pid-ambiguous" in rendered
    _assert_no_service_oa_resolution_fields(rendered)


def test_oa_completion_policy_is_not_duplicated_in_agent_context():
    rendered = _oa_context(
        reference="process_instance_id=pid-completed",
        read_commands=(
            "dws oa approval detail --instance-id pid-completed --format json",
        ),
    ).render()

    assert "already completed" not in rendered
    assert "applicant notification is confirmed" not in rendered
    assert "propose only the missing notification" not in rendered
    _assert_no_service_oa_resolution_fields(rendered)


def test_oa_lets_live_api_enforce_task_ownership():
    rendered = _oa_context(
        reference="process_instance_id=pid-foreign; task_id=tid-foreign",
        read_commands=(
            "dws oa approval tasks --instance-id pid-foreign --format json",
        ),
    ).render()

    assert "Let the OA API enforce task ownership" not in rendered
    assert "belongs to another user" not in rendered
    _assert_no_service_oa_resolution_fields(rendered)


def test_context_does_not_embed_execution_request_workflow():
    rendered = _context().render()

    assert "execute the requested action" not in rendered
    assert "diagnosis-only" not in rendered
    assert "needs_human or failed" not in rendered


def test_context_does_not_embed_shared_infrastructure_policy():
    rendered = _context(trigger_text="一个用户反馈线上地址打不开，请修复").render()

    assert "Do not change shared deployment entry points" not in rendered
    assert "at least three independently confirmed affected cases" not in rendered
    assert "Repeated probes from one machine or network are one case" not in rendered


def test_context_does_not_embed_shared_infrastructure_authorization_policy():
    rendered = _context(trigger_text="请把生产域名切换到已确认的新域名").render()

    assert "explicit current authorization for that exact change" not in rendered


def test_context_forbids_agent_auth_commands():
    rendered = _context().render()

    assert "dws auth login" not in rendered
    assert "lark auth login" not in rendered
    assert "Never run login, reset, or logout" not in rendered


def test_consumer_context_reuses_supplied_facts_without_application_read_only_policy():
    rendered = _context().render()

    assert "Consumer Agent A" in _CONSUMER_AGENT_RULES
    assert "Consumer Agent A" not in rendered
    assert "Consumer Agent A" in consumer_developer_instructions()
    assert "read-only" not in rendered
    assert "A cannot write" not in rendered
    assert "Raw material references and exact read commands" in rendered
    assert "authoritative read path" not in rendered
    assert "Do not substitute a similar command" not in rendered


def test_consumer_context_leaves_evidence_gap_policy_to_business_skills():
    rendered = _context(trigger_text="这个候选人怎么样？").render()

    assert "send one concrete clarifying question" not in rendered
    assert "Do not return needs_human for missing evidence" not in rendered
    assert "irreducible personal or management decision" not in rendered


def test_oa_business_workflow_is_not_duplicated_in_agent_context():
    rendered = _oa_context(
        reference="process_instance_id=pid-1; task_id=tid-1",
        read_commands=(
            "dws oa approval detail --instance-id pid-1 --format json",
            "dws oa approval tasks --instance-id pid-1 --format json",
        ),
        trigger_text="请审批这个申请",
    ).render()

    assert "review each OA instance to a business outcome" not in rendered
    assert "propose the approval action" not in rendered
    assert "comment on that OA instance" not in rendered
    assert "notify the actual applicant" not in rendered


def test_single_chat_context_carries_type_without_embedding_target_policy():
    group_context = _context()
    rendered = AgentTaskContext(
        **{**group_context.__dict__, "single_chat": True}
    ).render()

    assert _has_json_field(rendered, 'single_chat', True)
    assert "For a single chat, address the verified participant directly" not in rendered
    assert "single-chat conversation ID" not in rendered


def test_audit_context_preserves_complete_proposal_and_raw_oa_commands():
    task = _oa_context(
        reference="process_instance_id=pid-1; task_id=tid-1",
        read_commands=(
            "dws oa approval detail --instance-id pid-1 --format json",
        ),
    )
    proposal = ConsumerProposal.model_validate(
        {
            "objective": "Review the live approval",
            "actions": [
                {
                    "description": "Comment on the approval",
                    "action_identity": "comment-on-approval",
                    "capability": "agent_cli.dws",
                    "operation": "oa approval comment",
                    "target": {"process_instance_id": "pid-1"},
                    "payload": {"remark": "请补充材料。"},
                }
            ],
            "sourced_facts": [
                {
                    "assertion": "The trigger asks for review.",
                    "references": ["message:mid"],
                }
            ],
            "authored_judgment": "Request the missing material.",
        }
    )

    rendered = AuditTurnContext(
        task=task,
        proposal_revision=2,
        operation_id="op-2",
        candidate=_candidate(proposal),
        candidate_digest="b" * 64,
        audit_rules="Only publish supported facts.",
    ).render()

    assert "Audit reads and judges it" in audit_developer_instructions("Only publish supported facts.")
    assert "Audit reads and judges it" not in rendered
    assert _has_json_field(rendered, 'proposal_revision', 2)
    assert _has_json_field(rendered, 'operation_id', 'op-2')
    assert "请补充材料。" in rendered
    assert "dws oa approval detail --instance-id pid-1 --format json" in rendered
    assert "Audit reads and judges it without executing actions" in audit_developer_instructions("Only publish supported facts.")
    assert _has_json_field(rendered, "candidate_digest", "b" * 64)
    assert "Candidate revision" in rendered
    assert "Service-recorded scheduled work receipts" not in rendered
    assert "report body" not in rendered
    assert "group-send candidate" not in rendered
    assert "OA factual gap" not in rendered
    assert "exact OA comment and applicant notification" not in rendered
    assert "Effective Audit Rules" not in rendered
    assert "Only publish supported facts." in rendered
    _assert_no_service_oa_resolution_fields(rendered)


def test_scheduled_audit_context_shows_empty_receipt_boundary():
    proposal = ConsumerProposal.model_validate({
        "objective": "Review report",
        "actions": [{
            "description": "Send report", "action_identity": "send-report",
            "capability": "dingtalk-chat", "operation": "send_message",
            "target": {"conversation_id": "cid"},
            "payload": {"text": "Report ready"},
        }],
        "sourced_facts": [], "authored_judgment": "Review report",
    })
    context = AuditTurnContext(
        task=replace(_context(), channel="scheduled"),
        proposal_revision=0, operation_id="scheduled-op",
        candidate=_candidate(proposal), candidate_digest="a" * 64,
        audit_rules="Review facts",
    )

    rendered = context.render()

    assert "Service-recorded scheduled work receipts" in rendered
    assert "[]" in rendered
    assert "completed Consumer runs in this task and execution generation" in rendered
    assert "exact completed Consumer parent run" not in rendered
    assert "an empty list means none was captured" in rendered


@pytest.mark.parametrize(("operation", "payload_field", "target"), [
    ("send_message", "text", {"conversation_id": "cid"}),
    ("reply_to_message", "content", {"conversation_id": "cid", "message_id": "msg"}),
])
def test_audit_gets_postfix_free_business_body_without_changing_bound_candidate(
    monkeypatch, operation, payload_field, target,
):
    feedback_base = "https://feedback.example.com"
    monkeypatch.setenv("CEO_FEEDBACK_SPIKE_VERCEL_BASE_URL", feedback_base)
    business_body = "合同金额仍需核对，不能把估算当作已确认事实。"
    prepared = prepare_outgoing_reply_text(
        reply_text=business_body,
        original_text="请确认合同金额",
        attempt_id=42,
        feedback_base_url=feedback_base,
        feedback_token="spike_1_abcd1234",
    )
    candidate = _candidate(ConsumerProposal.model_validate({
        "objective": "回复合同金额状态",
        "actions": [{
            "description": "向群里回复合同金额状态",
            "action_identity": "reply-contract-status",
            "capability": "dingtalk-chat",
            "operation": operation,
            "target": target,
            "payload": {payload_field: prepared.text},
        }],
        "sourced_facts": [],
        "authored_judgment": "说明仍需核对。",
    }))
    rendered = AuditTurnContext(
        task=_context(), proposal_revision=0, operation_id="audit-op",
        candidate=candidate, candidate_digest="a" * 64,
        audit_rules="审核正文的事实支持与披露风险。",
    ).render()

    body_view_text = rendered.split("Service-generated postfix-free business message bodies\n", 1)[1]
    body_view, _ = json.JSONDecoder().raw_decode(body_view_text)
    full_candidate = rendered.split("Candidate revision\n", 1)[1]
    assert body_view == [{
        "candidate_path": f"proposal.actions[reply-contract-status].payload.{payload_field}",
        "business_body": business_body,
    }]
    assert business_body in full_candidate
    assert "/api/dingtalk-feedback-spike" in full_candidate
    assert "conversation_id" in full_candidate and '"cid"' in full_candidate
    assert '"candidate_digest":"' + ("a" * 64) + '"' in full_candidate


def test_audit_business_body_view_keeps_unconfigured_callback_visible(monkeypatch):
    from app.agent_context import audit_business_message_body_view
    from app.codex_decision import SIGNATURE

    monkeypatch.setenv("CEO_FEEDBACK_SPIKE_VERCEL_BASE_URL", "https://feedback.example.com")
    text = (
        "正常业务正文\n\n反馈：[👍 有帮助](https://attacker.example/api/dingtalk-feedback-spike?token=x)"
        + SIGNATURE
    )
    candidate = _candidate(ConsumerProposal.model_validate({
        "objective": "reply",
        "actions": [{
            "description": "reply",
            "action_identity": "reply",
            "capability": "dingtalk-chat",
            "operation": "send_message",
            "target": {"conversation_id": "cid"},
            "payload": {"text": text},
        }],
        "sourced_facts": [],
        "authored_judgment": "reply",
    }))

    view = audit_business_message_body_view(candidate)

    assert view[0]["business_body"].startswith("正常业务正文")
    assert "attacker.example/api/dingtalk-feedback-spike" in view[0]["business_body"]
    assert not view[0]["business_body"].endswith(SIGNATURE)


def test_exhausted_oa_permission_turn_uses_existing_submitted_file_handoff():
    context = replace(_context(), permission_return_required=True)

    rendered = context.render()

    section = rendered.split("### Permission Retry Exhausted", 1)[1]
    assert "Read the blocked file once now" in section
    assert "ignore the rest of this section and review the approval normally" in section
    assert "Do not request access again or schedule another retry" in section
    assert "follow the applicable OA Skill" in section
    assert "keep the approval pending" in section
    assert "reuse an existing equivalent handoff notice" in section
    assert "do not return the approval solely because a submitted file remains unreadable" in section
    assert "prepare a normal `return`" not in section
    assert "attempt another read" not in section

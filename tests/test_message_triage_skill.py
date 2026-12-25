from pathlib import Path

from app.consumer_agent import (
    AUDIT_DYNAMIC_SKILL_BODY,
    CONSUMER_DYNAMIC_SKILL_BODY,
    audit_developer_instructions,
    consumer_developer_instructions,
)

import pytest

from app.business_skills import bundled_business_skills_root

SKILLS_ROOT = bundled_business_skills_root()


ROOT = Path(__file__).resolve().parents[1]
SKILL_PATH = SKILLS_ROOT / "ceo-message-triage" / "SKILL.md"


def _skill_text() -> str:
    return SKILL_PATH.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("case", "handling"),
    [
        (
            "direct_decision_request",
            "Use canonical `proposal` with a grounded response or authorized action.",
        ),
        (
            "acknowledgment_without_responsibility_change",
            "Use canonical `proposal` only for a useful reaction action; otherwise use canonical `no_action`.",
        ),
        (
            "broadcast_without_principal_action",
            "Use canonical `no_action`.",
        ),
        (
            "direct_agent_mention",
            "Apply the same responsibility test as a direct principal mention.",
        ),
        (
            "participant_can_supply_missing_fact",
            "Use canonical `proposal` with one concrete clarification action.",
        ),
        (
            "newer_context_completed_matter",
            "Use canonical `no_action`.",
        ),
        (
            "oa_change_already_submitted",
            "Read the live OA process and compare its latest form with the announced change; do not request a duplicate submission, and identify only a concrete mismatch that remains.",
        ),
    ],
)
def test_message_triage_skill_defines_behavior_case(case: str, handling: str):
    assert f"- `{case}`: {handling}" in _skill_text()


def test_message_triage_skill_uses_only_canonical_consumer_outcomes():
    text = _skill_text()

    assert "`reaction_or_no_action`" not in text
    assert "`clarification_proposal`" not in text
    assert "A reaction or clarification is an action inside a canonical `proposal`" in text
    assert "never a workflow-specific outcome" in text


def test_message_triage_skill_defines_complete_judgment_workflow():
    text = _skill_text()

    for required in (
        "Load `dingtalk-chat` before reading conversation context",
        "direct mention of the configured agent identity",
        "same as a direct mention of the principal",
        "requires a decision, commitment, explanation, correction, or next step",
        "does not change responsibility, delivery, timing, permission, cost, or approval",
        "reaction action in a canonical `proposal` only when it adds useful acknowledgment",
        "A broadcast mention alone does not create principal responsibility",
        "one concrete factual question to that participant in a canonical `proposal`",
        "not an A/B selection and not `needs_human`",
        "newer context shows completion, supersession, or a sufficient response",
        "Do not invent recipients, accounts, identifiers, responsibilities, or targets",
        "Do not create a follow-up that the message did not request",
    ):
        assert required in text


def test_message_triage_skill_verifies_external_target_before_asking_for_disambiguation():
    text = _skill_text()

    for required in (
        "identifying or verifying an external object, fact, or target",
        "available read-only capabilities and current context",
        "exactly one match",
        "Only after that search remains ambiguous or empty",
        "never guess the target",
    ):
        assert required in text


def test_unavailable_contextual_remediation_does_not_fail_an_answerable_original_request():
    text = (ROOT / "ci/shared-skills/ceo-message-triage/SKILL.md").read_text(
        encoding="utf-8"
    )

    for required in (
        "A later troubleshooting suggestion is context for the triggering request, not a replacement for it",
        "If you cannot perform a suggested remediation, still answer the original inquiry",
        "state only the verified observation",
        "explain the specific limitation",
        "ask for the next fact or action needed to continue",
        "Do not return `failed` solely because an optional remediation step is unavailable",
    ):
        assert required in text


def test_message_triage_skill_reconciles_material_chat_updates_with_live_oa_state():
    text = _skill_text()

    for required in (
        "material change to a project or approval-backed request",
        "load `dingtalk-oa-approval` and the relevant business Skill",
        "read-only DWS OA detail and operation records",
        "compare the announced change with the newest submitted form",
        "does not prove the process is cancelled; verify its live status",
        "If a matching new submission already exists, do not ask for another submission",
        "Identify the exact mismatch in the live form",
        "Keep chat acknowledgment separate from the OA decision",
    ):
        assert required in text



def test_oa_reminder_matches_the_specific_submission_before_reporting_status():
    text = _skill_text()

    assert "including a reminder to act" in text
    assert "check the current OA pending list" in text
    assert "An older completed application with a matching title does not establish the current status" in text
    assert "If you cannot identify the specific submission" in text


def test_canonical_prompt_delegates_message_triage_judgment_to_skill():
    text = consumer_developer_instructions(runtime_context="", work_profile="")

    assert "单聊里如果对方只是表示感谢、确认收到、认可或客气收口" not in text
    assert "群聊里的 @所有人、全员通知、流程提醒" not in text
    assert "有些消息不需要正式文字回复，但适合轻量表达态度" not in text
    assert CONSUMER_DYNAMIC_SKILL_BODY in text
    assert AUDIT_DYNAMIC_SKILL_BODY in audit_developer_instructions("audit only", runtime_context="", work_profile="")
    assert "independently selects and applies every applicable" in text
    assert "independently selects and reads every applicable" not in text
    assert "2. [output_contracts] Output Contracts:" in text


def test_message_triage_skill_has_no_command_catalog_or_python_router():
    text = _skill_text()

    for forbidden in (
        "dws chat message send",
        "dws chat message list",
        "--group",
        "--user",
        "re.compile",
        "sender_name ==",
    ):
        assert forbidden not in text

    assert "An `@all` broadcast with no principal action" in text
    assert "Reuse confirmed facts" in text


def test_message_triage_skill_does_not_treat_receipt_as_substantive_completion():
    text = _skill_text()

    for required in (
        "smallest response that genuinely satisfies the message",
        "incoming acknowledgment",
        "outgoing receipt confirmation",
        "current work profile",
        "substantive material",
    ):
        assert required in text

    for forbidden in (
        "financial material",
        "three questions",
        "minimum reply length",
        "re.compile",
    ):
        assert forbidden not in text


def test_authentication_requests_are_handed_off_without_a_chat_reply():
    text = (ROOT / "ci/shared-skills/ceo-message-triage/SKILL.md").read_text(encoding="utf-8")
    assert "`handoff_authentication`" in text
    assert "Do not send a refusal, acknowledgment, reaction, or follow-up" in text
    assert "a message that merely mentions verification codes" in text
    assert "A reply already sent for the original message remains historical" in text
    assert "Audit must return any outbound proposal for this authentication request" in text


def test_low_risk_capability_gap_stays_agent_owned():
    text = Path("ci/shared-skills/ceo-message-triage/SKILL.md").read_text()
    assert "do not use `handoff_principal`" in text
    assert "missing connector operation is a runtime capability gap" in text

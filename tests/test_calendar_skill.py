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
SKILL_PATH = SKILLS_ROOT / "ceo-calendar-invite" / "SKILL.md"


def _skill_text() -> str:
    return SKILL_PATH.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("case", "decision", "clarification"),
    [
        ("clear_value", "accept", "no"),
        ("worth_holding_but_uncertain", "tentative", "no"),
        ("self_organized_conflict", "report_conflict", "no"),
        ("no_principal_input_needed", "decline", "no"),
        ("recurring_customer_over_owned_weekly", "accept", "no"),
        ("internal_standup_against_customer", "decline", "no"),
        ("decision_from_context", "accept", "no"),
        ("optional_with_followup", "decline", "no"),
        ("broadcast_without_input", "decline", "no"),
        ("missing_attendance_value", "clarify_inviter", "yes"),
        ("missing_description_but_clear_title", "accept", "no"),
        ("value_clear_from_title", "accept", "no"),
        ("silent_meeting_with_material", "process_material_and_accept", "no"),
        ("silent_meeting_without_material", "clarify_exact_material", "yes"),
    ],
)
def test_calendar_skill_defines_behavior_case(
    case: str,
    decision: str,
    clarification: str,
):
    row = f"| `{case}` | `{decision}` | `{clarification}` |"

    assert row in _skill_text()


def test_title_established_value_needs_a_concrete_topic_not_a_project_name():
    text = _skill_text()

    assert "states a one-to-one conversation with a colleague" in text
    assert "names a concrete topic to discuss or decide" in text
    assert "only names a project or a progress follow-up" in text
    assert "remains the Agent's judgment from the live event" in text


def test_calendar_skill_defines_complete_read_and_decision_workflow():
    text = _skill_text()

    for required in (
        "Load `dingtalk-calendar` before every calendar read or write",
        "Load `dingtalk-chat` before a chat fallback",
        "title, time, organizer, attendees, description, comments, linked materials",
        "the principal's current response state",
        "conflicting accepted events",
        "A personal `Blocked` or sleep hold is a hard boundary",
        "If the available facts cannot establish which meeting is more important",
        "A missing description alone is not a reason to clarify",
        "customer, product, personnel, or cross-team",
        "ask the verified inviter one concrete factual question",
        "prefer a calendar comment when the installed capability supports it",
        "A resolvable factual question is a Consumer proposal, never `needs_human`",
        "read and process every linked material",
        "ask for that exact material",
        "rereads the live event state",
        "already-applied exact response",
        "already-sent exact clarification",
        "A clarification sent before the invitation's latest update is stale",
        "accept_already_confirmed",
        "Reuse confirmed facts",
    ):
        assert required in text


def test_developer_prompts_delegate_calendar_policy_to_business_skills():
    text = consumer_developer_instructions(runtime_context="", work_profile="")

    assert "<var: calendar_rules_path>" not in text
    assert CONSUMER_DYNAMIC_SKILL_BODY in text
    assert AUDIT_DYNAMIC_SKILL_BODY in audit_developer_instructions("audit only", runtime_context="", work_profile="")
    assert "agent_cli.read_skill" not in text
    assert "最具体适用的业务 Skill" not in text
    assert "## Pydantic Wire Contract" in text
    assert "2. [output_contracts] Output Contracts:" in text
    assert "user_response.mode 必须是" not in text


def test_runtime_developer_prompt_is_ignored_deployment_state():
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")

    # Task 10 deploys and reads back this installation-local copy explicitly.
    # Code tests cover only the canonical seed and never assume prompt equality.
    assert "data/prompts/" in gitignore


def test_calendar_e2e_does_not_import_the_unit_worker_harness():
    e2e = (
        ROOT / "tests" / "e2e" / "test_consumer_audit_live.py"
    ).read_text(encoding="utf-8")

    assert "tests.test_agent_runtime_worker" not in e2e

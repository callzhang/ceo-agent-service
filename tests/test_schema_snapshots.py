"""Every committed schema in app/schemas is pinned to the model it describes.

A schema file is data: it is live the moment it is saved. A Pydantic model is
code: it is live only after a restart. Wherever the two are compared at run
time, editing both in one commit takes the service down until someone restarts
it, which is how ~77 reply tasks were burned on 2026-09-10. So the comparison
belongs here, at commit time, and nowhere in the request path.

Pinning them also catches the quieter failure. For most of these files the
on-disk copy is what the agent is actually handed as its output contract, so a
file that has drifted from its model asks an agent for a shape the service will
not parse, or fails to ask for fields the service now expects.

Every file in app/schemas must appear in exactly one registry below, so a new
schema cannot be added without someone deciding which of the three it is.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest

SCHEMA_DIR = Path(__file__).resolve().parent.parent / "app" / "schemas"

# Snapshots that equal their model today. Keep them that way.
PINNED: dict[str, tuple[str, str]] = {
    "automatic_repair.diagnosis.v1.schema.json": ("app.automatic_repair_contracts", "RepairDiagnosis"),
    "automatic_repair.pr.v3.schema.json": ("app.automatic_repair_contracts", "PRRepairResult"),
    "automatic_repair.merge.v1.schema.json": ("app.automatic_repair_contracts", "RepairMergeResult"),
    "automatic_repair.user_feedback.v1.schema.json": (
        "app.automatic_repair_contracts", "FeedbackRepairDiagnosis",
    ),
    "audit_agent_result.schema.json": ("app.agent_contracts", "AuditAgentResult"),
    "consumer_agent_result.schema.json": ("app.consumer_agent", "ConsumerAgentResult"),
    "meeting_alignment_decision.schema.json": (
        "app.meeting_alignment_models",
        "MeetingAlignmentDecision",
    ),
}

# Snapshots that do NOT equal their model. Each of these files is read at run
# time and handed to an agent, so regenerating one changes what that agent is
# asked to produce; that call belongs to the module's owner, not to this test.
# Listing them keeps the debt visible and stops any of it growing silently.
KNOWN_DRIFT: dict[str, tuple[str, str, str]] = {
    "agent_envelope.schema.json": (
        "app.agent_envelope",
        "AgentEnvelope",
        "on-disk copy is stricter than the model: it requires `title` on the "
        "markdown reply action and seven fields on the reaction action where "
        "the model requires one",
    ),
    "codex_decision.schema.json": (
        "app.dingtalk_models",
        "CodexDecision",
        "drifted both ways: the file still requires eight fields the model has "
        "made optional, and never mentions system_actions, failure_code or "
        "external_dependency_failed, which the model now carries",
    ),
    "task_agent_decision.schema.json": (
        "app.task_models",
        "TaskAgentDecision",
        "the strict native-output snapshot also requires model-defaulted list fields; "
        "tests/test_work_tracking_skill.py compares it with task_agent_output_schema()",
    ),
    "repository_upgrade_suggestion.schema.json": (
        "app.repository_upgrade_agent",
        "PreservationSuggestion",
        "same fields, types and constraints; differs only in the per-property "
        "and top-level `title` strings pydantic v2 emits",
    ),
    "wechat_memory_write_result.schema.json": (
        "app.codex_memory_write",
        "MemoryWriteTypedResult",
        "same fields, types and constraints; differs only in the per-property "
        "and top-level `title` strings pydantic v2 emits",
    ),
    "meeting_alignment_audit.schema.json": (
        "app.meeting_alignment_models",
        "MeetingAlignmentAuditResult",
        "provider snapshot inlines MeetingAlignmentAuditFeedback and removes "
        "Pydantic titles and descriptions while preserving its strict fields",
    ),
}

# Composite envelopes with no single root model to compare in PINNED.
# Any component snapshot checks belong with the owning module's tests.
NO_SINGLE_MODEL: dict[str, str] = {
    "audit_agent_native_output.schema.json": (
        "Codex structural projection generated from AuditAgentWireResult; "
        "tests/test_native_audit_output.py pins the projected contract"
    ),
    "consumer_general_agent_native_output.schema.json": (
        "Codex structural projection of the purpose-specific Consumer wire model; "
        "tests/test_native_consumer_output.py pins the projected contract"
    ),
    "consumer_oa_agent_native_output.schema.json": (
        "Codex structural projection of the OA Consumer wire model; "
        "tests/test_native_consumer_output.py pins its purpose-specific actions"
    ),
    "okr_review.schema.json": (
        "agent_envelope snapshot with app.okr_models.OkrReviewPayload as the strict "
        "domain_payload; tests/test_okr_output_schema.py pins both parts"
    ),
    "repository_release_summary.schema.json": (
        "manual one-field output contract for ReleaseSummaryAgent; "
        "app.repository_release_notes._summary enforces the same 1..500 characters"
    ),
    "wechat_memory_candidates.schema.json": (
        "envelope around a list of app.wechat.memory_import.ExtractedMemoryCandidate"
    ),
    "wechat_memory_dedupe.schema.json": (
        "envelope around a list of app.wechat.memory_import.DurableMemoryMatch"
    ),

}


def _model_schema(module_name: str, class_name: str) -> dict:
    return getattr(importlib.import_module(module_name), class_name).model_json_schema()


def _snapshot(file_name: str) -> dict:
    loaded = json.loads((SCHEMA_DIR / file_name).read_text(encoding="utf-8"))
    # A committed snapshot may declare its JSON Schema dialect; the model never
    # emits that key, and it says nothing about the shape being described.
    return {key: value for key, value in loaded.items() if key != "$schema"}


def test_every_schema_file_is_accounted_for() -> None:
    on_disk = {path.name for path in SCHEMA_DIR.glob("*.json")}
    registered = set(PINNED) | set(KNOWN_DRIFT) | set(NO_SINGLE_MODEL)
    assert on_disk == registered, (
        "every file in app/schemas must be registered in exactly one of "
        "PINNED, KNOWN_DRIFT or NO_SINGLE_MODEL; unregistered: "
        f"{sorted(on_disk - registered)}, registered but missing: "
        f"{sorted(registered - on_disk)}"
    )


def test_registries_do_not_overlap() -> None:
    assert not set(PINNED) & set(KNOWN_DRIFT)
    assert not set(PINNED) & set(NO_SINGLE_MODEL)
    assert not set(KNOWN_DRIFT) & set(NO_SINGLE_MODEL)


@pytest.mark.parametrize("file_name", sorted(PINNED))
def test_pinned_snapshot_equals_its_model(file_name: str) -> None:
    module_name, class_name = PINNED[file_name]
    assert _snapshot(file_name) == _model_schema(module_name, class_name), (
        f"app/schemas/{file_name} no longer matches "
        f"{module_name}.{class_name}. Regenerate the snapshot from the model in "
        "the same commit that changed the model, and restart the service once "
        "it lands."
    )


def test_meeting_planner_schema_declares_all_visible_object_fields_as_required() -> None:
    # The structured-output provider validates nested objects before loading a meeting.
    schema = _snapshot("meeting_alignment_decision.schema.json")
    for name, node in [("root", schema), *schema["$defs"].items()]:
        if node.get("type") == "object":
            assert set(node["required"]) == set(node["properties"]), name
            assert all("default" not in prop for prop in node["properties"].values()), name
    assert set(schema["$defs"]["MeetingCalendarReference"]["properties"]) == {"event_id"}
    assert set(schema["$defs"]["MeetingFollowUpTodo"]["properties"]) == {
        "kind", "title", "executor_user_id", "assignment_paragraphs", "due",
    }


def _refs_with_siblings(node: object, path: tuple[str, ...] = ()) -> list[str]:
    found: list[str] = []
    if isinstance(node, dict):
        if "$ref" in node and len(node) > 1:
            siblings = ", ".join(sorted(key for key in node if key != "$ref"))
            found.append(f"{'/'.join(path) or '(root)'} carries {siblings}")
        for key, value in node.items():
            found += _refs_with_siblings(value, path + (key,))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found += _refs_with_siblings(value, path + (str(index),))
    return found


@pytest.mark.parametrize(
    "file_name", sorted(set(PINNED) | set(KNOWN_DRIFT) | set(NO_SINGLE_MODEL))
)
def test_no_schema_puts_keywords_beside_a_ref(file_name: str) -> None:
    """OpenAI refuses the whole request for a `$ref` with a sibling keyword.

    The message is "$ref cannot have keywords {'description'}", and it is
    returned before the model sees any of the prompt, so every turn using that
    schema fails identically and no retry helps. A description on a field whose
    type is a single model is enough to cause it: that is what stopped every
    meeting alignment run on 2026-09-11. Put the guidance in the prompt's
    cross-field rules instead, where the model reads it anyway.
    """
    offenders = _refs_with_siblings(_snapshot(file_name))

    assert not offenders, f"app/schemas/{file_name}: " + "; ".join(offenders)


@pytest.mark.parametrize("file_name", sorted(KNOWN_DRIFT))
def test_known_drift_is_still_drift(file_name: str) -> None:
    """When someone repairs one of these, make them move it to PINNED.

    A debt list nobody maintains is worse than no list, because it reads as a
    statement about the code that has quietly stopped being true.
    """
    module_name, class_name, reason = KNOWN_DRIFT[file_name]
    assert _snapshot(file_name) != _model_schema(module_name, class_name), (
        f"app/schemas/{file_name} now matches {module_name}.{class_name} "
        f"({reason}). Move it from KNOWN_DRIFT to PINNED so it stays matched."
    )

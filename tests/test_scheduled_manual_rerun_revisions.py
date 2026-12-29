from __future__ import annotations

from dataclasses import replace
import json

import pytest

from app.agent_cron.context import ScheduledAgentContextBuilder
from app.agent_cron.context import ScheduledAgentContext
from app.audit_web import refresh_scheduled_rerun_skill_snapshot
from app.audit_web import handle_rerun_attempt_post
from app.store import AutoReplyStore, ManualRerunConflict
from tests.support.native_task_fields import set_native_task_fields
from tests.test_scheduled_agent_consumer import fixture as scheduled_fixture


def test_scheduled_manual_rerun_refreshes_only_the_selected_skill_snapshot(tmp_path):
    store, run, options = scheduled_fixture(tmp_path)
    builder = ScheduledAgentContextBuilder(options)
    original = builder.build(run, reply_task_id=417543)
    original_json = original.to_execution_json()
    current = store.get_scheduled_task(run.scheduled_task_id)
    assert current is not None
    old_ref = run.snapshot.skill_refs[0]
    revision = store.create_managed_skill_revision(
        old_ref.managed_skill_id,
        "---\nname: managed-check\ndescription: updated\nmetadata:\n  managed_by: ceo-agent-service\n---\n\nUPDATED MANAGED BODY\n",
        source="settings",
    )
    current_refs = (
        replace(old_ref, managed_revision_id=revision.id),
        *current.skill_refs[1:],
    )
    current = store.update_scheduled_task(
        current.id, expected_version=current.version, skill_refs=current_refs, now=run.scheduled_for
    )
    options.managed = revision

    refreshed_json = refresh_scheduled_rerun_skill_snapshot(
        original_json,
        store=store,
        skill_options=options,
        reply_task_id=417543,
    )
    refreshed = ScheduledAgentContext.from_execution_json(
        refreshed_json,
        reply_task_id=417543,
    )

    assert refreshed.context.trigger_raw_payload["scheduled_task_run_id"] == run.id
    assert refreshed.context.trigger_raw_payload["scheduled_for"] == run.scheduled_for.isoformat()
    assert refreshed.context.trigger_raw_payload["scheduled_task_version"] == run.snapshot.task_version
    assert refreshed.context.trigger_raw_payload["skills"][0]["revision_id"] == revision.id
    assert "UPDATED MANAGED BODY" in refreshed.skill_materials[0].content
    assert refreshed.route == original.route
    assert refreshed.context.trigger_text == original.context.trigger_text
    assert original.to_execution_json() == original_json


def test_dingtalk_producer_rerun_refreshes_only_the_frozen_skill_context(tmp_path):
    from types import SimpleNamespace
    from app.audit_web import refresh_dingtalk_producer_rerun_skills

    store, run, options = scheduled_fixture(tmp_path)
    producer = replace(run, snapshot=replace(run.snapshot, command="produce-once"),
                       dispatch_status="dispatched", execution_kind="service_command",
                       execution_id="produce-once")
    original = ScheduledAgentContextBuilder(options).build_consumer_context(producer)
    original_payload = {
        "open_message_id": "message-1",
        "raw_payload": {"scheduled_consumer": original.to_payload(), "other": "unchanged"},
    }
    original_json = json.dumps(original_payload)
    newer_revision = replace(options.managed, id=options.managed.id + 1, content="current triage rules")
    options.managed = newer_revision
    current_task = replace(
        store.get_scheduled_task(run.snapshot.task_id),
        command="produce-once",
        prompt="new producer prompt unrelated to the original request",
        skill_refs=(replace(run.snapshot.skill_refs[0], managed_revision_id=newer_revision.id),
                    *run.snapshot.skill_refs[1:]),
    )
    saved = SimpleNamespace(
        get_scheduled_task=lambda _: current_task, get_scheduled_task_run=lambda _: producer,
    )

    refreshed = json.loads(refresh_dingtalk_producer_rerun_skills(
        original_json, store=saved, skill_options_factory=lambda: options,
    ))
    updated = refreshed["raw_payload"].pop("scheduled_consumer")
    assert updated["prompt"] == original.prompt
    assert updated["scheduled_task_id"] == original.scheduled_task_id
    assert updated["scheduled_task_run_id"] == original.scheduled_task_run_id
    assert "current triage rules" in updated["skill_materials"][0]["content"]
    assert refreshed == {"open_message_id": "message-1", "raw_payload": {"other": "unchanged"}}
    assert "current triage rules" not in original_json


def test_manual_scheduled_rerun_budget_is_per_exact_input_revision(tmp_path):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    source = {
        "channel": "scheduled",
        "conversation_id": "scheduled-task-run:408515",
        "conversation_title": "CEO 每日总结",
        "single_chat": False,
        "trigger_message_id": "run-408515",
        "trigger_create_time": "2026-10-26T13:00:00+00:00",
        "trigger_sender": "Agent Cron",
        "trigger_text": "生成 CEO 每日总结",
    }
    attempt_id = store.record_reply_attempt(
        channel="scheduled",
        conversation_id=source["conversation_id"],
        conversation_title=source["conversation_title"],
        trigger_message_id=source["trigger_message_id"],
        trigger_sender=source["trigger_sender"],
        trigger_text=source["trigger_text"],
        action="agent_run",
        sensitivity_kind="general",
        send_status="failed",
    )

    def rerun(skill_revision: int):
        return store.enqueue_manual_rerun_reply_task(
            **source,
            trigger_message_json=json.dumps(
                {"schema": "scheduled_agent_execution.v1", "skill_revision": skill_revision}
            ),
            oa_url="",
            attempt_id=attempt_id,
        )

    for _ in range(3):
        task = rerun(267)
        with store._connect() as db:
            set_native_task_fields(db, "reply_tasks", task.id, {"status": "failed"})

    with pytest.raises(ManualRerunConflict, match="three manual retries"):
        rerun(267)

    revised = rerun(277)
    assert revised.status == "pending"
    assert revised.manual_rerun_attempt_id == attempt_id


def test_history_rerun_queues_the_refreshed_input_for_the_original_occurrence(tmp_path):
    store, run, options = scheduled_fixture(tmp_path)
    original = ScheduledAgentContextBuilder(options).build(run, reply_task_id=0)
    old_json = original.to_execution_json()
    conversation_id = original.context.conversation_id
    store.enqueue_reply_task(
        channel="scheduled",
        conversation_id=conversation_id,
        conversation_title=original.context.conversation_title,
        single_chat=False,
        trigger_message_id=original.context.trigger_message_id,
        trigger_create_time=original.context.trigger_create_time,
        trigger_sender=original.context.trigger_sender,
        trigger_text=original.context.trigger_text,
        trigger_message_json=old_json,
    )
    task = store.get_reply_task_for_message(
        conversation_id,
        original.context.trigger_message_id,
        channel="scheduled",
    )
    assert task is not None
    with store._connect() as db:
        set_native_task_fields(db, "reply_tasks", task.id, {"status": "failed"})
    attempt_id = store.record_reply_attempt(
        channel="scheduled",
        conversation_id=conversation_id,
        conversation_title=original.context.conversation_title,
        trigger_message_id=original.context.trigger_message_id,
        trigger_sender=original.context.trigger_sender,
        trigger_text=original.context.trigger_text,
        action="agent_run",
        sensitivity_kind="general",
        send_status="failed",
    )
    selected = store.get_scheduled_task(run.scheduled_task_id)
    assert selected is not None
    old_ref = run.snapshot.skill_refs[0]
    revision = store.create_managed_skill_revision(
        old_ref.managed_skill_id,
        "---\nname: managed-check\ndescription: updated\nmetadata:\n  managed_by: ceo-agent-service\n---\n\nUPDATED MANAGED BODY\n",
        source="settings",
    )
    selected = store.update_scheduled_task(
        selected.id,
        expected_version=selected.version,
        skill_refs=(replace(old_ref, managed_revision_id=revision.id), *selected.skill_refs[1:]),
        now=run.scheduled_for,
    )
    options.managed = revision

    status, headers, body = handle_rerun_attempt_post(
        store,
        attempt_id,
        skill_options_factory=lambda: options,
    )

    assert (status, headers["Location"], body) == (
        303,
        f"/attempts/{attempt_id}",
        "",
    )
    rerun = store.get_reply_task(task.id)
    assert rerun is not None and rerun.status == "pending"
    assert rerun.trigger_message_json != old_json
    refreshed = ScheduledAgentContext.from_execution_json(
        rerun.trigger_message_json,
        reply_task_id=rerun.id,
    )
    assert refreshed.context.trigger_raw_payload["scheduled_task_run_id"] == run.id
    assert refreshed.context.trigger_raw_payload["scheduled_for"] == run.scheduled_for.isoformat()
    assert refreshed.context.trigger_raw_payload["skills"][0]["revision_id"] == revision.id
    assert "UPDATED MANAGED BODY" in refreshed.skill_materials[0].content


def _compacted_scheduled_source(tmp_path):
    from tests.test_scheduled_agent_consumer import dispatch

    store, run, options = scheduled_fixture(tmp_path)
    linked = dispatch(store, run, options)
    task = store.get_reply_task(int(linked.execution_id))
    attempt_id = store.record_reply_attempt(
        channel='scheduled', conversation_id=task.conversation_id,
        conversation_title=task.conversation_title,
        trigger_message_id=task.trigger_message_id, trigger_sender=task.trigger_sender,
        trigger_text=task.trigger_text, action='agent_run', sensitivity_kind='general',
        send_status='completed',
    )
    claimed = store.claim_reply_task(task.id)
    assert claimed is not None
    store.complete_reply_task(task.id, expected_execution_generation=claimed.execution_generation)
    task = store.get_reply_task(task.id)
    assert task.input_compacted and task.status == 'done'
    return store, linked, options, task, attempt_id


@pytest.mark.parametrize("refresh_skill", [False, True])
def test_compacted_scheduled_rerun_uses_canonical_occurrence_in_new_revision(tmp_path, refresh_skill):
    store, run, options, original, attempt_id = _compacted_scheduled_source(tmp_path)
    before_snapshot = store.get_scheduled_task_run(run.id).snapshot
    if refresh_skill:
        selected = store.get_scheduled_task(run.scheduled_task_id)
        old_ref = selected.skill_refs[0]
        revision = store.create_managed_skill_revision(
            old_ref.managed_skill_id,
            "---\nname: managed-check\ndescription: current\nmetadata:\n  managed_by: ceo-agent-service\n---\n\nCURRENT MANAGED BODY\n",
            source="settings",
        )
        store.update_scheduled_task(
            selected.id, expected_version=selected.version,
            skill_refs=(replace(old_ref, managed_revision_id=revision.id), *selected.skill_refs[1:]),
            now=run.scheduled_for,
        )
        options.managed = revision
    with store._connect() as db:
        prior_input = tuple(db.execute(
            'select id,input_compacted,trigger_message_json from task_inputs where task_id=?',
            (original.id,),
        ).fetchone())
    assert store.record_reply_feedback(attempt_id, feedback='Revise only the group message.')
    status, headers, body = handle_rerun_attempt_post(
        store, attempt_id, skill_options_factory=lambda: options,
    )
    assert (status, headers.get('Location'), body) == (303, f'/attempts/{attempt_id}', '')
    revised = store.get_reply_task(original.id)
    assert revised.status == 'pending' and not revised.input_compacted
    assert revised.input_version > original.input_version
    assert revised.execution_generation != original.execution_generation
    assert revised.manual_rerun_attempt_id == attempt_id
    built = ScheduledAgentContext.from_execution_json(revised.trigger_message_json, reply_task_id=revised.id)
    assert built.context.trigger_raw_payload['scheduled_task_run_id'] == run.id
    assert built.context.trigger_raw_payload['scheduled_for'] == run.scheduled_for.isoformat()
    assert built.context.trigger_text == run.snapshot.prompt
    assert built.route.name == run.snapshot.runtime_id
    if refresh_skill:
        assert built.context.trigger_raw_payload["skills"][0]["revision_id"] == revision.id
        assert "CURRENT MANAGED BODY" in built.skill_materials[0].content
    assert store.get_scheduled_task_run(run.id).snapshot == before_snapshot
    with store._connect() as db:
        assert tuple(db.execute(
            'select id,input_compacted,trigger_message_json from task_inputs where id=?',
            (prior_input[0],),
        ).fetchone()) == prior_input


@pytest.mark.parametrize('fault', ['missing', 'wrong_owner', 'wrong_trigger'])
def test_compacted_scheduled_rerun_rejects_unbound_canonical_source(tmp_path, monkeypatch, fault):
    store, run, options, original, attempt_id = _compacted_scheduled_source(tmp_path)
    replacement = None if fault == 'missing' else replace(
        run, **({'execution_id': str(original.id + 1)} if fault == 'wrong_owner' else {'event_id': 'another-trigger'})
    )
    monkeypatch.setattr(store, 'get_scheduled_task_run_for_reply_execution', lambda task_id: replacement)
    status, _, _ = handle_rerun_attempt_post(store, attempt_id, skill_options_factory=lambda: options)
    assert status == 409
    assert store.get_reply_task(original.id) == original


def test_minutes_rerun_migrates_retired_memory_provider_only(tmp_path):
    from app.agent_cron.seeds import MINUTES_MEMORY_MIGRATION_KEY, MINUTES_MEMORY_CONSUMER_PROMPT
    store, run, options = scheduled_fixture(tmp_path)
    builder = ScheduledAgentContextBuilder(options)
    current = replace(store.get_scheduled_task(run.scheduled_task_id),
                      migration_key=MINUTES_MEMORY_MIGRATION_KEY, prompt=MINUTES_MEMORY_CONSUMER_PROMPT)
    from app.agent_cron.seeds import RETIRED_MINUTES_PROMPTS
    for old in (*RETIRED_MINUTES_PROMPTS, "custom"):
        source = replace(run, snapshot=replace(run.snapshot, prompt=old))
        prior = builder.build(source, reply_task_id=417543)
        result = builder.refresh_manual_rerun_context(prior, source, current)
        assert result.context.trigger_text == ("custom" if old == "custom" else current.prompt)
        assert prior.context.trigger_text == old


def test_scheduled_consumer_keeps_required_tools_on_failover(tmp_path):
    from app.consumer_agent import ConsumerAgentRunner
    from app.agent_runtime_contracts import runtime_route_surface_capabilities
    from app.agent_runtime_config import load_runtime_config

    _, run, options = scheduled_fixture(tmp_path)
    snapshot = replace(run.snapshot, required_runtime_capabilities_json='["cosens_memory"]')
    ctx = ScheduledAgentContextBuilder(options).build(replace(run, snapshot=snapshot), reply_task_id=1)
    assert "cosens_memory" in ConsumerAgentRunner._required_capabilities(ctx.context)
    native, other = load_runtime_config({"CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,claude_oauth"}).routes
    assert "cosens_memory" in runtime_route_surface_capabilities(native)
    assert "cosens_memory" not in runtime_route_surface_capabilities(other)

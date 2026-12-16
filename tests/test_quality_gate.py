from tests.support.legacy_todo_facts import seed_legacy_todo_link, seed_legacy_todo_outbox, seed_legacy_work_project, seed_legacy_work_todo
import json
import sqlite3
from types import SimpleNamespace

import pytest
from datetime import datetime, timedelta, timezone

from app.state_storage import insert_state
from app.action_storage import REPLY_ATTEMPT_COMMON_SQL, insert_action, update_action, update_sync_action, insert_error_action, error_set_parts
from app.run_entity_storage import create_run, create_runtime_attempt
from app.task_entity_storage import append_task_input, bind_current_input, create_task, update_task_cas
from app.quality_gate import (
    add_channel_health,
    required_live_channels,
    scan_hourly_quality,
    write_hourly_quality_state,
)
from app.cli import WorkerSettings, quality_check_command
from app.email_store import EmailStore
from app.store import AgentRole, AutoReplyStore
from app.action_feedback_storage import resolve_feedback_events
from tests.wechat.support import create_wechat_delivery
from tests.support.legacy_todo_facts import seed_legacy_follow_up
from tests.support.legacy_todo_facts import legacy_outbox_snapshot


NOW = datetime(2026, 8, 7, 1, 0, tzinfo=timezone.utc)
REPLY_TASK_SQL = "select * from (select tasks.id,tasks.status,tasks.available_at,tasks.attempts,tasks.error,tasks.updated_at,inputs.channel,inputs.conversation_id,inputs.conversation_title,inputs.single_chat,inputs.trigger_message_id,inputs.trigger_create_time,inputs.trigger_sender,inputs.trigger_text,inputs.trigger_message_json,inputs.business_object_key,inputs.oa_url from tasks join task_inputs inputs on inputs.id=tasks.current_input_id where tasks.kind='reply')"


def test_feedback_quality_reads_selected_actions_and_resolution(tmp_path):
    from app.quality_gate import _check_feedback

    store = AutoReplyStore(tmp_path / "feedback-quality.sqlite3")
    store.upsert_feedback_event(key="unresolved", feedback_token="token-one")
    store.upsert_feedback_event(key="resolved", feedback_token="token-two")
    with store._connect() as db:
        assert resolve_feedback_events(db, ["resolved"], "2026-10-17 00:00:00") == 1
        violations = []
        attention = []
        _check_feedback(db, violations, attention)
    assert [(item.source, item.code, item.count) for item in violations] == [
        ("feedback_events", "unresolved", 1),
    ]
    assert attention == []
    report = scan_hourly_quality(store.path, now=NOW)
    assert "feedback_events" in report.checked_sources
    assert "feedback_events" not in report.missing_sources


def _insert_task(db, kind, values):
    if kind == 'reply_tasks':
        return _insert_canonical_reply_task(db, **values)
    status = values.get('status', 'pending')
    if kind == 'reply_task_inputs':
        raise ValueError('Reply TaskInput fixtures are appended through the native owner')
    task_kind = {
        'meeting_alignment_jobs': 'meeting_alignment',
        'work_summary_inputs': 'work_summary',
        'okr_review_requests': 'okr_review',
        'email_agent_classification_tasks': 'email_classification',
    }.get(kind)
    if task_kind is None:
        raise ValueError(f"unsupported native quality fixture owner: {kind}")
    task_parameters = ({
        key: value for key, value in values.items()
        if key in {'meeting_id', 'title', 'source_json', 'participants_json', 'ended_at', 'eligible_at',
                   'conversation_id', 'conversation_title', 'trigger_message_id', 'trigger_sender',
                   'trigger_sender_user_id', 'trigger_text', 'period_label', 'period_start',
                   'period_end', 'okr_source_json', 'codex_session_id'}
    } if task_kind in {'meeting_alignment', 'okr_review'} else {})
    task = create_task(db, values={
        'kind': task_kind, 'status': status, 'available_at': '',
        'attempts': int(values.get('attempts', 0)), 'error': values.get('error', ''),
        'created_at': values.get('created_at', '2026-08-07 00:00:00'),
        'updated_at': values.get('updated_at', '2026-08-07 00:00:00'),
    }, parameters=task_parameters)
    if kind == 'work_summary_inputs':
        db.execute(
            "insert into work_summary_inputs(task_id,source_type,source_ref,payload_json) values(?,?,?,?)",
            (task['id'], values['source_type'], values['source_ref'], values.get('payload_json', '{}')),
        )
    elif kind == 'email_agent_classification_tasks':
        db.execute(
            "insert into email_classification_inputs(task_id,stable_message_identity,input_json) "
            "values(?,?,?)",
            (task['id'], values['stable_message_identity'], values['input_json']),
        )
    return SimpleNamespace(lastrowid=task['id'])


def insert_run(db, kind, values):
    if kind == 'agent_runs':
        row = create_run(db, values={
            'execution_generation': '', 'proposal_revision': 0, 'turn_attempt': 0,
            'operation_id': '', 'role': '', 'status': 'failed', 'session_id': '',
            'transcript_start': 0, 'transcript_end': 0, 'structured_error_json': '',
            'error': '', 'lease_owner': '', 'lease_expires_at': '',
            'started_at': '2026-08-07 00:00:00', 'completed_at': '',
            'updated_at': '2026-08-07 00:00:00', **values,
        })
        return SimpleNamespace(lastrowid=row['id'])
    if kind != 'agent_runtime_attempts':
        raise ValueError(f"unsupported native quality Run fixture owner: {kind}")
    row = create_runtime_attempt(db, values={
        'route_name': '', 'runtime_kind': '', 'credential_mode': '', 'model': '',
        'session_mode': 'fresh', 'source_session_id': '', 'attempt_purpose': 'normal',
        'validation_retry_policy_id': '', 'validation_result_schema_id': '',
        'session_id': '', 'transcript_reference': '', 'transcript_start': 0,
        'transcript_end': 0, 'status': 'failed', 'failure_class': '',
        'failure_code': '', 'failover_permitted': 0, 'lease_owner': '',
        'lease_expires_at': '', 'first_effect_started_at': '', 'result_schema_id': '',
        'started_at': '2026-08-07 00:00:00', 'finished_at': '',
        'created_at': '2026-08-07 00:00:00', 'updated_at': '2026-08-07 00:00:00',
        **values,
    })
    return SimpleNamespace(lastrowid=row['id'])


def test_reply_quality_counts_do_not_read_business_payloads(tmp_path):
    from app.quality_gate import _check_reply_attempts

    store = AutoReplyStore(tmp_path / "quality-projection.sqlite3")
    violations, attention = [], []
    with store._connect() as db:
        def authorize(action, table, column, database, source):
            if action == sqlite3.SQLITE_READ and table == "reply_attempts":
                if column in {"trigger_text", "final_reply_text", "context_json"}:
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        db.set_authorizer(authorize)
        _check_reply_attempts(db, NOW, violations, attention)
    assert violations == []
    assert attention == []


def _structured_needs_human_result(
    *, risk="high", confidence=0.2, rule_coverage=1.0,
    information_completeness=1.0, options=None,
):
    return {
        "outcome": "needs_human",
        "summary": "decision required",
        "proposal_revision": 0,
        "feedback": None,
        "external_result": None,
        "decision_options": options or [
            {"key": "approve", "label": "Approve", "instruction": "approve", "consequence": "run", "applies_to": "task_class"},
            {"key": "reject", "label": "Reject", "instruction": "reject", "consequence": "stop", "applies_to": "task_class"},
        ],
        "error": {"code": "", "retryable": False, "authorization_required": False},
        "risk": risk,
        "confidence": confidence,
        "rule_coverage": rule_coverage,
        "information_completeness": information_completeness,
        "needs_human_reason": "The applicable task class requires a rule choice.",
        "decision_basis": {
            "verified_facts": [{"assertion": "The task was read.", "references": ["task:1"]}],
            "rule_evidence": [{"assertion": "The rule gap was checked.", "references": ["skill:review"]}],
            "quality_explanation": "The score reflects the verified evidence and rule gap.",
            "no_external_action_evidence": [{"assertion": "No write occurred.", "references": ["attempt:1"]}],
            "conclusion": "A reusable rule choice is required.",
        },
    }


def _insert_needs_human_projection(
    store, *, monkeypatch, result, status="needs_human", task_status="needs_human",
    native_available=True,
):
    store.enqueue_reply_task(
        conversation_id="conversation", conversation_title="group", single_chat=False,
        trigger_message_id="message", trigger_create_time="2026-08-07 00:00:00",
        trigger_sender="sender", trigger_text="trigger", execution_generation="generation",
    )
    attempt_id = store.record_reply_attempt(
        conversation_id="conversation", conversation_title="group",
        trigger_message_id="message", trigger_sender="sender", trigger_text="trigger",
        action="agent_run", sensitivity_kind="general", send_status=status,
    )
    with store._connect() as db:
        task_id = db.execute(
            f"select id from ({REPLY_TASK_SQL}) where conversation_id='conversation' and trigger_message_id='message'"
        ).fetchone()[0]
        task_row = db.execute('select status from tasks where id=?', (task_id,)).fetchone()
        assert update_task_cas(db, task_id=task_id, expected={'status': task_row[0]},
                               changes={'status': task_status}) is not None
        # Preserve each authored result as a native assistant final, without
        # adopting it as an approved candidate. Pretty JSON is a native format.
        native = store.path.with_suffix('.native.jsonl')
        native.write_text(json.dumps({"type": "response_item", "payload": {
            "type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": json.dumps(result, indent=2)}
            ],
        }}) + "\n")
        monkeypatch.setattr("app.native_trajectory.find_codex_session_path", lambda *a, **k: native)
        run = create_run(db, values={
            'task_id': task_id, 'execution_generation': 'generation',
            'proposal_revision': 0, 'turn_attempt': 0, 'operation_id': '',
            'role': 'audit', 'status': 'completed',
            'session_id': 'quality-native' if native_available else '',
            'transcript_start': 0,
            'transcript_end': 1 if native_available else 0,
            'structured_error_json': '', 'error': '', 'lease_owner': '',
            'lease_expires_at': '', 'started_at': '2026-08-07 00:00:00',
            'completed_at': '2026-08-07 00:00:00', 'updated_at': '2026-08-07 00:00:00',
        })
        run_id = run['id']
        if native_available:
            create_runtime_attempt(db, values={
                'parent_id': run_id, 'workload_kind': 'agent_run',
                'workload_key': str(run_id), 'attempt_number': 1,
                'route_name': 'codex_oauth', 'runtime_kind': 'codex_cli',
                'credential_mode': 'local_oauth', 'model': 'quality-fixture',
                'session_mode': 'fresh', 'source_session_id': '',
                'attempt_purpose': 'normal', 'validation_retry_policy_id': '',
                'validation_result_schema_id': '', 'session_id': 'quality-native',
                'transcript_reference': '', 'transcript_start': 0, 'transcript_end': 1,
                'status': 'completed', 'failure_class': '', 'failure_code': '',
                'failover_permitted': 0, 'lease_owner': '', 'lease_expires_at': '',
                'first_effect_started_at': '', 'result_schema_id': '',
                'started_at': '2026-08-07 00:00:00', 'finished_at': '2026-08-07 00:00:00',
                'created_at': '2026-08-07 00:00:00', 'updated_at': '2026-08-07 00:00:00',
            })
        update_action(db, "reply_attempts", attempt_id, {"agent_run_id": run_id})
    if native_available:
        assert json.loads(store.get_agent_run(run_id).final_result_json) == result
    return attempt_id


def _insert_canonical_reply_task(db, **overrides):
    fields = dict(channel="dingtalk", conversation_id="conversation",
                  conversation_title="group", single_chat=0,
                  trigger_message_id="message", trigger_create_time="2026-08-07 00:00:00",
                  trigger_sender="sender", trigger_text="trigger", trigger_message_json="{}",
                  business_object_key="", oa_url="")
    fields.update(overrides)
    task = create_task(db, values={
        'kind': 'reply', 'status': fields.get('status', 'pending'),
        'available_at': fields.get('available_at', ''), 'attempts': fields.get('attempts', 0),
        'error': fields.get('error', ''),
        'execution_generation': fields.get('execution_generation', 'quality-fixture'),
        'created_at': fields.get('created_at', '2026-08-07 00:00:00'),
        'updated_at': fields.get('updated_at', '2026-08-07 00:00:00'),
    }, parameters={})
    snapshot = {key: fields[key] for key in (
        'channel', 'conversation_id', 'conversation_title', 'single_chat',
        'trigger_message_id', 'trigger_create_time', 'trigger_sender', 'trigger_text',
        'trigger_message_json', 'business_object_key', 'oa_url')}
    snapshot['business_object_key'] = snapshot['business_object_key'] or f"reply:{task['id']}"
    snapshot['input_revision_key'] = f"quality:{task['id']}"
    item, _ = append_task_input(db, task_id=task['id'], values=snapshot)
    assert bind_current_input(db, task_id=task['id'], input_id=item['id'],
                              expected_input_version=None, input_version=1)
    return SimpleNamespace(lastrowid=task['id'])


def _insert_reply_task(store, *, channel="dingtalk", status="pending", updated_at="2026-08-07 00:59:00"):
    with store._connect() as db:
        _insert_canonical_reply_task(db, channel=channel, status=status, updated_at=updated_at)


def test_quality_gate_fails_closed_when_a_required_source_is_missing(tmp_path):
    report = scan_hourly_quality(tmp_path / "empty.sqlite3", now=NOW)

    assert not report.ok
    assert "reply_tasks" in report.missing_sources
    assert {issue.code for issue in report.violations} == {"source_missing"}


def test_quality_gate_runtime_attempt_invariants_use_persisted_rows(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    with store._connect() as db:
        db.execute("pragma foreign_keys=off")
        insert_run(
            db, 'agent_runtime_attempts', {
                'parent_id': 999,
                'workload_kind': 'agent_run',
                'workload_key': '999',
                'attempt_number': 1,
                'route_name': 'codex_oauth',
                'runtime_kind': 'codex_cli',
                'credential_mode': 'local_oauth',
                'model': 'gpt-5.5',
                'status': 'completed',
                'first_effect_started_at': '2026-08-07 00:00:00',
            },
        )
        insert_run(
            db, 'agent_runtime_attempts', {
                'parent_id': 999,
                'workload_kind': 'agent_run',
                'workload_key': '999',
                'attempt_number': 2,
                'route_name': 'codex_api',
                'runtime_kind': 'codex_cli',
                'credential_mode': 'service_api',
                'model': 'gpt-5.5',
                'status': 'running',
            },
        )
    codes = {issue.code for issue in scan_hourly_quality(store.path, now=NOW).violations}
    assert {
        "runtime_attempt_without_parent",
        "completed_runtime_attempt_without_final_run",
    } <= codes
    assert "unsafe_runtime_failover" not in codes
    assert "unknown_effect_with_fallback_attempt" not in codes


def test_quality_gate_runtime_attempt_invariants_follow_all_native_run_owners(tmp_path):
    from app.quality_gate import _check_runtime_attempt_invariants

    store = AutoReplyStore(tmp_path / "runtime-attempt-native-parent.sqlite3")
    with store._connect() as db:
        db.execute("pragma foreign_keys=off")
        parent_ids = {}
        for label, status in (("terminal", "completed"), ("nonterminal", "running")):
            task = create_task(db, values={
                "kind": "work_summary", "status": "completed",
                "created_at": "2026-08-07 00:00:00", "updated_at": "2026-08-07 00:00:00",
            }, parameters={})
            run = create_run(db, values={
                "task_id": task["id"], "status": status,
                "created_at": "2026-08-07 00:00:00", "updated_at": "2026-08-07 00:00:00",
            })
            db.execute(
                "insert into run_provenance(run_id,source_type) values(?, 'task_agent_runs')",
                (run["id"],),
            )
            parent_ids[label] = run["id"]

        meeting_run = create_run(db, values={
            "status": "ready_to_send",
            "created_at": "2026-08-07 00:00:00", "updated_at": "2026-08-07 00:00:00",
        })
        db.execute(
            "insert into run_provenance(run_id,source_type,job_id) values(?, 'meeting_alignment_runs', 1)",
            (meeting_run["id"],),
        )
        parent_ids["meeting"] = meeting_run["id"]

        attempts = (
            ("agent_run", parent_ids["terminal"]),
            ("agent_run", parent_ids["nonterminal"]),
            ("meeting", parent_ids["meeting"]),
            ("agent_run", 999999),
        )
        for attempt_number, (workload_kind, parent_id) in enumerate(
            attempts, start=1
        ):
            insert_run(db, "agent_runtime_attempts", {
                "parent_id": parent_id,
                "workload_kind": workload_kind,
                "workload_key": str(parent_id),
                "attempt_number": attempt_number,
                "status": "completed",
            })

        violations = []
        _check_runtime_attempt_invariants(db, violations)

    counts = {issue.code: issue.count for issue in violations}
    assert counts["runtime_attempt_without_parent"] == 1
    assert counts["completed_runtime_attempt_without_final_run"] == 2


def test_quality_gate_covers_every_runtime_attempt_invariant_with_persisted_rows(tmp_path):
    seeders = {
        "runtime_attempt_without_parent": [
            "pragma foreign_keys=off",
            lambda db, values=(): insert_run(
                db, 'agent_runtime_attempts', {
                    'parent_id': 999,
                    'workload_kind': 'agent_run',
                    'workload_key': '999',
                    'attempt_number': 1,
                    'route_name': 'codex_oauth',
                    'runtime_kind': 'codex_cli',
                    'credential_mode': 'local_oauth',
                    'model': 'gpt-5.5',
                    'status': 'failed',
                },
            ),
        ],
        "multiple_active_runtime_attempts": [
            lambda db, values=(): insert_run(
                db, 'agent_runtime_attempts', {
                    'workload_kind': 'task',
                    'workload_key': 'active-pair',
                    'attempt_number': 1,
                    'route_name': 'codex_oauth',
                    'runtime_kind': 'codex_cli',
                    'credential_mode': 'local_oauth',
                    'model': 'gpt-5.5',
                    'status': 'running',
                    'lease_owner': 'worker-1',
                    'lease_expires_at': '2026-08-07 01:00:00',
                },
            ),
            lambda db, values=(): insert_run(
                db, 'agent_runtime_attempts', {
                    'workload_kind': 'task',
                    'workload_key': 'active-pair',
                    'attempt_number': 2,
                    'route_name': 'codex_api',
                    'runtime_kind': 'codex_cli',
                    'credential_mode': 'service_api',
                    'model': 'gpt-5.5',
                    'status': 'starting',
                    'lease_owner': 'worker-2',
                    'lease_expires_at': '2026-08-07 01:00:00',
                },
            ),
        ],
        "completed_runtime_attempt_without_final_run": [
            "pragma foreign_keys=off",
            lambda db, values=(): insert_run(
                db, 'agent_runtime_attempts', {
                    'parent_id': 998,
                    'workload_kind': 'agent_run',
                    'workload_key': '998',
                    'attempt_number': 1,
                    'route_name': 'codex_oauth',
                    'runtime_kind': 'codex_cli',
                    'credential_mode': 'local_oauth',
                    'model': 'gpt-5.5',
                    'status': 'completed',
                },
            ),
        ],
        "runtime_secret_leak": [
            lambda db, values=(): insert_run(
                db, 'agent_runtime_attempts', {
                    'workload_kind': 'task',
                    'workload_key': 'secret-row',
                    'attempt_number': 1,
                    'route_name': 'sk-proj-abcdefghijklmnopqrstuvwxyz',
                    'runtime_kind': 'codex_cli',
                    'credential_mode': 'service_api',
                    'model': 'gpt-5.5',
                    'status': 'failed',
                },
            ),
        ],
    }
    for code, statements in seeders.items():
        store = AutoReplyStore(tmp_path / f"{code}.sqlite3")
        with store._connect() as db:
            for statement in statements:
                if callable(statement):
                    statement(db)
                else:
                    db.execute(statement)
        codes = {issue.code for issue in scan_hourly_quality(store.path, now=NOW).violations}
        assert code in codes


def test_quality_gate_treats_route_pause_as_warning_with_healthy_alternative(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    with store._connect() as db:
        db.execute("begin")
        insert_state(db, "runtime_route_pauses", {
            "route_name": "codex_oauth", "failure_code": "codex_login_required",
            "retry_at": "2026-08-07 02:00:00", "opened_at": "2026-08-07 00:00:00",
            "updated_at": "2026-08-07 00:00:00",
        })
        insert_run(
            db, 'agent_runtime_attempts', {
                'workload_kind': 'task',
                'workload_key': 'healthy-alternative',
                'attempt_number': 1,
                'route_name': 'codex_api',
                'runtime_kind': 'codex_cli',
                'credential_mode': 'service_api',
                'model': 'gpt-5.5',
                'status': 'completed',
                'finished_at': '2026-08-07 00:01:00',
            },
        )

    report = scan_hourly_quality(store.path, now=NOW)

    assert report.ok
    assert ("runtime_route_pauses", "route_paused_with_healthy_alternative", 1) in {
        (issue.source, issue.code, issue.count) for issue in report.attention
    }


def test_required_live_channels_skips_unused_lark_but_includes_referenced_lark(
    tmp_path,
):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    _insert_reply_task(store)

    assert required_live_channels(store.path) == frozenset({"codex", "dingtalk"})

    with store._connect() as db:
        input_id = db.execute(
            "select current_input_id from tasks join task_inputs on task_inputs.id=tasks.current_input_id "
            "where tasks.kind='reply' and task_inputs.conversation_id='conversation'"
        ).fetchone()[0]
        db.execute('update task_inputs set trigger_message_json=? where id=?',
                   ('{"link":"https://example.larksuite.com/docx/demo"}', input_id))

    assert required_live_channels(store.path) == frozenset(
        {"codex", "dingtalk", "lark"}
    )


def test_quality_gate_detects_failed_queues_and_stale_processing(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    EmailStore(store.path)
    stale = (NOW - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    _insert_reply_task(store, status="processing", updated_at=stale)
    with store._connect() as db:
        _insert_task(db, 'meeting_alignment_jobs', {'meeting_id': 'meeting', 'status': 'failed', 'error': '', 'updated_at': stale})
        _insert_task(db, 'work_summary_inputs', {'source_type': 'message', 'source_ref': 'work', 'payload_json': '{}', 'status': 'failed', 'updated_at': stale})
        _insert_task(db, 'email_agent_classification_tasks', {
            'channel': 'email', 'stable_message_identity': 'account:inbox:1',
            'input_json': '{}', 'status': 'failed',
            'error': 'invalid classification input', 'updated_at': stale,
        })
        insert_error_action(db, {
            "conversation_id": "conversation", "message_id": "message",
            "kind": "producer", "detail": "temporary failure",
            "created_at": "2026-08-07 00:59:00",
        })

    report = scan_hourly_quality(store.path, now=NOW)

    assert not report.ok
    assert {(issue.source, issue.code) for issue in report.violations} >= {
        ("reply_tasks", "processing_stale"),
        ("meeting_alignment_jobs", "failed"),
        ("work_summary_inputs", "failed"),
        ("email_agent_classification_tasks", "failed"),
        ("errors", "recent_error"),
    }


def test_reply_processing_stale_gate_uses_current_run_and_runtime_progress(tmp_path):
    store = AutoReplyStore(tmp_path / "reply-progress.sqlite3")
    EmailStore(store.path)
    stale = (NOW - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    recent = (NOW - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
    lease_until = (NOW + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")

    with store._connect() as db:
        task_with_run_progress = _insert_canonical_reply_task(
            db, status="processing", updated_at=stale,
            execution_generation="generation-run-progress",
            trigger_message_id="message-run-progress",
        ).lastrowid
        insert_run(db, "agent_runs", {
            "task_id": task_with_run_progress,
            "execution_generation": "generation-run-progress",
            "role": "consumer", "status": "running",
            "transcript_start": 352, "transcript_end": 477,
            "started_at": stale, "updated_at": recent,
        }).lastrowid

        task_with_runtime_progress = _insert_canonical_reply_task(
            db, status="processing", updated_at=stale,
            execution_generation="generation-runtime-progress",
            trigger_message_id="message-runtime-progress",
        ).lastrowid
        run_without_recent_progress = insert_run(db, "agent_runs", {
            "task_id": task_with_runtime_progress,
            "execution_generation": "generation-runtime-progress",
            "role": "consumer", "status": "running",
            "transcript_start": 0, "transcript_end": 0,
            "started_at": stale, "updated_at": stale,
        }).lastrowid
        insert_run(db, "agent_runtime_attempts", {
            "parent_id": run_without_recent_progress,
            "workload_kind": "agent_run",
            "workload_key": str(run_without_recent_progress),
            "attempt_number": 1,
            "route_name": "codex", "runtime_kind": "codex_cli",
            "credential_mode": "native", "model": "test-model",
            "status": "running", "lease_owner": "worker",
            "lease_expires_at": lease_until,
            "started_at": stale, "updated_at": recent,
        })

        task_with_old_generation_progress = _insert_canonical_reply_task(
            db, status="processing", updated_at=stale,
            execution_generation="generation-current",
            trigger_message_id="message-old-generation-progress",
        ).lastrowid
        insert_run(db, "agent_runs", {
            "task_id": task_with_old_generation_progress,
            "execution_generation": "generation-old",
            "role": "consumer", "status": "running",
            "transcript_start": 0, "transcript_end": 125,
            "started_at": stale, "updated_at": recent,
        })

    report = scan_hourly_quality(store.path, now=NOW)
    stale_issues = [
        issue for issue in report.violations
        if issue.source == "reply_tasks" and issue.code == "processing_stale"
    ]
    assert [(issue.count, issue.severity) for issue in stale_issues] == [(1, "error")]


def test_quality_gate_does_not_count_email_tasks_as_generic_reply_backlog(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    stale = (NOW - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    _insert_reply_task(store, channel="email", status="pending", updated_at=stale)

    report = scan_hourly_quality(store.path, now=NOW)

    assert not [
        issue
        for issue in (*report.violations, *report.attention)
        if issue.source == "reply_tasks"
        and issue.code in {"pending_overdue", "processing_stale", "failed"}
    ]


def test_quality_gate_accepts_explicit_terminal_failures(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    with store._connect() as db:
        _insert_canonical_reply_task(db, channel='dingtalk', conversation_id='conversation', conversation_title='group', single_chat=0, trigger_message_id='message', trigger_create_time='2026-08-07 00:00:00', trigger_sender='sender', trigger_text='trigger', status='failed', error='image_dependency_unavailable')
        _insert_task(db, 'meeting_alignment_jobs', {
            'meeting_id': 'meeting', 'status': 'failed',
            'error': '{"kind":"meeting_agent","message":"runtime_execution_failed"}',
        })

    report = scan_hourly_quality(store.path, now=NOW)

    assert not [
        issue for issue in report.violations
        if issue.code == "failed"
        and issue.source in {"reply_tasks", "meeting_alignment_jobs"}
    ]


def test_quality_gate_excludes_recent_error_recovered_by_later_attempt(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    with store._connect() as db:
        insert_error_action(db, {
            "conversation_id": "conversation", "message_id": "message",
            "kind": "consumer", "detail": "temporary failure",
            "created_at": "2026-08-07 00:30:00",
        })
        insert_action(db, "reply_attempts", {
            "conversation_id": "conversation", "conversation_title": "group",
            "trigger_message_id": "message", "trigger_sender": "sender",
            "trigger_text": "trigger", "action": "agent_run",
            "sensitivity_kind": "normal", "final_reply_text": "",
            "permission_action": "none", "send_status": "completed",
            "updated_at": "2026-08-07 00:45:00",
        })

    report = scan_hourly_quality(store.path, now=NOW)

    assert not [
        issue
        for issue in report.violations
        if issue.source == "errors" and issue.code == "recent_error"
    ]


def test_quality_gate_excludes_explicitly_resolved_global_error(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    store.record_error(None, None, "task_agent", "temporary provider failure")
    error_id = store.list_errors(limit=1)[0].id

    assert store.resolve_errors(
        [error_id],
        resolution="Codex channel is healthy after readback.",
    ) == 1

    report = scan_hourly_quality(store.path, now=NOW)

    assert not [
        issue
        for issue in report.violations
        if issue.source == "errors" and issue.code == "recent_error"
    ]


def test_quality_gate_includes_open_global_service_error(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    store.record_error(None, None, "read_robot_direct_messages", "temporary DWS failure")
    with store._connect() as db:
        assignment, args = error_set_parts({
            "created_at": (NOW - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"),
        })
        db.execute(f"update actions set {assignment} where record_type='errors' "
                   "and error_kind='read_robot_direct_messages'", args)

    report = scan_hourly_quality(store.path, now=NOW)

    assert [
        issue
        for issue in report.violations
        if issue.source == "errors" and issue.code == "recent_error"
    ]


def test_quality_gate_reports_active_codex_capacity_pause_as_attention(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    store.open_codex_capacity_pause(
        retry_at=(NOW + timedelta(minutes=30)).isoformat(), now=NOW
    )
    store.record_error(
        None,
        None,
        "codex_capacity_pause",
        "Codex workspace credits are exhausted; work is paused until the next capacity check",
    )

    report = scan_hourly_quality(store.path, now=NOW)

    assert report.ok
    assert [(issue.source, issue.code, issue.count) for issue in report.attention] == [
        ("codex_capacity", "paused", 1)
    ]


def test_quality_gate_marks_overdue_pending_reply_as_attention_during_capacity_pause(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    stale = (NOW - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    _insert_reply_task(store, updated_at=stale)
    store.open_codex_capacity_pause(
        retry_at=(NOW + timedelta(minutes=30)).isoformat(), now=NOW
    )

    report = scan_hourly_quality(store.path, now=NOW)

    assert report.ok
    assert ("reply_tasks", "capacity_paused", 1) in {
        (issue.source, issue.code, issue.count) for issue in report.attention
    }


def test_quality_gate_reports_deferred_minutes_pagination_as_attention(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    store.set_daily_scan_state(
        "ai_minutes",
        last_success_at=NOW.isoformat(),
        cursor_json='{"pagination_deferred": true}',
    )

    report = scan_hourly_quality(store.path, now=NOW)

    assert report.ok
    assert ("daily_scan_state", "pagination_deferred", 1) in {
        (issue.source, issue.code, issue.count) for issue in report.attention
    }


def test_quality_gate_keeps_scheduled_capability_skip_out_of_scheduler_health(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    store.record_error(
        "scheduled-task:7",
        "scheduled:7:2026-09-08T12:00:00+00:00",
        "scheduled_task_runtime_unavailable",
        "configured runtime is unavailable; no fallback was used",
    )

    report = scan_hourly_quality(store.path, now=NOW)

    assert not any(issue.code == "recent_error" for issue in report.violations)
    assert any(
        issue.source == "scheduled_task_runs"
        and issue.code == "scheduled_task_execution_unavailable"
        and issue.count == 1
        for issue in report.attention
    )


def test_quality_gate_only_downgrades_exact_scheduled_capability_errors(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    capability_kinds = (
        "scheduled_task_runtime_unavailable",
        "scheduled_task_managed_skill_unavailable",
        "scheduled_task_operation_skill_unavailable",
        "scheduled_task_execution_unavailable",
    )
    for index, kind in enumerate(capability_kinds):
        store.record_error(
            "scheduled-task:7",
            f"scheduled:7:{index}",
            kind,
            "configured capability is unavailable",
        )
    store.record_error(
        "scheduled-task:7",
        "scheduled:7:database",
        "scheduled_task_database_error",
        "database disk write failed",
    )

    report = scan_hourly_quality(store.path, now=NOW)

    assert any(
        issue.code == "scheduled_task_execution_unavailable" and issue.count == 4
        for issue in report.attention
    )
    assert any(
        issue.code == "recent_error" and issue.count == 1
        for issue in report.violations
    )


def test_quality_gate_reports_scheduler_health_observation_that_stopped(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    store.set_service_health_component(
        "agent-cron-scheduler",
        state="healthy",
        status="running",
        latest_tick_at=(NOW - timedelta(minutes=6)).isoformat(),
    )

    report = scan_hourly_quality(store.path, now=NOW)

    assert any(
        issue.source == "service_state"
        and issue.code == "scheduler_tick_stale"
        and issue.count == 1
        for issue in report.violations
    )


def test_quality_gate_accepts_recent_scheduler_health_observation(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    store.set_service_health_component(
        "agent-cron-scheduler",
        state="healthy",
        status="running",
        latest_tick_at=(NOW - timedelta(minutes=4, seconds=59)).isoformat(),
    )

    report = scan_hourly_quality(store.path, now=NOW)

    assert not any(
        issue.code == "scheduler_tick_stale" for issue in report.violations
    )

def test_quality_gate_ignores_legacy_follow_up_drafts(tmp_path):
    # Derek, 2026-09-25: follow-ups are sent only when he clicks one, so a
    # legacy draft that is overdue, future or failed will never be sent and
    # is history, not a delivery backlog.
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    overdue = (NOW - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    future = (NOW + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
    for status, scheduled_at in (
        ("draft", overdue), ("approved", future), ("failed", overdue),
    ):
        seed_legacy_follow_up(store,
            project_id=1, status=status, scheduled_at=scheduled_at,
            dedupe_key=f"quality-gate:{status}",
        )

    report = scan_hourly_quality(store.path, now=NOW)

    assert report.ok
    assert not any(
        issue.source == "follow_up_drafts"
        for issue in (*report.violations, *report.attention)
    )


def test_quality_gate_keeps_terminal_quarantine_and_discard_out_of_failures(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    with store._connect() as db:
        _insert_task(db, 'meeting_alignment_jobs', {'meeting_id': 'meeting', 'status': 'quarantined', 'error': 'delivery could not be verified'})
        _insert_task(db, 'okr_review_requests', {
            'conversation_id': 'conversation', 'conversation_title': 'group',
            'trigger_message_id': 'message', 'trigger_sender': 'sender',
            'trigger_text': 'trigger', 'period_label': '2026 Q3',
            'period_start': '2026-07-01', 'period_end': '2026-09-30',
            'status': 'discarded', 'error': 'not assigned to principal',
        })

    report = scan_hourly_quality(store.path, now=NOW)

    assert report.ok
    assert not [
        item
        for item in report.violations
        if item.source in {"meeting_alignment_jobs", "okr_review_requests"}
    ]


def test_quality_gate_deduplicates_historical_attempts_after_a_later_success(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    with store._connect() as db:
        for status, updated_at in (
            ("blocked", "2026-08-07 00:00:00"),
            ("sent", "2026-08-07 00:30:00"),
        ):
            insert_action(db, "reply_attempts", {
                "conversation_id": "conversation", "conversation_title": "group",
                "trigger_message_id": "message", "trigger_sender": "sender",
                "trigger_text": "trigger", "action": "send_reply",
                "sensitivity_kind": "normal", "final_reply_text": "reply",
                "permission_action": "send", "send_status": status,
                "updated_at": updated_at,
            })

    report = scan_hourly_quality(store.path, now=NOW)

    assert report.ok
    assert not [item for item in report.violations if item.source == "reply_attempts"]


def test_quality_gate_ignores_dry_run_when_done_task_has_no_unknown_effect(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    with store._connect() as db:
        _insert_canonical_reply_task(db, channel='dingtalk', conversation_id='conversation', conversation_title='group', single_chat=0, trigger_message_id='message', trigger_create_time='2026-08-07 00:00:00', trigger_sender='sender', trigger_text='trigger', status='done', updated_at='2026-08-07 00:59:00')
        insert_action(db, "reply_attempts", {
            "conversation_id": "conversation", "conversation_title": "group",
            "trigger_message_id": "message", "trigger_sender": "sender",
            "trigger_text": "trigger", "action": "agent_run",
            "sensitivity_kind": "general", "send_status": "dry_run",
            "updated_at": "2026-08-07 00:59:00",
        })

    report = scan_hourly_quality(store.path, now=NOW)

    assert report.ok
    assert not [item for item in report.violations if item.code == "recent_dry_run"]


def test_quality_gate_ignores_unbound_needs_human_attempt_for_current_task(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    with store._connect() as db:
        _insert_canonical_reply_task(
            db, status="needs_human", trigger_message_id="current",
        )
        for status, message, updated_at in (
            ("needs_human", "current", "2026-08-07 00:30:00"),
            ("needs_human", "recovered", "2026-08-07 00:00:00"),
            ("completed", "recovered", "2026-08-07 00:30:00"),
        ):
            insert_action(db, "reply_attempts", {
                "channel": "dingtalk", "conversation_id": "conversation",
                "conversation_title": "group", "trigger_message_id": message,
                "trigger_sender": "sender", "trigger_text": "trigger",
                "action": "agent_run", "sensitivity_kind": "normal",
                "codex_reason": "specific action required", "send_status": status,
                "updated_at": updated_at,
            })

    report = scan_hourly_quality(store.path, now=NOW)

    assert not any(item.code == "needs_human" for item in report.attention)
    assert not any(item.code == "invalid_needs_human_result" for item in report.violations)


def test_quality_gate_excludes_reviewed_needs_human_attempt(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    with store._connect() as db:
        insert_action(db, "reply_attempts", {
            "channel": "dingtalk", "conversation_id": "conversation",
            "conversation_title": "group", "trigger_message_id": "message",
            "trigger_sender": "sender", "trigger_text": "trigger",
            "action": "agent_run", "sensitivity_kind": "normal",
            "codex_reason": "specific action required", "send_status": "needs_human",
            "reviewed_at": "2026-08-07 00:45:00", "updated_at": "2026-08-07 00:30:00",
        })

    report = scan_hourly_quality(store.path, now=NOW)

    assert not [
        item
        for item in report.attention
        if item.source == "reply_attempts" and item.code == "needs_human"
    ]
    assert store.count_current_unresolved_problem_attempts() == 0


def test_quality_gate_excludes_resolved_needs_human_attempt(tmp_path, monkeypatch):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    attempt_id = _insert_needs_human_projection(
        store, monkeypatch=monkeypatch,
        result={"outcome": "proposal"},
    )
    with store._connect() as db:
        update_action(db, "reply_attempts", attempt_id, {
            "send_status": "needs_human", "resolved_at": "2026-08-07 01:00:00",
            "resolution": "Live provider state reached a terminal outcome.",
        })

    report = scan_hourly_quality(store.path, now=NOW)

    assert not any(
        item.source == "reply_attempts"
        and item.code in {"needs_human", "invalid_needs_human_result"}
        for item in [*report.attention, *report.violations]
    )


def test_quality_gate_rejects_unreviewed_legacy_human_projection_when_queue_task_is_done(tmp_path, monkeypatch):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    _insert_needs_human_projection(
        store, monkeypatch=monkeypatch, result=_structured_needs_human_result(),
        task_status="done",
    )

    report = scan_hourly_quality(store.path, now=NOW)

    assert ("reply_attempts", "needs_human", 1) not in {
        (item.source, item.code, item.count) for item in report.attention
    }
    assert ("reply_attempts", "invalid_needs_human_result", 1) not in {
        (item.source, item.code, item.count) for item in report.violations
    }
    # A terminal task keeps its raw legacy result in History but does not
    # project it as current quality-gate work.
    assert store.count_current_unresolved_problem_attempts() == 0


def test_quality_gate_rejects_service_generated_confirmation_options(tmp_path, monkeypatch):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    attempt_id = _insert_needs_human_projection(
        store, monkeypatch=monkeypatch, native_available=False,
        result={"outcome": "needs_human"},
    )
    options = _structured_needs_human_result()["decision_options"]
    store.update_reply_attempt(
        attempt_id,
        send_error="confirmation_required",
        human_decision_options_json=json.dumps(options),
    )

    report = scan_hourly_quality(store.path, now=NOW)

    assert not any(item.code == "needs_human" for item in report.attention)
    assert any(
        item.code == "invalid_needs_human_result" for item in report.violations
    )


def test_quality_gate_rejects_service_generated_uncertain_unsubscribe_options(
    tmp_path,
    monkeypatch,
):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    attempt_id = _insert_needs_human_projection(
        store, monkeypatch=monkeypatch,
        result={"outcome": "proposal"},
    )
    options = _structured_needs_human_result()["decision_options"]
    store.update_reply_attempt(
        attempt_id,
        send_error="email_unsubscribe_effect_uncertain",
        human_decision_options_json=json.dumps(options),
    )

    report = scan_hourly_quality(store.path, now=NOW)

    assert not any(item.code == "needs_human" for item in report.attention)
    assert any(
        item.code == "invalid_needs_human_result" for item in report.violations
    )


def test_quality_gate_rejects_service_generated_receipt_failure_without_typed_decision(
    tmp_path,
    monkeypatch,
):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    attempt_id = _insert_needs_human_projection(
        store, monkeypatch=monkeypatch, native_available=False,
        result={"outcome": "proposal"},
    )
    store.update_reply_attempt(
        attempt_id,
        send_error=(
            "needs_human:provider_receipt_missing: external write was not "
            "safe to replay"
        ),
        human_decision_options_json="[]",
    )

    report = scan_hourly_quality(store.path, now=NOW)

    assert not any(item.code == "needs_human" for item in report.attention)
    assert any(
        item.code == "invalid_needs_human_result" for item in report.violations
    )


def test_quality_gate_rejects_audit_revision_failure_as_human_decision(tmp_path, monkeypatch):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    attempt_id = _insert_needs_human_projection(
        store, monkeypatch=monkeypatch,
        result={"outcome": "feedback_provided"},
    )
    options = _structured_needs_human_result()["decision_options"]
    store.update_reply_attempt(
        attempt_id,
        send_error="audit_revision_exhausted",
        human_decision_options_json=json.dumps(options),
    )

    report = scan_hourly_quality(store.path, now=NOW)

    assert not any(item.code == "needs_human" for item in report.attention)
    assert any(
        item.code == "invalid_needs_human_result" for item in report.violations
    )


def test_quality_gate_requires_approved_review_even_with_structured_high_risk_options(tmp_path, monkeypatch):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    _insert_needs_human_projection(store, monkeypatch=monkeypatch, result=_structured_needs_human_result())

    report = scan_hourly_quality(store.path, now=NOW)

    assert ("reply_attempts", "invalid_needs_human_result", 1) in {
        (item.source, item.code, item.count) for item in report.violations
    }


def test_quality_gate_rejects_legacy_missing_coverage_fields(tmp_path, monkeypatch):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    result = _structured_needs_human_result()
    result.pop("rule_coverage")
    result.pop("information_completeness")
    _insert_needs_human_projection(store, monkeypatch=monkeypatch, result=result)

    report = scan_hourly_quality(store.path, now=NOW)

    assert not any(item.code == "needs_human" for item in report.attention)
    assert any(
        item.code == "invalid_needs_human_result" for item in report.violations
    )


def test_quality_gate_does_not_report_low_risk_or_confident_needs_human_projection(tmp_path, monkeypatch):
    for name, result in {
        "low-risk": _structured_needs_human_result(risk="low"),
        "confident": _structured_needs_human_result(confidence=0.5),
    }.items():
        store = AutoReplyStore(tmp_path / f"{name}.sqlite3")
        _insert_needs_human_projection(store, monkeypatch=monkeypatch, result=result)
        report = scan_hourly_quality(store.path, now=NOW)
        assert not any(item.code == "needs_human" for item in report.attention)


def test_quality_gate_low_rule_coverage_does_not_replace_approved_review(tmp_path, monkeypatch):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    _insert_needs_human_projection(
        store, monkeypatch=monkeypatch,
        result=_structured_needs_human_result(risk="low", rule_coverage=0.4),
    )

    report = scan_hourly_quality(store.path, now=NOW)

    assert ("reply_attempts", "invalid_needs_human_result", 1) in {
        (item.source, item.code, item.count) for item in report.violations
    }


def test_quality_gate_rejects_needs_human_projection_with_inconsistent_outcome(tmp_path, monkeypatch):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    result = _structured_needs_human_result()
    result.pop("outcome")
    _insert_needs_human_projection(store, monkeypatch=monkeypatch, result=result)

    report = scan_hourly_quality(store.path, now=NOW)

    assert not any(item.code == "needs_human" for item in report.attention)
    assert any(item.code == "invalid_needs_human_result" for item in report.violations)


def test_quality_gate_rejects_autonomous_outcome_even_when_information_is_incomplete(
    tmp_path,
    monkeypatch,
):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    result = _structured_needs_human_result(information_completeness=0.4)
    result["outcome"] = "autonomous"
    _insert_needs_human_projection(store, monkeypatch=monkeypatch, result=result)

    report = scan_hourly_quality(store.path, now=NOW)

    assert not any(item.code == "needs_human" for item in report.attention)
    assert any(item.code == "invalid_needs_human_result" for item in report.violations)


def test_quality_gate_never_activates_unreviewed_quality_threshold_questions(tmp_path, monkeypatch):
    complete = AutoReplyStore(tmp_path / "complete.sqlite3")
    _insert_needs_human_projection(
        complete, monkeypatch=monkeypatch,
        result=_structured_needs_human_result(rule_coverage=0.4),
    )
    assert any(
        item.code == "invalid_needs_human_result"
        for item in scan_hourly_quality(complete.path, now=NOW).violations
    )

    incomplete = AutoReplyStore(tmp_path / "incomplete.sqlite3")
    _insert_needs_human_projection(
        incomplete, monkeypatch=monkeypatch,
        result=_structured_needs_human_result(
            rule_coverage=0.1, information_completeness=0.4
        ),
    )
    assert not any(
        item.code == "needs_human"
        for item in scan_hourly_quality(incomplete.path, now=NOW).attention
    )


def test_quality_gate_marks_missing_structured_needs_human_result_invalid(tmp_path, monkeypatch):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    _insert_needs_human_projection(store, monkeypatch=monkeypatch, result={"outcome": "needs_human"})

    report = scan_hourly_quality(store.path, now=NOW)

    assert not any(item.code == "needs_human" for item in report.attention)
    assert any(item.code == "invalid_needs_human_result" for item in report.violations)


def test_quality_gate_does_not_count_failed_projection_as_needs_human(tmp_path, monkeypatch):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    _insert_needs_human_projection(
        store, monkeypatch=monkeypatch,
        result=_structured_needs_human_result(confidence=0.1),
        status="failed",
    )

    report = scan_hourly_quality(store.path, now=NOW)

    assert not any(item.code == "needs_human" for item in report.attention)


def test_quality_gate_excludes_needs_human_from_historical_business_object_task(
    tmp_path,
):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    with store._connect() as db:
        historical_task = _insert_canonical_reply_task(db, channel='dingtalk', conversation_id='work-notice', conversation_title='工作通知', single_chat=0, trigger_message_id='old-message', trigger_create_time='2026-08-07 00:00:00', trigger_sender='OA审批', trigger_text='旧审批通知', business_object_key='oa:process:task', status='done')
        current_task = _insert_canonical_reply_task(db, channel='dingtalk', conversation_id='oa-pending-scan', conversation_title='审批待办', single_chat=0, trigger_message_id='current-message', trigger_create_time='2026-08-07 00:30:00', trigger_sender='OA审批', trigger_text='当前审批任务', business_object_key='oa:process:task', status='done')
        from app.task_entity_storage import associate_business_key
        associate_business_key(db, task_id=current_task.lastrowid, business_key='oa:process:task')
        insert_action(db, "reply_attempts", {
            "channel": "dingtalk", "conversation_id": "work-notice",
            "conversation_title": "工作通知", "trigger_message_id": "old-message",
            "trigger_sender": "OA审批", "trigger_text": "旧审批通知",
            "action": "agent_run", "sensitivity_kind": "normal",
            "codex_reason": "specific action required", "send_status": "needs_human",
            "updated_at": "2026-08-07 00:30:00",
        })

    report = scan_hourly_quality(store.path, now=NOW)

    assert not [
        item
        for item in report.attention
        if item.source == "reply_attempts" and item.code == "needs_human"
    ]
    assert store.count_current_unresolved_problem_attempts() == 0
    with store._connect() as db:
        historical_attempt = db.execute(
            f"select send_status from ({REPLY_ATTEMPT_COMMON_SQL}) where trigger_message_id='old-message'"
        ).fetchone()
        assert historical_attempt["send_status"] == "needs_human"
        assert historical_task.lastrowid != current_task.lastrowid


def test_quality_gate_deduplicates_failed_delivery_after_sent_reply_receipt(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    with store._connect() as db:
        insert_action(db, "reply_attempts", {
            "channel": "dingtalk", "conversation_id": "conversation",
            "conversation_title": "group", "trigger_message_id": "message",
            "trigger_sender": "sender", "trigger_text": "trigger",
            "action": "send_reply", "sensitivity_kind": "normal",
            "final_reply_text": "reply", "permission_action": "send",
            "send_status": "failed", "updated_at": "2026-08-07 00:30:00",
        })
    store.record_sent_reply("conversation", "message", "reply")

    report = scan_hourly_quality(store.path, now=NOW)

    assert report.ok
    assert not [item for item in report.violations if item.source == "reply_attempts"]


def test_quality_gate_does_not_treat_agent_run_block_as_delivery_failure(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    with store._connect() as db:
        insert_action(db, "reply_attempts", {
            "channel": "dingtalk", "conversation_id": "conversation",
            "conversation_title": "group", "trigger_message_id": "message",
            "trigger_sender": "sender", "trigger_text": "trigger",
            "action": "agent_run", "sensitivity_kind": "normal",
            "final_reply_text": "", "permission_action": "",
            "send_status": "blocked", "updated_at": "2026-08-07 00:30:00",
        })

    report = scan_hourly_quality(store.path, now=NOW)

    assert report.ok
    assert not [item for item in report.violations if item.source == "reply_attempts"]


def test_quality_gate_deduplicates_oa_failure_after_later_success(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    with store._connect() as db:
        for status, updated_at in (
            ("blocked", "2026-08-07 00:00:00"),
            ("completed", "2026-08-07 00:30:00"),
        ):
            insert_action(db, "reply_attempts", {
                "channel": "dingtalk", "conversation_id": "conversation",
                "conversation_title": "group", "trigger_message_id": "message",
                "trigger_sender": "sender", "trigger_text": "trigger",
                "action": "oa_approval", "sensitivity_kind": "normal",
                "oa_process_instance_id": "approval-instance",
                "send_status": status, "updated_at": updated_at,
            })

    report = scan_hourly_quality(store.path, now=NOW)

    assert report.ok
    assert not [item for item in report.violations if item.source == "reply_attempts"]


def test_quality_gate_deduplicates_oa_failure_after_agent_receipt_success(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    with store._connect() as db:
        for values in (
            {"action": "oa_approval", "send_status": "blocked", "updated_at": "2026-08-07 01:00:00"},
            {"action": "agent_run", "send_status": "completed", "updated_at": "2026-08-07 00:30:00",
             "oa_action_result_json": '{"success":true,"taskStatus":"COMPLETED"}'},
        ):
            insert_action(db, "reply_attempts", {
                "channel": "dingtalk", "conversation_id": "conversation",
                "conversation_title": "group", "trigger_message_id": "message",
                "trigger_sender": "sender", "trigger_text": "trigger",
                "sensitivity_kind": "normal", "oa_process_instance_id": "approval-instance",
                **values,
            })

        from app.oa_history_normalization import normalize_oa_history
        normalize_oa_history(db)

    report = scan_hourly_quality(store.path, now=NOW)

    assert report.ok
    assert not [item for item in report.violations if item.source == "reply_attempts"]


def test_quality_gate_counts_only_latest_oa_failure_per_approval_instance(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    with store._connect() as db:
        for updated_at in ("2026-08-07 00:00:00", "2026-08-07 00:30:00"):
            insert_action(db, "reply_attempts", {
                "channel": "dingtalk", "conversation_id": "conversation",
                "conversation_title": "group", "trigger_message_id": "message",
                "trigger_sender": "sender", "trigger_text": "trigger",
                "action": "oa_approval", "sensitivity_kind": "normal",
                "oa_process_instance_id": "approval-instance",
                "send_status": "failed", "updated_at": updated_at,
            })

    report = scan_hourly_quality(store.path, now=NOW)

    issue = next(item for item in report.violations if item.source == "reply_attempts")
    assert issue.count == 1


def test_quality_gate_preserves_retired_wechat_delivery_without_monitoring_it(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    with store._connect() as db:
        task_id = _insert_canonical_reply_task(db, channel='wechat', conversation_id='conversation', conversation_title='chat', single_chat=1, trigger_message_id='message', trigger_create_time='2026-08-07 00:00:00', trigger_sender='sender', trigger_text='trigger', status='done').lastrowid
    delivery_id = create_wechat_delivery(store,
        reply_task_id=task_id,
        account_id="account",
        target_type="direct",
        target_id="target",
        conversation_id="conversation",
        reply_text="reply",
    )
    from tests.support.action_fixtures import update_delivery_fixture

    with store._connect() as db:
        update_delivery_fixture(db, "wechat_deliveries", delivery_id, {
            "status": "send_unknown",
            "error": "read_only_reconciliation_inconclusive",
        })

    report = scan_hourly_quality(store.path, now=NOW)

    assert report.ok
    assert "wechat_deliveries" not in report.checked_sources
    assert "wechat_read_state" not in report.checked_sources
    assert store.get_wechat_delivery_by_id(delivery_id).status == "send_unknown"


def test_quality_gate_preserves_historical_todo_links_without_monitoring_them(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    project_id = seed_legacy_work_project(store, title="project", status="active")
    todo_id = seed_legacy_work_todo(store,
        project_id=project_id, title="follow up", owner_user_id="owner",
        status="open", deadline_at="2026-08-08 12:00:00",
    )
    seed_legacy_todo_link(store,
        work_todo_id=todo_id, status="failed", last_error="transient create error"
    )
    seed_legacy_todo_link(store,
        work_todo_id=todo_id, dingtalk_task_id="external-task", status="active"
    )

    report = scan_hourly_quality(store.path, now=NOW)

    assert "work_todo_dingtalk_links" not in report.checked_sources
    assert "work_todo_dingtalk_links" not in report.missing_sources
    assert not [item for item in (*report.violations, *report.attention)
                if item.source == "work_todo_dingtalk_links"]
    assert [row.status.value for row in sorted(store.list_work_todo_dingtalk_links_for_todos([todo_id]).get(todo_id, []), key=lambda link: link.id)] == ["failed", "active"]


def test_quality_gate_writes_coverage_state(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")
    state_path = tmp_path / "hourly-quality-gate.json"

    report = scan_hourly_quality(store.path, now=NOW)
    write_hourly_quality_state(report, state_path)

    content = state_path.read_text(encoding="utf-8")
    assert '"mode": "fail_closed_queue_coverage"' in content
    assert '"reply_tasks"' in content
    assert "native_delivery_coverage" not in content
    assert report.to_dict()["native_delivery_coverage"] is not None


def test_quality_check_command_writes_state_and_returns_nonzero_for_violation(tmp_path):
    db_path = tmp_path / "state.sqlite3"
    AutoReplyStore(db_path)
    state_path = tmp_path / "gate.json"

    assert quality_check_command(WorkerSettings(db_path=db_path), state_file=state_path) == 0
    with AutoReplyStore(db_path)._connect() as db:
        _insert_task(db, 'work_summary_inputs', {'source_type': 'message', 'source_ref': 'failed', 'payload_json': '{}', 'status': 'failed'})

    assert quality_check_command(WorkerSettings(db_path=db_path), state_file=state_path) == 2


def test_quality_required_channels_skips_inactive_optional_channel(tmp_path):
    from app.cli import _quality_required_channels

    store = AutoReplyStore(tmp_path / "state.sqlite3")
    with store._connect() as db:
        _insert_canonical_reply_task(db, channel='lark', conversation_id='lark-group', conversation_title='Lark', single_chat=0, trigger_message_id='msg-lark', trigger_create_time='2026-08-12 10:00:00', trigger_sender='Derek', trigger_text='check', status='pending')

    assert _quality_required_channels(store.path) == {"dingtalk", "lark"}

    with store._connect() as db:
        task_id = db.execute(
            "select tasks.id from tasks join task_inputs on task_inputs.id=tasks.current_input_id "
            "where tasks.kind='reply' and task_inputs.channel='lark'"
        ).fetchone()[0]
        current = db.execute('select status from tasks where id=?', (task_id,)).fetchone()[0]
        assert update_task_cas(db, task_id=task_id, expected={'status': current},
                               changes={'status': 'done'}) is not None

    assert _quality_required_channels(store.path) == {"dingtalk"}


def test_quality_gate_fails_when_a_live_channel_is_not_ready(tmp_path):
    store = AutoReplyStore(tmp_path / "state.sqlite3")

    report = add_channel_health(
        scan_hourly_quality(store.path, now=NOW),
        {"dingtalk": "ready", "wechat": "blocked"},
    )

    assert not report.ok
    assert report.checked_sources[-2:] == ("channel:dingtalk", "channel:wechat")
    assert [(item.source, item.code) for item in report.violations] == [
        ("channel:wechat", "not_ready")
    ]


def _outbox_row(store: AutoReplyStore, *, key: str, status: str, attempts: int) -> None:
    seed_legacy_todo_outbox(store,
        operation_key=key, work_todo_id=1, operation="create"
    )
    row = legacy_outbox_snapshot(store)[-1]
    with store._immediate_write_transaction() as db:
        update_sync_action(
            db, "task_todo_sync_outbox", int(row["id"]),
            {"status": status, "attempt_count": attempts},
        )


def test_quality_gate_keeps_historical_todo_outbox_out_of_coverage(tmp_path):
    store = AutoReplyStore(tmp_path / "outbox.sqlite3")

    report = scan_hourly_quality(store.path, now=NOW)

    assert "task_todo_sync_outbox" not in report.checked_sources
    assert "task_todo_sync_outbox" not in report.missing_sources


def test_quality_gate_keeps_failed_historical_outbox_as_facts_only(tmp_path):
    store = AutoReplyStore(tmp_path / "outbox-failed.sqlite3")
    _outbox_row(store, key="exhausted", status="failed", attempts=3)
    _outbox_row(store, key="unreconciled", status="unknown", attempts=1)

    report = scan_hourly_quality(store.path, now=NOW)

    assert "task_todo_sync_outbox" not in report.checked_sources
    assert not [issue for issue in (*report.violations, *report.attention)
                if issue.source == "task_todo_sync_outbox"]
    assert {row["status"] for row in legacy_outbox_snapshot(store)} == {"failed", "unknown"}


def test_quality_gate_preserves_historical_retry_status_without_attention(tmp_path):
    store = AutoReplyStore(tmp_path / "outbox-retrying.sqlite3")
    _outbox_row(store, key="retrying", status="failed", attempts=1)
    _outbox_row(store, key="done", status="completed", attempts=1)
    _outbox_row(store, key="nothing-to-do", status="skipped", attempts=1)

    report = scan_hourly_quality(store.path, now=NOW)

    assert not any(issue.source == "task_todo_sync_outbox"
                   for issue in (*report.violations, *report.attention))
    assert {row["status"] for row in legacy_outbox_snapshot(store)} == {
        "failed", "completed", "skipped"
    }


def test_an_executed_send_with_no_delivery_record_is_reported(tmp_path, monkeypatch):
    """Nothing rebuilds a delivery any more, so a missing one must be visible.

    The sweep that used to fill these in wrote seven rows for sends that never
    happened, and it existed only because the live write had been broken for
    months. The gap is reported and left alone: filling it in is how a failure
    to send becomes a record of sending.
    """
    from app.quality_gate import _check_delivery_records

    database = tmp_path / "delivery.sqlite3"
    store = AutoReplyStore(database)
    store.enqueue_reply_task(
        conversation_id="cid-1", conversation_title="Group", single_chat=False,
        trigger_message_id="trigger-1", trigger_create_time="2026-09-18 01:00:00",
        trigger_sender="Derek", trigger_text="请回复",
    )
    task = store.claim_reply_tasks(limit=1)[0]
    consumer = store.claim_agent_run(
        task.id, task.execution_generation, role=AgentRole.CONSUMER,
        proposal_revision=0, turn_attempt=0, parent_agent_run_id=None,
        operation_id="", owner="consumer",
    ).run
    audit = store.claim_agent_run(
        task.id, task.execution_generation, role=AgentRole.AUDIT,
        proposal_revision=0, turn_attempt=0, parent_agent_run_id=consumer.id,
        operation_id="op-1", owner="audit",
    ).run
    native_result = {
        "outcome": "executed", "risk": "low", "confidence": 1.0,
        "rule_coverage": 1.0, "information_completeness": 1.0,
        "summary": "sent", "proposal_revision": 0, "feedback": None,
        "external_result": {"operation_id": "op-1",
            "live_result_reference": {"open_task_id": "openTask-1"}},
        "error": {"code": "", "retryable": False, "authorization_required": False},
    }
    store.complete_agent_run(audit.id, native_result, owner="audit")
    monkeypatch.setattr(
        "app.native_trajectory.read_native_result_json",
        lambda _db, _row: json.dumps(native_result),
    )

    with sqlite3.connect(database) as db:
        db.row_factory = sqlite3.Row
        violations: list = []
        coverage = _check_delivery_records(db, violations)

    assert [item.code for item in violations] == ["executed_without_record"]
    assert violations[0].count == 1
    assert "do not backfill" in violations[0].detail
    assert coverage == {"checked": 1, "unavailable": 0}


def test_missing_native_delivery_evidence_is_reported_as_coverage_not_success(tmp_path):
    from app.quality_gate import _check_delivery_records

    store = AutoReplyStore(tmp_path / "delivery.sqlite3")
    with store._connect() as db:
        task_id = _insert_canonical_reply_task(db, channel='dingtalk', single_chat=0, conversation_id='c', conversation_title='Group', trigger_message_id='m', trigger_create_time='2026-10-10', trigger_sender='Derek', trigger_text='reply').lastrowid
        insert_run(
            db, 'agent_runs', {
                'task_id': task_id,
                'execution_generation': 'initial',
                'role': 'audit',
                'status': 'completed',
                'completed_at': db.execute("select datetime('now')").fetchone()[0],
            },
        )
    with store._connect() as db:
        issues: list = []
        coverage = _check_delivery_records(db, issues)
    assert coverage == {"checked": 0, "unavailable": 1}
    assert issues == []


def _runtime_sample(store, *, outcome, recorded_at, fallback_code=""):
    with store._connect() as db:
        db.execute(
            "insert into email_classifier_runtime_samples "
            "(model_id,outcome,fallback_code,cache_hit,runtime_warm,queue_ms,http_ms,"
            "embedding_ms,head_ms,total_ms,created_at) values(?,?,?,?,?,?,?,?,?,?,?)",
            ('email-model-1', outcome, fallback_code, 1, 1, 0, 0, 0, 1.0, 1.0,
             recorded_at),
        )


def test_an_email_model_that_raises_instead_of_deciding_is_a_violation(tmp_path):
    """A schema the runtime cannot read sent every message to the Agent silently."""

    store = AutoReplyStore(tmp_path / "model-failing.sqlite3")
    EmailStore(store.path)
    recent = (NOW - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
    for _ in range(3):
        _runtime_sample(store, outcome="failure", recorded_at=recent,
                        fallback_code="ValueError")

    report = scan_hourly_quality(store.path, now=NOW)

    failing = [
        issue for issue in report.violations
        if issue.source == "email_classifier_runtime_samples"
    ]
    assert len(failing) == 1
    assert failing[0].code == "model_failing"
    assert failing[0].count == 3
    assert report.ok is False


def test_email_model_recovers_after_a_later_successful_decision(tmp_path):
    store = AutoReplyStore(tmp_path / "model-recovered.sqlite3")
    EmailStore(store.path)
    failed_at = (NOW - timedelta(minutes=6)).strftime("%Y-%m-%d %H:%M:%S")
    recovered_at = (NOW - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
    _runtime_sample(
        store,
        outcome="failure",
        recorded_at=failed_at,
        fallback_code="OnlineEmbeddingBatchError",
    )
    _runtime_sample(store, outcome="success", recorded_at=recovered_at)

    report = scan_hourly_quality(store.path, now=NOW)

    assert not any(
        issue.source == "email_classifier_runtime_samples"
        and issue.code == "model_failing"
        for issue in report.violations
    )


def test_an_email_model_that_mostly_defers_is_attention_not_a_violation(tmp_path):
    """Handing unsure mail back is the design; doing it for most mail is news."""

    store = AutoReplyStore(tmp_path / "model-unsure.sqlite3")
    EmailStore(store.path)
    recent = (NOW - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
    for _ in range(7):
        _runtime_sample(store, outcome="rejected", recorded_at=recent,
                        fallback_code="model_rejected")
    for _ in range(3):
        _runtime_sample(store, outcome="success", recorded_at=recent)

    report = scan_hourly_quality(store.path, now=NOW)

    assert not any(
        issue.source == "email_classifier_runtime_samples"
        for issue in report.violations
    )
    deferred = [
        issue for issue in report.attention
        if issue.source == "email_classifier_runtime_samples"
    ]
    assert len(deferred) == 1
    assert deferred[0].code == "model_rarely_decides"
    assert deferred[0].count == 7


def test_a_model_deciding_most_of_its_mail_is_not_reported(tmp_path):
    store = AutoReplyStore(tmp_path / "model-healthy.sqlite3")
    EmailStore(store.path)
    recent = (NOW - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
    for _ in range(8):
        _runtime_sample(store, outcome="success", recorded_at=recent)
    for _ in range(2):
        _runtime_sample(store, outcome="rejected", recorded_at=recent,
                        fallback_code="model_rejected")

    report = scan_hourly_quality(store.path, now=NOW)

    assert not any(
        issue.source == "email_classifier_runtime_samples"
        for issue in (*report.violations, *report.attention)
    )


def test_an_idle_email_model_is_not_mistaken_for_a_broken_one(tmp_path):
    """No samples means no mail was seen, which is not a finding."""

    store = AutoReplyStore(tmp_path / "model-idle.sqlite3")
    EmailStore(store.path)

    report = scan_hourly_quality(store.path, now=NOW)

    assert "email_classifier_runtime_samples" in report.checked_sources
    assert not any(
        issue.source == "email_classifier_runtime_samples"
        for issue in (*report.violations, *report.attention)
    )


def _activation_file(root, *, mode="model_primary"):
    root.mkdir(parents=True, exist_ok=True)
    (root / "online-active.json").write_text(
        json.dumps({"mode": mode, "model_id": "email-model-1"}), encoding="utf-8"
    )


def test_an_activated_model_the_service_no_longer_runs_is_a_violation(tmp_path):
    """The file said model_primary for days while every message went to the Agent."""

    store = AutoReplyStore(tmp_path / "activated-off.sqlite3")
    EmailStore(store.path)
    _activation_file(store.path.parent / "email-models")

    report = scan_hourly_quality(store.path, now=NOW)

    found = [
        issue for issue in report.violations
        if issue.source == "email_model_activation"
    ]
    assert len(found) == 1
    assert found[0].code == "activated_model_not_deciding"
    assert report.ok is False


def test_an_agent_primary_activation_file_is_not_a_finding(tmp_path):
    store = AutoReplyStore(tmp_path / "activation-agent.sqlite3")
    EmailStore(store.path)
    _activation_file(store.path.parent / "email-models", mode="agent_primary")

    report = scan_hourly_quality(store.path, now=NOW)

    assert not any(
        issue.source == "email_model_activation" for issue in report.violations
    )


def test_no_activation_file_is_not_a_finding(tmp_path):
    store = AutoReplyStore(tmp_path / "never-activated.sqlite3")
    EmailStore(store.path)

    report = scan_hourly_quality(store.path, now=NOW)

    assert not any(
        issue.source == "email_model_activation" for issue in report.violations
    )


def test_quality_delivery_requires_exact_current_actions_declaration(tmp_path):
    from app.quality_gate import _check_memory_write_queue

    store = AutoReplyStore(tmp_path / "quality-final-action-declaration.sqlite3")
    with store._connect() as db:
        _check_memory_write_queue(db, [], [])
        db.execute("create index unexpected_quality_action_index on actions(id)")
        with pytest.raises(sqlite3.IntegrityError, match="unsupported or mixed Attempt/Memory action schema"):
            _check_memory_write_queue(db, [], [])


def _feedback_on_attempt(tmp_path, *, send_status, task_updated_at, received_at):
    from app.quality_gate import _check_feedback

    store = AutoReplyStore(tmp_path / "recovered-feedback.sqlite3")
    with store._connect() as db:
        _insert_canonical_reply_task(db, channel='dingtalk', conversation_id='conversation', conversation_title='group', single_chat=0, trigger_message_id='message', trigger_create_time='2026-08-07 00:00:00', trigger_sender='sender', trigger_text='trigger', status='done', updated_at=task_updated_at)
        attempt_id = insert_action(db, "reply_attempts", {
            "conversation_id": "conversation", "conversation_title": "group",
            "trigger_message_id": "message", "trigger_sender": "sender",
            "trigger_text": "trigger", "action": "agent_run",
            "sensitivity_kind": "general", "send_status": send_status,
            "updated_at": "2026-08-07 00:10:00",
        }).lastrowid
    store.upsert_feedback_event(
        key=f"manual:{attempt_id}", feedback_token="", received_at=received_at
    )
    violations, attention = [], []
    with store._connect() as db:
        _check_feedback(db, violations, attention)
    return (
        [(item.code, item.count) for item in violations],
        [(item.code, item.count) for item in attention],
    )


def test_feedback_on_a_failed_attempt_whose_trigger_later_finished_is_attention(tmp_path):
    assert _feedback_on_attempt(
        tmp_path, send_status="failed",
        task_updated_at="2026-08-07 00:50:00", received_at="2026-08-07T00:20:00+00:00",
    ) == ([], [("recovered_unresolved", 1)])


def test_feedback_on_a_sent_attempt_stays_an_error_even_if_the_task_is_done(tmp_path):
    assert _feedback_on_attempt(
        tmp_path, send_status="sent",
        task_updated_at="2026-08-07 00:50:00", received_at="2026-08-07T00:20:00+00:00",
    ) == ([("unresolved", 1)], [])


def test_feedback_after_the_task_finished_stays_an_error(tmp_path):
    assert _feedback_on_attempt(
        tmp_path, send_status="failed",
        task_updated_at="2026-08-07 00:15:00", received_at="2026-08-07T00:20:00+00:00",
    ) == ([("unresolved", 1)], [])


def test_oa_quality_ignores_unrelated_receipt_metadata(tmp_path):
    from app.action_entity_storage import create_action, append_action_receipt
    from app.oa_history_normalization import normalize_oa_history
    from app.reply_receipt_reference import add_reference
    store = AutoReplyStore(tmp_path / 'state.sqlite3')
    attempt_id = store.record_reply_attempt(
        conversation_id='c', conversation_title='group', trigger_message_id='m',
        trigger_sender='s', trigger_text='t', action='oa_approval', sensitivity_kind='normal',
        oa_process_instance_id='p', oa_task_id='t', oa_action_result_json='{"success":false}',
        send_status='failed',
    )
    with store._connect() as db:
        action = create_action(db, values={})
        receipt = append_action_receipt(db, action['id'], values={'provider_result_json': '{"success":false}'})
        add_reference(db, attempt_id=attempt_id, receipt_id=receipt, expected_body='{"success":false}')
        append_action_receipt(db, action['id'], values={
            'provider_receipt_id': receipt, 'operation': 'approve', 'status': 'done',
            'target': '{"process_instance_id":"p","task_id":"t"}',
            'outcome_json': '{"success":1}',
        })
        normalize_oa_history(db)
    report = scan_hourly_quality(store.path, now=NOW)
    assert any(issue.source == 'reply_attempts' for issue in report.violations)

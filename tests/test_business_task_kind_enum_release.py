"""Business/Task kind enum release: real data survives the DDL-only round trip."""
import sqlite3

import pytest

from app.business_candidate_storage import insert_business_candidate
from app.business_source_reader import SourceVersionBinding
from app.business_storage import insert_business
from app.provenance_storage import insert_signal_version
from app.task_entity_storage import create_task
from app.task_semantic_service import SourceSignal
from tests.support.store30_1_source import source_database

NOW = "2026-01-01T00:00:00+00:00"

_TASK_PARAMETERS = {
    "reply": {},
    "work_summary": {},
    "meeting_alignment": {"meeting_id": "m1"},
    "okr_review": {
        "conversation_id": "c", "conversation_title": "t", "period_end": "e",
        "period_label": "l", "period_start": "s", "trigger_message_id": "m",
        "trigger_sender": "u", "trigger_text": "text",
    },
    "okr_analysis": {"manager_user_id": "u", "source_digest": "d", "week_end": "w"},
    "email_classification": {},
    "feedback_processing": {},
    "workbench_turn": {},
}


def _seed_every_kind(db):
    """Insert one row per current business kind and per current task kind."""
    db.row_factory = sqlite3.Row
    if not db.in_transaction:
        db.execute("begin")
    anchor_id = insert_business(db, "anchor", {
        "id": None, "anchor_type": "project", "anchor_ref": "ref-a", "title": "anchor a",
    }).lastrowid
    project_id = insert_business(db, "project", {
        "id": None, "canonical_anchor_id": anchor_id, "title": "project a", "registry_source": "test",
    }).lastrowid
    insert_business(db, "project_context_revision", {
        "id": None, "project_id": project_id, "context_json": "{}", "evidence_json": "[]",
    })
    cluster_id = insert_business(db, "work_cluster", {"id": None, "title": "cluster a"}).lastrowid
    work_project_id = insert_business(db, "work_project", {"id": None, "title": "work project a"}).lastrowid
    insert_business(db, "work_todo", {"id": None, "project_id": work_project_id, "title": "work todo a"})
    insert_business(db, "service_bugfix_candidate", {
        "id": None, "feedback_event_key": "fk1", "title": "bug", "reason": "r", "feedback_comment": "c",
    })
    insert_business(db, "todo_evidence_candidate", {
        "id": None, "project_id": project_id, "todo_id": 1,
        "source_type": "minutes", "source_ref": "ref", "dedupe_key": "dk1",
    })
    insert_business(db, "task", {"id": None, "title": "sim task", "stage": "candidate"})

    signal = SourceSignal(source_type="minutes", source_ref="ref", evidence_text="evidence", dedupe_key="dk-signal")
    binding = SourceVersionBinding.from_signal(signal)
    signal_id = insert_signal_version(
        db, binding, conversation_title="", context_json="{}", dedupe_key="dk-signal", created_at=NOW,
    )
    insert_business_candidate(db, "attention_item", {
        "id": None, "stable_key": "sk1", "category": "fyi", "title": "attn",
        "why_attention": "why", "current_state": "state", "ceo_action": "action",
        "anchor_id": anchor_id, "evidence_signal_id": signal_id,
    })
    insert_business_candidate(db, "project_candidate", {
        "id": None, "cluster_id": cluster_id, "title": "proj candidate", "reason": "reason",
    })
    insert_business_candidate(db, "wechat_memory_candidate", {
        "id": None, "import_run_id": "run1", "account_id": "acct", "statement": "stmt",
        "category": "other", "confidence": 0.5, "sensitivity": "low",
    })

    for kind, parameters in _TASK_PARAMETERS.items():
        create_task(db, values={"kind": kind, "status": "queued", "created_at": NOW, "updated_at": NOW},
                    parameters=parameters)
    db.commit()


def _snapshot(db):
    return (
        [tuple(row) for row in db.execute("select * from business order by id")],
        [tuple(row) for row in db.execute("select * from tasks order by id")],
    )


def test_exact_predecessor_round_trip(tmp_path):
    from pathlib import Path
    from app.current_schema_manifest import schema_objects, schema_is_current
    from app.store_schema_release import prepare_database_schema_release

    path = tmp_path / "source.sqlite3"
    source_database(path)
    with sqlite3.connect(path) as db:
        before = schema_objects(db)
    release = prepare_database_schema_release(Path(__file__).parents[1], path)
    release.publish()
    with sqlite3.connect(path) as db:
        assert schema_is_current(db)
    release.rollback()
    with sqlite3.connect(path) as db:
        assert schema_objects(db) == before


def test_every_kind_round_trip_preserves_data(tmp_path):
    from app.business_task_kind_enum_release import prepare_business_task_kind_enum_release
    from app.current_schema_manifest import require_current_pair, schema_objects

    path = tmp_path / "every-kind.sqlite3"
    source_database(path)
    with sqlite3.connect(path) as db:
        _seed_every_kind(db)
        before_schema = schema_objects(db)
        before_data = _snapshot(db)
        assert len(before_data[0]) == 12 and len(before_data[1]) == 8

    release = prepare_business_task_kind_enum_release(path)
    release.publish()
    with sqlite3.connect(path) as db:
        assert _snapshot(db) == before_data
        assert "record_type in" not in db.execute(
            "select sql from sqlite_master where name='business'").fetchone()[0]
        assert "kind IN" not in db.execute(
            "select sql from sqlite_master where name='tasks'").fetchone()[0]
    require_current_pair(path)

    release.rollback()
    with sqlite3.connect(path) as db:
        assert schema_objects(db) == before_schema
        assert _snapshot(db) == before_data


def test_interrupted_release_rolls_back_schema_and_data(tmp_path, monkeypatch):
    from app import business_task_kind_enum_release as module
    from app.current_schema_manifest import schema_objects

    path = tmp_path / "atomic.sqlite3"
    source_database(path)
    with sqlite3.connect(path) as db:
        _seed_every_kind(db)
        before = (schema_objects(db), _snapshot(db))

    release = module.prepare_business_task_kind_enum_release(path)

    def fail(*_args):
        raise RuntimeError("interrupted publication")

    monkeypatch.setattr(module, "_write_marker", fail)
    with pytest.raises(RuntimeError, match="interrupted"):
        release.publish()
    with sqlite3.connect(path) as db:
        assert (schema_objects(db), _snapshot(db)) == before

"""Generic activity validation and Skill-selected document destinations/readback."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.agent_cli import build_role_server
from app.store import AutoReplyStore


@pytest.fixture(autouse=True)
def isolate_task_artifact_roots(tmp_path, monkeypatch):
    monkeypatch.setattr("app.task_artifacts.TASK_ARTIFACT_ROOT", tmp_path / "task-artifacts")
    monkeypatch.setattr("app.config.workspace_path", lambda: tmp_path / "workspace")


@pytest.fixture
def scheduled_task(tmp_path):
    store = AutoReplyStore(tmp_path / "runtime-activity.sqlite3")
    task = store.ensure_reply_task(
        channel="scheduled",
        conversation_id="scheduled-task:1",
        conversation_title="Report",
        single_chat=True,
        trigger_message_id="run",
        trigger_create_time="2026-10-07 00:00:00",
        trigger_sender="scheduler",
        trigger_text="Read activity.",
    )
    return store, task.id


@pytest.mark.parametrize("role", ["consumer", "audit"])
def test_service_activity_tool_uses_schema_only_email_validation(
    monkeypatch, role, scheduled_task
):
    import app.email_store as email_store_module
    import app.service_activity as service_activity

    validations = []
    real_email_store = email_store_module.EmailStore
    store, task_id = scheduled_task

    def track_email_store(path, **kwargs):
        validations.append(kwargs.get("validate_rows", True))
        return real_email_store(path, **kwargs)

    monkeypatch.setattr(email_store_module, "EmailStore", track_email_store)
    monkeypatch.setattr(
        "app.agent_cli._bound_scheduled_run",
        lambda *args: (
            store,
            SimpleNamespace(id=42, scheduled_for=datetime(2026, 10, 7, tzinfo=UTC)),
        ),
    )
    calls = []

    def collect(bound_store, mail_store, start, end, sources):
        calls.append(
            (bound_store, isinstance(mail_store, real_email_store), start, end, sources)
        )
        return {"validated": True}

    monkeypatch.setattr(service_activity, "collect_service_activity", collect)
    tool = (
        build_role_server(role, db_path=store.path, task_id=task_id)
        ._tool_manager.get_tool("read_service_activity")
        .fn
    )
    result = tool("2026-10-06T00:00:00+00:00", "2026-10-07T00:00:00+00:00", ["emails"])

    assert result == {"validated": True}
    assert validations == [False]
    assert calls == [
        (
            store,
            True,
            datetime(2026, 10, 6, tzinfo=UTC),
            datetime(2026, 10, 7, tzinfo=UTC),
            ["emails"],
        )
    ]


@pytest.mark.parametrize(
    "start,end,sources,error",
    [
        ("2026-10-06T00:00:00", "2026-10-07T00:00:00+00:00", [], "aware"),
        ("2026-10-07T00:00:00+00:00", "2026-10-06T00:00:00+00:00", [], "start < end"),
        (
            "2026-10-06T00:00:00+00:00",
            "2026-10-07T00:00:00+00:00",
            ["unknown"],
            "unknown activity source",
        ),
    ],
)
def test_generic_activity_tool_rejects_invalid_interval_or_source(
    monkeypatch, start, end, sources, error, scheduled_task
):
    monkeypatch.setattr(
        "app.agent_cli._bound_scheduled_run",
        lambda *args: (
            object(),
            SimpleNamespace(id=42, scheduled_for=datetime(2026, 10, 7, tzinfo=UTC)),
        ),
    )
    monkeypatch.setattr("app.email_store.EmailStore", lambda *args, **kwargs: object())
    store, task_id = scheduled_task
    tool = (
        build_role_server("audit", db_path=store.path, task_id=task_id)
        ._tool_manager.get_tool("read_service_activity")
        .fn
    )
    with pytest.raises(ValueError, match=error):
        tool(start, end, sources)


def test_scheduled_activity_rejects_window_after_trigger_before_read(
    monkeypatch, scheduled_task
):
    scheduled_for = datetime(2026, 10, 7, 13, tzinfo=UTC)
    monkeypatch.setattr(
        "app.agent_cli._bound_scheduled_run",
        lambda *args: (object(), SimpleNamespace(id=42, scheduled_for=scheduled_for)),
    )
    monkeypatch.setattr(
        "app.email_store.EmailStore",
        lambda *args, **kwargs: pytest.fail("provider access must not begin"),
    )
    store, task_id = scheduled_task
    tool = (
        build_role_server("consumer", db_path=store.path, task_id=task_id)
        ._tool_manager.get_tool("read_service_activity")
        .fn
    )

    with pytest.raises(ValueError, match="cannot end after scheduled_for"):
        tool(
            "2026-10-06T13:00:00+00:00",
            "2026-10-07T16:00:00+00:00",
            ["meetings"],
        )

"""Native SQL boundaries for scheduled trigger occurrences."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping


def historical_zero_result(command: str, summary: str) -> bool:
    """Recognize only complete, frozen historical zero-output summaries."""
    expected = {
        "email-message-check-once": {"accounts", "discovered", "failures"},
        "produce-once": {"queued"},
        "calendar-invites-once": {"queued"},
        "wechat-produce-once": {"queued"},
        "scan-oa-approvals": {"queued"},
        "scan-meeting-todos-once": {"queued"},
        "request-minutes-access": {
            "discovered", "requested", "already_requested", "readable",
            "unresolved", "failed",
        },
        "sync-minutes-once": {
            "discovered", "synced", "skipped", "permission_requested",
            "permission_pending", "failed",
        },
    }.get(command)
    if expected is None:
        return False
    fields = summary.split()
    prefix = ["wechat", "produce-once"] if command == "wechat-produce-once" else [command]
    if fields[:len(prefix)] != prefix:
        return False
    values = {}
    for field in fields[len(prefix):]:
        key, separator, value = field.partition("=")
        if not separator or key not in expected or key in values or not value.isdecimal():
            return False
        values[key] = int(value)
    if set(values) != expected:
        return False
    nonzero_allowed = {"accounts"} if command == "email-message-check-once" else set()
    return all(value == 0 for key, value in values.items() if key not in nonzero_allowed)


OCCURRENCE_COLUMNS = (
    "id, event_id, scheduled_task_id, trigger_kind, scheduled_for, "
    "first_scheduled_for, occurrence_count, dispatch_status, "
    "skip_or_error_reason, "
    "(select schedule_config_snapshot_json from configs "
    "where schedule_snapshot_public_id=snapshot_id) as snapshot_json, "
    "execution_kind, execution_id, lease_owner, lease_expires_at, "
    "created_at, dispatched_at, result_summary"
)


def insert_occurrence(db: sqlite3.Connection, values: Mapping[str, object]):
    fields = tuple(values)
    columns = ",".join(fields)
    placeholders = ",".join("?" for _ in fields)
    return db.execute(
        f"insert into schedule_occurrences({columns}) values({placeholders})",
        tuple(values[field] for field in fields),
    )


def occurrence_query(where: str = "", *, order: str = "", limit: str = "") -> str:
    suffix = (" where " + where if where else "")
    suffix += (" order by " + order if order else "")
    suffix += (" limit " + limit if limit else "")
    return f"select {OCCURRENCE_COLUMNS} from schedule_occurrences{suffix}"


def scheduled_service_recovery_sql(conversation: str, event: str, created_at: str) -> str:
    """A later completion of the same scheduled command resolves its bound incident."""
    return f"""
        exists (
            select 1
            from schedule_occurrences as failed_run
            join configs as failed_config on failed_config.schedule_snapshot_public_id=failed_run.snapshot_id
                and failed_config.record_type='scheduled_task_config_versions'
            join schedule_occurrences as recovered_run on recovered_run.scheduled_task_id=failed_run.scheduled_task_id
                and recovered_run.id>failed_run.id
            join configs as recovered_config on recovered_config.schedule_snapshot_public_id=recovered_run.snapshot_id
                and recovered_config.record_type='scheduled_task_config_versions'
            where failed_run.event_id={event}
                and {conversation}='scheduled-task:' || cast(failed_run.scheduled_task_id as text)
                and recovered_run.dispatch_status='dispatched'
                and recovered_run.execution_kind='service_command'
                and coalesce(recovered_run.execution_id, '')<>''
                and recovered_run.execution_id=json_extract(failed_config.schedule_config_snapshot_json, '$.command')
                and recovered_run.execution_id=json_extract(recovered_config.schedule_config_snapshot_json, '$.command')
                and datetime(recovered_run.dispatched_at)>=datetime({created_at})
        )
    """

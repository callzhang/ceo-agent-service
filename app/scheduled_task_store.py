"""Read projections for configured schedules and their recorded occurrences."""

import sqlite3
from collections.abc import Sequence

from app.action_storage import REPLY_ATTEMPT_COMMON_SQL
from app.agent_cron.models import (
    ScheduledTask, ScheduledTaskRun, ScheduledTaskSnapshot,
    canonical_capabilities_json, canonical_json_object,
    decode_capabilities_json, decode_json_object, parse_utc_datetime,
)
from app.configs_definitions import config_projection
from app.schedules_definitions import schedule_projection


_SCHEDULED_TASK_RUN_ID_JSON_PATHS = (
    "$.scheduled_consumer.scheduled_task_run_id",
    "$.raw_payload.scheduled_consumer.scheduled_task_run_id",
    "$.context.trigger_raw_payload.scheduled_task_run_id",
)
# Trigger producers emit exactly one of these shapes. Fixed precedence keeps a
# malformed mixed-shape payload from linking one input to multiple Trigger runs.
_SCHEDULED_TASK_RUN_ID_FROM_INPUT_SQL = (
    "case when inputs.input_compacted=1 then "
    "case when json_type(inputs.input_provenance_json, '$.source.scheduled_task_run_id')='integer' "
    "then json_extract(inputs.input_provenance_json, '$.source.scheduled_task_run_id') end "
    "when json_valid(inputs.trigger_message_json) then coalesce("
    + ", ".join(
        "case when json_type(inputs.trigger_message_json, "
        f"'{path}')='integer' then json_extract(inputs.trigger_message_json, "
        f"'{path}') end"
        for path in _SCHEDULED_TASK_RUN_ID_JSON_PATHS
    )
    + ") end"
)


class ScheduledTaskStoreMixin:
    """Resolve scheduling records with the same snapshots as trigger writers."""

    @classmethod
    def _scheduled_task_from_row(
        cls,
        db: sqlite3.Connection,
        row: sqlite3.Row,
    ) -> ScheduledTask:
        deleted_at = row["deleted_at"]
        task_id = int(row["id"])
        runtime_options_json = canonical_json_object(
            decode_json_object(
                str(row["runtime_options_json"]),
                field="scheduled task runtime options",
            ),
            field="scheduled task runtime options",
        )
        required_runtime_capabilities_json = canonical_capabilities_json(
            decode_capabilities_json(
                str(row["required_runtime_capabilities_json"]),
                field="scheduled task required runtime capabilities",
            ),
            field="scheduled task required runtime capabilities",
        )
        return ScheduledTask(
            id=task_id,
            migration_key=(
                str(row["migration_key"])
                if row["migration_key"] is not None
                else None
            ),
            name=str(row["name"]),
            description=str(row["description"] or row["name"]),
            prompt=str(row["prompt"]),
            command=str(row["command"]),
            cron_expression=str(row["cron_expression"]),
            timezone_name=str(row["timezone"]),
            runtime_id=str(row["runtime_id"]),
            runtime_options_json=runtime_options_json,
            required_runtime_capabilities_json=(
                required_runtime_capabilities_json
            ),
            working_directory=str(row["working_directory"]),
            enabled=bool(row["enabled"]),
            notify_on_completion=bool(row["notify_on_completion"]),
            version=int(row["version"]),
            skill_refs=cls._scheduled_task_skill_refs_in_connection(db, task_id),
            created_at=parse_utc_datetime(
                row["created_at"], field="scheduled task created_at"
            ),
            updated_at=parse_utc_datetime(
                row["updated_at"], field="scheduled task updated_at"
            ),
            deleted_at=(
                parse_utc_datetime(deleted_at, field="scheduled task deleted_at")
                if deleted_at is not None
                else None
            ),
        )

    @staticmethod
    def _scheduled_task_columns() -> str:
        return (
            "id, migration_key, name, description, prompt, command, cron_expression, timezone, "
            "runtime_id, runtime_options_json, working_directory, enabled, notify_on_completion, "
            "required_runtime_capabilities_json, "
            "version, created_at, updated_at, deleted_at"
        )

    def get_scheduled_task(
        self,
        task_id: int,
        *,
        include_deleted: bool = False,
    ) -> ScheduledTask | None:
        deleted_filter = "" if include_deleted else " and deleted_at is null"
        with self._connect() as db:
            row = db.execute(
                f"select {self._scheduled_task_columns()} "
                f"from ({schedule_projection()}) where id=?{deleted_filter}",
                (task_id,),
            ).fetchone()
            return self._scheduled_task_from_row(db, row) if row is not None else None

    def list_scheduled_tasks(
        self,
        *,
        include_deleted: bool = False,
    ) -> tuple[ScheduledTask, ...]:
        deleted_filter = "" if include_deleted else " where deleted_at is null"
        with self._connect() as db:
            rows = db.execute(
                f"select {self._scheduled_task_columns()} from ({schedule_projection()})"
                f"{deleted_filter} order by id"
            ).fetchall()
            return tuple(self._scheduled_task_from_row(db, row) for row in rows)

    def scheduled_task_ids_for_reply_tasks(
        self, reply_task_ids: tuple[int, ...]
    ) -> dict[int, int]:
        """Map a reply task id to the scheduled task that queued it, if any.

        Derek, 2026-09-27: a queue row for a scheduled task's own reply task
        had nowhere to link while it was still running (no Attempt exists
        yet), so History sent it to the generic Status page. It belongs on
        that scheduled task's own run history instead.
        """
        if not reply_task_ids:
            return {}
        placeholders = ",".join("?" for _ in reply_task_ids)
        with self._connect() as db:
            rows = db.execute(
                f"""
                select execution_id, scheduled_task_id
                from schedule_occurrences as scheduled_task_runs
                where execution_kind='reply_task' and execution_id in ({placeholders})
                order by id
                """,
                reply_task_ids,
            ).fetchall()
        # A reply task is queued by at most one scheduled task run; keep the
        # latest if a stale row is ever reused.
        return {int(row["execution_id"]): int(row["scheduled_task_id"]) for row in rows}

    @staticmethod
    def _scheduled_task_run_columns(alias: str = "scheduled_task_runs") -> str:
        from app.scheduled_occurrence_storage import OCCURRENCE_COLUMNS
        if alias == "scheduled_task_runs":
            return OCCURRENCE_COLUMNS
        return (
            f"{alias}.id, {alias}.event_id, {alias}.scheduled_task_id, "
            f"{alias}.trigger_kind, {alias}.scheduled_for, "
            f"{alias}.first_scheduled_for, {alias}.occurrence_count, "
            f"{alias}.dispatch_status, {alias}.skip_or_error_reason, "
            f"(select schedule_config_snapshot_json from configs where "
            f"schedule_snapshot_public_id={alias}.snapshot_id) as snapshot_json, "
            f"{alias}.execution_kind, {alias}.execution_id, {alias}.lease_owner, "
            f"{alias}.lease_expires_at, {alias}.created_at, "
            f"{alias}.dispatched_at, {alias}.result_summary"
        )

    @classmethod
    def _scheduled_task_run_from_row(cls, row: sqlite3.Row) -> ScheduledTaskRun:
        lease_expires_at = row["lease_expires_at"]
        dispatched_at = row["dispatched_at"]
        try:
            snapshot = ScheduledTaskSnapshot.from_json(str(row["snapshot_json"]))
        except ValueError as exc:
            raise ValueError("scheduled task run snapshot is invalid") from exc
        scheduled_task_id = int(row["scheduled_task_id"])
        if snapshot.task_id != scheduled_task_id:
            raise ValueError("scheduled task run snapshot task identity is invalid")
        return ScheduledTaskRun(
            id=int(row["id"]),
            event_id=str(row["event_id"]),
            scheduled_task_id=scheduled_task_id,
            trigger_kind=str(row["trigger_kind"]),
            scheduled_for=parse_utc_datetime(
                row["scheduled_for"], field="scheduled task run scheduled_for"
            ),
            first_scheduled_for=parse_utc_datetime(
                row["first_scheduled_for"],
                field="scheduled task run first_scheduled_for",
            ),
            occurrence_count=int(row["occurrence_count"]),
            dispatch_status=str(row["dispatch_status"]),
            skip_or_error_reason=str(row["skip_or_error_reason"]),
            snapshot=snapshot,
            execution_kind=str(row["execution_kind"]),
            execution_id=str(row["execution_id"]),
            result_summary=str(row["result_summary"]),
            lease_owner=str(row["lease_owner"]),
            lease_expires_at=(
                parse_utc_datetime(
                    lease_expires_at,
                    field="scheduled task run lease_expires_at",
                )
                if lease_expires_at is not None
                else None
            ),
            created_at=parse_utc_datetime(
                row["created_at"], field="scheduled task run created_at"
            ),
            dispatched_at=(
                parse_utc_datetime(
                    dispatched_at,
                    field="scheduled task run dispatched_at",
                )
                if dispatched_at is not None
                else None
            ),
        )

    def list_scheduled_task_runs(
        self,
        task_id: int,
    ) -> tuple[ScheduledTaskRun, ...]:
        with self._connect() as db:
            rows = db.execute(
                f"select {self._scheduled_task_run_columns()} "
                f"from schedule_occurrences as scheduled_task_runs where scheduled_task_id=? order by id",
                (task_id,),
            ).fetchall()
        return tuple(self._scheduled_task_run_from_row(row) for row in rows)

    def get_scheduled_task_run(self, run_id: int) -> ScheduledTaskRun | None:
        if type(run_id) is not int or run_id <= 0:
            raise ValueError("scheduled task run id must be positive")
        with self._connect() as db:
            row = db.execute(
                f"select {self._scheduled_task_run_columns()} "
                f"from schedule_occurrences as scheduled_task_runs where id=?", (run_id,),
            ).fetchone()
        return self._scheduled_task_run_from_row(row) if row is not None else None

    def has_later_scheduled_service_success(self, run: ScheduledTaskRun) -> bool:
        """Require a completed receipt for the same schedule and command."""
        with self._connect() as db:
            return db.execute(
                "select 1 from schedule_occurrences where scheduled_task_id=? "
                "and (scheduled_for>? or (scheduled_for=? and id>?)) "
                "and dispatch_status='dispatched' and execution_kind='service_command' "
                "and execution_id=? and dispatched_at is not null limit 1",
                (run.scheduled_task_id, run.scheduled_for.isoformat(),
                 run.scheduled_for.isoformat(), run.id, run.snapshot.command),
            ).fetchone() is not None

    def get_scheduled_task_run_for_reply_execution(
        self, reply_task_id: int
    ) -> ScheduledTaskRun | None:
        if type(reply_task_id) is not int or reply_task_id <= 0:
            raise ValueError("scheduled reply execution id must be positive")
        with self._connect() as db:
            row = db.execute(
                f"select {self._scheduled_task_run_columns()} "
                f"from schedule_occurrences as scheduled_task_runs where execution_kind='reply_task' "
                "and cast(execution_id as integer)=? order by id desc limit 1",
                (reply_task_id,),
            ).fetchone()
        return self._scheduled_task_run_from_row(row) if row is not None else None

    def latest_scheduled_task_overlap_candidate(
        self,
        task_id: int,
    ) -> ScheduledTaskRun | None:
        """Return the latest pending trigger or linked execution fact."""
        with self._connect() as db:
            row = db.execute(
                f"select {self._scheduled_task_run_columns()} "
                f"from schedule_occurrences as scheduled_task_runs where scheduled_task_id=? and ("
                "dispatch_status='pending' or "
                "(execution_kind<>'' and execution_id<>'')) "
                "order by id desc limit 1",
                (task_id,),
            ).fetchone()
        return self._scheduled_task_run_from_row(row) if row is not None else None

    def latest_scheduled_task_runs(
        self,
        task_ids: Sequence[int],
    ) -> dict[int, ScheduledTaskRun]:
        normalized_ids = tuple(task_ids)
        if any(type(task_id) is not int or task_id <= 0 for task_id in normalized_ids):
            raise ValueError("scheduled task ids must be positive integers")
        if not normalized_ids:
            return {}
        placeholders = ",".join("?" for _ in normalized_ids)
        with self._connect() as db:
            rows = db.execute(
                f"""
                select {self._scheduled_task_run_columns("run")}
                  from schedule_occurrences as run
                 where run.scheduled_task_id in ({placeholders})
                   and run.id = (
                       select max(latest.id)
                         from schedule_occurrences as latest
                        where latest.scheduled_task_id=run.scheduled_task_id
                   )
                 order by run.scheduled_task_id
                """,
                normalized_ids,
            ).fetchall()
        runs = tuple(self._scheduled_task_run_from_row(row) for row in rows)
        return {run.scheduled_task_id: run for run in runs}

    def list_scheduled_task_runs_page(
        self,
        task_id: int,
        *,
        before_id: int | None,
        limit: int,
    ) -> tuple[ScheduledTaskRun, ...]:
        if type(task_id) is not int or task_id <= 0:
            raise ValueError("scheduled task id must be a positive integer")
        if before_id is not None and (type(before_id) is not int or before_id <= 0):
            raise ValueError("scheduled task run cursor must be a positive integer")
        if type(limit) is not int or limit <= 0:
            raise ValueError("scheduled task run page limit must be positive")
        cursor_sql = " and id < ?" if before_id is not None else ""
        parameters: tuple[object, ...] = (
            (task_id, before_id, limit)
            if before_id is not None
            else (task_id, limit)
        )
        with self._connect() as db:
            rows = db.execute(
                f"select {self._scheduled_task_run_columns()} "
                f"from schedule_occurrences as scheduled_task_runs where scheduled_task_id=?"
                f"{cursor_sql} order by id desc limit ?",
                parameters,
            ).fetchall()
        return tuple(self._scheduled_task_run_from_row(row) for row in rows)

    def list_scheduled_task_run_attempts(
        self,
        run_ids: Sequence[int],
    ) -> dict[int, tuple[tuple[int, str], ...]]:
        """Return reply Attempt ids and states produced from each Trigger run."""

        normalized_ids = tuple(run_ids)
        if any(type(run_id) is not int or run_id <= 0 for run_id in normalized_ids):
            raise ValueError("scheduled task run ids must be positive integers")
        if not normalized_ids:
            return {}
        placeholders = ",".join("?" for _ in normalized_ids)
        with self._connect() as db:
            rows = db.execute(
                f"""
                select distinct
                       cast({_SCHEDULED_TASK_RUN_ID_FROM_INPUT_SQL} as integer)
                           as scheduled_task_run_id,
                       attempts.id as attempt_id,
                       attempts.send_status as attempt_status
                  from task_inputs as inputs
                  join ({REPLY_ATTEMPT_COMMON_SQL}) as attempts
                    on attempts.channel=inputs.channel
                   and attempts.conversation_id=inputs.conversation_id
                   and attempts.trigger_message_id=inputs.trigger_message_id
                 where {_SCHEDULED_TASK_RUN_ID_FROM_INPUT_SQL}
                       in ({placeholders})
                 order by scheduled_task_run_id, attempt_id desc
                """,
                normalized_ids,
            ).fetchall()
        grouped: dict[int, list[tuple[int, str]]] = {
            run_id: [] for run_id in normalized_ids
        }
        for row in rows:
            grouped[int(row["scheduled_task_run_id"])].append(
                (int(row["attempt_id"]), str(row["attempt_status"]))
            )
        return {run_id: tuple(attempts) for run_id, attempts in grouped.items()}

    def latest_scheduled_task_run_with_attempt(
        self,
        task_id: int,
    ) -> ScheduledTaskRun | None:
        """Return the newest Trigger that produced a persisted Agent Attempt."""

        if type(task_id) is not int or task_id <= 0:
            raise ValueError("scheduled task id must be a positive integer")
        with self._connect() as db:
            row = db.execute(
                f"""
                select run.*, config.snapshot_json
                  from task_inputs as inputs
                  join schedule_occurrences as run
                    on run.id=cast(
                        {_SCHEDULED_TASK_RUN_ID_FROM_INPUT_SQL} as integer
                    )
                  join ({config_projection('scheduled_task_config_versions')}) as config on config.id=run.snapshot_id
                  join ({REPLY_ATTEMPT_COMMON_SQL}) as attempts
                    on attempts.channel=inputs.channel
                   and attempts.conversation_id=inputs.conversation_id
                   and attempts.trigger_message_id=inputs.trigger_message_id
                 where run.scheduled_task_id=?
                 order by inputs.id desc, attempts.id desc
                 limit 1
                """,
                (task_id,),
            ).fetchone()
        return self._scheduled_task_run_from_row(row) if row is not None else None

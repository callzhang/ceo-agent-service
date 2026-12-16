"""Store configured schedules, their frozen snapshots and recorded occurrences."""

import json
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from types import MappingProxyType
from uuid import uuid4

from app.action_storage import REPLY_ATTEMPT_COMMON_SQL
from app.agent_cron.models import (
    ScheduledTask, ScheduledTaskRun, ScheduledTaskSkillRef, ScheduledTaskSnapshot, ScheduledTaskVersionConflictError,
    canonical_capabilities_json, canonical_json_object,
    decode_capabilities_json, decode_json_object, ensure_utc_datetime, parse_utc_datetime,
)
from app.configs_definitions import config_projection
from app.configs_storage import delete_config, insert_config
from app.schedules_definitions import schedule_projection
from app.schedules_storage import delete_schedule, insert_schedule, update_schedule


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
    """Own schedule definitions and occurrences using shared Store transactions."""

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

    def scheduled_reply_execution_statuses(
        self, runs: Sequence[ScheduledTaskRun],
    ) -> dict[str, str]:
        ids = {run.execution_id for run in runs
               if run.execution_kind == "reply_task" and run.dispatch_status == "dispatched"}
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        with self._connect() as db:
            rows = db.execute(
                f"select id, status from tasks where kind='reply' and id in ({placeholders})",
                tuple(ids),
            ).fetchall()
        return {str(row["id"]): str(row["status"]) for row in rows}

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

    @staticmethod
    def _scheduled_task_time_text(value: datetime, *, field: str) -> str:
        return ensure_utc_datetime(value, field=field).isoformat(timespec="seconds")

    @staticmethod
    def _require_scheduled_task_text(value: object, *, field: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} must be nonempty")
        return value.strip()

    @staticmethod
    def _scheduled_task_result_summary(value: object) -> str:
        if not isinstance(value, str):
            raise ValueError("scheduled task run result summary must be text")
        return value.strip()

    @staticmethod
    def _require_scheduled_task_version(value: object) -> int:
        if type(value) is not int or value <= 0:
            raise ValueError(
                "expected scheduled task version must be a positive integer"
            )
        return value

    @staticmethod
    def _normalize_scheduled_task_skill_refs(
        skill_refs: Sequence[ScheduledTaskSkillRef],
    ) -> tuple[ScheduledTaskSkillRef, ...]:
        if not isinstance(skill_refs, Sequence) or isinstance(skill_refs, (str, bytes)):
            raise ValueError("scheduled task Skill refs must be a sequence")
        refs = tuple(skill_refs)
        if any(not isinstance(ref, ScheduledTaskSkillRef) for ref in refs):
            raise ValueError("scheduled task Skill refs contain an invalid item")
        positions = tuple(ref.position for ref in refs)
        if positions != tuple(range(len(refs))):
            raise ValueError("scheduled task Skill ref positions must be contiguous")
        return refs

    @classmethod
    def _validate_scheduled_task_skill_refs(
        cls,
        db: sqlite3.Connection,
        skill_refs: Sequence[ScheduledTaskSkillRef],
        *,
        scheduled_task_id: int = 0,
    ) -> tuple[ScheduledTaskSkillRef, ...]:
        refs = cls._normalize_scheduled_task_skill_refs(skill_refs)
        for ref in refs:
            if ref.scheduled_task_id not in (0, scheduled_task_id):
                raise ValueError("scheduled task Skill ref belongs to another task")
            skill_name = cls._require_scheduled_task_text(
                ref.skill_name,
                field="scheduled task Skill ref name",
            )
            if ref.skill_source == "managed":
                if ref.managed_skill_id is None or ref.managed_revision_id is None:
                    raise ValueError("managed Skill ref requires an exact revision")
                row = db.execute(
                    f"""
                    select skill.name
                      from ({config_projection('managed_skills')}) skill
                      join ({config_projection('managed_skill_revisions')}) revision
                        on revision.skill_id=skill.id
                     where skill.id=? and revision.id=?
                    """,
                    (ref.managed_skill_id, ref.managed_revision_id),
                ).fetchone()
                if row is None:
                    skill = db.execute(
                        f"select 1 from ({config_projection('managed_skills')}) where id=?",
                        (ref.managed_skill_id,),
                    ).fetchone()
                    if skill is None:
                        raise ValueError("managed Skill does not exist")
                    raise ValueError("managed Skill revision does not belong to Skill")
                if str(row["name"]) != skill_name:
                    raise ValueError("managed Skill ref name does not match Skill")
            elif ref.skill_source == "operation":
                if (
                    ref.managed_skill_id is not None
                    or ref.managed_revision_id is not None
                ):
                    raise ValueError(
                        "operation Skill ref must not include managed identifiers"
                    )
            else:
                raise ValueError("scheduled task Skill ref source is invalid")
        return refs

    @staticmethod
    def _scheduled_task_skill_refs_in_connection(
        db: sqlite3.Connection,
        scheduled_task_id: int,
    ) -> tuple[ScheduledTaskSkillRef, ...]:
        rows = db.execute(
            f"""
            select scheduled_task_id, skill_source, skill_name,
                   managed_skill_id, managed_revision_id, position
              from ({config_projection('scheduled_task_skill_refs')})
             where scheduled_task_id=?
             order by position
            """,
            (scheduled_task_id,),
        ).fetchall()
        return tuple(
            ScheduledTaskSkillRef(
                scheduled_task_id=int(row["scheduled_task_id"]),
                skill_source=str(row["skill_source"]),
                skill_name=str(row["skill_name"]),
                managed_skill_id=(
                    int(row["managed_skill_id"])
                    if row["managed_skill_id"] is not None
                    else None
                ),
                managed_revision_id=(
                    int(row["managed_revision_id"])
                    if row["managed_revision_id"] is not None
                    else None
                ),
                position=int(row["position"]),
            )
            for row in rows
        )

    @staticmethod
    def _validate_scheduled_task_execution(
        *,
        command: str,
        prompt: str,
        runtime_id: str,
        runtime_options_json: str,
        required_runtime_capabilities_json: str,
        working_directory: str,
        skill_refs: Sequence[ScheduledTaskSkillRef],
    ) -> None:
        """Keep trigger execution separate from its downstream Agent instructions."""
        if command:
            runtime_fields = (
                runtime_id,
                working_directory,
                runtime_options_json != "{}",
                required_runtime_capabilities_json != "[]",
            )
            if any(runtime_fields):
                raise ValueError(
                    "service command scheduled task must not carry runtime "
                    "or working directory settings"
                )
            if bool(prompt) != bool(skill_refs):
                raise ValueError(
                    "service command scheduled task must carry its consumer "
                    "prompt and Skill refs together"
                )
            if skill_refs:
                from app.agent_cron.commands import consumer_skill_names_from_prompt

                if consumer_skill_names_from_prompt(prompt) != tuple(
                    ref.skill_name for ref in skill_refs
                ):
                    raise ValueError(
                        "service command scheduled task Skill refs must exactly "
                        "match $skill references in prompt"
                    )
            return
        if not prompt:
            raise ValueError("scheduled task prompt must be nonempty")
        if not runtime_id:
            raise ValueError("scheduled task runtime must be nonempty")

    @classmethod
    def _replace_scheduled_task_skill_refs(
        cls,
        db: sqlite3.Connection,
        scheduled_task_id: int,
        skill_refs: Sequence[ScheduledTaskSkillRef],
    ) -> None:
        refs = cls._validate_scheduled_task_skill_refs(
            db,
            skill_refs,
            scheduled_task_id=scheduled_task_id,
        )
        for row in db.execute(
            f"select rowid from ({config_projection('scheduled_task_skill_refs', include_rowid=True)}) "
            "where scheduled_task_id=?", (scheduled_task_id,)
        ).fetchall():
            delete_config(db, "scheduled_task_skill_refs", row["rowid"])
        for ref in refs:
            insert_config(db, "scheduled_task_skill_refs", {
                "scheduled_task_id": scheduled_task_id,
                "skill_source": ref.skill_source,
                "skill_name": ref.skill_name.strip(),
                "managed_skill_id": ref.managed_skill_id,
                "managed_revision_id": ref.managed_revision_id,
                "position": ref.position,
            })

    def create_scheduled_task(
        self,
        *,
        name: str,
        description: str = "",
        prompt: str = "",
        command: str = "",
        cron_expression: str,
        timezone_name: str,
        runtime_id: str = "",
        runtime_options: Mapping[str, object] = MappingProxyType({}),
        required_runtime_capabilities: Sequence[str] = (),
        working_directory: str = "",
        skill_refs: Sequence[ScheduledTaskSkillRef] = (),
        enabled: bool = True,
        migration_key: str | None = None,
        now: datetime | None = None,
    ) -> ScheduledTask:
        name = self._require_scheduled_task_text(name, field="scheduled task name")
        cron_expression = self._require_scheduled_task_text(
            cron_expression, field="scheduled task Cron expression"
        )
        timezone_name = self._require_scheduled_task_text(
            timezone_name, field="scheduled task timezone"
        )
        for field_name, value in (
            ("description", description),
            ("prompt", prompt),
            ("command", command),
            ("runtime", runtime_id),
            ("working directory", working_directory),
        ):
            if not isinstance(value, str):
                raise ValueError(f"scheduled task {field_name} must be text")
        description = description.strip() or name
        prompt, command, runtime_id = prompt.strip(), command.strip(), runtime_id.strip()
        if not isinstance(enabled, bool):
            raise ValueError("scheduled task enabled must be a boolean")
        if migration_key is not None:
            migration_key = self._require_scheduled_task_text(
                migration_key, field="scheduled task migration key"
            )
        runtime_options_json = canonical_json_object(
            runtime_options,
            field="scheduled task runtime options",
        )
        required_runtime_capabilities_json = canonical_capabilities_json(
            required_runtime_capabilities,
            field="scheduled task required runtime capabilities",
        )
        self._validate_scheduled_task_execution(
            command=command,
            prompt=prompt,
            runtime_id=runtime_id,
            runtime_options_json=runtime_options_json,
            required_runtime_capabilities_json=required_runtime_capabilities_json,
            working_directory=working_directory,
            skill_refs=skill_refs,
        )
        now_value = ensure_utc_datetime(
            now or datetime.now(timezone.utc),
            field="scheduled task now",
        )
        now_text = now_value.isoformat(timespec="seconds")
        with self._immediate_write_transaction() as db:
            if migration_key is not None:
                existing = db.execute(
                    f"select {self._scheduled_task_columns()} "
                    f"from ({schedule_projection()}) where migration_key=?",
                    (migration_key,),
                ).fetchone()
                if existing is not None:
                    return self._scheduled_task_from_row(db, existing)
            refs = self._validate_scheduled_task_skill_refs(db, skill_refs)
            task_id = int(insert_schedule(db, {
                "migration_key": migration_key, "name": name,
                "description": description, "prompt": prompt, "command": command,
                "cron_expression": cron_expression, "timezone": timezone_name,
                "runtime_id": runtime_id, "runtime_options_json": runtime_options_json,
                "working_directory": working_directory,
                "required_runtime_capabilities_json": required_runtime_capabilities_json,
                "enabled": int(enabled), "version": 1,
                "created_at": now_text, "updated_at": now_text,
            }))
            self._replace_scheduled_task_skill_refs(db, task_id, refs)
            row = db.execute(
                f"select {self._scheduled_task_columns()} "
                f"from ({schedule_projection()}) where id=?",
                (task_id,),
            ).fetchone()
            assert row is not None
            return self._scheduled_task_from_row(db, row)

    def update_scheduled_task(
        self,
        task_id: int,
        *,
        expected_version: int,
        name: str | None = None,
        description: str | None = None,
        prompt: str | None = None,
        command: str | None = None,
        cron_expression: str | None = None,
        timezone_name: str | None = None,
        runtime_id: str | None = None,
        runtime_options: Mapping[str, object] | None = None,
        required_runtime_capabilities: Sequence[str] | None = None,
        working_directory: str | None = None,
        skill_refs: Sequence[ScheduledTaskSkillRef] | None = None,
        now: datetime | None = None,
    ) -> ScheduledTask:
        expected_version = self._require_scheduled_task_version(expected_version)
        now_text = self._scheduled_task_time_text(
            now or datetime.now(timezone.utc),
            field="scheduled task now",
        )
        with self._immediate_write_transaction() as db:
            row = db.execute(
                f"select {self._scheduled_task_columns()} "
                f"from ({schedule_projection()}) where id=? and deleted_at is null",
                (task_id,),
            ).fetchone()
            if row is None:
                raise ValueError("scheduled task does not exist")
            current = self._scheduled_task_from_row(db, row)
            if current.version != expected_version:
                raise ScheduledTaskVersionConflictError(
                    "scheduled task version conflict"
                )
            next_name = (
                self._require_scheduled_task_text(
                    name, field="scheduled task name"
                )
                if name is not None
                else current.name
            )
            updates = {
                "name": next_name,
                "description": (
                    (description.strip() or next_name)
                    if description is not None
                    else current.description
                ),
                "prompt": prompt.strip() if prompt is not None else current.prompt,
                "command": (
                    command.strip() if command is not None else current.command
                ),
                "cron_expression": (
                    self._require_scheduled_task_text(
                        cron_expression, field="scheduled task Cron expression"
                    )
                    if cron_expression is not None
                    else current.cron_expression
                ),
                "timezone": (
                    self._require_scheduled_task_text(
                        timezone_name, field="scheduled task timezone"
                    )
                    if timezone_name is not None
                    else current.timezone_name
                ),
                "runtime_id": (
                    runtime_id.strip() if runtime_id is not None else current.runtime_id
                ),
                "runtime_options_json": (
                    canonical_json_object(
                        runtime_options,
                        field="scheduled task runtime options",
                    )
                    if runtime_options is not None
                    else current.runtime_options_json
                ),
                "required_runtime_capabilities_json": (
                    canonical_capabilities_json(
                        required_runtime_capabilities,
                        field="scheduled task required runtime capabilities",
                    )
                    if required_runtime_capabilities is not None
                    else current.required_runtime_capabilities_json
                ),
                "working_directory": (
                    working_directory
                    if working_directory is not None
                    else current.working_directory
                ),
            }
            for field_name in ("prompt", "command", "runtime_id", "working_directory"):
                if not isinstance(updates[field_name], str):
                    raise ValueError(
                        f"scheduled task {field_name.replace('_', ' ')} must be text"
                    )
            next_refs = current.skill_refs if skill_refs is None else tuple(skill_refs)
            self._validate_scheduled_task_execution(
                command=updates["command"],
                prompt=updates["prompt"],
                runtime_id=updates["runtime_id"],
                runtime_options_json=updates["runtime_options_json"],
                required_runtime_capabilities_json=(
                    updates["required_runtime_capabilities_json"]
                ),
                working_directory=updates["working_directory"],
                skill_refs=next_refs,
            )
            validated_refs = self._validate_scheduled_task_skill_refs(
                db,
                next_refs,
                scheduled_task_id=task_id,
            )
            if update_schedule(db, task_id, expected_version, {
                **updates, "updated_at": now_text,
            }) != 1:
                raise ScheduledTaskVersionConflictError(
                    "scheduled task version conflict"
                )
            self._replace_scheduled_task_skill_refs(db, task_id, validated_refs)
            updated_row = db.execute(
                f"select {self._scheduled_task_columns()} "
                f"from ({schedule_projection()}) where id=?",
                (task_id,),
            ).fetchone()
            assert updated_row is not None
            return self._scheduled_task_from_row(db, updated_row)

    def adopt_scheduled_task_service_command(
        self,
        *,
        migration_key: str,
        command: str,
        seed_description: str = "",
        consumer_prompt: str = "",
        consumer_skill_refs: Sequence[ScheduledTaskSkillRef] = (),
        legacy_consumer_prompt: str = "",
        legacy_consumer_skill_refs: Sequence[ScheduledTaskSkillRef] = (),
        now: datetime | None = None,
    ) -> ScheduledTask | None:
        """Adopt a repository seed into a service-trigger workflow.

        Name, Cron, and timezone remain user-owned. Runtime and working directory
        fields are cleared; commands with an Agent consumer receive their default
        prompt and exact Skill refs only when no consumer config exists yet.
        Whether the task runs is never touched: a fresh install starts every
        seeded task paused, and an existing task keeps the state it has.
        """
        migration_key = self._require_scheduled_task_text(
            migration_key, field="scheduled task migration key"
        )
        command = self._require_scheduled_task_text(
            command, field="scheduled task command"
        )
        if not isinstance(seed_description, str):
            raise ValueError("scheduled task seed description must be text")
        seed_description = seed_description.strip()
        if not isinstance(consumer_prompt, str):
            raise ValueError("scheduled task consumer prompt must be text")
        consumer_prompt = consumer_prompt.strip()
        if not isinstance(legacy_consumer_prompt, str):
            raise ValueError("scheduled task legacy consumer prompt must be text")
        legacy_consumer_prompt = legacy_consumer_prompt.strip()
        self._validate_scheduled_task_execution(
            command=command,
            prompt=consumer_prompt,
            runtime_id="",
            runtime_options_json="{}",
            required_runtime_capabilities_json="[]",
            working_directory="",
            skill_refs=consumer_skill_refs,
        )
        now_text = self._scheduled_task_time_text(
            now or datetime.now(timezone.utc), field="scheduled task now"
        )
        with self._immediate_write_transaction() as db:
            row = db.execute(
                f"select {self._scheduled_task_columns()} "
                f"from ({schedule_projection()}) where migration_key=?",
                (migration_key,),
            ).fetchone()
            if row is None:
                return None
            current = self._scheduled_task_from_row(db, row)
            if current.deleted_at is not None:
                return current
            same_command = current.command == command
            current_consumer_skill_signature = tuple(
                (
                    ref.skill_source,
                    ref.skill_name,
                    ref.managed_skill_id,
                    ref.managed_revision_id,
                    ref.position,
                )
                for ref in current.skill_refs
            )
            legacy_consumer_skill_signature = tuple(
                (
                    ref.skill_source,
                    ref.skill_name,
                    ref.managed_skill_id,
                    ref.managed_revision_id,
                    ref.position,
                )
                for ref in legacy_consumer_skill_refs
            )
            legacy_consumer_config = (
                same_command
                and bool(legacy_consumer_prompt)
                and current.prompt == legacy_consumer_prompt
                and current_consumer_skill_signature == legacy_consumer_skill_signature
            )
            preserve_consumer_config = same_command and bool(
                current.prompt or current.skill_refs
            ) and not legacy_consumer_config
            target_prompt = (
                current.prompt if preserve_consumer_config else consumer_prompt
            )
            target_skill_refs = (
                current.skill_refs
                if preserve_consumer_config
                else tuple(consumer_skill_refs)
            )
            target_description = (
                seed_description
                if seed_description and current.description.strip() == current.name.strip()
                else current.description
            )
            if (
                same_command
                and target_prompt == current.prompt
                and tuple(target_skill_refs) == current.skill_refs
                and target_description == current.description
            ):
                return current
            validated_refs = self._validate_scheduled_task_skill_refs(
                db,
                target_skill_refs,
                scheduled_task_id=current.id,
            )
            self._validate_scheduled_task_execution(
                command=command,
                prompt=target_prompt,
                runtime_id="",
                runtime_options_json="{}",
                required_runtime_capabilities_json="[]",
                working_directory="",
                skill_refs=validated_refs,
            )
            enabled = current.enabled
            update_schedule(db, current.id, current.version, {
                "description": target_description, "command": command,
                "prompt": target_prompt, "runtime_id": "",
                "runtime_options_json": "{}",
                "required_runtime_capabilities_json": "[]",
                "working_directory": "", "enabled": int(enabled),
                "updated_at": now_text,
            })
            self._replace_scheduled_task_skill_refs(db, current.id, validated_refs)
            updated_row = db.execute(
                f"select {self._scheduled_task_columns()} "
                f"from ({schedule_projection()}) where id=?",
                (current.id,),
            ).fetchone()
            assert updated_row is not None
            return self._scheduled_task_from_row(db, updated_row)

    def upgrade_scheduled_task_default_copy(
        self,
        task_id: int,
        *,
        expected_version: int,
        old_name: str,
        old_description: str,
        name: str,
        description: str,
        now: datetime | None = None,
    ) -> ScheduledTask:
        """Upgrade only individual label fields that still match old seed copy."""
        if type(task_id) is not int or task_id <= 0:
            raise ValueError("scheduled task id must be a positive integer")
        expected_version = self._require_scheduled_task_version(expected_version)
        old_name = self._require_scheduled_task_text(
            old_name, field="old scheduled task name"
        )
        old_description = self._require_scheduled_task_text(
            old_description, field="old scheduled task description"
        )
        name = self._require_scheduled_task_text(name, field="scheduled task name")
        description = self._require_scheduled_task_text(
            description, field="scheduled task description"
        )
        now_text = self._scheduled_task_time_text(
            now or datetime.now(timezone.utc), field="scheduled task now"
        )
        with self._immediate_write_transaction() as db:
            row = db.execute(
                f"select {self._scheduled_task_columns()} from ({schedule_projection()}) where id=?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise ValueError("scheduled task does not exist")
            current = self._scheduled_task_from_row(db, row)
            if current.version != expected_version:
                raise ScheduledTaskVersionConflictError(
                    "scheduled task version conflict"
                )
            if current.deleted_at is not None:
                return current
            target_name = name if current.name == old_name else current.name
            target_description = (
                description if current.description == old_description else current.description
            )
            if target_name == current.name and target_description == current.description:
                return current
            update_schedule(db, task_id, current.version, {
                "name": target_name, "description": target_description,
                "updated_at": now_text,
            })
            updated_row = db.execute(
                f"select {self._scheduled_task_columns()} from ({schedule_projection()}) where id=?",
                (task_id,),
            ).fetchone()
            assert updated_row is not None
            return self._scheduled_task_from_row(db, updated_row)

    def set_scheduled_task_enabled(
        self,
        task_id: int,
        *,
        enabled: bool,
        expected_version: int,
        now: datetime | None = None,
    ) -> ScheduledTask:
        if not isinstance(enabled, bool):
            raise ValueError("scheduled task enabled must be a boolean")
        expected_version = self._require_scheduled_task_version(expected_version)
        now_text = self._scheduled_task_time_text(
            now or datetime.now(timezone.utc),
            field="scheduled task now",
        )
        with self._immediate_write_transaction() as db:
            if update_schedule(db, task_id, expected_version, {
                "enabled": int(enabled), "updated_at": now_text,
            }) != 1:
                row = db.execute(
                    f"select 1 from ({schedule_projection()}) where id=? and deleted_at is null",
                    (task_id,),
                ).fetchone()
                if row is None:
                    raise ValueError("scheduled task does not exist")
                raise ScheduledTaskVersionConflictError(
                    "scheduled task version conflict"
                )
            row = db.execute(
                f"select {self._scheduled_task_columns()} "
                f"from ({schedule_projection()}) where id=?",
                (task_id,),
            ).fetchone()
            assert row is not None
            return self._scheduled_task_from_row(db, row)

    def delete_scheduled_task(
        self,
        task_id: int,
        *,
        expected_version: int,
        now: datetime | None = None,
    ) -> ScheduledTask:
        expected_version = self._require_scheduled_task_version(expected_version)
        now_text = self._scheduled_task_time_text(
            now or datetime.now(timezone.utc),
            field="scheduled task now",
        )
        with self._immediate_write_transaction() as db:
            if delete_schedule(db, task_id, expected_version, now_text) != 1:
                row = db.execute(
                    f"select 1 from ({schedule_projection()}) where id=? and deleted_at is null",
                    (task_id,),
                ).fetchone()
                if row is None:
                    raise ValueError("scheduled task does not exist")
                raise ScheduledTaskVersionConflictError(
                    "scheduled task version conflict"
                )
            row = db.execute(
                f"select {self._scheduled_task_columns()} "
                f"from ({schedule_projection()}) where id=?",
                (task_id,),
            ).fetchone()
            assert row is not None
            self._resolve_retired_scheduled_service_command_errors(db)
            return self._scheduled_task_from_row(db, row)

    def create_scheduled_task_run(
        self,
        task_id: int,
        *,
        trigger_kind: str,
        scheduled_for: datetime,
        now: datetime | None = None,
        event_id: str | None = None,
    ) -> ScheduledTaskRun:
        run, _created = self._create_scheduled_task_run(
            task_id,
            trigger_kind=trigger_kind,
            scheduled_for=scheduled_for,
            now=now,
            event_id=event_id,
            dispatch_status="pending",
            reason="",
        )
        return run

    def _create_scheduled_task_run(
        self,
        task_id: int,
        *,
        trigger_kind: str,
        scheduled_for: datetime,
        now: datetime | None,
        event_id: str | None,
        dispatch_status: str,
        reason: str,
    ) -> tuple[ScheduledTaskRun, bool]:
        if trigger_kind not in {"scheduled", "manual"}:
            raise ValueError("scheduled task trigger kind is invalid")
        if dispatch_status not in {"pending", "skipped"}:
            raise ValueError("initial scheduled task dispatch status is invalid")
        if not isinstance(reason, str):
            raise ValueError("initial scheduled task dispatch reason must be text")
        reason = reason.strip()
        if (dispatch_status == "skipped") != bool(reason):
            raise ValueError("initial skipped status requires exactly one reason")
        scheduled_for_text = self._scheduled_task_time_text(
            scheduled_for,
            field="scheduled task run scheduled_for",
        )
        now_text = self._scheduled_task_time_text(
            now or datetime.now(timezone.utc),
            field="scheduled task run now",
        )
        if event_id is None:
            event_id = uuid4().hex
        event_id = self._require_scheduled_task_text(
            event_id, field="scheduled task run event id"
        )
        with self._immediate_write_transaction() as db:
            task_row = db.execute(
                f"select {self._scheduled_task_columns()} "
                f"from ({schedule_projection()}) where id=? and deleted_at is null",
                (task_id,),
            ).fetchone()
            if task_row is None:
                raise ValueError("scheduled task does not exist")
            task = self._scheduled_task_from_row(db, task_row)
            snapshot_json = ScheduledTaskSnapshot.from_task(task).to_json()
            # Verify the exact bytes that will be persisted are readable.
            ScheduledTaskSnapshot.from_json(snapshot_json)
            from app.scheduled_config_storage import intern_scheduled_config
            snapshot_id = intern_scheduled_config(db, snapshot_json)
            try:
                from app.scheduled_occurrence_storage import insert_occurrence
                cursor = insert_occurrence(
                    db,
                    {
                        "event_id": event_id,
                        "scheduled_task_id": task_id,
                        "trigger_kind": trigger_kind,
                        "scheduled_for": scheduled_for_text,
                        "first_scheduled_for": scheduled_for_text,
                        "occurrence_count": 1,
                        "dispatch_status": dispatch_status,
                        "skip_or_error_reason": reason,
                        "execution_kind": "",
                        "execution_id": "",
                        "result_summary": "",
                        "lease_owner": "",
                        "lease_expires_at": None,
                        "snapshot_id": snapshot_id,
                        "created_at": now_text,
                        "dispatched_at": now_text
                        if dispatch_status == "skipped"
                        else None,
                    },
                )
            except sqlite3.IntegrityError:
                if trigger_kind != "scheduled":
                    raise
                existing = db.execute(
                    f"select {self._scheduled_task_run_columns()} "
                    f"from schedule_occurrences as scheduled_task_runs "
                    "where scheduled_task_id=? and trigger_kind='scheduled' "
                    "and scheduled_for=?",
                    (task_id, scheduled_for_text),
                ).fetchone()
                if existing is None:
                    raise
                return self._scheduled_task_run_from_row(existing), False
            row = db.execute(
                f"select {self._scheduled_task_run_columns()} "
                f"from schedule_occurrences as scheduled_task_runs where id=?",
                (cursor.lastrowid,),
            ).fetchone()
            assert row is not None
            return self._scheduled_task_run_from_row(row), True

    def link_scheduled_task_run_execution(
        self,
        run_id: int,
        *,
        owner: str,
        execution_kind: str,
        execution_id: str,
        result_summary: str = "",
        now: datetime | None = None,
    ) -> ScheduledTaskRun:
        owner = self._require_scheduled_task_text(
            owner, field="scheduled task run lease owner"
        )
        execution_kind = self._require_scheduled_task_text(
            execution_kind, field="scheduled task run execution kind"
        )
        execution_id = self._require_scheduled_task_text(
            execution_id, field="scheduled task run execution id"
        )
        result_summary = self._scheduled_task_result_summary(result_summary)
        now_text = self._scheduled_task_time_text(
            now or datetime.now(timezone.utc),
            field="scheduled task run execution link time",
        )
        with self._immediate_write_transaction() as db:
            cursor = db.execute(
                """
                update schedule_occurrences
                   set execution_kind=?, execution_id=?, result_summary=?
                 where id=? and dispatch_status='pending' and lease_owner=?
                   and lease_expires_at > ?
                   and execution_kind='' and execution_id=''
                """,
                (execution_kind, execution_id, result_summary, run_id, owner, now_text),
            )
            if cursor.rowcount != 1:
                raise ValueError(
                    "scheduled task run lease owner, expiry, or state changed"
                )
            row = db.execute(
                f"select {self._scheduled_task_run_columns()} "
                f"from schedule_occurrences as scheduled_task_runs where id=?",
                (run_id,),
            ).fetchone()
            assert row is not None
            return self._scheduled_task_run_from_row(row)

    def finish_scheduled_task_dispatch(
        self,
        run_id: int,
        *,
        owner: str,
        status: str,
        reason: str = "",
        now: datetime | None = None,
    ) -> ScheduledTaskRun:
        owner = self._require_scheduled_task_text(
            owner, field="scheduled task run lease owner"
        )
        if status not in {"dispatched", "skipped", "failed"}:
            raise ValueError("scheduled task dispatch terminal status is invalid")
        if not isinstance(reason, str):
            raise ValueError("scheduled task dispatch reason must be text")
        if status != "dispatched" and not reason.strip():
            raise ValueError("skipped or failed dispatch requires a reason")
        now_text = self._scheduled_task_time_text(
            now or datetime.now(timezone.utc),
            field="scheduled task dispatch completion time",
        )
        with self._immediate_write_transaction() as db:
            row = db.execute(
                """
                select execution_kind, execution_id
                 from schedule_occurrences as scheduled_task_runs
                 where id=? and dispatch_status='pending' and lease_owner=?
                   and lease_expires_at > ?
                """,
                (run_id, owner, now_text),
            ).fetchone()
            if row is None:
                raise ValueError(
                    "scheduled task run lease owner, expiry, or state changed"
                )
            if status == "dispatched" and (
                not str(row["execution_kind"]) or not str(row["execution_id"])
            ):
                raise ValueError("dispatched scheduled task run requires execution link")
            db.execute(
                """
                update schedule_occurrences
                   set dispatch_status=?, skip_or_error_reason=?,
                       lease_owner='', lease_expires_at=null, dispatched_at=?
                 where id=? and dispatch_status='pending' and lease_owner=?
                   and lease_expires_at > ?
                """,
                (status, reason.strip(), now_text, run_id, owner, now_text),
            )
            finished = db.execute(
                f"select {self._scheduled_task_run_columns()} "
                f"from schedule_occurrences as scheduled_task_runs where id=?",
                (run_id,),
            ).fetchone()
            assert finished is not None
            return self._scheduled_task_run_from_row(finished)

    @staticmethod
    def _scheduled_occurrence_has_task_reference(db, occurrence_id: int) -> bool:
        def unique_objects(pairs):
            value = {}
            for key, child in pairs:
                if key in value:
                    raise ValueError("duplicate JSON object key")
                value[key] = child
            return value

        for trigger, provenance in db.execute(
            "select trigger_message_json,input_provenance_json from task_inputs "
            "where trigger_message_json like '%scheduled_task_run_id%' "
            "or input_provenance_json like '%scheduled_task_run_id%'"
        ):
            try:
                if isinstance(trigger, str):
                    json.loads(trigger, object_pairs_hook=unique_objects)
                if isinstance(provenance, str):
                    json.loads(provenance, object_pairs_hook=unique_objects)
            except (TypeError, ValueError, json.JSONDecodeError):
                return True
        paths = (
            "$.scheduled_consumer.scheduled_task_run_id",
            "$.raw_payload.scheduled_consumer.scheduled_task_run_id",
            "$.context.trigger_raw_payload.scheduled_task_run_id",
        )
        input_match = " or ".join(
            f"cast(json_extract(trigger_message_json,'{path}') as integer)=?"
            for path in paths
        )
        if db.execute(
            "select 1 from task_inputs where "
            "json_valid(trigger_message_json) and (" + input_match + ") limit 1",
            (occurrence_id,) * len(paths),
        ).fetchone():
            return True
        if db.execute(
            "select 1 from task_inputs where json_valid(input_provenance_json) "
            "and cast(json_extract(input_provenance_json,'$.source.scheduled_task_run_id') "
            "as integer)=? limit 1", (occurrence_id,),
        ).fetchone():
            return True
        for (encoded,) in db.execute(
            "select json(parameters_json) from tasks where kind='meeting_alignment'"
        ):
            try:
                if not isinstance(encoded, str):
                    return True
                parameters = json.loads(encoded, object_pairs_hook=unique_objects)
                if not isinstance(parameters, dict):
                    return True
                source = json.loads(
                    parameters.get("source_json", "{}"),
                    object_pairs_hook=unique_objects,
                )
                if not isinstance(source, dict):
                    return True
            except (TypeError, ValueError, json.JSONDecodeError):
                # A malformed historical source cannot prove the row is unrelated.
                return True
            reference = source.get("scheduled_consumer_reference") if isinstance(source, dict) else None
            if (isinstance(reference, dict)
                    and type(reference.get("scheduled_task_run_id")) is int
                    and reference["scheduled_task_run_id"] == occurrence_id):
                return True
        return False

    def coalesce_empty_scheduled_occurrence(self, run_id: int, *, command_result) -> bool:
        """Retire one immediately preceding, proven-empty scheduled command tick."""
        if not getattr(command_result, "zero_work", False):
            return False
        from app.agent_cron.schedule import CronSchedule
        from datetime import UTC, datetime

        with self._immediate_write_transaction() as db:
            current = db.execute(
                "select id,scheduled_task_id,trigger_kind,scheduled_for,first_scheduled_for,"
                "occurrence_count,dispatch_status,execution_kind,execution_id,snapshot_id,result_summary "
                "from schedule_occurrences where id=?", (run_id,),
            ).fetchone()
            if (current is None or current["trigger_kind"] != "scheduled"
                    or current["dispatch_status"] != "dispatched"
                    or current["execution_kind"] != "service_command"
                    or self._scheduled_occurrence_has_task_reference(db, run_id)):
                return False
            snapshot = db.execute(
                "select schedule_config_snapshot_json from configs "
                "where schedule_snapshot_public_id=?", (current["snapshot_id"],),
            ).fetchone()
            if snapshot is None:
                return False
            try:
                payload = json.loads(snapshot[0])
            except (TypeError, json.JSONDecodeError):
                return False
            command = payload.get("command")
            if not isinstance(command, str) or command != current["execution_id"]:
                return False
            typed_counts = getattr(command_result, "producer_counts", None)
            if (command_result.summary != current["result_summary"]
                or not isinstance(typed_counts, tuple)
                    or len({name for name, _count in typed_counts}) != len(typed_counts)
                    or any(type(count) is not int or count != 0 for _name, count in typed_counts)):
                return False
            prior = db.execute(
                "select id,scheduled_task_id,trigger_kind,scheduled_for,first_scheduled_for,"
                "occurrence_count,dispatch_status,execution_kind,execution_id,snapshot_id,result_summary "
                "from schedule_occurrences where scheduled_task_id=? and ("
                "julianday(scheduled_for)<julianday(?) or "
                "(julianday(scheduled_for)=julianday(?) and id<?)) "
                "order by julianday(scheduled_for) desc,id desc limit 1",
                (current["scheduled_task_id"], current["scheduled_for"],
                 current["scheduled_for"], run_id),
            ).fetchone()
            if (prior is None or prior["scheduled_task_id"] != current["scheduled_task_id"]
                    or prior["trigger_kind"] != "scheduled"
                    or prior["dispatch_status"] != "dispatched"
                    or prior["execution_kind"] != "service_command"
                    or prior["execution_id"] != command
                    or prior["snapshot_id"] != current["snapshot_id"]
                    or prior["occurrence_count"] < 1
                    or self._scheduled_occurrence_has_task_reference(db, int(prior["id"]))):
                return False
            # Producer counts are transient. A coalesced row therefore remains
            # eligible as a prior only when its persisted summary independently
            # proves the complete frozen historical zero grammar.
            if not self._historical_zero_service_command(command, prior["result_summary"]):
                return False
            try:
                prior_end = datetime.fromisoformat(str(prior["scheduled_for"]).replace("Z", "+00:00"))
                current_at = datetime.fromisoformat(str(current["scheduled_for"]).replace("Z", "+00:00"))
                schedule = CronSchedule.parse(payload["cron_expression"], payload["timezone_name"])
            except (KeyError, TypeError, ValueError):
                return False
            next_at = schedule.next_after(prior_end)
            if next_at.astimezone(UTC) != current_at.astimezone(UTC):
                return False
            db.execute(
                "update schedule_occurrences set first_scheduled_for=?,occurrence_count=? where id=?",
                (prior["first_scheduled_for"],
                 int(current["occurrence_count"]) + int(prior["occurrence_count"]), run_id),
            )
            db.execute(
                "delete from run_entity_identity_map where source_kind='scheduled_task_runs' "
                "and target_id=?", (int(prior["id"]),),
            )
            db.execute("delete from schedule_occurrences where id=?", (int(prior["id"]),))
            return True

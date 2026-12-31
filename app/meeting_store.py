"""Store Meeting tasks and read their results, destinations, and Runs."""

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from pydantic import TypeAdapter

from app.action_storage import (
    OUTBOUND_POSTFIX_RECEIPT_SQL, OUTBOUND_POSTFIX_SQL, upsert_meeting_alignment_delivery_claim,
)
from app.deployment_drain import claim_connection
from app.meeting_alignment_models import (
    MeetingAlignmentDecision, MeetingAlignmentJob, MeetingAlignmentQueueStatus, MeetingAlignmentRun,
)
from app.outbound_postfix import PreparedOutboundMessage
from app.state_definitions import state_projection
from app.state_storage import state_json_field, upsert_state


def _meeting_alignment_job_span(
    job: "MeetingAlignmentJob",
) -> tuple[datetime | None, datetime | None]:
    """A stored job's own start and end, read back from the source it was built from."""
    end = _parse_optional_datetime(job.ended_at)
    start = None
    try:
        source = json.loads(job.source_json or "{}")
    except (TypeError, ValueError):
        source = {}
    discovery = source.get("discovery")
    if isinstance(discovery, dict):
        start = _parse_optional_datetime(discovery.get("started_at"))
    return start, end


def _parse_optional_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None

class MeetingStoreMixin:
    """Own Meeting tasks and results using the shared Store connection and transactions."""

    @staticmethod
    def _native_meeting_alignment_job(db: sqlite3.Connection, task_id: int) -> MeetingAlignmentJob | None:
        from app.task_entity_storage import get_task

        task = get_task(db, task_id)
        if task is None or task["kind"] != "meeting_alignment":
            return None
        parameters = task["parameters"]
        result = db.execute(
            "select * from task_results where task_id=? and result_kind='meeting_alignment'",
            (task_id,),
        ).fetchone()
        output = {} if result is None else dict(result)
        values = {
            "id": task_id, "meeting_id": parameters["meeting_id"],
            "title": parameters.get("title", ""), "source_json": parameters.get("source_json", "{}"),
            "participants_json": parameters.get("participants_json", "[]"),
            "ended_at": parameters.get("ended_at", ""), "eligible_at": parameters.get("eligible_at", ""),
            "status": task["status"], "attempts": task["attempts"] or 0,
            "locked_at": task["locked_at"], "available_at": task["available_at"] or "",
            "error": task["error"] or "", "created_at": task["created_at"],
            "updated_at": task["updated_at"],
            **{name: output.get(name) for name in (
                "decision_json", "target_kind", "target_id", "target_title", "mentions_json",
                "final_message", "send_result_json", "calendar_summary_status",
                "calendar_summary_result_json",
            )},
        }
        defaults = {"decision_json": "{}", "target_kind": "", "target_id": "", "target_title": "",
                    "mentions_json": "[]", "final_message": "", "send_result_json": "{}",
                    "calendar_summary_status": "not_started", "calendar_summary_result_json": "{}"}
        for name, default in defaults.items():
            if values[name] is None:
                values[name] = default
        return MeetingAlignmentJob.model_validate(values)

    @staticmethod
    def _meeting_alignment_run_from_row(
        row: sqlite3.Row,
        ref: object,
    ) -> MeetingAlignmentRun:
        from app.native_standalone import NativeStandaloneDecision, meeting_decision

        values = {key: row[key] for key in row.keys() if key in MeetingAlignmentRun.model_fields}
        if "task_id" in row.keys():
            values.setdefault("task_id", row["task_id"])
        if "completed_at" in row.keys():
            values.setdefault("finished_at", row["completed_at"] or "")
        if "session_id" in row.keys():
            values.setdefault("codex_session_id", row["session_id"] or "")
        if "transcript_start" in row.keys():
            values.setdefault("codex_transcript_start_line", row["transcript_start"] or 0)
        if "transcript_end" in row.keys():
            values.setdefault("codex_transcript_end_line", row["transcript_end"] or 0)
        native = (meeting_decision(ref) if ref is not None else
                  NativeStandaloneDecision(
                      False, "native_reference_unavailable",
                      tool_events_reason="native_reference_unavailable",
                  ))
        values.update(
            decision_json=native.decision_json,
            audit_summary=native.audit_summary,
            audit_tool_events_json=native.audit_tool_events_json,
            native_available=native.available,
            native_reason=native.reason,
            tool_events_available=native.tool_events_available,
            tool_events_reason=native.tool_events_reason,
        )
        return MeetingAlignmentRun.model_validate(values)

    def get_meeting_alignment_job(self, job_id: int) -> MeetingAlignmentJob:
        with self._connect() as db:
            job = self._native_meeting_alignment_job(db, job_id)
            if job is None:
                raise ValueError(f"meeting alignment job not found: {job_id}")
            return job

    def get_meeting_delivery_key(self, task_id: int) -> str:
        from app.task_entity_storage import get_meeting_delivery_key

        with self._connect() as db:
            return get_meeting_delivery_key(db, task_id)

    def find_meeting_alignment_job_for_segment(
        self,
        *,
        title: str,
        started_at: str,
        ended_at: str,
        max_gap: timedelta,
    ) -> MeetingAlignmentJob | None:
        """The job for the meeting this recording belongs to, if one exists.

        One meeting can be recorded in several parts, and each part arrives with
        its own provider id, so the id alone cannot tell two recordings of one
        meeting apart from two meetings. Same title within `max_gap` of an
        existing job's own span is the same meeting.
        """
        segment_start = datetime.fromisoformat(started_at)
        segment_end = datetime.fromisoformat(ended_at)
        with self._connect() as db:
            ids = [int(row[0]) for row in db.execute(
                "select id from tasks where kind='meeting_alignment' and json_extract(parameters_json,'$.title')=? "
                "order by datetime(json_extract(parameters_json,'$.ended_at')) desc,id desc limit 50", (title,))]
            jobs = [self._native_meeting_alignment_job(db, task_id) for task_id in ids]
        for job in jobs:
            if job is None:
                continue
            other_start, other_end = _meeting_alignment_job_span(job)
            if other_start is None or other_end is None:
                continue
            if segment_start - other_end <= max_gap and other_start - segment_end <= max_gap:
                return job
        return None

    def get_meeting_alignment_job_by_meeting_id(
        self,
        meeting_id: str,
    ) -> MeetingAlignmentJob | None:
        with self._connect() as db:
            row = db.execute("select id from tasks where kind='meeting_alignment' and json_extract(parameters_json,'$.meeting_id')=?", (meeting_id,)).fetchone()
            return None if row is None else self._native_meeting_alignment_job(db, int(row["id"]))

    def list_sent_meeting_alignment_jobs(self) -> list[MeetingAlignmentJob]:
        """Return delivered meeting conclusions in stable chronological order."""
        with self._connect() as db:
            ids = [int(row[0]) for row in db.execute(
                "select t.id from tasks t join task_results r on r.task_id=t.id and r.result_kind='meeting_alignment' "
                "where t.kind='meeting_alignment' and t.status='sent' and trim(r.final_message)<>'' "
                "order by datetime(json_extract(t.parameters_json,'$.ended_at')),t.id")]
            return [job for task_id in ids if (job := self._native_meeting_alignment_job(db, task_id)) is not None]

    def list_meeting_alignment_jobs_ended_between(
        self, start: str, end: str
    ) -> list[MeetingAlignmentJob]:
        """Every discovered meeting that ended in [start, end), oldest first."""
        with self._connect() as db:
            ids = [int(row[0]) for row in db.execute(
                "select id from tasks where kind='meeting_alignment' "
                "and datetime(json_extract(parameters_json,'$.ended_at'))>=datetime(?) "
                "and datetime(json_extract(parameters_json,'$.ended_at'))<datetime(?) "
                "order by datetime(json_extract(parameters_json,'$.ended_at')),id", (start, end))]
            return [job for task_id in ids if (job := self._native_meeting_alignment_job(db, task_id)) is not None]

    def recurring_meeting_group_targets(self, title: str) -> list[tuple[str, str, int]]:
        with self._connect() as db:
            rows = db.execute(
                "select r.target_id,max(r.target_title) as target_title,count(*) as sent_count "
                "from tasks t join task_results r on r.task_id=t.id and r.result_kind='meeting_alignment' "
                "where t.kind='meeting_alignment' and json_extract(t.parameters_json,'$.title')=? "
                "and t.status='sent' and r.target_kind='group' and trim(r.target_id)<>'' and trim(r.final_message)<>'' "
                "group by r.target_id having count(*)>=2 "
                "order by sent_count desc,max(t.id) desc limit 5",
                (title,),
            ).fetchall()
        return [
            (str(row["target_id"]), str(row["target_title"]), int(row["sent_count"]))
            for row in rows
        ]

    def list_meeting_alignment_runs(
        self,
        job_id: int,
    ) -> list[MeetingAlignmentRun]:
        from app.native_standalone import native_run_ref

        with self._connect() as db:
            rows = db.execute(
                """
                select r.*, p.job_id from runs r
                join run_provenance p on p.run_id=r.id and p.source_type='meeting_alignment_runs'
                where r.task_id=?
                order by r.id desc
                """,
                (job_id,),
            ).fetchall()
            runs = [(row, native_run_ref(db, row["id"], "meeting_alignment_runs")) for row in rows]
        return [self._meeting_alignment_run_from_row(row, provenance) for row, provenance in runs]

    def get_meeting_alignment_run(self, run_id: int) -> MeetingAlignmentRun | None:
        from app.native_standalone import native_run_ref
        with self._connect() as db:
            row = db.execute(
                "select r.*, p.job_id from runs r join run_provenance p on p.run_id=r.id "
                "where r.id=? and p.source_type='meeting_alignment_runs'", (run_id,),
            ).fetchone()
            if row is None:
                return None
            return self._meeting_alignment_run_from_row(row, native_run_ref(db, run_id, "meeting_alignment_runs"))

    def recovered_meeting_alignment_run_ids_since(
        self,
        created_since: str,
    ) -> set[int]:
        """Return retry runs superseded by a completed meeting outcome."""
        with self._connect() as db:
            rows = db.execute("select earlier.id from runs earlier "
                "join run_provenance ep on ep.run_id=earlier.id and ep.source_type='meeting_alignment_runs' "
                "join tasks jobs on jobs.id=earlier.task_id and jobs.kind='meeting_alignment' "
                "where earlier.created_at>=? and earlier.status in ('retry','failed') and jobs.status in ('sent','no_action') "
                "and exists (select 1 from runs later join run_provenance lp on lp.run_id=later.id "
                "and lp.source_type='meeting_alignment_runs' where later.task_id=earlier.task_id "
                "and later.id>earlier.id and later.status in ('ready_to_send','sent','no_action'))", (created_since,)).fetchall()
        return {int(row["id"]) for row in rows}

    def has_later_meeting_alignment_run(self, job_id: int, run_id: int) -> bool:
        with self._connect() as db:
            row = db.execute("select 1 from runs r join run_provenance p on p.run_id=r.id "
                "where p.source_type='meeting_alignment_runs' and r.task_id=? and r.id>? limit 1",
                (job_id, run_id)).fetchone()
        return row is not None

    def list_meeting_alignment_runs_for_codex_session(
        self,
        codex_session_id: str,
    ) -> list[MeetingAlignmentRun]:
        from app.native_standalone import native_run_ref

        with self._connect() as db:
            rows = db.execute(
                """
                select r.*, r.task_id as job_id from runs r
                join run_provenance p on p.run_id=r.id and p.source_type='meeting_alignment_runs'
                where r.session_id=? order by r.id desc
                """,
                (codex_session_id,),
            ).fetchall()
            runs = [(row, native_run_ref(db, row["id"], "meeting_alignment_runs")) for row in rows]
        return [self._meeting_alignment_run_from_row(row, provenance) for row, provenance in runs]

    @staticmethod
    def _validate_meeting_alignment_status(status: object) -> str:
        return TypeAdapter(MeetingAlignmentQueueStatus).validate_python(status)

    def attach_meeting_alignment_segment(
        self,
        job_id: int,
        *,
        segment_id: str,
        eligible_at: str,
        status: str,
    ) -> bool:
        """Record a later recording of a meeting and reopen its job to re-summarise.

        Returns False when this recording is already attached, so a repeated scan
        does not keep reopening a job that is already covering it.
        """
        with self._immediate_write_transaction() as db:
            from app.task_entity_storage import get_task, update_task_cas

            row = db.execute(
                "select id from tasks where kind='meeting_alignment' and id=?",
                (job_id,),
            ).fetchone()
            if row is None:
                return False
            task = get_task(db, job_id)
            assert task is not None
            source_json = task["parameters"].get("source_json", "{}")
            try:
                source = json.loads(source_json or "{}")
            except (TypeError, ValueError):
                source = {}
            segments = source.get("extra_segment_ids")
            segments = list(segments) if isinstance(segments, list) else []
            if segment_id in segments:
                return False
            segments.append(segment_id)
            source["extra_segment_ids"] = segments
            params = {**task["parameters"], "source_json": json.dumps(source, ensure_ascii=False, sort_keys=True),
                      "eligible_at": eligible_at}
            changed = update_task_cas(
                db, task_id=job_id, expected={"status": task["status"]},
                changes={"status": status, "attempts": 0, "locked_at": None,
                         "available_at": "", "error": "", "updated_at": db.execute("select current_timestamp").fetchone()[0]},
                parameters=params,
            )
            return changed is not None

    def upsert_meeting_alignment_job(
        self,
        *,
        meeting_id: str,
        title: str,
        source_json: str,
        participants_json: str,
        ended_at: str,
        eligible_at: str,
        status: MeetingAlignmentQueueStatus,
    ) -> int:
        validated_status = self._validate_meeting_alignment_status(status)
        from app.task_entity_storage import associate_business_key, create_task, get_task

        with self._immediate_write_transaction() as db:
            existing = db.execute(
                "select id from tasks where kind='meeting_alignment' and json_extract(parameters_json,'$.meeting_id')=?",
                (meeting_id,),
            ).fetchone()
            if existing is None:
                task = create_task(db, values={"kind": "meeting_alignment", "status": validated_status,
                    "available_at": "", "attempts": 0, "error": "", "locked_at": None,
                    "created_at": db.execute("select current_timestamp").fetchone()[0],
                    "updated_at": db.execute("select current_timestamp").fetchone()[0]}, parameters={
                    "meeting_id": meeting_id, "title": title, "source_json": source_json,
                    "participants_json": participants_json, "ended_at": ended_at, "eligible_at": eligible_at})
                task_id = int(task["id"])
                associate_business_key(db, task_id=task_id,
                    business_key=f"meeting-alignment:{task_id}:{meeting_id}")
                db.execute(
                    "insert into task_results(task_id,result_kind,decision_json,target_kind,target_id,target_title,"
                    "mentions_json,final_message,send_result_json,calendar_summary_status,calendar_summary_result_json) "
                    "values(?,'meeting_alignment','{}','','','','[]','','{}','not_started','{}')",
                    (task_id,),
                )
                return task_id
            task_id = int(existing["id"])
            task = get_task(db, task_id)
            assert task is not None
            if task["status"] == "waiting":
                parameters = {**task["parameters"], "title": title, "source_json": source_json,
                    "participants_json": participants_json, "ended_at": ended_at, "eligible_at": eligible_at}
                from app.task_entity_storage import update_task_cas
                update_task_cas(db, task_id=task_id, expected={"status": "waiting"},
                    changes={"status": validated_status, "updated_at": db.execute("select current_timestamp").fetchone()[0]},
                    parameters=parameters)
            return task_id









    def claim_meeting_alignment_jobs(
        self,
        limit: int,
        now: str,
    ) -> list[MeetingAlignmentJob]:
        if limit <= 0:
            return []
        from app.task_entity_storage import update_task_cas
        with self._immediate_write_transaction() as db:
            rows = db.execute(
                "select id,status,locked_at,attempts,available_at,parameters_json from tasks "
                "where kind='meeting_alignment' and status in ('waiting','pending','retry') "
                "and datetime(json_extract(parameters_json,'$.eligible_at'))<=datetime(?) "
                "and (coalesce(available_at,'')='' or datetime(available_at)<=datetime(?)) "
                "order by max(datetime(json_extract(parameters_json,'$.eligible_at')) ,"
                "coalesce(datetime(nullif(available_at,'')),datetime(json_extract(parameters_json,'$.eligible_at')))),id limit ?",
                (now, now, limit),
            ).fetchall()
            jobs = []
            stamp = db.execute("select current_timestamp").fetchone()[0]
            for row in rows:
                task_id = int(row["id"])
                changed = update_task_cas(db, task_id=task_id,
                    expected={"status": row["status"], "locked_at": row["locked_at"]},
                    changes={"status": "processing", "attempts": (row["attempts"] or 0) + 1,
                             "locked_at": stamp, "updated_at": stamp})
                if changed is not None:
                    job = self._native_meeting_alignment_job(db, task_id)
                    if job is not None:
                        jobs.append(job)
            return sorted(jobs, key=lambda job: (
                max(self._parse_stored_timestamp(job.eligible_at),
                    self._parse_stored_timestamp(job.available_at or job.eligible_at)), job.id))

    def update_meeting_alignment_job(self, job_id: int, **values: object) -> None:
        if not values:
            return
        allowed_columns = {
            "title",
            "source_json",
            "participants_json",
            "ended_at",
            "eligible_at",
            "status",
            "locked_at",
            "available_at",
            "error",
            "decision_json",
            "target_kind",
            "target_id",
            "target_title",
            "mentions_json",
            "final_message",
            "send_result_json",
            "calendar_summary_status",
            "calendar_summary_result_json",
        }
        filtered = self._filter_allowed_values(values, allowed_columns)
        settled_status = filtered.get("status")
        release_ready_lock_on_transition = False
        if "status" in filtered:
            filtered["status"] = self._validate_meeting_alignment_status(
                filtered["status"]
            )
            if (
                filtered["status"] == "ready_to_send"
                and "locked_at" not in filtered
            ):
                release_ready_lock_on_transition = True
                filtered.setdefault("available_at", "")
            elif filtered["status"] in {
                "waiting",
                "pending",
                "no_action",
                "sent",
                "retry",
                "failed",
                "quarantined",
                "skipped",
                "needs_human",
            }:
                filtered.setdefault("locked_at", None)
        from app.task_entity_storage import get_task, update_task_cas
        lifecycle_fields = {name: filtered.pop(name) for name in tuple(filtered)
                            if name in {"status", "locked_at", "available_at", "error"}}
        with self._immediate_write_transaction() as db:
            task = get_task(db, job_id)
            if task is None or task["kind"] != "meeting_alignment":
                return
            parameters = {name: filtered.pop(name) for name in tuple(filtered)
                          if name in {"title", "source_json", "participants_json", "ended_at", "eligible_at"}}
            results = filtered
            if lifecycle_fields.get("status") in {"waiting", "pending", "no_action", "sent", "retry", "failed", "quarantined", "skipped", "needs_human"}:
                lifecycle_fields.setdefault("locked_at", None)
            if release_ready_lock_on_transition and lifecycle_fields.get("status") == "ready_to_send":
                lifecycle_fields.setdefault("available_at", "")
                if task["status"] != "ready_to_send":
                    lifecycle_fields.setdefault("locked_at", None)
            if lifecycle_fields:
                lifecycle_fields["updated_at"] = db.execute("select current_timestamp").fetchone()[0]
                update_task_cas(db, task_id=job_id,
                    expected={"status": task["status"], "locked_at": task["locked_at"]},
                    changes=lifecycle_fields,
                    parameters={**task["parameters"], **parameters} if parameters else None)
            elif parameters:
                update_task_cas(db, task_id=job_id,
                    expected={"status": task["status"]}, changes={"updated_at": db.execute("select current_timestamp").fetchone()[0]},
                    parameters={**task["parameters"], **parameters})
            if results:
                inserted = {
                    "task_id": job_id, "result_kind": "meeting_alignment",
                    "decision_json": "{}", "target_kind": "", "target_id": "", "target_title": "",
                    "mentions_json": "[]", "final_message": "", "send_result_json": "{}",
                    "calendar_summary_status": "not_started", "calendar_summary_result_json": "{}",
                    **results,
                }
                columns = list(inserted)
                db.execute(
                    f"insert into task_results({','.join(columns)}) values({','.join('?' for _ in columns)}) "
                    f"on conflict(task_id,result_kind) do update set {','.join(f'{name}=excluded.{name}' for name in results)}",
                    tuple(inserted.values()),
                )
        if settled_status in {"sent", "skipped"}:
            self.compact_meeting_consumer_input(job_id)

    def compact_meeting_consumer_input(self, job_id: int) -> bool:
        """Retire nonreplayable input only after every field has an exact source."""
        from app.meeting_consumer_source import (
            compact_meeting_consumer, scheduled_consumer_source_fields,
        )

        job = self.get_meeting_alignment_job(job_id)
        if job.status not in {"sent", "skipped"}:
            return False
        if "scheduled_consumer" not in json.loads(job.source_json):
            return False
        with self._connect() as db:
            attempts = db.execute(
                "select a.runtime_kind,a.session_id,a.transcript_start,a.transcript_end "
                "from runtime_attempts a join runs r on a.parent_id=r.id "
                "join run_provenance p on p.run_id=r.id and p.source_type='meeting_alignment_runs' "
                "where r.task_id=? and a.status not in ('starting','running') order by a.id desc",
                (job_id,),
            ).fetchall()
        compact = compact_meeting_consumer(job.source_json, attempts,
            source_reader=lambda context: scheduled_consumer_source_fields(self, context))
        if compact is None:
            return False
        from app.task_entity_storage import get_task, update_task_cas
        with self._immediate_write_transaction() as db:
            task = get_task(db, job_id)
            if task is None or task["kind"] != "meeting_alignment" or task["status"] not in {"sent", "skipped"}:
                return False
            if task["parameters"].get("source_json", "{}") != job.source_json:
                return False
            parameters = {**task["parameters"], "source_json": compact}
            changed = update_task_cas(db, task_id=job_id,
                expected={"status": task["status"], "updated_at": task["updated_at"]},
                changes={"updated_at": db.execute("select current_timestamp").fetchone()[0]},
                parameters=parameters)
            return changed is not None

    def compact_terminal_meeting_consumer_inputs(self) -> dict[str, int]:
        """One explicit migration batch; normal writes compact their own job."""
        with self._connect() as db:
            ids = [int(row[0]) for row in db.execute(
                "select id from tasks where kind='meeting_alignment' and status in ('sent','skipped')"
            )]
        compacted = sum(self.compact_meeting_consumer_input(job_id) for job_id in ids)
        return {"examined": len(ids), "compacted": compacted}


    def claim_ready_to_send_meeting_alignment_jobs(
        self,
        limit: int,
        now: str,
    ) -> list[MeetingAlignmentJob]:
        if limit <= 0:
            return []
        token = uuid4().hex
        from app.task_entity_storage import update_task_cas
        with self._connect() as db:
            candidate = db.execute(
                "select 1 from tasks where kind='meeting_alignment' and status='ready_to_send' and locked_at is null "
                "and (coalesce(available_at,'')='' or datetime(available_at)<=datetime(?)) "
                "limit 1",
                (now,),
            ).fetchone()
            if candidate is None:
                return []
        with claim_connection(self, immediate=True) as db:
            if db is None:
                return []
            ids = [int(row[0]) for row in db.execute(
                "select id from tasks where kind='meeting_alignment' and status='ready_to_send' "
                "and locked_at is null and (coalesce(available_at,'')='' or datetime(available_at)<=datetime(?)) "
                "order by id limit ?", (now, limit))]
            jobs = []
            stamp = db.execute("select current_timestamp").fetchone()[0]
            for task_id in ids:
                changed = update_task_cas(db, task_id=task_id,
                    expected={"status": "ready_to_send", "locked_at": None},
                    changes={"locked_at": stamp, "updated_at": stamp})
                if changed is None:
                    continue
                upsert_meeting_alignment_delivery_claim(
                    db, job_id=task_id, claim_token=token,
                )
                job = self._native_meeting_alignment_job(db, task_id)
                if job is not None:
                    jobs.append(job.model_copy(update={"delivery_claim_token": token}))
            return jobs

    def claim_ready_to_send_meeting_alignment_job(
        self, job_id: int, *, now: str
    ) -> MeetingAlignmentJob | None:
        if job_id <= 0:
            raise ValueError("meeting alignment job id must be positive")
        from app.task_entity_storage import update_task_cas
        with claim_connection(self, immediate=True) as db:
            if db is None:
                return None
            row = db.execute("select status,locked_at,available_at from tasks "
                "where id=? and kind='meeting_alignment'", (job_id,)).fetchone()
            if row is None or row["status"] != "ready_to_send" or row["locked_at"] is not None or (
                row["available_at"] and db.execute("select datetime(?)<=datetime(?)", (row["available_at"], now)).fetchone()[0] != 1
            ):
                return None
            stamp = db.execute("select current_timestamp").fetchone()[0]
            if update_task_cas(db, task_id=job_id, expected={"status": "ready_to_send", "locked_at": None},
                               changes={"locked_at": stamp, "updated_at": stamp}) is None:
                return None
            token = uuid4().hex
            upsert_meeting_alignment_delivery_claim(
                db, job_id=job_id, claim_token=token,
            )
            job = self._native_meeting_alignment_job(db, job_id)
            return None if job is None else job.model_copy(update={"delivery_claim_token": token})

    def release_ready_to_send_meeting_alignment_claims(
        self, jobs: list[MeetingAlignmentJob]
    ) -> None:
        if not jobs:
            return
        from app.task_entity_storage import update_task_cas
        with self._immediate_write_transaction() as db:
            stamp = db.execute("select current_timestamp").fetchone()[0]
            for job in jobs:
                claim = db.execute("select td_claim_token from actions where record_type='meeting_alignment_delivery_claims' "
                    "and td_claim_job_id=?", (job.id,)).fetchone()
                if claim is None or claim[0] != job.delivery_claim_token or not job.delivery_claim_token:
                    continue
                update_task_cas(db, task_id=job.id,
                    expected={"status": "ready_to_send", "locked_at": job.locked_at},
                    changes={"locked_at": None, "updated_at": stamp})
                db.execute("delete from actions where record_type='meeting_alignment_delivery_claims' "
                           "and td_claim_job_id=? and td_claim_token=?", (job.id, job.delivery_claim_token))

    def schedule_ready_to_send_meeting_alignment_retry(
        self,
        job_id: int,
        *,
        error: str,
        available_at: str,
        calendar_result_json: str | None = None,
        send_result_json: str | None = None,
        exhausted: bool = False,
    ) -> MeetingAlignmentJob:
        from app.task_entity_storage import get_task, update_task_cas
        with self._immediate_write_transaction() as db:
            task = get_task(db, job_id)
            if task is None or task["kind"] != "meeting_alignment" or task["status"] != "ready_to_send" or task["locked_at"] is None:
                raise ValueError(
                    "ready meeting retry requires an exclusive claim"
                )
            updated = update_task_cas(db, task_id=job_id,
                expected={"status": "ready_to_send", "locked_at": task["locked_at"]},
                changes={"attempts": (task["attempts"] or 0) + 1, "available_at": available_at,
                         **({"status": "failed"} if exhausted else {}),
                         "error": error, "locked_at": None,
                         "updated_at": db.execute("select current_timestamp").fetchone()[0]})
            assert updated is not None
            if calendar_result_json is not None:
                db.execute(
                    "update task_results set calendar_summary_status='failed', calendar_summary_result_json=?, "
                    "send_result_json=coalesce(?,send_result_json) "
                    "where task_id=? and result_kind='meeting_alignment'",
                    (calendar_result_json, send_result_json, job_id),
                )
            return self._native_meeting_alignment_job(db, job_id)

    def reset_ready_to_send_meeting_alignment_jobs(
        self,
    ) -> list[MeetingAlignmentJob]:
        from app.task_entity_storage import update_task_cas
        with self._immediate_write_transaction() as db:
            rows = db.execute("select id,locked_at from tasks where kind='meeting_alignment' "
                              "and status='ready_to_send' and locked_at is not null").fetchall()
            updated_ids = []
            stamp = db.execute("select current_timestamp").fetchone()[0]
            for row in rows:
                changed = update_task_cas(db, task_id=int(row["id"]),
                    expected={"status": "ready_to_send", "locked_at": row["locked_at"]},
                    changes={"locked_at": None, "updated_at": stamp})
                if changed is not None:
                    updated_ids.append(int(row["id"]))
            db.execute("delete from actions where record_type='meeting_alignment_delivery_claims'")
            jobs = [job for task_id in updated_ids if (job := self._native_meeting_alignment_job(db, task_id)) is not None]
            return sorted(jobs, key=lambda job: job.id)

    def reset_processing_meeting_alignment_jobs(
        self,
    ) -> list[MeetingAlignmentJob]:
        with self._agent_run_write_transaction(None) as (db, (_, now_text)):
            from app.task_entity_storage import update_task_cas
            from app.run_entity_storage import update_run_cas, update_runtime_attempt_cas

            task_rows = db.execute("select id,attempts,locked_at,lease_owner,lease_expires_at from tasks "
                "where kind='meeting_alignment' and status='processing' order by id").fetchall()
            recovered = []
            for task in task_rows:
                task_id = int(task["id"])
                changed = update_task_cas(db, task_id=task_id,
                    expected={"status": "processing", "locked_at": task["locked_at"]},
                    changes={"status": "retry", "attempts": max((task["attempts"] or 0) - 1, 0),
                             "locked_at": None, "lease_owner": "", "owner_pid": 0,
                             "lease_expires_at": "", "updated_at": now_text})
                if changed is not None:
                    job = self._native_meeting_alignment_job(db, task_id)
                    if job is not None:
                        recovered.append(job)
            task_ids = [int(task["id"]) for task in task_rows]
            if task_ids:
                placeholders = ",".join("?" for _ in task_ids)
                runs = db.execute("select r.id from runs r join run_provenance p on p.run_id=r.id "
                    f"where p.source_type='meeting_alignment_runs' and r.task_id in ({placeholders}) "
                    "and r.status='running' order by r.id", task_ids).fetchall()
                error = json.dumps({"kind": "meeting_alignment_service_startup_requeue",
                    "message": "service restarted while meeting work was claimed"}, ensure_ascii=False)
                for row in runs:
                    run_id = int(row["id"])
                    update_run_cas(db, run_id=run_id, expected={"status": "running"},
                        changes={"status": "retry", "error": error, "completed_at": now_text,
                                 "updated_at": now_text, "lease_owner": "", "lease_expires_at": ""})
                    attempts = db.execute("select id,status from runtime_attempts where parent_id=? "
                        "and workload_kind in ('meeting','meeting_audit') and status in ('starting','running')", (run_id,)).fetchall()
                    for attempt in attempts:
                        update_runtime_attempt_cas(db, attempt_id=int(attempt["id"]),
                            expected={"status": attempt["status"]},
                            changes={"status": "failed", "failure_class": "process",
                                     "failure_code": "runtime_parent_requeued", "failover_permitted": 1,
                                     "lease_owner": "", "lease_expires_at": "", "finished_at": now_text,
                                     "updated_at": now_text})
            return sorted(recovered, key=lambda job: job.id)

    def rerun_meeting_alignment_jobs(self, job_ids: list[int]) -> list[int]:
        """Reset selected unsent terminal meeting jobs for fresh analysis.

        Existing meeting alignment runs remain immutable. Only the queue
        projection and retry counter are reset; delivery must be reached again
        through the current analysis and target-selection path. A prepared
        delivery or live owner must use its existing recovery path instead.
        """
        ids = sorted({int(job_id) for job_id in job_ids if int(job_id) > 0})
        if not ids:
            return []
        with self._immediate_write_transaction() as db:
            from app.task_entity_storage import get_meeting_delivery_key, update_task_cas

            changed_ids = []
            for task_id in ids:
                task = db.execute("select * from tasks where id=? and kind='meeting_alignment'", (task_id,)).fetchone()
                if task is None or task["status"] not in {"failed", "no_action", "needs_human"} or task["locked_at"] is not None:
                    continue
                result = db.execute("select * from task_results where task_id=? and result_kind='meeting_alignment'", (task_id,)).fetchone()
                if result is None or result["send_result_json"] != "{}":
                    continue
                key = get_meeting_delivery_key(db, task_id)
                target_key_prefix = key + ":target:"
                if db.execute(
                    f"select 1 from ({OUTBOUND_POSTFIX_SQL}) where channel='dingtalk' "
                    "and (delivery_key in (?,?) or substr(delivery_key,1,length(?))=?) limit 1",
                    (key, key + ":sensitive", target_key_prefix, target_key_prefix),
                ).fetchone() or db.execute(
                    f"select 1 from ({OUTBOUND_POSTFIX_RECEIPT_SQL}) where channel='dingtalk' "
                    "and (delivery_key in (?,?) or substr(delivery_key,1,length(?))=?) limit 1",
                    (key, key + ":sensitive", target_key_prefix, target_key_prefix),
                ).fetchone():
                    continue
                if db.execute("select 1 from actions where record_type='meeting_alignment_delivery_claims' and td_claim_job_id=? limit 1", (task_id,)).fetchone():
                    continue
                if task["lease_owner"] and db.execute("select julianday(?)>julianday('now')", (task["lease_expires_at"],)).fetchone()[0]:
                    continue
                if db.execute("select 1 from runs r join run_provenance p on p.run_id=r.id "
                    "where p.source_type='meeting_alignment_runs' and r.task_id=? and r.status='running' limit 1", (task_id,)).fetchone():
                    continue
                if db.execute("select 1 from runtime_attempts a join runs r on r.id=a.parent_id "
                    "join run_provenance p on p.run_id=r.id and p.source_type='meeting_alignment_runs' "
                    "where r.task_id=? and a.status in ('starting','running') limit 1", (task_id,)).fetchone():
                    continue
                changed = update_task_cas(db, task_id=task_id,
                    expected={"status": task["status"], "locked_at": task["locked_at"], "updated_at": task["updated_at"]},
                    changes={"status": "retry", "attempts": 0, "locked_at": None, "available_at": "", "error": "",
                             "updated_at": db.execute("select current_timestamp").fetchone()[0]})
                if changed is None:
                    continue
                db.execute("update task_results set decision_json='{}',target_kind='',target_id='',target_title='',mentions_json='[]',final_message='',send_result_json='{}' "
                           "where task_id=? and result_kind='meeting_alignment'", (task_id,))
                changed_ids.append(task_id)
            return changed_ids

    def attach_asr_transcript_and_rerun_meeting_job(
        self, job_id: int, transcript: dict[str, Any]
    ) -> int | None:
        """Bind a complete, provenance-bearing ASR transcript to one failed job.

        This is a same-identity source recovery, not a delivery retry. It applies
        the ordinary meeting rerun effect guards and preserves prior runs.
        """
        from app.meeting_alignment_source import MeetingAsrTranscript

        if not isinstance(job_id, int) or isinstance(job_id, bool) or job_id <= 0:
            return None
        evidence = MeetingAsrTranscript.model_validate(transcript)
        transcript_json = evidence.model_dump(mode="json")
        with self._immediate_write_transaction() as db:
            from app.task_entity_storage import get_meeting_delivery_key, get_task, update_task_cas
            task = get_task(db, job_id)
            if task is None or task["kind"] != "meeting_alignment" or task["status"] != "failed" or task["locked_at"] is not None:
                return None
            try:
                source_json = task["parameters"].get("source_json", "{}")
                source = json.loads(source_json or "{}")
            except (TypeError, ValueError):
                return None
            if (
                not isinstance(source, dict)
                or source.get("meeting_id") != task["parameters"].get("meeting_id")
                or "asr_transcript" in source
                or not isinstance(source.get("calendar_evidence"), dict)
                or source["calendar_evidence"].get("source") != "calendar"
                or self._native_meeting_alignment_job(db, job_id).send_result_json != "{}"
            ):
                return None
            delivery_key = get_meeting_delivery_key(db, job_id)
            target_key_prefix = delivery_key + ":target:"
            if db.execute(
                f"select 1 from ({OUTBOUND_POSTFIX_SQL}) outbound where outbound.channel='dingtalk' "
                "and (outbound.delivery_key in (?,?) or substr(outbound.delivery_key,1,length(?))=?) limit 1",
                (delivery_key, delivery_key + ":sensitive", target_key_prefix, target_key_prefix),
            ).fetchone() or db.execute(
                f"select 1 from ({OUTBOUND_POSTFIX_RECEIPT_SQL}) outbound where outbound.channel='dingtalk' "
                "and (outbound.delivery_key in (?,?) or substr(outbound.delivery_key,1,length(?))=?) limit 1",
                (delivery_key, delivery_key + ":sensitive", target_key_prefix, target_key_prefix),
            ).fetchone():
                return None
            if db.execute(
                "select 1 from actions where record_type='meeting_alignment_delivery_claims' and td_claim_job_id=? limit 1", (job_id,),
            ).fetchone():
                return None
            if task["lease_owner"] and db.execute("select julianday(?)>julianday('now')", (task["lease_expires_at"],)).fetchone()[0]:
                return None
            if db.execute(
                "select 1 from runs r join run_provenance p on p.run_id=r.id "
                "where p.source_type='meeting_alignment_runs' and r.task_id=? and r.status='running' limit 1",
                (job_id,),
            ).fetchone():
                return None
            if db.execute(
                "select 1 from runtime_attempts a join runs r on r.id=a.parent_id "
                "join run_provenance p on p.run_id=r.id and p.source_type='meeting_alignment_runs' "
                "where a.workload_kind in ('meeting','meeting_audit') and r.task_id=? and a.status in ('starting','running') limit 1",
                (job_id,),
            ).fetchone():
                return None

            source["asr_transcript"] = transcript_json
            source_json = json.dumps(source, ensure_ascii=False, sort_keys=True)
            params = {**task["parameters"], "source_json": source_json}
            updated = update_task_cas(db, task_id=job_id,
                expected={"status": "failed", "locked_at": None, "updated_at": task["updated_at"]},
                changes={"status": "retry", "attempts": 0, "locked_at": None, "available_at": "", "error": "",
                         "updated_at": db.execute("select current_timestamp").fetchone()[0]}, parameters=params)
            if updated is None:
                return None
            db.execute("update task_results set decision_json='{}',target_kind='',target_id='',target_title='',mentions_json='[]',final_message='',send_result_json='{}' "
                       "where task_id=? and result_kind='meeting_alignment'", (job_id,))
            return job_id

    def baseline_meeting_alignment_jobs_before(
        self,
        activated_at: str,
    ) -> list[MeetingAlignmentJob]:
        from app.task_entity_storage import update_task_cas
        with self._immediate_write_transaction() as db:
            rows = db.execute("select t.id,t.status,t.locked_at,t.updated_at from tasks t join task_results r "
                "on r.task_id=t.id and r.result_kind='meeting_alignment' where t.kind='meeting_alignment' "
                "and datetime(json_extract(t.parameters_json,'$.ended_at'))<datetime(?) "
                "and t.status in ('waiting','pending','processing','retry','ready_to_send','failed') "
                "and r.send_result_json='{}' order by t.id", (activated_at,)).fetchall()
            jobs = []
            for row in rows:
                task_id = int(row["id"])
                changed = update_task_cas(db, task_id=task_id,
                    expected={"status": row["status"], "locked_at": row["locked_at"], "updated_at": row["updated_at"]},
                    changes={"status": "no_action", "locked_at": None, "available_at": "", "error": "",
                             "updated_at": db.execute("select current_timestamp").fetchone()[0]})
                if changed is None:
                    continue
                db.execute("update task_results set decision_json='{}',target_kind='',target_id='',target_title='',mentions_json='[]',final_message='',send_result_json='{}' "
                           "where task_id=? and result_kind='meeting_alignment'", (task_id,))
                job = self._native_meeting_alignment_job(db, task_id)
                if job is not None:
                    jobs.append(job)
            return jobs

    @staticmethod
    def _meeting_has_outbound_history(db: sqlite3.Connection, job_id: int) -> bool:
        from app.task_entity_storage import get_meeting_delivery_key

        key = get_meeting_delivery_key(db, job_id)
        target_prefix = key + ":target:"
        for projection in (OUTBOUND_POSTFIX_SQL, OUTBOUND_POSTFIX_RECEIPT_SQL):
            if db.execute(
                f"select 1 from ({projection}) outbound where channel='dingtalk' "
                "and (delivery_key in (?,?) or substr(delivery_key,1,length(?))=?) limit 1",
                (key, key + ":sensitive", target_prefix, target_prefix),
            ).fetchone():
                return True
        return False

    def claim_meeting_todo_creation(self, key: str) -> bool:
        with self._immediate_write_transaction() as db:
            if db.execute(
                f"select 1 from ({state_projection('service_state')}) where key=?",
                (key,),
            ).fetchone():
                return False
            upsert_state(
                db, "service_state", {"key": key, "value": "creating"},
                {"value": state_json_field("value"), "updated_at": "json_quote(current_timestamp)"},
            )
            return True

    def meeting_has_outbound_history(self, job_id: int) -> bool:
        with self._connect() as db:
            return self._meeting_has_outbound_history(db, job_id)

    def reopen_meeting_alignment_job_for_replay(
        self,
        job_id: int,
        *,
        title: str,
        source_json: str,
        participants_json: str,
        ended_at: str,
        eligible_at: str,
        explicit_replay: bool = False,
    ) -> MeetingAlignmentJob | None:
        from app.meeting_alignment_models import previous_meeting_audit_feedback
        from app.task_entity_storage import get_task, update_task_cas
        with self._immediate_write_transaction() as db:
            task = get_task(db, job_id)
            current = self._native_meeting_alignment_job(db, job_id)
            if (task is None or task["kind"] != "meeting_alignment" or current is None
                    or task["status"] not in {"no_action", "failed", "needs_human"}
                    or task["locked_at"] is not None or current.send_result_json != "{}"):
                return None
            if db.execute(
                "select 1 from actions where record_type='meeting_alignment_delivery_claims' "
                "and td_claim_job_id=? limit 1",
                (job_id,),
            ).fetchone():
                return None
            if task["lease_owner"] and db.execute(
                "select julianday(?)>julianday('now')", (task["lease_expires_at"],)
            ).fetchone()[0]:
                return None
            if db.execute(
                "select 1 from runs r join run_provenance p on p.run_id=r.id "
                "where p.source_type='meeting_alignment_runs' and r.task_id=? "
                "and r.status='running' limit 1",
                (job_id,),
            ).fetchone() or db.execute(
                "select 1 from runtime_attempts a join runs r on r.id=a.parent_id "
                "join run_provenance p on p.run_id=r.id "
                "and p.source_type='meeting_alignment_runs' "
                "where r.task_id=? and a.status in ('starting','running') limit 1",
                (job_id,),
            ).fetchone():
                return None
            if self._meeting_has_outbound_history(db, job_id):
                return None
            parameters = {**task["parameters"], "title": title, "source_json": source_json,
                          "participants_json": participants_json, "ended_at": ended_at, "eligible_at": eligible_at}
            changed = update_task_cas(db, task_id=job_id,
                expected={"status": task["status"], "updated_at": task["updated_at"]},
                changes={"status": "pending", "attempts": 0, "locked_at": None,
                         "available_at": "", "error": "",
                         "updated_at": db.execute("select current_timestamp").fetchone()[0]},
                parameters=parameters)
            if changed is None:
                return None
            feedback, _ = previous_meeting_audit_feedback(current.decision_json)
            retained_decision = "{}"
            if feedback is not None:
                audit = json.loads(current.decision_json)["_service_audit"]
                if explicit_replay and current.status in {"failed", "needs_human"}:
                    audit["feedback_cycles"] = 0
                retained_decision = json.dumps({"_service_audit": audit}, ensure_ascii=False)
            db.execute("update task_results set decision_json=?,target_kind='',target_id='',target_title='',mentions_json='[]',final_message='',send_result_json='{}' "
                       "where task_id=? and result_kind='meeting_alignment'", (retained_decision, job_id))
            return self._native_meeting_alignment_job(db, job_id)

    def list_failed_meeting_receipt_candidates(self, *, after_id: int, limit: int) -> list[int]:
        with self._connect() as db:
            return [
                int(row[0])
                for row in db.execute(
                    f"""
                    select task.id from tasks task
                    join task_results result on result.task_id=task.id and result.result_kind='meeting_alignment'
                    join task_business_keys identity on identity.task_id=task.id
                    where task.kind='meeting_alignment' and task.status='failed'
                      and task.locked_at is null and task.id>? and result.send_result_json='{{}}'
                      and exists (
                          select 1 from ({OUTBOUND_POSTFIX_RECEIPT_SQL}) receipt
                          where receipt.channel='dingtalk'
                            and receipt.delivery_key=identity.business_key
                          union all
                          select 1 from ({OUTBOUND_POSTFIX_RECEIPT_SQL}) receipt
                          where receipt.channel='dingtalk'
                            -- The ':' byte before ';' bounds the entire ':target:' prefix.
                            and receipt.delivery_key>=identity.business_key || ':target:'
                            and receipt.delivery_key<identity.business_key || ':target;'
                      )
                    order by task.id limit ?
                    """,
                    (after_id, limit),
                )
            ]

    def restore_confirmed_meeting_delivery(
        self, job: MeetingAlignmentJob, *, key: str, prepared: PreparedOutboundMessage,
        receipt: dict[str, object], result_json: str, settle_delivery_only: bool = False,
    ) -> bool:
        """Restore confirmed deliveries only while every local proof still matches."""
        from app.meeting_alignment_delivery import MeetingDeliveryResult, meeting_followup_delivery_plan
        from app.meeting_alignment_models import (
            load_persisted_meeting_alignment_decision,
            meeting_decision_audit_is_approved,
        )

        result = MeetingDeliveryResult.model_validate_json(result_json)
        if (result.message_text != prepared.final_body or result.send_result != receipt
                or result.target_kind != job.target_kind or result.target_id != job.target_id
                or result.sensitive_private_merged):
            return False
        try:
            stored_decision = json.loads(job.decision_json)
            if (
                isinstance(stored_decision, dict)
                and "_service_audit" in stored_decision
                and not meeting_decision_audit_is_approved(job.decision_json)
            ):
                return False
            decision, _ = load_persisted_meeting_alignment_decision(job.decision_json)
        except (TypeError, ValueError, json.JSONDecodeError):
            return False
        if decision.target is None:
            return False
        if (decision.ordinary_follow_up_messages or decision.sensitive_private_messages) and (
            not meeting_decision_audit_is_approved(job.decision_json) or decision.follow_up_todos
        ):
            return False
        binding_target_kind = (
            "group" if decision.target.kind == "group"
            else "user" if decision.target.direct_user_id
            else "open_user"
        )
        from app.task_entity_storage import get_meeting_delivery_key, get_task, update_task_cas
        with self._immediate_write_transaction() as db:
            base_key = get_meeting_delivery_key(db, job.id)
            try:
                live_key = self.resolve_meeting_alignment_delivery_key(
                    base_key, target_kind=binding_target_kind, target_id=job.target_id, _db=db,
                )
            except ValueError:
                return False
            if live_key != key:
                return False
            proofs = [(key, binding_target_kind, job.target_id, prepared.final_body, receipt)]
            ordinary_plan, private_plan = meeting_followup_delivery_plan(decision, base_key, key)
            for plan, deliveries in (
                (ordinary_plan, result.ordinary_follow_up_deliveries),
                (private_plan, result.sensitive_private_deliveries),
            ):
                by_target = {delivery.target_id: delivery for delivery in deliveries}
                keys = {message.target.direct_user_id.strip(): message_key for message, message_key in plan}
                if len(by_target) != len(deliveries) or by_target.keys() != keys.keys():
                    return False
                proofs.extend(
                    (keys[target_id], "user", target_id, delivery.message_text, delivery.send_result)
                    for target_id, delivery in by_target.items()
                )
            split_key = f"{key}:sensitive"
            if not any(message_key == split_key for _, message_key in private_plan) and db.execute(
                f"select 1 from ({OUTBOUND_POSTFIX_SQL}) where channel='dingtalk' and delivery_key=?",
                (split_key,),
            ).fetchone():
                return False
            for proof_key, kind, target_id, body, provider_result in proofs:
                proof = db.execute(f"""
                    select prepared.final_body, receipt.provider_result_json, target.value as target
                    from ({OUTBOUND_POSTFIX_SQL}) prepared
                    join ({OUTBOUND_POSTFIX_RECEIPT_SQL}) receipt using (channel, delivery_key)
                    join ({state_projection('service_state')}) target on target.key=?
                    where prepared.channel='dingtalk' and prepared.delivery_key=?
                    """, (f"meeting_delivery_target:v1:dingtalk:{proof_key}", proof_key),
                ).fetchone()
                if (
                    proof is None or proof["final_body"] != body
                    or json.loads(proof["provider_result_json"]) != provider_result
                    or json.loads(proof["target"]) != {"kind": kind, "id": target_id}
                ):
                    return False
            task = get_task(db, job.id)
            if task is None or task["kind"] != "meeting_alignment" or task["lease_owner"] and db.execute(
                "select julianday(?)>julianday('now')", (task["lease_expires_at"],)).fetchone()[0]:
                return False
            current = self._native_meeting_alignment_job(db, job.id)
            if (current is None or current.status != "failed" or current.locked_at is not None
                    or current.send_result_json != "{}" or current.decision_json != job.decision_json
                    or current.target_kind != job.target_kind or current.target_id != job.target_id
                    or current.updated_at != job.updated_at or current.source_json != job.source_json
                    or current.calendar_summary_status != job.calendar_summary_status
                    or current.calendar_summary_result_json != job.calendar_summary_result_json):
                return False
            result_update = db.execute(
                "update task_results set send_result_json=?,final_message=? where task_id=? "
                "and result_kind='meeting_alignment' and decision_json=? and target_kind=? and target_id=? "
                "and send_result_json='{}' and final_message=?",
                (result_json, prepared.final_body, job.id, job.decision_json, job.target_kind,
                 job.target_id, job.final_message),
            )
            if result_update.rowcount != 1:
                return False
            changed = update_task_cas(db, task_id=job.id,
                expected={"status": "failed", "locked_at": None, "updated_at": job.updated_at,
                          "lease_owner": task["lease_owner"], "lease_expires_at": task["lease_expires_at"]},
                changes={"status": "sent" if settle_delivery_only else "ready_to_send",
                         "available_at": "", "error": "",
                         "updated_at": db.execute("select current_timestamp").fetchone()[0]})
            if changed is None:
                raise RuntimeError("Meeting Task changed while restoring the confirmed delivery")
            return True

    def resume_verified_meeting_calendar(self, job: MeetingAlignmentJob) -> bool:
        """Compare the exact snapshot checked by recover_meeting_todos, retaining sent JSON."""
        from app.task_entity_storage import update_task_cas

        with self._immediate_write_transaction() as db:
            if (job.status != "failed" or job.locked_at or job.send_result_json == "{}"
                    or self._native_meeting_alignment_job(db, job.id) != job):
                return False
            return bool(update_task_cas(
                db, task_id=job.id, expected={"status": "failed", "locked_at": None,
                                              "updated_at": job.updated_at},
                changes={"status": "ready_to_send", "available_at": "", "error": "",
                         "updated_at": db.execute("select current_timestamp").fetchone()[0]},
            ))

    def requeue_failed_meeting_delivery(self, job_id: int) -> MeetingAlignmentJob | None:
        """Resume a reviewed unsent delivery after independent provider readback."""
        from app.meeting_alignment_models import (
            load_persisted_meeting_alignment_decision,
            meeting_decision_audit_is_approved,
        )
        from app.task_entity_storage import get_task, update_task_cas

        current = self.get_meeting_alignment_job(job_id)
        if current is None or not meeting_decision_audit_is_approved(current.decision_json):
            return None
        decision, _ = load_persisted_meeting_alignment_decision(current.decision_json)
        if decision.target is None:
            return None
        target_kind = (
            "group" if decision.target.kind == "group"
            else "user" if decision.target.direct_user_id
            else "open_user"
        )
        target_id = (
            decision.target.conversation_id if target_kind == "group"
            else decision.target.direct_user_id or decision.target.open_dingtalk_id
        )
        if target_id != current.target_id:
            return None
        with self._immediate_write_transaction() as db:
            task = get_task(db, job_id)
            latest = self._native_meeting_alignment_job(db, job_id)
            if (task is None or latest is None or task["kind"] != "meeting_alignment"
                    or task["status"] != "failed" or task["locked_at"] is not None
                    or latest.decision_json != current.decision_json
                    or latest.updated_at != current.updated_at
                    or latest.source_json != current.source_json
                    or latest.send_result_json != "{}"
                    or latest.target_kind != current.target_kind
                    or latest.target_id != current.target_id
                    or latest.final_message != current.final_message
                    or latest.error != current.error):
                return None
            from app.task_entity_storage import get_meeting_delivery_key
            delivery_key = get_meeting_delivery_key(db, job_id)
            target_key_prefix = delivery_key + ":target:"
            if db.execute(
                f"select 1 from ({OUTBOUND_POSTFIX_RECEIPT_SQL}) outbound "
                "where outbound.channel='dingtalk' and (outbound.delivery_key in (?,?) "
                "or substr(outbound.delivery_key,1,length(?))=?) limit 1",
                (delivery_key, delivery_key + ":sensitive", target_key_prefix, target_key_prefix),
            ).fetchone():
                return None
            if task["lease_owner"] and db.execute(
                "select julianday(?)>julianday('now')", (task["lease_expires_at"],),
            ).fetchone()[0]:
                return None
            changed = update_task_cas(
                db, task_id=job_id,
                expected={"status": "failed", "locked_at": None,
                          "updated_at": task["updated_at"]},
                changes={"status": "ready_to_send", "available_at": "", "error": "",
                         "updated_at": db.execute("select current_timestamp").fetchone()[0]},
            )
            return self._native_meeting_alignment_job(db, job_id) if changed else None

    def request_failed_meeting_audit_recovery(
        self, job_id: int, *, expected_candidate_sha256: str,
    ) -> MeetingAlignmentJob | None:
        """Queue one independent Audit of an unchanged failed Meeting candidate."""
        import hmac
        from app.meeting_alignment_models import (
            load_persisted_meeting_alignment_decision,
            meeting_alignment_decision_digest,
            meeting_audit_result_from_record,
            meeting_decision_audit_is_approved,
        )

        current = self.get_meeting_alignment_job(job_id)
        if (
            current is None or current.status != "failed" or current.locked_at
            or current.send_result_json != "{}" or current.decision_json == "{}"
        ):
            return None
        try:
            error = json.loads(current.error)
            raw_decision = json.loads(current.decision_json)
            decision, _ = load_persisted_meeting_alignment_decision(
                current.decision_json
            )
            candidate_json = current.decision_json
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        if not isinstance(error, dict) or not isinstance(raw_decision, dict):
            return None
        prior_audit = raw_decision.get("_service_audit")
        prior_result = (
            prior_audit.get("result") if isinstance(prior_audit, dict) else None
        )
        try:
            parsed_prior_result = meeting_audit_result_from_record(
                prior_result, digest=meeting_alignment_decision_digest(decision),
            )
        except (TypeError, ValueError):
            parsed_prior_result = None
        prior_return = (
            error.get("kind") == "meeting_audit_recovery_unapproved"
            and isinstance(prior_audit, dict)
            and parsed_prior_result is not None
            and parsed_prior_result.outcome == "return"
            and prior_audit.get("candidate_sha256")
            == meeting_alignment_decision_digest(decision)
        )
        if prior_return:
            candidate_json = json.dumps(
                decision.model_dump(mode="json"),
                ensure_ascii=False,
                separators=(",", ":"),
            )
        initial_target_failure = (
            error.get("kind") == "meeting_target"
            and not isinstance(prior_audit, dict)
        )
        if (
            not (initial_target_failure or prior_return)
            or meeting_decision_audit_is_approved(current.decision_json)
            or not expected_candidate_sha256
            or not hmac.compare_digest(
                meeting_alignment_decision_digest(decision),
                expected_candidate_sha256,
            )
            or decision.action != "send" or decision.target is None
            or decision.ordinary_follow_up_messages
            or decision.sensitive_private_messages
            or decision.final_message != current.final_message
        ):
            return None
        target_kind = (
            "group" if decision.target.kind == "group"
            else "user" if decision.target.direct_user_id
            else "open_user"
        )
        target_id = (
            decision.target.conversation_id if target_kind == "group"
            else decision.target.direct_user_id or decision.target.open_dingtalk_id
        )
        if not target_id or (decision.target.kind, target_id) != (
            current.target_kind, current.target_id,
        ):
            return None
        marker = json.dumps({
            "kind": "meeting_audit_recovery_requested",
            "message": "Audit the unchanged failed Meeting candidate only.",
            "candidate_sha256": expected_candidate_sha256,
        }, ensure_ascii=False, sort_keys=True)
        from app.task_entity_storage import get_task, update_task_cas
        with self._immediate_write_transaction() as db:
            task = get_task(db, job_id)
            latest = self._native_meeting_alignment_job(db, job_id)
            if (task is None or latest is None or task["kind"] != "meeting_alignment"
                    or task["status"] != "failed" or task["locked_at"] is not None
                    or latest.decision_json != current.decision_json
                    or latest.source_json != current.source_json
                    or latest.target_kind != current.target_kind
                    or latest.target_id != current.target_id
                    or latest.final_message != current.final_message
                    or latest.error != current.error or latest.send_result_json != "{}"
                    or latest.updated_at != current.updated_at):
                return None
            from app.task_entity_storage import get_meeting_delivery_key
            delivery_key = get_meeting_delivery_key(db, job_id)
            target_key_prefix = delivery_key + ":target:"
            if db.execute(
                f"select 1 from ({OUTBOUND_POSTFIX_RECEIPT_SQL}) outbound "
                "where outbound.channel='dingtalk' and (outbound.delivery_key in (?,?) "
                "or substr(outbound.delivery_key,1,length(?))=?) limit 1",
                (delivery_key, delivery_key + ":sensitive", target_key_prefix, target_key_prefix),
            ).fetchone():
                return None
            changed = update_task_cas(
                db, task_id=job_id,
                expected={"status": "failed", "locked_at": None,
                          "updated_at": task["updated_at"]},
                changes={"status": "retry", "available_at": "", "error": marker,
                         "updated_at": db.execute("select current_timestamp").fetchone()[0]},
            )
            if changed is None:
                return None
            candidate = db.execute(
                "update task_results set decision_json=? where task_id=? "
                "and result_kind='meeting_alignment' and decision_json=?",
                (candidate_json, job_id, current.decision_json),
            )
            if candidate.rowcount != 1:
                raise RuntimeError("Meeting candidate changed while queuing its frozen re-audit")
            return self._native_meeting_alignment_job(db, job_id)

    def complete_failed_meeting_audit_recovery(
        self, job: MeetingAlignmentJob, *, audited_decision_json: str | None,
        approved: bool, error: str = "",
    ) -> MeetingAlignmentJob | None:
        """CAS the exact audit-only result; approve alone re-enters delivery."""
        from app.meeting_alignment_models import (
            meeting_alignment_decision_digest,
            meeting_decision_audit_is_approved,
        )

        try:
            original = MeetingAlignmentDecision.model_validate_json(job.decision_json)
            audited_payload = (
                json.loads(audited_decision_json)
                if audited_decision_json is not None else None
            )
            if isinstance(audited_payload, dict):
                audited_payload = {
                    key: value for key, value in audited_payload.items()
                    if key != "_service_audit"
                }
            audited = (
                MeetingAlignmentDecision.model_validate(audited_payload)
                if audited_payload is not None else original
            )
        except (TypeError, ValueError):
            return None
        original_digest = meeting_alignment_decision_digest(original)
        if (
            meeting_alignment_decision_digest(audited) != original_digest
            or original.model_dump(mode="json") != audited.model_dump(mode="json")
            or (approved and (
                audited_decision_json is None
                or not meeting_decision_audit_is_approved(audited_decision_json)
            ))
            or (approved and error)
            or (not approved and not error)
            or job.status != "processing"
            or job.send_result_json != "{}"
        ):
            return None
        next_status = "ready_to_send" if approved else "failed"
        target_kind = "group" if original.target and original.target.kind == "group" else "user"
        target_id = (
            original.target.conversation_id if target_kind == "group"
            else (original.target.direct_user_id or original.target.open_dingtalk_id)
            if original.target else ""
        )
        binding_kind = (
            "group" if target_kind == "group"
            else "user" if original.target and original.target.direct_user_id
            else "open_user"
        )
        delivery_key = self.resolve_meeting_alignment_delivery_key(
            f"meeting-alignment:{job.id}:{job.meeting_id}",
            target_kind=binding_kind,
            target_id=target_id,
        )
        from app.task_entity_storage import get_task, update_task_cas
        with self._immediate_write_transaction() as db:
            task = get_task(db, job.id)
            current = self._native_meeting_alignment_job(db, job.id)
            if (task is None or current is None or task["kind"] != "meeting_alignment"
                    or task["status"] != "processing" or task["locked_at"] != job.locked_at
                    or current.decision_json != job.decision_json
                    or current.source_json != job.source_json
                    or current.target_kind != job.target_kind
                    or current.target_id != job.target_id
                    or current.final_message != job.final_message
                    or current.error != job.error or current.send_result_json != "{}"):
                return None
            if next_status == "ready_to_send" and db.execute(
                f"select 1 from ({OUTBOUND_POSTFIX_RECEIPT_SQL}) "
                "where channel='dingtalk' and delivery_key=?", (delivery_key,),
            ).fetchone():
                return None
            if task["lease_owner"] and db.execute(
                "select julianday(?)>julianday('now')", (task["lease_expires_at"],),
            ).fetchone()[0]:
                return None
            result = db.execute(
                "update task_results set decision_json=? where task_id=? "
                "and result_kind='meeting_alignment' and decision_json=? "
                "and target_kind=? and target_id=? and final_message=? "
                "and send_result_json='{}'",
                (audited_decision_json or job.decision_json, job.id,
                 job.decision_json, job.target_kind, job.target_id, job.final_message),
            )
            if result.rowcount != 1:
                return None
            changed = update_task_cas(
                db, task_id=job.id,
                expected={"status": "processing", "locked_at": job.locked_at,
                          "updated_at": task["updated_at"]},
                changes={"status": next_status, "locked_at": None, "available_at": "",
                         "error": error,
                         "updated_at": db.execute("select current_timestamp").fetchone()[0]},
            )
            if changed is None:
                raise RuntimeError("Meeting Task changed while completing Audit recovery")
            return self._native_meeting_alignment_job(db, job.id)

    def defer_meeting_alignment_job_for_capacity(
        self, job_id: int, *, available_at: str, error: str
    ) -> None:
        from app.task_entity_storage import get_task, update_task_cas
        with self._immediate_write_transaction() as db:
            task = get_task(db, job_id)
            if task is None or task["kind"] != "meeting_alignment" or task["status"] != "processing":
                return
            update_task_cas(db, task_id=job_id,
                expected={"status": "processing", "locked_at": task["locked_at"]},
                changes={"status": "retry", "attempts": max((task["attempts"] or 0) - 1, 0),
                         "locked_at": None, "available_at": available_at, "error": error,
                         "updated_at": db.execute("select current_timestamp").fetchone()[0]})

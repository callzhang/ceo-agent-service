"""Read projections for Meeting tasks, destinations, and Runs."""

import json
import sqlite3
from datetime import datetime, timedelta

from app.meeting_alignment_models import MeetingAlignmentJob, MeetingAlignmentRun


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
    """Read the existing Meeting owners using the Store's current connection."""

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

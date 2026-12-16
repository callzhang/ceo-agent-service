"""Work Summary input storage on the shared Task and source owners."""

import hashlib
import json
import sqlite3

from app.task_models import WorkSummaryInput
from app.work_summary_payload import decode_work_summary_payload, encode_work_summary_payload


WORK_SUMMARY_INPUT_SQL = """select t.id, w.source_type, w.source_ref, w.payload_json,
    w.source_created_at, w.body_sha256, w.body_bytes, w.body_compacted,
    t.status, t.attempts, t.error, t.available_at, t.created_at, t.updated_at
    from tasks t join work_summary_inputs w on w.task_id=t.id
    where t.kind='work_summary'"""


class WorkSummaryStoreMixin:
    """Own inputs and their lifecycle on the shared Store connection."""

    def enqueue_work_summary_input(
        self,
        source_type: str,
        source_ref: str,
        payload_json: str,
    ) -> int:
        source_created_at, body_sha256, body_bytes = self._work_summary_input_provenance(payload_json)
        with self._immediate_write_transaction() as db:
            from app.task_entity_storage import create_task
            row = db.execute(
                "select task_id from work_summary_inputs where source_type=? and source_ref=?",
                (source_type, source_ref),
            ).fetchone()
            if row is None:
                created_at = db.execute("select current_timestamp").fetchone()[0]
                task = create_task(db, values={
                    "kind": "work_summary", "status": "pending", "available_at": "",
                    "attempts": 0, "error": "", "created_at": created_at,
                    "updated_at": created_at,
                })
                db.execute(
                    "insert into work_summary_inputs(task_id,source_type,source_ref,payload_json,source_created_at,body_sha256,body_bytes,body_compacted) values(?,?,?,?,?,?,?,0)",
                    (task["id"], source_type, source_ref, encode_work_summary_payload(payload_json), source_created_at, body_sha256, body_bytes),
                )
                return int(task["id"])
            task_id = int(row["task_id"])
            status = db.execute("select status from tasks where id=?", (task_id,)).fetchone()[0]
            if status not in {"processing", "done", "skipped"}:
                db.execute(
                    "update work_summary_inputs set payload_json=?,source_created_at=?,body_sha256=?,body_bytes=? where task_id=? and body_compacted=0",
                    (encode_work_summary_payload(payload_json), source_created_at, body_sha256, body_bytes, task_id),
                )
                db.execute("update tasks set updated_at=current_timestamp where id=?", (task_id,))
            return task_id

    @staticmethod
    def _work_summary_input_provenance(payload_json: str | bytes) -> tuple[str, str, int]:
        payload_text = decode_work_summary_payload(payload_json)
        try:
            decoded = json.loads(payload_text)
        except json.JSONDecodeError:
            decoded = {}
        source = decoded.get("source", {}) if isinstance(decoded, dict) else {}
        source_created_at = str(source.get("created_at") or "") if isinstance(source, dict) else ""
        body = payload_text.encode("utf-8")
        return source_created_at, hashlib.sha256(body).hexdigest(), len(body)

    @staticmethod
    def _compact_work_summary_input(
        db: sqlite3.Connection, input_id: int, *, status: str, error: str
    ) -> None:
        row = db.execute(
            "select tasks.id from tasks join work_summary_inputs on work_summary_inputs.task_id=tasks.id "
            "where tasks.id=? and tasks.kind='work_summary' "
            "and tasks.status not in ('done', 'skipped') and work_summary_inputs.body_compacted=0",
            (input_id,),
        ).fetchone()
        if row is None:
            return
        db.execute(
            "update work_summary_inputs set payload_json='{}',body_compacted=1 where task_id=? and body_compacted=0",
            (input_id,),
        )
        db.execute(
            "update tasks set status=?,error=?,updated_at=current_timestamp where id=? and kind='work_summary' and status not in ('done','skipped')",
            (status, error, input_id),
        )

    def claim_work_summary_inputs(
        self,
        limit: int,
        *,
        now: str | None = None,
    ) -> list[WorkSummaryInput]:
        if limit <= 0:
            return []
        with self._immediate_write_transaction() as db:
            now_expression = "current_timestamp" if now is None else "?"
            args: list[object] = [] if now is None else [now]
            args.append(limit)
            rows = db.execute(
                f"""
                select *
                from ({WORK_SUMMARY_INPUT_SQL})
                where status='pending'
                  and (available_at='' or datetime(available_at) <= datetime({now_expression}))
                order by id
                limit ?
                """,
                args,
            ).fetchall()
            ids = [row["id"] for row in rows]
            if not ids:
                return []
            placeholders = ",".join("?" for _ in ids)
            db.execute(
                f"""
                update tasks
                set status='processing',attempts=attempts+1,error='',available_at='',updated_at=current_timestamp
                where kind='work_summary' and id in ({placeholders}) and status='pending'
                """,
                ids,
            )
            claimed = db.execute(
                f"""
                select *
                from ({WORK_SUMMARY_INPUT_SQL})
                where id in ({placeholders})
                order by id
                """,
                ids,
            ).fetchall()
            return [WorkSummaryInput.model_validate(dict(row)) for row in claimed]

    def get_work_summary_input(self, input_id: int) -> WorkSummaryInput | None:
        with self._connect() as db:
            row = db.execute(
                f'select * from ({WORK_SUMMARY_INPUT_SQL}) where id=?', (input_id,)
            ).fetchone()
        return WorkSummaryInput.model_validate(dict(row)) if row is not None else None

    def reset_stale_processing_work_summary_inputs(self, max_age_seconds: int) -> int:
        if max_age_seconds <= 0:
            return 0
        with self._connect() as db:
            db.execute("begin immediate")
            stale = [
                int(row["id"])
                for row in db.execute(
                    f"""
                    select id from ({WORK_SUMMARY_INPUT_SQL})
                    where status='processing'
                      and datetime(updated_at) <= datetime('now', ?)
                    """,
                    (f"-{int(max_age_seconds)} seconds",),
                )
            ]
            if not stale:
                return 0
            placeholders = ",".join("?" for _ in stale)
            cursor = db.execute(
                f"""
                update tasks
                set status='pending',attempts=max(attempts-1,0),error='',updated_at=current_timestamp where kind='work_summary' and id in ({placeholders}) and status='processing'
                """,
                stale,
            )
            self._close_task_runs_leaving_processing(db, stale)
            return cursor.rowcount

    def reset_processing_work_summary_inputs(self) -> list[WorkSummaryInput]:
        with self._immediate_write_transaction() as db:
            rows = db.execute(
                f"""
                select *
                from ({WORK_SUMMARY_INPUT_SQL})
                where status='processing'
                order by updated_at, id
                """
            ).fetchall()
            input_ids = [row["id"] for row in rows]
            if not input_ids:
                return []
            placeholders = ",".join("?" for _ in input_ids)
            db.execute(
                f"""
                update tasks
                set status='pending',attempts=max(attempts-1,0),error='',updated_at=current_timestamp where kind='work_summary' and id in ({placeholders}) and status='processing'
                """,
                input_ids,
            )
            self._close_task_runs_leaving_processing(db, input_ids)
            return [WorkSummaryInput.model_validate(dict(row)) for row in rows]

    def mark_work_summary_input_done(
        self, input_id: int, *, _db: sqlite3.Connection | None = None
    ) -> None:
        with self._optional_connection(_db) as db:
            self._compact_work_summary_input(db, input_id, status="done", error="")

    def mark_work_summary_input_skipped(
        self,
        input_id: int,
        reason: str,
        *,
        _db: sqlite3.Connection | None = None,
    ) -> None:
        with self._optional_connection(_db) as db:
            self._compact_work_summary_input(db, input_id, status="skipped", error=reason)

    def mark_work_summary_input_failed(self, input_id: int, error: str) -> None:
        with self._connect() as db:
            db.execute(
                """
                update tasks
                set status='failed',error=?,updated_at=current_timestamp where kind='work_summary' and id=? and status not in ('done','skipped')
                  and exists(select 1 from work_summary_inputs where task_id=tasks.id and body_compacted=0)
                """,
                (error, input_id),
            )

    def requeue_failed_work_summary_input(self, input_id: int, reason: str) -> bool:
        """Restore one reviewed failure after its root cause has been fixed."""
        with self._connect() as db:
            cursor = db.execute(
                """
                update tasks
                set status='pending',attempts=0,error=?,available_at='',updated_at=current_timestamp where kind='work_summary' and id=? and status='failed'
                  and exists(select 1 from work_summary_inputs where task_id=tasks.id and body_compacted=0)
                """,
                (reason.strip(), input_id),
            )
            return cursor.rowcount == 1

    def schedule_work_summary_input_retry(
        self, input_id: int, error: str, *, available_at: str
    ) -> None:
        with self._connect() as db:
            cursor = db.execute(
                """
                update tasks
                set status='pending',error=?,available_at=?,updated_at=current_timestamp where kind='work_summary' and id=? and status not in ('done','skipped')
                  and exists(select 1 from work_summary_inputs where task_id=tasks.id and body_compacted=0)
                """,
                (error, available_at, input_id),
            )
            if cursor.rowcount:
                self._close_task_runs_leaving_processing(db, [input_id])

    def defer_work_summary_input_for_capacity(
        self, input_id: int, error: str, *, available_at: str
    ) -> None:
        with self._connect() as db:
            cursor = db.execute(
                """
                update tasks
                set status='pending',attempts=max(attempts-1,0),error=?,available_at=?,updated_at=current_timestamp where kind='work_summary' and id=? and status in ('processing','failed')
                  and exists(select 1 from work_summary_inputs where task_id=tasks.id and body_compacted=0)
                """,
                (error, available_at, input_id),
            )
            if cursor.rowcount:
                self._close_task_runs_leaving_processing(db, [input_id])

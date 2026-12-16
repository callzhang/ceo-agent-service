"""Reply Agent Run and runtime attempt storage on the shared Store connections."""

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class AgentRole(StrEnum):
    CONSUMER = "consumer"
    AUDIT = "audit"

class RuntimeAttemptSessionMode(StrEnum):
    FRESH = "fresh"
    RESUME = "resume"

class AgentRun(BaseModel):
    id: int
    reply_task_id: int
    execution_generation: str
    role: AgentRole
    proposal_revision: int
    turn_attempt: int
    parent_agent_run_id: int | None
    operation_id: str
    status: str
    codex_session_id: str = ""
    transcript_start_line: int = 0
    transcript_end_line: int = 0
    final_result_json: str = ""
    adopted_result_json: str = ""
    structured_error_json: str = ""
    tool_events: list[dict[str, object]] = Field(default_factory=list)
    lease_owner: str = ""
    lease_expires_at: str = ""
    started_at: str = ""
    completed_at: str = ""
    created_at: str
    updated_at: str

class AgentRuntimeAttempt(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: int
    parent_id: int | None = None
    workload_kind: str
    workload_key: str
    attempt_number: int
    route_name: str
    runtime_kind: str
    credential_mode: str
    model: str
    session_mode: RuntimeAttemptSessionMode = RuntimeAttemptSessionMode.FRESH
    source_session_id: str = ""
    attempt_purpose: str = "normal"
    validation_retry_policy_id: str = ""
    validation_result_schema_id: str = ""
    session_id: str = ""
    status: str
    failure_class: str = ""
    failure_code: str = ""
    failover_permitted: bool = False
    transcript_reference: str = ""
    transcript_start: int = 0
    transcript_end: int = 0
    first_effect_started_at: str = ""
    lease_owner: str = ""
    lease_expires_at: str = ""
    result_schema_id: str = ""
    started_at: str
    finished_at: str = ""
    created_at: str
    updated_at: str

@dataclass(frozen=True)
class AgentRunClaim:
    run: AgentRun
    claimed: bool

class AgentRunLeaseLostError(RuntimeError):
    pass


class AgentRunStoreMixin:
    """Access Run and Attempt records without opening a separate Store."""

    @staticmethod
    def _agent_run_from_row(
        row: sqlite3.Row,
        *,
        db: sqlite3.Connection,
        load_events: bool = True,
    ) -> AgentRun:
        from app.native_trajectory import hydrate_run_events, read_native_result_json
        tool_events: list[dict[str, object]] = []
        if load_events:
            db_path = str(db.execute("pragma database_list").fetchone()[2])
            tool_events = hydrate_run_events(db, row, db_path)
        return AgentRun(
            id=row["id"],
            reply_task_id=row["task_id"],
            execution_generation=row["execution_generation"],
            role=AgentRole(row["role"]),
            proposal_revision=row["proposal_revision"],
            turn_attempt=row["turn_attempt"],
            parent_agent_run_id=row["parent_id"],
            operation_id=row["operation_id"],
            status=row["status"],
            codex_session_id=row["session_id"],
            transcript_start_line=row["transcript_start"],
            transcript_end_line=row["transcript_end"],
            final_result_json=(
                read_native_result_json(db, row)
                if load_events and row["status"] == "completed" else ""
            ),
            adopted_result_json=(
                str(row["adopted_result_json"] or "")
                if "adopted_result_json" in row.keys() else ""
            ),
            structured_error_json=row["structured_error_json"],
            tool_events=tool_events,
            lease_owner=row["lease_owner"],
            lease_expires_at=row["lease_expires_at"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _agent_runtime_attempt_from_row(row: sqlite3.Row) -> AgentRuntimeAttempt:
        return AgentRuntimeAttempt.model_validate(dict(row))

    def get_agent_run(self, run_id: int, *, load_events: bool = True) -> AgentRun | None:
        from app.native_trajectory import (
            hydrate_run_events_from_attempts,
            read_native_result_json_from_attempt,
        )

        with self._connect() as db:
            row = db.execute(
                """select runs.*,
                          case runs.role
                            when 'consumer' then candidate.candidate_json
                            when 'audit' then review.result_json
                          end as adopted_result_json
                   from runs
                   left join run_adopted_results candidate on candidate.consumer_run_id=runs.id
                   left join run_adopted_reviews review on review.audit_run_id=runs.id
                   where runs.id=? and runs.role in ('consumer','audit')""",
                (run_id,),
            ).fetchone()
            if row is None:
                return None
            run = self._agent_run_from_row(row, db=db, load_events=False)
            if not load_events:
                return run
            event_attempts = db.execute(
                "select runtime_kind, session_id, transcript_reference, transcript_start, transcript_end, started_at, finished_at, parent_id as agent_run_id from runtime_attempts where parent_id=? and session_id<>'' order by id",
                (run_id,),
            ).fetchall()
            result_attempt = db.execute(
                "select runtime_kind, session_id, transcript_start, transcript_end from runtime_attempts where parent_id=? and status='completed' order by id desc limit 1",
                (run_id,),
            ).fetchone()
            db_path = str(self.path.resolve())

        return run.model_copy(update={
            "tool_events": hydrate_run_events_from_attempts(
                row, event_attempts, db_path
            ),
            "final_result_json": (
                read_native_result_json_from_attempt(row, result_attempt)
                if run.status == "completed" else ""
            ),
        })

    def _agent_run_native_snapshot(self, row: sqlite3.Row, *, db: sqlite3.Connection):
        """Capture metadata and native references together, without file I/O."""
        run = self._agent_run_from_row(row, db=db, load_events=False)
        event_attempts = db.execute(
            "select runtime_kind, session_id, transcript_reference, "
            "transcript_start, transcript_end, started_at, finished_at "
            "from runtime_attempts "
            "where parent_id=? and session_id<>'' order by id",
            (run.id,),
        ).fetchall()
        result_attempt = (
            db.execute(
                "select runtime_kind, session_id, transcript_start, transcript_end "
                "from runtime_attempts "
                "where parent_id=? and status='completed' "
                "order by id desc limit 1",
                (run.id,),
            ).fetchone()
            if run.status == "completed" else None
        )
        return run, event_attempts, result_attempt

    def _hydrate_written_agent_run(self, row: sqlite3.Row, snapshot) -> AgentRun:
        """Read native files only after the metadata transaction commits."""
        from app.native_trajectory import (
            hydrate_run_events_from_attempts,
            read_native_result_json_from_attempt,
        )

        run, event_attempts, result_attempt = snapshot
        return run.model_copy(update={
            "tool_events": hydrate_run_events_from_attempts(
                row, event_attempts, str(self.path.resolve())
            ),
            "final_result_json": (
                read_native_result_json_from_attempt(row, result_attempt)
                if run.status == "completed" else ""
            ),
        })

    def next_agent_run_turn_attempt(
        self,
        reply_task_id: int,
        execution_generation: str,
        *,
        role: AgentRole,
        proposal_revision: int,
    ) -> int:
        """Return the next persisted attempt number for one Agent role/revision."""
        role = AgentRole(role)
        if not execution_generation.strip():
            raise ValueError("execution_generation must be non-empty")
        if proposal_revision < 0:
            raise ValueError("proposal_revision must not be negative")
        with self._connect() as db:
            row = db.execute(
                """select coalesce(max(turn_attempt), -1) + 1 as next_turn_attempt
                from runs where task_id=? and execution_generation=? and role=?
                  and proposal_revision=?""",
                (
                    reply_task_id,
                    execution_generation,
                    role.value,
                    proposal_revision,
                ),
            ).fetchone()
            return int(row["next_turn_attempt"])

    def latest_completed_consumer_run_id_for_business_object(
        self, business_object_key: str
    ) -> int | None:
        """The newest completed Consumer run on any task of one business object."""
        if not business_object_key:
            return None
        with self._connect() as db:
            row = db.execute(
                """select runs.id from runs join tasks on tasks.id=runs.task_id
                join task_inputs input on input.id=tasks.current_input_id
                where tasks.kind='reply' and input.business_object_key=?
                  and runs.role='consumer' and runs.status='completed'
                order by runs.id desc limit 1""",
                (business_object_key,),
            ).fetchone()
        return int(row["id"]) if row else None

    def list_agent_runs_for_task_generation(
        self,
        reply_task_id: int,
        execution_generation: str,
        *,
        load_events: bool = True,
    ) -> list[AgentRun]:
        with self._connect() as db:
            rows = db.execute(
                """select runs.*,
                       case runs.role when 'consumer' then candidate.candidate_json
                         when 'audit' then review.result_json end as adopted_result_json
                from runs left join run_adopted_results candidate on candidate.consumer_run_id=runs.id
                left join run_adopted_reviews review on review.audit_run_id=runs.id
                where runs.task_id=? and runs.execution_generation=? and runs.role in ('consumer','audit')
                order by runs.proposal_revision, case runs.role when 'consumer' then 0 else 1 end,
                         runs.turn_attempt, runs.id""",
                (reply_task_id, execution_generation),
            ).fetchall()
            runs = [
                self._agent_run_from_row(row, db=db, load_events=False)
                for row in rows
            ]
            event_attempts_by_run = {}
            result_attempt_by_run = {}
            if load_events and rows:
                run_ids = [int(row["id"]) for row in rows]
                placeholders = ",".join("?" for _ in run_ids)
                event_attempts = db.execute(
                    "select parent_id as agent_run_id, runtime_kind, session_id, transcript_reference, "
                    "transcript_start, transcript_end, started_at, finished_at "
                    f"from runtime_attempts where session_id<>'' and parent_id in ({placeholders}) order by parent_id,id",
                    run_ids,
                ).fetchall()
                for attempt in event_attempts:
                    event_attempts_by_run.setdefault(int(attempt["agent_run_id"]), []).append(attempt)
                result_attempts = db.execute(
                    "select parent_id as agent_run_id, runtime_kind, session_id, transcript_start, transcript_end "
                    f"from runtime_attempts where status='completed' and parent_id in ({placeholders}) order by parent_id,id desc",
                    run_ids,
                ).fetchall()
                for attempt in result_attempts:
                    result_attempt_by_run.setdefault(int(attempt["agent_run_id"]), attempt)

        if not load_events or not rows:
            return runs
        from app.native_trajectory import (
            hydrate_run_events_from_attempts,
            read_native_result_json_from_attempt,
        )
        db_path = str(self.path.resolve())
        hydrated = []
        for run, row in zip(runs, rows):
            run_id = int(row["id"])
            hydrated.append(run.model_copy(update={
                "tool_events": hydrate_run_events_from_attempts(
                    row, event_attempts_by_run.get(run_id, []), db_path
                ),
                "final_result_json": read_native_result_json_from_attempt(
                    row, result_attempt_by_run.get(run_id)
                ) if run.status == "completed" else "",
            }))
        return hydrated

    def list_agent_run_summaries_for_terminal_runs(
        self,
        run_ids: list[int],
    ) -> dict[int, list[AgentRun]]:
        terminal_ids = list(
            dict.fromkeys(
                run_id for run_id in run_ids if type(run_id) is int and run_id > 0
            )
        )
        if not terminal_ids:
            return {}
        placeholders = ", ".join("?" for _ in terminal_ids)
        with self._connect() as db:
            rows = db.execute(
                f"""with terminal_runs as (
                    select id as terminal_id, task_id, execution_generation from runs
                    where id in ({placeholders}) and role in ('consumer','audit'))
                select terminal_runs.terminal_id, runs.*,
                       case runs.role when 'consumer' then candidate.candidate_json
                         when 'audit' then review.result_json end as adopted_result_json
                from terminal_runs join runs on runs.task_id=terminal_runs.task_id
                  and runs.execution_generation=terminal_runs.execution_generation
                left join run_adopted_results candidate on candidate.consumer_run_id=runs.id
                left join run_adopted_reviews review on review.audit_run_id=runs.id
                order by terminal_runs.terminal_id, runs.proposal_revision,
                         case runs.role when 'consumer' then 0 else 1 end,
                         runs.turn_attempt, runs.id""",
                terminal_ids,
            ).fetchall()
            summaries: dict[int, list[AgentRun]] = {}
            for row in rows:
                terminal_id = int(row["terminal_id"])
                summaries.setdefault(terminal_id, []).append(
                    self._agent_run_from_row(row, db=db, load_events=False)
                )
            return summaries

    def list_agent_runtime_attempts(
        self,
        agent_run_id: int,
    ) -> list[AgentRuntimeAttempt]:
        with self._connect() as db:
            rows = db.execute(
                """
                select * from runtime_attempts
                where workload_kind='agent_run' and parent_id=?
                order by attempt_number
                """,
                (agent_run_id,),
            ).fetchall()
            return [self._agent_runtime_attempt_from_row(row) for row in rows]

    def list_agent_runtime_attempts_for_runs(
        self,
        agent_run_ids: list[int],
    ) -> dict[int, list[AgentRuntimeAttempt]]:
        run_ids = list(
            dict.fromkeys(
                run_id
                for run_id in agent_run_ids
                if type(run_id) is int and run_id > 0
            )
        )
        attempts_by_run: dict[int, list[AgentRuntimeAttempt]] = {
            run_id: [] for run_id in run_ids
        }
        if not run_ids:
            return attempts_by_run
        with self._connect() as db:
            for start in range(0, len(run_ids), 800):
                chunk = run_ids[start : start + 800]
                placeholders = ", ".join("?" for _ in chunk)
                rows = db.execute(
                    f"select * from runtime_attempts "
                    f"where workload_kind='agent_run' and parent_id in ({placeholders}) "
                    "order by parent_id, attempt_number",
                    tuple(chunk),
                ).fetchall()
                for row in rows:
                    run_id = int(row["parent_id"])
                    attempts_by_run[run_id].append(
                        self._agent_runtime_attempt_from_row(row)
                    )
        return attempts_by_run

    def list_runtime_operation_attempts(
        self,
        workload_kind: str,
        workload_key: str,
    ) -> list[AgentRuntimeAttempt]:
        workload_kind, workload_key = self._validate_runtime_operation_workload(
            workload_kind, workload_key
        )
        with self._connect() as db:
            rows = db.execute(
                """
                select * from runtime_attempts
                where workload_kind<>'agent_run'
                  and workload_kind=? and workload_key=?
                order by attempt_number
                """,
                (workload_kind, workload_key),
            ).fetchall()
            return [self._agent_runtime_attempt_from_row(row) for row in rows]

    def get_agent_runtime_attempt(self, attempt_id: int) -> AgentRuntimeAttempt | None:
        with self._connect() as db:
            row = db.execute(
                'select * from runtime_attempts where id=?', (attempt_id,)
            ).fetchone()
            return None if row is None else self._agent_runtime_attempt_from_row(row)

    def claim_agent_run(
        self,
        reply_task_id: int,
        execution_generation: str,
        *,
        role: AgentRole,
        proposal_revision: int,
        turn_attempt: int,
        parent_agent_run_id: int | None,
        operation_id: str,
        owner: str,
        fresh_session: bool = False,
        lease_seconds: int = 1800,
        now: str | datetime | None = None,
    ) -> AgentRunClaim:
        role = AgentRole(role)
        if not execution_generation.strip():
            raise ValueError("execution_generation must be non-empty")
        if proposal_revision < 0:
            raise ValueError("proposal_revision must not be negative")
        if turn_attempt < 0:
            raise ValueError("turn_attempt must not be negative")
        if parent_agent_run_id is not None and parent_agent_run_id <= 0:
            raise ValueError("parent_agent_run_id must be positive")
        operation_id = operation_id.strip()
        if role is AgentRole.CONSUMER and operation_id:
            raise ValueError("Consumer operation_id must be empty")
        if role is AgentRole.AUDIT and not operation_id:
            raise ValueError("Audit operation_id must be non-empty")
        if (
            role is AgentRole.CONSUMER
            and proposal_revision == 0
            and parent_agent_run_id is not None
        ):
            raise ValueError("Initial Consumer parent must be empty")
        if (
            role is AgentRole.CONSUMER
            and proposal_revision > 0
            and parent_agent_run_id is None
        ):
            raise ValueError("Revised Consumer parent must be non-empty")
        if not owner.strip():
            raise ValueError("owner must be non-empty")
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        with self._agent_run_write_transaction(now) as (
            db,
            (now_value, now_text),
        ):
            lease_expires_at = (
                now_value + timedelta(seconds=lease_seconds)
            ).strftime("%Y-%m-%d %H:%M:%S")
            task = db.execute(
                "select execution_generation from tasks where id=? and kind='reply'",
                (reply_task_id,),
            ).fetchone()
            if task is None:
                raise ValueError("reply task does not exist")
            if task["execution_generation"] != execution_generation:
                raise ValueError("reply task execution generation mismatch")
            parent = None
            if role is AgentRole.AUDIT and parent_agent_run_id is not None:
                parent = db.execute(
                    """select id from runs where id=? and role='consumer' and task_id=?
                      and execution_generation=? and proposal_revision=?""",
                    (
                        parent_agent_run_id,
                        reply_task_id,
                        execution_generation,
                        proposal_revision,
                    ),
                ).fetchone()
                if parent is None:
                    raise ValueError(
                        "Audit parent must be the matching Consumer turn"
                    )
            if role is AgentRole.CONSUMER and proposal_revision > 0:
                parent = db.execute(
                    """select id from runs where id=? and role='audit' and task_id=?
                      and execution_generation=? and proposal_revision=?""",
                    (
                        parent_agent_run_id,
                        reply_task_id,
                        execution_generation,
                        proposal_revision - 1,
                    ),
                ).fetchone()
                if parent is None:
                    raise ValueError(
                        "Revised Consumer parent must be the previous Audit turn"
                    )
            prior_revision_predicate = (
                "proposal_revision<=?" if role is AgentRole.AUDIT
                else "proposal_revision=?"
            )
            prior_session = db.execute(
                f"""
                select case
                  when status='failed' and json_valid(structured_error_json)
                  then case when json_type(structured_error_json, '$.session_continuable')='false'
                    then '' else session_id end
                  else session_id end as session_id
                from runs
                where task_id=? and execution_generation=? and role=?
                  and {prior_revision_predicate}
                order by proposal_revision desc, turn_attempt desc, id desc
                limit 1
                """,
                (
                    reply_task_id,
                    execution_generation,
                    role.value,
                    proposal_revision,
                ),
            ).fetchone()
            codex_session_id = (
                str(prior_session["session_id"])
                if prior_session is not None and not fresh_session
                else ""
            )
            cursor = db.execute(
                """insert or ignore into runs
                (task_id,execution_generation,role,proposal_revision,turn_attempt,parent_id,
                 operation_id,session_id,lease_owner,lease_expires_at,started_at,created_at,
                 updated_at,status,transcript_start,transcript_end,structured_error_json,error,completed_at)
                values (?,?,?,?,?,?,?,?,?,?,?,?,?,'running',0,0,'',NULL,'')""",
                (reply_task_id, execution_generation, role.value, proposal_revision,
                 turn_attempt, parent_agent_run_id, operation_id, codex_session_id,
                 owner, lease_expires_at, now_text, now_text, now_text),
            )
            claimed = cursor.rowcount == 1
            row = db.execute(
                """select runs.* from runs join tasks on tasks.id=runs.task_id
                where runs.task_id=? and tasks.kind='reply' and runs.execution_generation=? and runs.role=?
                  and runs.proposal_revision=? and runs.turn_attempt=?""",
                (
                    reply_task_id,
                    execution_generation,
                    role.value,
                    proposal_revision,
                    turn_attempt,
                ),
            ).fetchone()
            if row is None:
                raise RuntimeError("agent run claim did not create a row")
            if (
                row["parent_id"] != parent_agent_run_id
                or row["operation_id"] != operation_id
            ):
                raise ValueError("conflicting agent turn identity")
            if (
                not claimed
                and row["status"] == "running"
                and row["lease_expires_at"] <= now_text
            ):
                reclaimed = db.execute(
                    """update runs set lease_owner=?, lease_expires_at=?, updated_at=?
                    where id=? and role in ('consumer','audit') and status='running' and lease_expires_at<=?""",
                    (owner, lease_expires_at, now_text, row["id"], now_text),
                )
                claimed = reclaimed.rowcount == 1
                row = db.execute("select * from runs where id=?", (row["id"],)).fetchone()
            snapshot = self._agent_run_native_snapshot(row, db=db)
        return AgentRunClaim(
            run=self._hydrate_written_agent_run(row, snapshot),
            claimed=claimed,
        )

    def renew_agent_run_lease(
        self,
        run_id: int,
        *,
        owner: str,
        lease_seconds: int = 1800,
        now: str | datetime | None = None,
    ) -> AgentRun:
        if not owner.strip():
            raise ValueError("owner must be non-empty")
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        with self._agent_run_write_transaction(now) as (
            db,
            (now_value, now_text),
        ):
            self._require_current_agent_run_write_access(
                db,
                run_id,
                owner=owner,
                now_text=now_text,
                expected_status="running",
                status_error="agent run lease requires running status",
            )
            lease_expires_at = (
                now_value + timedelta(seconds=lease_seconds)
            ).strftime("%Y-%m-%d %H:%M:%S")
            cursor = db.execute(
                """
                update runs
                set lease_expires_at=?, updated_at=?
                where id=? and role in ('consumer','audit') and status='running' and lease_owner=?
                  and lease_expires_at>?
                """,
                (
                    lease_expires_at,
                    now_text,
                    run_id,
                    owner,
                    now_text,
                ),
            )
            if cursor.rowcount != 1:
                row = db.execute(
                    "select * from runs where id=? and role in ('consumer','audit')",
                    (run_id,),
                ).fetchone()
                if row is None:
                    raise ValueError("agent run does not exist")
                if row["status"] != "running":
                    raise AgentRunLeaseLostError(f"agent run lease lost: {run_id}")
                raise AgentRunLeaseLostError(f"agent run lease lost: {run_id}")
            updated = db.execute(
                "select * from runs where id=? and role in ('consumer','audit')",
                (run_id,),
            ).fetchone()
            snapshot = self._agent_run_native_snapshot(updated, db=db)
        return self._hydrate_written_agent_run(updated, snapshot)

    def set_agent_run_session(
        self,
        run_id: int,
        codex_session_id: str,
        *,
        owner: str,
        transcript_start_line: int = 0,
        allow_session_handoff: bool = False,
        now: str | datetime | None = None,
    ) -> AgentRun:
        if not codex_session_id.strip():
            raise ValueError("codex_session_id must be non-empty")
        if not owner.strip():
            raise ValueError("owner must be non-empty")
        if transcript_start_line < 0:
            raise ValueError("transcript_start_line must not be negative")
        with self._agent_run_write_transaction(now) as (db, (_, now_text)):
            self._require_current_agent_run_write_access(
                db,
                run_id,
                owner=owner,
                now_text=now_text,
                status_error="agent run session requires running status",
            )
            current = db.execute(
                "select role, session_id from runs where id=?",
                (run_id,),
            ).fetchone()
            if current is None:
                raise ValueError("agent run does not exist")
            current_session_id = str(current["session_id"] or "")
            replace_session = (
                allow_session_handoff
                and bool(current_session_id)
                and current_session_id != codex_session_id
            )
            cursor = db.execute(
                """
                update runs
                set session_id=case
                        when session_id='' or ? then ? else session_id
                    end,
                    transcript_start=case
                        when session_id='' or ? then ? else transcript_start
                    end,
                    transcript_end=max(transcript_end, ?),
                    updated_at=?
                where id=? and role in ('consumer','audit') and status='running' and lease_owner=?
                  and lease_expires_at>?
                  and (session_id='' or session_id=? or ?)
                """,
                (
                    int(replace_session),
                    codex_session_id,
                    int(replace_session),
                    transcript_start_line,
                    transcript_start_line,
                    now_text,
                    run_id,
                    owner,
                    now_text,
                    codex_session_id,
                    int(replace_session),
                ),
            )
            if cursor.rowcount != 1:
                row = db.execute(
                    "select * from runs where id=?",
                    (run_id,),
                ).fetchone()
                if row is None:
                    raise ValueError("agent run does not exist")
                if row["status"] != "running":
                    raise ValueError("agent run session requires running status")
                if (
                    row["lease_owner"] != owner
                    or row["lease_expires_at"] <= now_text
                ):
                    raise AgentRunLeaseLostError(f"agent run lease lost: {run_id}")
                raise ValueError("agent run session cannot be replaced")
            updated = db.execute(
                "select * from runs where id=? and role in ('consumer','audit')",
                (run_id,),
            ).fetchone()
            snapshot = self._agent_run_native_snapshot(updated, db=db)
        return self._hydrate_written_agent_run(updated, snapshot)

    def set_agent_runtime_attempt_session(
        self,
        attempt_id: int,
        session_id: str,
        transcript_reference: str | None = None,
        *,
        transcript_start: int | None = None,
        owner: str = "legacy-runtime-owner",
        now: str | datetime | None = None,
    ) -> AgentRuntimeAttempt:
        session_id = self._require_runtime_attempt_text(
            session_id, field="session_id"
        )
        if transcript_reference is not None and not isinstance(
            transcript_reference, str
        ):
            raise TypeError("transcript_reference must be a string")
        with self._agent_run_write_transaction(now) as (db, (_, now_text)):
            row = self._runtime_attempt_for_transition(db, attempt_id)
            selected_reference = (
                row["transcript_reference"]
                if transcript_reference is None
                else transcript_reference
            )
            if row["status"] not in {"starting", "running"}:
                if (
                    row["session_id"] == session_id
                    and row["transcript_reference"] == selected_reference
                ):
                    return self._agent_runtime_attempt_from_row(row)
                raise ValueError("cannot mutate terminal runtime attempt")
            self._require_runtime_attempt_owner(row, owner=owner, now_text=now_text)
            from app.run_entity_storage import update_runtime_attempt_cas
            changes = {
                "session_id": session_id,
                "transcript_reference": selected_reference,
                "transcript_start": row["transcript_start"] if transcript_start is None else transcript_start,
                "transcript_end": max(row["transcript_end"], row["transcript_start"] if transcript_start is None else transcript_start),
                "updated_at": now_text,
            }
            if update_runtime_attempt_cas(
                db, attempt_id=attempt_id, expected={"status": row["status"]}, changes=changes
            ) is None:
                raise ValueError("runtime attempt transition conflict")
            return self._agent_runtime_attempt_from_row(
                self._runtime_attempt_for_transition(db, attempt_id)
            )

    def mark_agent_runtime_attempt_superseded(
        self,
        attempt_id: int,
    ) -> AgentRuntimeAttempt:
        with self._agent_run_write_transaction(None) as (db, (_, now_text)):
            row = self._runtime_attempt_for_transition(db, attempt_id)
            if row["status"] == "superseded":
                return self._agent_runtime_attempt_from_row(row)
            if row["status"] == "completed":
                raise ValueError("cannot transition from completed runtime attempt")
            if row["status"] != "failed":
                raise ValueError("only failed runtime attempts can be superseded")
            successor = db.execute(
                """
                select 1 from runtime_attempts as agent_runtime_attempts
                where workload_kind=? and workload_key=? and attempt_number>?
                limit 1
                """,
                (row["workload_kind"], row["workload_key"], row["attempt_number"]),
            ).fetchone()
            if successor is None:
                raise ValueError("runtime attempt requires a durably claimed successor")
            cursor = db.execute(
                """
                update runtime_attempts as agent_runtime_attempts
                set status='superseded', updated_at=?
                where agent_runtime_attempts.id=? and status='failed'
                """,
                (now_text, attempt_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("runtime attempt transition conflict")
            return self._agent_runtime_attempt_from_row(
                self._runtime_attempt_for_transition(db, attempt_id)
            )

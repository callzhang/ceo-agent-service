"""Setup wizard progress and execution history on the shared Store."""

from app.state_definitions import state_projection
from app.state_storage import state_json_field, upsert_state


class SetupWizardStoreMixin:
    """Keep setup steps and their execution logs on the existing transaction API."""

    def upsert_setup_wizard_step(
        self,
        *,
        step_id: str,
        status: str,
        summary: str,
        manual_confirmed_by: str = "",
    ) -> None:
        with self._connect() as db:
            db.execute("begin")
            upsert_state(
                db, "setup_wizard_steps",
                {"step_id": step_id, "status": status, "summary": summary,
                 "manual_confirmed_by": manual_confirmed_by},
                {"status": state_json_field("status"),
                 "summary": state_json_field("summary"),
                 "manual_confirmed_at": (
                     "case when excluded.manual_confirmed_by != '' "
                     "then json_quote(current_timestamp) else " +
                     state_json_field("manual_confirmed_at", "state") + " end"
                 ),
                 "manual_confirmed_by": (
                     "case when excluded.manual_confirmed_by != '' then " +
                     state_json_field("manual_confirmed_by") + " else " +
                     state_json_field("manual_confirmed_by", "state") + " end"
                 ),
                 "updated_at": "json_quote(current_timestamp)"},
                insert_json={"manual_confirmed_at":
                             "json_quote(case when ? != '' then current_timestamp else '' end)"},
                insert_parameters=(manual_confirmed_by,),
            )

    def get_setup_wizard_step(self, step_id: str) -> dict[str, str] | None:
        projection = "(" + state_projection("setup_wizard_steps") + ")"
        with self._connect() as db:
            row = db.execute(
                f"""
                select step_id, status, summary, manual_confirmed_at,
                       manual_confirmed_by, updated_at
                from {projection}
                where step_id=?
                """,
                (step_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def list_setup_wizard_steps(self) -> list[dict[str, str]]:
        projection = "(" + state_projection("setup_wizard_steps") + ")"
        with self._connect() as db:
            rows = db.execute(
                f"""
                select step_id, status, summary, manual_confirmed_at,
                       manual_confirmed_by, updated_at
                from {projection}
                order by updated_at desc, step_id
                """
            ).fetchall()
            return [dict(row) for row in rows]

    def record_setup_wizard_event(
        self,
        *,
        step_id: str,
        action_id: str,
        status: str,
        summary: str = "",
        evidence_json: str = "{}",
        stdout_excerpt: str = "",
        stderr_excerpt: str = "",
    ) -> int:
        with self._connect() as db:
            result = db.execute(
                "insert into setup_wizard_events "
                "(step_id,action_id,status,summary,evidence_json,stdout_excerpt,stderr_excerpt,created_at,finished_at) "
                "values(?,?,?,?,?,?,?,current_timestamp,case when ?='running' then '' else current_timestamp end)",
                (step_id, action_id, status, summary, evidence_json, stdout_excerpt,
                 stderr_excerpt, status),
            )
            return int(result.lastrowid)

    def list_setup_wizard_events(
        self,
        step_id: str | None = None,
        *,
        action_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, str | int]]:
        with self._connect() as db:
            args: list[str | int] = []
            conditions: list[str] = []
            if step_id is not None:
                conditions.append("step_id=?")
                args.append(step_id)
            if action_id is not None:
                conditions.append("action_id=?")
                args.append(action_id)
            where = "where " + " and ".join(conditions) if conditions else ""
            args.append(limit)
            rows = db.execute(
                f"""
                select id, step_id, action_id, status, summary, evidence_json,
                       stdout_excerpt, stderr_excerpt, created_at as started_at, finished_at
                from setup_wizard_events
                {where}
                order by id desc
                limit ?
                """,
                args,
            ).fetchall()
            return [dict(row) for row in rows]

"""Service Error history and current health on the shared Action and State owners."""

import json
import sqlite3
from datetime import datetime, timezone

from pydantic import BaseModel

from app.action_error_definitions import error_projection
from app.action_storage import error_set_parts, insert_error_action
from app.state_definitions import state_projection
from app.state_storage import state_json_field, upsert_state


ERROR_SQL = error_projection()
ERROR_RESOLVE_PARAM_SET_SQL = error_set_parts(
    update_sql={"resolved_at": "current_timestamp", "resolution": "?"})[0]
ERROR_REDACT_SET_SQL = error_set_parts(
    update_sql={"detail": "?", "resolved_at": "current_timestamp", "resolution": "?"})[0]
SERVICE_HEALTH_STATE_PREFIX = "service_health:"
SERVICE_HEALTH_STATES = frozenset({"healthy", "degraded"})


class ReplyError(BaseModel):
    id: int
    conversation_id: str | None = None
    message_id: str | None = None
    kind: str
    detail: str
    created_at: str
    resolved_at: str = ""
    resolution: str = ""

class ServiceStateStoreMixin:
    """Read and update service health and Error records using shared Store transactions."""

    def has_unresolved_error(self, conversation_id: str, kind: str) -> bool:
        """Whether an incident of this kind is already open for this source."""
        with self._connect() as db:
            row = db.execute(
                f"""
                select 1 from ({ERROR_SQL})
                where conversation_id=? and kind=? and coalesce(resolved_at, '')=''
                limit 1
                """,
                (conversation_id, kind),
            ).fetchone()
        return row is not None

    def record_error(
        self,
        conversation_id: str | None,
        message_id: str | None,
        kind: str,
        detail: str,
        *,
        exception: Exception | None = None,
    ) -> None:
        from app.failure_recovery import software_defect_evidence

        defect = software_defect_evidence(exception)
        with self._immediate_write_transaction() as db:
            result = insert_error_action(db, {"conversation_id": conversation_id,
                                              "message_id": message_id, "kind": kind,
                                              "detail": detail})
            if defect is not None:
                from app.automatic_repair_store import enqueue_in_transaction

                enqueue_in_transaction(db, "errors", int(result.lastrowid), defect=defect)

    def list_errors(
        self, limit: int | None = None, offset: int = 0
    ) -> list[ReplyError]:
        with self._connect() as db:
            query = f"""
                select *
                from ({ERROR_SQL})
                order by id desc
            """
            args: tuple[int, ...] = ()
            if limit is not None:
                query = f"{query} limit ? offset ?"
                args = (limit, max(0, offset))
            rows = db.execute(query, args).fetchall()
            return [ReplyError.model_validate(dict(row)) for row in rows]

    def get_error(self, error_id: int) -> ReplyError | None:
        with self._connect() as db:
            row = db.execute(
                f"select * from ({ERROR_SQL}) where id=?",
                (error_id,),
            ).fetchone()
            return None if row is None else ReplyError.model_validate(dict(row))

    def list_errors_after(self, error_id: int) -> list[ReplyError]:
        with self._connect() as db:
            rows = db.execute(
                f"""
                select *
                from ({ERROR_SQL})
                where id > ?
                order by id asc
                """,
                (error_id,),
            ).fetchall()
            return [ReplyError.model_validate(dict(row)) for row in rows]

    def resolve_errors(self, error_ids: list[int], *, resolution: str) -> int:
        """Close verified historical incidents without removing their audit rows."""
        unique_ids = sorted({error_id for error_id in error_ids if error_id > 0})
        if not unique_ids:
            return 0
        if not resolution.strip():
            raise ValueError("error resolution must be non-empty")
        placeholders = ",".join("?" for _ in unique_ids)
        with self._connect() as db:
            cursor = db.execute(
                f"""
                update actions
                set {ERROR_RESOLVE_PARAM_SET_SQL}
                where record_type='errors' and cast(legacy_key as integer) in ({placeholders})
                  and error_resolved_at=''
                """,
                (resolution.strip(), *unique_ids),
            )
            return cursor.rowcount

    def resolve_errors_before_successful_component_tick(
        self, component: str, *, tick_at: datetime
    ) -> int:
        if not component.strip():
            raise ValueError("component must be non-empty")
        instant = tick_at if tick_at.tzinfo else tick_at.replace(tzinfo=timezone.utc)
        # SQLite incident timestamps have second precision; the tick's second
        # cannot establish whether an incident preceded or followed its start.
        cutoff = instant.astimezone(timezone.utc).replace(microsecond=0).isoformat()
        with self._connect() as db:
            eligible = db.execute(
                f"""
                select 1 from ({ERROR_SQL})
                where kind=? and coalesce(resolved_at, '')=''
                  and julianday(created_at) < julianday(?) limit 1
                """,
                (component, cutoff),
            ).fetchone()
        if eligible is None:
            return 0
        with self._immediate_write_transaction() as db:
            cursor = db.execute(
                f"""
                update actions
                set {ERROR_RESOLVE_PARAM_SET_SQL}
                where record_type='errors' and error_kind=? and coalesce(error_resolved_at, '')=''
                  and julianday(created_at) < julianday(?)
                """,
                (
                    f"recovered_by_successful_tick:{instant.isoformat()}",
                    component,
                    cutoff,
                ),
            )
            return cursor.rowcount

    def resolve_unresolved_errors_by_kind(
        self,
        kind: str,
        *,
        resolution: str,
    ) -> int:
        """Close service incidents after the same component succeeds later."""
        normalized_kind = kind.strip()
        normalized_resolution = resolution.strip()
        if not normalized_kind:
            raise ValueError("error kind must be non-empty")
        if not normalized_resolution:
            raise ValueError("error resolution must be non-empty")
        with self._immediate_write_transaction() as db:
            cursor = db.execute(
                f"""
                update actions
                set {ERROR_RESOLVE_PARAM_SET_SQL}
                where record_type='errors' and replace(error_kind, '-', '_')=replace(?, '-', '_')
                  and coalesce(error_resolved_at, '')=''
                """,
                (normalized_resolution, normalized_kind),
            )
            return cursor.rowcount

    def resolve_unresolved_errors_for_conversation_kind(
        self,
        conversation_id: str,
        kind: str,
        *,
        resolution: str,
    ) -> int:
        """Close only read incidents verified by a later success in that conversation."""
        normalized_conversation_id = conversation_id.strip()
        normalized_kind = kind.strip()
        normalized_resolution = resolution.strip()
        if not normalized_conversation_id:
            raise ValueError("conversation id must be non-empty")
        if not normalized_kind:
            raise ValueError("error kind must be non-empty")
        if not normalized_resolution:
            raise ValueError("error resolution must be non-empty")
        with self._immediate_write_transaction() as db:
            cursor = db.execute(
                f"""
                update actions
                set {ERROR_RESOLVE_PARAM_SET_SQL}
                where record_type='errors' and error_conversation_id=?
                  and replace(error_kind, '-', '_')=replace(?, '-', '_')
                  and coalesce(error_resolved_at, '')=''
                """,
                (
                    normalized_resolution,
                    normalized_conversation_id,
                    normalized_kind,
                ),
            )
            return cursor.rowcount

    def set_service_health_component(
        self,
        component: str,
        *,
        state: str,
        detail: str = "",
        status: str | None = None,
        latest_tick_at: str | None = None,
        latest_error: str | None = None,
        latest_error_at: str | None = None,
        heartbeat_only: bool = False,
    ) -> None:
        """Persist component health or refresh its liveness timestamp alone."""
        normalized_component = component.strip()
        normalized_state = state.strip().lower()
        if not normalized_component:
            raise ValueError("service health component must be non-empty")
        if normalized_state not in SERVICE_HEALTH_STATES:
            raise ValueError("invalid service health state")
        key = f"{SERVICE_HEALTH_STATE_PREFIX}{normalized_component}"
        with self._immediate_write_transaction() as db:
            existing_row = db.execute(
                f"select value from ({state_projection('service_state')}) where key=?", (key,)
            ).fetchone()
            try:
                existing = json.loads(str(existing_row["value"] or "")) if existing_row else {}
            except json.JSONDecodeError:
                existing = {}
            if not isinstance(existing, dict):
                existing = {}
            payload = {
                "state": normalized_state,
                "status": (status or normalized_state).strip().lower(),
                "detail": detail.strip()[:500],
                "latest_tick_at": (
                    latest_tick_at if latest_tick_at is not None
                    else str(existing.get("latest_tick_at") or "")
                ),
                "latest_error": (
                    latest_error.strip()[:500] if latest_error is not None
                    else str(existing.get("latest_error") or "")
                ),
                "latest_error_at": (
                    latest_error_at if latest_error_at is not None
                    else str(existing.get("latest_error_at") or "")
                ),
            }
            if heartbeat_only and str(existing.get("state") or "") in SERVICE_HEALTH_STATES:
                payload = {**existing, "latest_tick_at": payload["latest_tick_at"]}
            upsert_state(
                db, 'service_state',
                {'key': key, 'value': json.dumps(payload, ensure_ascii=False, sort_keys=True)},
                {'value': state_json_field('value'),
                 'updated_at': 'json_quote(current_timestamp)'},
            )

    def list_service_health_components(self) -> list[dict[str, str]]:
        """Return the current health projection for each service component."""
        with self._connect() as db:
            rows = db.execute(
                f"""
                select key, value, updated_at
                from ({state_projection('service_state')})
                where key like ?
                order by key asc
                """,
                (f"{SERVICE_HEALTH_STATE_PREFIX}%",),
            ).fetchall()
        components: list[dict[str, str]] = []
        for row in rows:
            try:
                payload = json.loads(str(row["value"] or ""))
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            state = str(payload.get("state") or "").strip().lower()
            if state not in SERVICE_HEALTH_STATES:
                continue
            components.append(
                {
                    "component": str(row["key"] or "").removeprefix(
                        SERVICE_HEALTH_STATE_PREFIX
                    ),
                    "state": state,
                    "status": str(payload.get("status") or state),
                    "detail": str(payload.get("detail") or ""),
                    "latest_tick_at": str(payload.get("latest_tick_at") or ""),
                    "latest_error": str(payload.get("latest_error") or ""),
                    "latest_error_at": str(payload.get("latest_error_at") or ""),
                    "updated_at": str(row["updated_at"] or ""),
                }
            )
        return components

    def redact_and_resolve_error(
        self,
        error_id: int,
        *,
        detail: str,
        resolution: str,
    ) -> bool:
        """Replace an unsafe historical detail while retaining its audit outcome."""
        if error_id <= 0:
            return False
        if not detail.strip() or not resolution.strip():
            raise ValueError("redacted detail and resolution must be non-empty")
        with self._connect() as db:
            cursor = db.execute(
                f"""
                update actions
                set {ERROR_REDACT_SET_SQL}
                where record_type='errors' and cast(legacy_key as integer)=? and coalesce(error_resolved_at, '')=''
                """,
                (detail.strip(), resolution.strip(), error_id),
            )
            return cursor.rowcount == 1

    def max_error_id(self) -> int:
        with self._connect() as db:
            row = db.execute(
                f"select coalesce(max(id), 0) as max_id from ({ERROR_SQL})"
            ).fetchone()
            return int(row["max_id"])

    def count_errors(self) -> int:
        with self._connect() as db:
            row = db.execute(f"select count(*) as count from ({ERROR_SQL})").fetchone()
            return int(row["count"])

    @staticmethod
    def _set_service_state_in_transaction(
        db: sqlite3.Connection,
        key: str,
        state: dict[str, object],
    ) -> None:
        safe_fields = {
            "status",
            "reason_code",
            "started_at",
            "checked_at",
            "exited_at",
            "pid",
        }
        safe_state = {
            field: value for field, value in state.items() if field in safe_fields
        }
        upsert_state(
            db, 'service_state',
            {'key': key, 'value': json.dumps(safe_state, ensure_ascii=False, sort_keys=True)},
            {'value': state_json_field('value'),
             'updated_at': 'json_quote(current_timestamp)'},
        )

    def get_service_state(self, key: str) -> str | None:
        projection = "(" + state_projection("service_state") + ")"
        with self._connect() as db:
            row = db.execute(
                f"select value from {projection} where key=?",
                (key,),
            ).fetchone()
            return None if row is None else row["value"]

"""Persist the execution marker for browser-based email unsubscribe."""

import hashlib
import json
import os
from datetime import datetime, timezone

from app.agent_run_store import AgentRunLeaseLostError
from app.shared_action_definitions import email_projection as email_action_projection
from app.state_definitions import state_projection
from app.state_storage import state_json_field, update_state_rows, upsert_state


class DirectEmailUnsubscribeStoreMixin:
    """Bind a single external attempt to its task, inputs, and terminal receipt."""

    def begin_direct_email_unsubscribe_execution(
        self, *, task_id: int, action_identity: str, execution_generation: str,
        input_version: int, input_digest: str, previous_receipt_digest: str = "",
        one_click: bool = False,
    ) -> str:
        """Fence an external attempt before opening its possibly effective URL."""
        from app.email_unsubscribe_direct import _RETRYABLE_SKIP_OUTCOMES
        from app.store import REPLY_TASK_CURRENT_SQL

        key = f"email_unsubscribe_execution_pending:v1:{action_identity}"
        with self._immediate_write_transaction() as db:
            task = db.execute(f"select * from ({REPLY_TASK_CURRENT_SQL}) as tasks where id=?", (task_id,)).fetchone()
            if (task is None or task["channel"] != "email"
                    or task["status"] not in {"failed", "pending", "processing", "done", "skipped"}
                    or task["trigger_message_id"] != action_identity
                    or task["execution_generation"] != execution_generation
                    or task["input_version"] != input_version
                    or hashlib.sha256(self._reply_task_from_row(task).trigger_message_json.encode("utf-8")).hexdigest() != input_digest):
                raise AgentRunLeaseLostError("unsubscribe execution identity changed")
            pending = db.execute(
                f"select value from ({state_projection('service_state')}) where key=?", (key,)
            ).fetchone()
            retry_count = 0
            if pending is not None:
                try:
                    previous = json.loads(pending["value"])
                except (TypeError, json.JSONDecodeError):
                    previous = None
                from app.email_unsubscribe import (
                    TRANSIENT_BROWSER_ERROR_CODES,
                    TRANSIENT_BROWSER_UNSUBSCRIBE_RETRIES,
                    UnsubscribeOutcomeUnresolvedError,
                )

                if (
                    one_click
                    or not isinstance(previous, dict)
                    or previous.get("state") != "retryable"
                    or previous.get("error_code") not in TRANSIENT_BROWSER_ERROR_CODES
                    or previous.get("task_id") != task_id
                    or previous.get("action_identity") != action_identity
                    or previous.get("input_digest") != input_digest
                ):
                    raise UnsubscribeOutcomeUnresolvedError(
                        "unsubscribe execution requires reconciliation"
                    )
                retry_count = int(previous.get("retry_count") or 0)
                # The marker counts retries already granted after a failed
                # attempt.  A count equal to the retry budget still permits
                # that final retry (initial attempt + N retries); the next
                # failed retry advances past the budget and is fenced here
                # before another browser call.
                if retry_count > TRANSIENT_BROWSER_UNSUBSCRIBE_RETRIES:
                    raise UnsubscribeOutcomeUnresolvedError(
                        "unsubscribe external retry budget exhausted; reconciliation required"
                    )
            receipt = db.execute(f"select effect_digest,outcome from ({email_action_projection('email_unsubscribe_receipts')}) where action_identity=?", (action_identity,)).fetchone()
            if receipt is not None and (
                receipt["effect_digest"] != previous_receipt_digest or receipt["outcome"] not in _RETRYABLE_SKIP_OUTCOMES
            ):
                raise ValueError("unsubscribe already has a terminal receipt")
            if receipt is None and previous_receipt_digest:
                raise ValueError("unsubscribe predecessor receipt changed")
            if task["status"] in {"done", "skipped"} and receipt is None:
                raise ValueError("finalized unsubscribe has no retryable receipt")
            value = json.dumps({
                "task_id": task_id, "action_identity": action_identity,
                "execution_generation": execution_generation, "input_version": input_version,
                "input_digest": input_digest, "owner_pid": os.getpid(),
                "state": "pending", "retry_count": retry_count,
                "started_at": datetime.now(timezone.utc).isoformat(),
            }, sort_keys=True)
            upsert_state(db, "service_state", {"key": key, "value": value},
                         {"value": state_json_field("value")})
            return value

    def record_direct_email_unsubscribe_retryable_failure(
        self, action_identity: str, execution_record: str, error_code: str
    ) -> None:
        """Authorize a bounded retry only after a typed transient browser error."""
        from app.email_unsubscribe import TRANSIENT_BROWSER_ERROR_CODES

        if error_code not in TRANSIENT_BROWSER_ERROR_CODES:
            raise ValueError("unsubscribe failure is not an external transient")
        key = f"email_unsubscribe_execution_pending:v1:{action_identity}"
        with self._immediate_write_transaction() as db:
            if db.execute(
                f"select 1 from ({email_action_projection('email_unsubscribe_receipts')}) where action_identity=?",
                (action_identity,),
            ).fetchone() is not None:
                raise ValueError("unsubscribe terminal receipt already exists")
            row = db.execute(
                f"select value from ({state_projection('service_state')}) where key=?", (key,)
            ).fetchone()
            if row is None or row["value"] != execution_record:
                raise ValueError("unsubscribe execution marker changed")
            try:
                marker = json.loads(execution_record)
            except (TypeError, json.JSONDecodeError) as exc:
                raise ValueError("unsubscribe execution marker is invalid") from exc
            if not isinstance(marker, dict) or marker.get("state") != "pending":
                raise ValueError("unsubscribe execution marker is not pending")
            marker.update(
                state="retryable",
                retry_count=int(marker.get("retry_count") or 0) + 1,
                error_code=error_code,
                failed_at=datetime.now(timezone.utc).isoformat(),
            )
            update_state_rows(
                db, "service_state", {"value": json.dumps(marker, sort_keys=True)},
                where_sql="key=? and value=?", parameters=(key, execution_record),
            )

    def get_direct_email_unsubscribe_execution_record(self, action_identity: str) -> str | None:
        """The pending execution fence for this action, exactly as it was stored."""
        with self._connect() as db:
            row = db.execute(
                f"select value from ({state_projection('service_state')}) where key=?",
                (f"email_unsubscribe_execution_pending:v1:{action_identity}",),
            ).fetchone()
        return None if row is None else str(row["value"])

    def settle_direct_email_unsubscribe_execution(self, action_identity: str, execution_record: str) -> None:
        """Clear only this attempt's fence after a real terminal receipt exists."""
        with self._immediate_write_transaction() as db:
            if db.execute(f"select 1 from ({email_action_projection('email_unsubscribe_receipts')}) where action_identity=?", (action_identity,)).fetchone() is None:
                raise ValueError("unsubscribe terminal receipt is unavailable")
            db.execute(
                "delete from state where record_type='service_state' and key=? and value=?",
                (f"email_unsubscribe_execution_pending:v1:{action_identity}", execution_record),
            )

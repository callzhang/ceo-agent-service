"""Prepared outbound messages and provider receipts on the shared Action owner."""

import hashlib
import json
import sqlite3
from datetime import datetime

from app import shared_action_lifecycle
from app.action_storage import OUTBOUND_POSTFIX_SQL, OUTBOUND_POSTFIX_RECEIPT_SQL
from app.config import feedback_spike_vercel_base_url
from app.outbound_postfix import (
    PreparedOutboundMessage, compose_outbound_postfix, normalize_outbound_postfix_inputs, outbound_body_echo_key,
)
from app.state_definitions import state_projection
from app.state_storage import insert_state


class OutboundMessageStoreMixin:
    """Keep provider preparation and receipt transactions on the Store connection."""

    def prepare_meeting_alignment_message(
        self, *, delivery_key: str, body: str, original_text: str,
        target_kind: str, target_id: str, feedback_base_url: str | None = None,
    ) -> PreparedOutboundMessage:
        """Atomically bind one meeting preparation to its immutable recipient."""
        _, key = normalize_outbound_postfix_inputs(
            channel="dingtalk", delivery_key=delivery_key, body=body
        )
        if target_kind not in {"group", "user", "open_user"} or not target_id.strip():
            raise ValueError("meeting delivery target is invalid")
        state_key = f"meeting_delivery_target:v1:dingtalk:{key}"
        target_json = json.dumps(
            {"kind": target_kind, "id": target_id.strip()}, sort_keys=True
        )
        with self._immediate_write_transaction() as db:
            target = db.execute(f"select value from ({state_projection('service_state')}) where key=?", (state_key,)).fetchone()
            prepared = db.execute(
                f"select 1 from ({OUTBOUND_POSTFIX_SQL}) where channel='dingtalk' and delivery_key=?", (key,)
            ).fetchone()
            if target is not None:
                if str(target["value"]) != target_json or prepared is None:
                    raise ValueError("meeting prepared target binding conflicts")
            elif prepared is not None:
                # Legacy receipts do not establish their recipient by body equality.
                raise ValueError("meeting prepared target is unverified")
            message = self._prepare_outbound_postfix_in_transaction(
                db, channel="dingtalk", delivery_key=key, body=body,
                original_text=original_text, feedback_base_url=feedback_base_url,
            )
            if target is None:
                insert_state(db, 'service_state', {'key': state_key, 'value': target_json})
                shared_action_lifecycle.record_meeting_delivery_prepared(db, delivery_key=key)
            return message

    def resolve_meeting_alignment_delivery_key(
        self, delivery_key: str, *, target_kind: str, target_id: str,
        _db: sqlite3.Connection | None = None,
    ) -> str:
        """Reuse a legacy key only for its exact bound recipient; scope new keys."""
        legacy_key = delivery_key.strip()
        if not legacy_key:
            raise ValueError("meeting delivery key is required")
        if target_kind not in {"group", "user", "open_user"} or not target_id.strip():
            raise ValueError("meeting delivery target is invalid")
        target_json = json.dumps(
            {"kind": target_kind, "id": target_id.strip()}, sort_keys=True
        )
        state_key = f"meeting_delivery_target:v1:dingtalk:{legacy_key}"
        with self._optional_connection(_db) as db:
            row = db.execute(
                f"select value from ({state_projection('service_state')}) where key=?", (state_key,),
            ).fetchone()
            bound = row["value"] if row else None
            prepared = db.execute(
                f"select 1 from ({OUTBOUND_POSTFIX_SQL}) where channel='dingtalk' and delivery_key=?",
                (legacy_key,),
            ).fetchone()
            receipt_row = db.execute(
                f"select provider_result_json from ({OUTBOUND_POSTFIX_RECEIPT_SQL}) "
                "where channel='dingtalk' and delivery_key=?",
                (legacy_key,),
            ).fetchone()
            receipt = json.loads(str(receipt_row["provider_result_json"])) if receipt_row else None
        if bound == target_json and prepared is not None:
            return legacy_key
        if bound is not None and prepared is None:
            raise ValueError("meeting prepared target binding conflicts")
        if bound is None and (prepared is not None or receipt is not None):
            raise ValueError("meeting prepared target is unverified")
        target_digest = hashlib.sha256(target_json.encode("utf-8")).hexdigest()
        return f"{legacy_key}:target:{target_digest}"

    def verify_meeting_alignment_target(self, delivery_key: str, *, target_kind: str, target_id: str) -> None:
        expected = json.dumps({"kind": target_kind, "id": target_id.strip()}, sort_keys=True)
        bound = self.get_service_state(f"meeting_delivery_target:v1:dingtalk:{delivery_key.strip()}")
        if bound != expected:
            raise ValueError("meeting prepared target binding conflicts")

    def prepare_outbound_postfix(
        self,
        channel: str,
        delivery_key: str,
        body: str,
        original_text: str,
        *,
        feedback_base_url: str | None = None,
    ) -> PreparedOutboundMessage:
        """Persist and return the immutable final form for one provider delivery."""
        with self._immediate_write_transaction() as db:
            return self._prepare_outbound_postfix_in_transaction(
                db,
                channel=channel,
                delivery_key=delivery_key,
                body=body,
                original_text=original_text,
                feedback_base_url=feedback_base_url,
            )

    @staticmethod
    def _prepare_outbound_postfix_in_transaction(
        db: sqlite3.Connection,
        *,
        channel: str,
        delivery_key: str,
        body: str,
        original_text: str,
        feedback_base_url: str | None = None,
    ) -> PreparedOutboundMessage:
        """Prepare one immutable body inside the caller's existing transaction."""
        normalized_channel, normalized_delivery_key = normalize_outbound_postfix_inputs(
            channel=channel,
            delivery_key=delivery_key,
            body=body,
        )
        row = db.execute(
            f'select channel, delivery_key, final_body, feedback_token, postfix_version\n               from ({OUTBOUND_POSTFIX_SQL})\n               where channel=? and delivery_key=?',
            (normalized_channel, normalized_delivery_key),
        ).fetchone()
        if row is not None:
            return PreparedOutboundMessage(
                channel=str(row["channel"]),
                delivery_key=str(row["delivery_key"]),
                final_body=str(row["final_body"]),
                feedback_token=str(row["feedback_token"]),
                postfix_version=str(row["postfix_version"]),
            )
        prepared = compose_outbound_postfix(
            channel=normalized_channel,
            delivery_key=normalized_delivery_key,
            body=body,
            original_text=original_text,
            feedback_base_url=(
                feedback_spike_vercel_base_url()
                if feedback_base_url is None
                else feedback_base_url
            ),
        )
        shared_action_lifecycle.prepare_outbound_action(
            db, channel=prepared.channel, delivery_key=prepared.delivery_key,
            final_body=prepared.final_body, feedback_token=prepared.feedback_token,
            postfix_version=prepared.postfix_version,
        )
        return prepared

    def get_outbound_postfix(
        self,
        channel: str,
        delivery_key: str,
    ) -> PreparedOutboundMessage | None:
        """Return an already-prepared outbound message without creating one."""
        normalized_channel = channel.strip()
        normalized_delivery_key = delivery_key.strip()
        if normalized_channel not in {"dingtalk", "wechat"}:
            raise ValueError("unsupported outbound channel")
        if not normalized_delivery_key:
            raise ValueError("delivery key is required")
        with self._connect() as db:
            row = db.execute(
                f'select channel, delivery_key, final_body, feedback_token, postfix_version\n                   from ({OUTBOUND_POSTFIX_SQL})\n                   where channel=? and delivery_key=?',
                (normalized_channel, normalized_delivery_key),
            ).fetchone()
        if row is None:
            return None
        return PreparedOutboundMessage(
            channel=str(row["channel"]),
            delivery_key=str(row["delivery_key"]),
            final_body=str(row["final_body"]),
            feedback_token=str(row["feedback_token"]),
            postfix_version=str(row["postfix_version"]),
        )

    def recorded_outbound_body_keys(self, channel: str, since: str) -> set[str]:
        """Echo keys for every message this service sent on a channel since `since`.

        DWS sends as the signed-in user, so a message the service delivered into
        the user's own robot chat carries the user's identity and cannot be told
        apart from something the user typed. This record of what we sent is the
        only thing that separates the two.
        """
        normalized_channel = channel.strip()
        if normalized_channel not in {"dingtalk", "wechat"}:
            raise ValueError("unsupported outbound channel")
        with self._connect() as db:
            rows = db.execute(
                f'select final_body from ({OUTBOUND_POSTFIX_SQL})\n                   where channel=? and created_at>=?',
                (normalized_channel, since),
            ).fetchall()
        return {outbound_body_echo_key(str(row["final_body"])) for row in rows}

    def claim_meeting_message_dispatch(self, delivery_key: str) -> int | None:
        with self._immediate_write_transaction() as db:
            if db.execute(
                "select 1 from actions a join action_receipts r on r.action_id=a.id "
                "where a.record_type='action' and a.action_delivery_channel='dingtalk' "
                "and a.action_delivery_key=? and r.operation='prepare_meeting_delivery' "
                "and r.target=a.action_delivery_key",
                (delivery_key,),
            ).fetchone() is None:
                return None
            claim = shared_action_lifecycle.claim_outbound_action(
                db, channel="dingtalk", delivery_key=delivery_key, operation="send_message",
                resume_preflight_rejection=True,
            )
            return claim.lastrowid if claim.rowcount == 1 else None

    def record_meeting_message_preflight_rejection(
        self, delivery_key: str, dispatch_id: int, *, error: str,
    ) -> bool:
        with self._immediate_write_transaction() as db:
            return shared_action_lifecycle.record_outbound_preflight_rejection(
                db, channel="dingtalk", delivery_key=delivery_key, operation="send_message",
                dispatch_id=dispatch_id, error=error,
            )

    def get_prepared_dispatch_time(
        self, channel: str, delivery_key: str, *, operation: str,
    ) -> datetime | None:
        """Read the dispatch fence, or the prepare time for readback of legacy actions."""
        with self._connect() as db:
            row = db.execute(
                "select coalesce((select r.dispatched_at from action_receipts r "
                "where r.action_id=a.id and r.operation=? and r.dispatched_at is not null "
                "order by r.id desc limit 1),a.action_prepared_at) as first_possible_at "
                "from actions a where a.record_type='action' and a.action_delivery_channel=? "
                "and a.action_delivery_key=?",
                (operation, channel, delivery_key),
            ).fetchone()
        return self._parse_stored_timestamp(row["first_possible_at"]) if row else None

    def get_outbound_postfix_receipt(
        self,
        channel: str,
        delivery_key: str,
    ) -> object | None:
        """Return the durable provider receipt for one prepared delivery."""
        normalized_channel, normalized_delivery_key = normalize_outbound_postfix_inputs(
            channel=channel,
            delivery_key=delivery_key,
            body="receipt",
        )
        with self._connect() as db:
            row = db.execute(
                f'select provider_result_json from ({OUTBOUND_POSTFIX_RECEIPT_SQL})\n                   where channel=? and delivery_key=?',
                (normalized_channel, normalized_delivery_key),
            ).fetchone()
        return None if row is None else json.loads(str(row["provider_result_json"]))

    def record_outbound_postfix_receipt(
        self,
        channel: str,
        delivery_key: str,
        provider_result: object,
        *,
        operation: str,
    ) -> object:
        """Persist a provider result once so native replies are not replayed."""
        normalized_channel, normalized_delivery_key = normalize_outbound_postfix_inputs(
            channel=channel,
            delivery_key=delivery_key,
            body="receipt",
        )
        serialized = json.dumps(provider_result, ensure_ascii=False, default=str)
        with self._immediate_write_transaction() as db:
            shared_action_lifecycle.record_outbound_action_receipt(
                db, channel=normalized_channel, delivery_key=normalized_delivery_key,
                provider_result_json=serialized, operation=operation,
            )
            row = db.execute(
                f'select provider_result_json from ({OUTBOUND_POSTFIX_RECEIPT_SQL})\n                   where channel=? and delivery_key=?',
                (normalized_channel, normalized_delivery_key),
            ).fetchone()
        assert row is not None
        return json.loads(str(row["provider_result_json"]))

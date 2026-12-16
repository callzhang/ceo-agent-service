"""Reconcile terminal-failed email move/trash actions with what the mailbox shows.

A direct action can end `failed` after the provider had already carried it out:
Gmail, once it throttles, appends its own text after the COPYUID code, the
parser rejected that, and every move Gmail had completed was recorded failed
(fixed in `68b9fa00`). Those failures are terminal, so the fix does not clear
them, and retrying would move a message twice or misjudge it.

This looks at the mailbox READ-ONLY and records `done` only where the message is
verified in the folder the action asked for. Everything else stays as it is.
No STORE, MOVE, COPY, EXPUNGE or APPEND is ever issued: the session is wrapped
so that anything but LIST, EXAMINE, UID SEARCH and UID FETCH raises.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
import json
import threading
import time
import sqlite3
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

from app.email_classifier_contracts import EmailAction
from app.email_provider_actions import (
    ImapDeterministicProvider,
    ProviderMessageState,
    _changed_locator,
)
from app.email_store import (
    EmailStore,
    FailedDirectAction,
    SkippedDirectAction,
    StoredEmailAction,
    email_imap_configuration_snapshot,
)

RECONCILED_OPERATION = "reconciled_readback"
RECONCILED_RESULT_PREFIX = "reconciled:"
RECONCILE_ACTIONS = (EmailAction.MOVE, EmailAction.TRASH)

VERIFIED = "verified"
IN_SOURCE = "in_source"
ELSEWHERE = "elsewhere"
NOT_FOUND = "not_found"
AMBIGUOUS = "ambiguous"
ERROR = "error"
OUTCOMES = (VERIFIED, IN_SOURCE, ELSEWHERE, NOT_FOUND, AMBIGUOUS, ERROR)

DEFAULT_LIMIT = 100
DEFAULT_PAUSE_SECONDS = 0.5
# Stop after this many failures in a row: the provider is refusing us, and
# hammering a throttling mailbox only lengthens the throttle.
MAX_CONSECUTIVE_ERRORS = 5
MAX_BACKOFF_SECONDS = 30.0
# One message (connect included) may take at most this long. The socket has its
# own read timeout, but a server that trickles bytes or a stalled TLS read once
# held a run for 30 minutes, so the wall clock is enforced here as well.
DEFAULT_MESSAGE_TIMEOUT_SECONDS = 60.0
PROGRESS_EVERY = 25


class ExistingReadOnlyEmailStore(EmailStore):
    """Open an existing validated database without schema initialization."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.training_run_id = None
        with self._connect() as db:
            self._validate_durable_state(db)

    def _open_connection(self, *, foreign_keys: bool = True) -> sqlite3.Connection:
        db = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("pragma busy_timeout=30000")
        db.execute("pragma foreign_keys = " + ("on" if foreign_keys else "off"))
        return db

_READ_ONLY_UID_COMMANDS = frozenset({"FETCH", "SEARCH"})
_READ_ONLY_METHODS = frozenset(
    {"list", "response", "capability", "logout", "shutdown"}
)


class ReadOnlyViolation(RuntimeError):
    """Something tried to change the mailbox through a reconciliation session."""


class ReadOnlyImapSession:
    """An IMAP session that can look but cannot touch.

    Allowed: LIST, EXAMINE (SELECT with readonly), UID SEARCH, UID FETCH,
    CAPABILITY, response lookup and LOGOUT. Anything else raises before it is
    sent.
    """

    def __init__(self, session: Any) -> None:
        self._session = session

    def select(self, mailbox: str = "INBOX", readonly: bool = False):
        if readonly is not True:
            raise ReadOnlyViolation("reconciliation may only EXAMINE a mailbox")
        return self._session.select(mailbox, readonly=True)

    def uid(self, command: str, *args: object):
        if str(command).upper() not in _READ_ONLY_UID_COMMANDS:
            raise ReadOnlyViolation(f"IMAP UID {command} is not read-only")
        return self._session.uid(command, *args)

    def __getattr__(self, name: str) -> Any:
        if name in _READ_ONLY_METHODS or name == "capabilities":
            return getattr(self._session, name)
        raise ReadOnlyViolation(f"IMAP {name} is not read-only")


class ReconcileMailbox(Protocol):
    def destination_folder(
        self, action_type: EmailAction, parameters: Mapping[str, object]
    ) -> str: ...

    def read_state_at(self, locator: Any, *, action_type: EmailAction) -> Any: ...

    def find_states(
        self, locator: Any, *, action_type: EmailAction, folders: Any = None
    ) -> list[ProviderMessageState]: ...

    def close(self) -> None: ...


def read_only_provider(provider: ImapDeterministicProvider) -> ImapDeterministicProvider:
    """Wrap a connected provider's session so it can only read."""

    provider.session = ReadOnlyImapSession(provider.session)
    return provider


@dataclass
class ReconcileReport:
    apply: bool
    examined: int = 0
    counts: dict[str, dict[str, int]] = field(default_factory=dict)
    applied: int = 0
    changed_meanwhile: int = 0
    record_failed: int = 0
    aborted: bool = False
    interrupted: bool = False
    next_after: str = ""

    def count(self, action_type: EmailAction, outcome: str) -> None:
        by_outcome = self.counts.setdefault(action_type.value, {})
        by_outcome[outcome] = by_outcome.get(outcome, 0) + 1

    def summary(self) -> str:
        parts = [
            f"mode={'apply' if self.apply else 'dry-run'}",
            f"examined={self.examined}",
        ]
        for action_type in (action.value for action in RECONCILE_ACTIONS):
            by_outcome = self.counts.get(action_type, {})
            parts.append(
                f"{action_type}["
                + " ".join(f"{name}={by_outcome.get(name, 0)}" for name in OUTCOMES)
                + "]"
            )
        parts.append(f"recorded_done={self.applied}")
        parts.append(f"changed_meanwhile={self.changed_meanwhile}")
        parts.append(f"record_failed={self.record_failed}")
        parts.append(f"aborted={str(self.aborted).lower()}")
        parts.append(f"interrupted={str(self.interrupted).lower()}")
        parts.append(f"next_after={self.next_after or '-'}")
        return " ".join(parts)


@dataclass(frozen=True)
class _Finding:
    outcome: str
    state: ProviderMessageState | None = None


def _examine(provider: ReconcileMailbox, action: StoredEmailAction) -> _Finding:
    """Say where the message is now, using reads only.

    The source is checked first: a message that is still there was not moved,
    even if a copy also sits in the target.
    """

    locator = action.locator
    destination = provider.destination_folder(action.action_type, action.parameters)

    def satisfied(state: ProviderMessageState) -> bool:
        return state.satisfies(
            action.action_type, action.parameters, destination_folder=destination
        )

    at_source = provider.read_state_at(locator, action_type=action.action_type)
    if at_source is not None:
        return _Finding(VERIFIED if satisfied(at_source) else IN_SOURCE, at_source)
    if locator.rfc_message_id is None:
        # Without a Message-ID the only handle is the old UID, and it is gone.
        return _Finding(NOT_FOUND)
    in_target = provider.find_states(
        locator, action_type=action.action_type, folders={destination}
    )
    if len(in_target) == 1 and satisfied(in_target[0]):
        return _Finding(VERIFIED, in_target[0])
    if len(in_target) > 1:
        return _Finding(AMBIGUOUS)
    anywhere = provider.find_states(locator, action_type=action.action_type)
    if not anywhere:
        return _Finding(NOT_FOUND)
    if len(anywhere) > 1:
        return _Finding(AMBIGUOUS)
    return _Finding(ELSEWHERE)


def inspect_interrupted_move(
    provider: ImapDeterministicProvider, action: StoredEmailAction,
) -> _Finding:
    """Read the exact source and destination on a session that cannot write."""
    session = provider.session
    try:
        read_only_provider(provider)
        finding = _examine(provider, action)
        if finding.state is None or finding.state.locator is None:
            return finding
        if finding.outcome == VERIFIED:
            if finding.state.locator.folder == action.locator.folder:
                return _Finding(AMBIGUOUS)
            # An old UID can disappear while the same message still exists
            # in the source at a new UID or UIDVALIDITY.
            if provider.find_states(
                action.locator, action_type=action.action_type, folders={action.locator.folder},
            ):
                return _Finding(AMBIGUOUS)
        if finding.outcome == IN_SOURCE:
            destination = provider.destination_folder(action.action_type, action.parameters)
            if finding.state.locator != action.locator or provider.find_states(
                action.locator, action_type=action.action_type, folders={destination},
            ):
                return _Finding(AMBIGUOUS)
        return finding
    finally:
        provider.session = session


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _received_datetime(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        parsed = parsedate_to_datetime(value)
    if parsed.tzinfo is None:
        raise ValueError("mail timestamp has no timezone")
    return parsed.astimezone(timezone.utc)


def _dws_sender(message: Mapping[str, Any]) -> str:
    sender = message.get("from")
    return str(sender.get("email", "")).strip().casefold() if isinstance(sender, Mapping) else ""


def _matches_dws_message(
    candidate: Mapping[str, Any], skipped: SkippedDirectAction
) -> bool:
    return (
        _dws_sender(candidate) == skipped.sender.casefold()
        and candidate.get("subject") == skipped.subject
        and isinstance(candidate.get("conversationId"), str)
        and bool(candidate["conversationId"].strip())
        and abs(
            (_received_datetime(str(candidate.get("receivedDateTime", "")))
             - _received_datetime(skipped.received_at)).total_seconds()
        ) <= 10
    )


def reconcile_skipped_email_move_from_dws(
    store: EmailStore,
    dws: Any,
    *,
    action_id: str,
    apply: bool,
    finished_at: str,
) -> dict[str, Any]:
    """Record a skipped move only after a unique DWS identity and folder readback.

    DWS has a separate message identifier from the stored RFC Message-ID. This
    one-shot path therefore binds account, sender, exact subject, DWS
    conversation, and received time, then confirms that same DWS ID in the
    exact target folder. It issues reads only; the normal Email worker handles
    dependent flag/read actions after a verified receipt is stored.
    """

    skipped = store.get_skipped_direct_action_for_reconciliation(action_id)
    if skipped is None:
        return {"outcome": "not_eligible", "recorded": False}
    account = store.get_account(skipped.action.account_id)
    mailbox = "" if account is None else str(account.get("email_address", "")).strip()
    if not mailbox:
        return {"outcome": "account_unavailable", "recorded": False}

    mailbox_result = dws.run_json(
        [dws.dws_bin, "mail", "mailbox", "list", "--format", "json"]
    )
    account_matches = [
        item for item in mailbox_result.get("emailAccounts", [])
        if item.get("type") == "ORG"
        and str(item.get("email", "")).casefold() == mailbox.casefold()
    ]
    if len(account_matches) != 1:
        return {"outcome": "account_ambiguous", "recorded": False}

    subject = skipped.subject.replace("\\", "\\\\").replace('"', '\\"')
    search_result = dws.run_json(
        [
            dws.dws_bin, "mail", "message", "search", "--email", mailbox,
            "--query", f'from:{skipped.sender} AND subject:"{subject}"',
            "--limit", "20", "--format", "json",
        ]
    )
    candidates = [
        item for item in search_result.get("messages", [])
        if isinstance(item, Mapping) and _matches_dws_message(item, skipped)
    ]
    if len(candidates) != 1:
        return {"outcome": "identity_ambiguous", "recorded": False}
    candidate = candidates[0]
    message_id = str(candidate.get("id", "")).strip()
    conversation_id = str(candidate.get("conversationId", "")).strip()
    if not message_id:
        return {"outcome": "identity_incomplete", "recorded": False}

    target_folder = str(skipped.action.parameters.get("target_folder", ""))
    folder_result = dws.run_json(
        [dws.dws_bin, "mail", "folder", "list", "--email", mailbox, "--format", "json"]
    )
    folders = [
        folder for folder in folder_result.get("folders", [])
        if isinstance(folder, Mapping) and folder.get("displayName") == target_folder
    ]
    if len(folders) != 1 or not str(folders[0].get("id", "")).strip():
        return {"outcome": "target_folder_ambiguous", "recorded": False}
    folder_id = str(folders[0]["id"])

    folder_result = dws.run_json(
        [
            dws.dws_bin, "mail", "message", "list", "--email", mailbox,
            "--folder-id", folder_id, "--limit", "100", "--format", "json",
        ]
    )
    folder_messages = folder_result.get("messages", [])
    try:
        complete_page = len(folder_messages) >= int(folder_result["total"])
    except (KeyError, TypeError, ValueError):
        complete_page = False
    matches = [
        item for item in folder_messages
        if isinstance(item, Mapping)
        and item.get("id") == message_id
        and item.get("conversationId") == conversation_id
        and _matches_dws_message(item, skipped)
    ]
    if not complete_page or len(matches) != 1:
        return {"outcome": "target_not_verified", "recorded": False}

    proof = sha256(
        json.dumps(
            {
                "account": mailbox.casefold(),
                "sender": skipped.sender.casefold(),
                "subject": skipped.subject,
                "conversation": conversation_id,
                "received_at": candidate["receivedDateTime"],
                "dws_message_id": message_id,
                "folder_id": folder_id,
                "action_id": action_id,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    if not apply:
        return {"outcome": VERIFIED, "recorded": False}

    claimed = store.claim_skipped_direct_action_for_reconciliation(
        expected=skipped,
        expected_attempt_count=skipped.action.attempt_number - 1,
        claimed_at=finished_at,
    )
    if claimed is None:
        return {"outcome": "changed_meanwhile", "recorded": False}
    store.complete_direct_action_attempt(
        claimed,
        status="done",
        provider_operation="reconciled_dws_readback",
        provider_target=claimed.locator.stable_message_identity,
        provider_result_id=f"dws-readback:{message_id}:{folder_id}:{proof}",
        error="",
        finished_at=finished_at,
        retryable=False,
    )
    return {"outcome": VERIFIED, "recorded": True}


class MessageTimeout(TimeoutError):
    """One message took longer than its wall-clock allowance."""


def _examine_with_deadline(
    provider: ReconcileMailbox | None,
    provider_factory: Callable[[], ReconcileMailbox],
    action: StoredEmailAction,
    timeout_seconds: float,
) -> tuple[ReconcileMailbox | None, _Finding]:
    """Connect if needed and examine one message, never blocking past the deadline.

    The work runs on a daemon thread. If it overruns, the session is shut down
    from here (which wakes a blocked socket read) and the thread is abandoned;
    the caller treats that as an error and reconnects.
    """

    box: dict[str, Any] = {"provider": provider}

    def work() -> None:
        try:
            if box["provider"] is None:
                box["provider"] = provider_factory()
                if box.get("abandoned"):
                    _force_close(box["provider"])
                    return
            box["finding"] = _examine(box["provider"], action)
        except BaseException as exc:  # handed to the caller, not swallowed
            box["error"] = exc

    thread = threading.Thread(target=work, name="email-reconcile-message", daemon=True)
    thread.start()
    thread.join(timeout_seconds)
    if thread.is_alive():
        box["abandoned"] = True
        _force_close(box["provider"])
        raise MessageTimeout("message examination exceeded its deadline")
    if "error" in box:
        _force_close(box["provider"])
        raise box["error"]
    return box["provider"], box["finding"]


def reconcile_email_actions(
    store: EmailStore,
    *,
    account_id: str,
    provider_factory: Callable[[], ReconcileMailbox],
    apply: bool = False,
    limit: int = DEFAULT_LIMIT,
    after_action_id: str = "",
    pause_seconds: float = DEFAULT_PAUSE_SECONDS,
    message_timeout_seconds: float = DEFAULT_MESSAGE_TIMEOUT_SECONDS,
    progress: Callable[[ReconcileReport], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], str] = _utc_now,
) -> ReconcileReport:
    """Examine failed move/trash actions and, with `apply`, record verified ones.

    Bounded by `limit` (rows examined, in `action_id` order; pass the printed
    `next_after` to continue). Idempotent: a row recorded done is no longer
    failed, and rows left failed are left byte-for-byte as they were.
    `progress` is called with the running report every PROGRESS_EVERY rows.
    """

    report = ReconcileReport(apply=apply)
    failed_rows = store.list_failed_direct_actions(
        account_id=account_id,
        action_types=RECONCILE_ACTIONS,
        limit=limit,
        after_action_id=after_action_id,
    )
    provider: ReconcileMailbox | None = None
    consecutive_errors = 0
    backoff = max(pause_seconds, 1.0)
    try:
        for index, failed in enumerate(failed_rows):
            if index and pause_seconds > 0:
                sleep(pause_seconds)
            report.examined += 1
            report.next_after = str(failed.action.action_id)
            action_type = failed.action.action_type
            try:
                provider, finding = _examine_with_deadline(
                    provider, provider_factory, failed.action, message_timeout_seconds
                )
            except ReadOnlyViolation:
                raise
            except Exception:
                # One message that times out or is throttled must not end the
                # run. The session may be half-dead, so drop it and reconnect
                # lazily.
                report.count(action_type, ERROR)
                consecutive_errors += 1
                _force_close(provider)
                provider = None
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    report.aborted = True
                    break
                sleep(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)
            else:
                consecutive_errors = 0
                backoff = max(pause_seconds, 1.0)
                report.count(action_type, finding.outcome)
                if finding.outcome == VERIFIED and apply and finding.state is not None:
                    try:
                        if _record_done(store, failed, finding.state, now()):
                            report.applied += 1
                        else:
                            report.changed_meanwhile += 1
                    except Exception:
                        report.record_failed += 1
            if progress is not None and report.examined % PROGRESS_EVERY == 0:
                progress(report)
    except KeyboardInterrupt:
        report.interrupted = True
    finally:
        _force_close(provider)
    return report


def release_source_verified_retry(
    store: EmailStore, *, account_id: str, action_id: str,
    provider_factory: Callable[[], ReconcileMailbox], apply: bool,
    message_timeout_seconds: float = DEFAULT_MESSAGE_TIMEOUT_SECONDS,
) -> dict[str, object]:
    """Read one exact source, then release its unchanged failure to the worker."""
    rows = store.list_failed_direct_actions(
        account_id=account_id, action_types=RECONCILE_ACTIONS, limit=1,
        action_id=action_id,
    )
    if not rows:
        return {"outcome": "not_current_failed", "eligible": False, "released": False}
    account = store.get_account(account_id)
    if account is None:
        return {"outcome": "account_unavailable", "eligible": False, "released": False}
    configuration_snapshot = getattr(provider_factory, "account_configuration_snapshot", None)
    if configuration_snapshot is None:
        return {"outcome": "configuration_evidence_missing", "eligible": False, "released": False}
    provider: ReconcileMailbox | None = None
    try:
        provider, finding = _examine_with_deadline(
            None, provider_factory, rows[0].action, message_timeout_seconds,
        )
        eligible = False
        if finding.outcome == IN_SOURCE and finding.state is not None and finding.state.locator is not None:
            eligible = store.release_source_verified_direct_action(
                rows[0], source_locator=finding.state.locator,
                source_revision=finding.state.revision, requested_at=_utc_now(),
                apply=apply,
                account_configuration_snapshot=configuration_snapshot,
            )
        return {"outcome": finding.outcome, "eligible": eligible, "released": eligible and apply}
    finally:
        _force_close(provider)


def _record_done(
    store: EmailStore,
    failed: FailedDirectAction,
    verified: ProviderMessageState,
    finished_at: str,
) -> bool:
    action = failed.action
    claimed = store.claim_failed_direct_action_for_reconciliation(
        action_id=str(action.action_id),
        expected_attempt_count=action.attempt_number - 1,
        claimed_at=finished_at,
    )
    if claimed is None:
        return False
    try:
        store.complete_direct_action_attempt(
            claimed,
            status="done",
            provider_operation=RECONCILED_OPERATION,
            provider_target=claimed.locator.stable_message_identity,
            provider_result_id=RECONCILED_RESULT_PREFIX + verified.revision,
            error="",
            finished_at=finished_at,
            updated_locator=_changed_locator(claimed.locator, verified.locator),
        )
    except Exception as exc:
        # Do not leave the claim `processing`: it would block the message's other
        # actions until a restart recovers it. Put the row back to failed.
        store.complete_direct_action_attempt(
            claimed,
            status="failed",
            provider_operation="reconcile_record",
            provider_target=claimed.locator.stable_message_identity,
            provider_result_id="",
            error=f"reconcile_record_failed:{type(exc).__name__}: {exc}"[:300],
            finished_at=finished_at,
            retryable=False,
        )
        raise
    return True


def _force_close(provider: object) -> None:
    """Drop a session without waiting for the server (LOGOUT may hang too)."""

    session = getattr(provider, "session", None)
    shutdown = getattr(session, "shutdown", None)
    if callable(shutdown):
        try:
            shutdown()
        except Exception:
            pass
    close = getattr(provider, "close", None)
    if callable(close) and not callable(shutdown):
        try:
            close()
        except Exception:
            pass


def build_gmail_read_only_provider_factory(
    store: EmailStore,
    account_id: str,
    environment: Mapping[str, str],
) -> Callable[[], ReconcileMailbox]:
    """Connect to the account's IMAP server with a session that cannot write."""

    from app.email_connector_config import resolve_secret

    account = store.get_account(account_id)
    if not isinstance(account, Mapping) or str(account.get("account_id")) != account_id:
        raise LookupError("email IMAP account is unavailable")
    if not bool(account.get("imap_tls")):
        raise ConnectionError("email IMAP TLS is required")
    secret = resolve_secret(str(account.get("imap_secret_reference") or ""), environment)
    if not secret:
        raise ConnectionError("email IMAP credential is unavailable")

    def connect() -> ReconcileMailbox:
        return read_only_provider(
            ImapDeterministicProvider.connect(
                str(account["imap_host"]),
                str(account["imap_username"]),
                secret,
                port=int(account["imap_port"]),
                account_id=account_id,
                move_mode=str(account.get("imap_move_mode") or "move"),
            )
        )

    connect.account_configuration_snapshot = email_imap_configuration_snapshot(account)
    return connect

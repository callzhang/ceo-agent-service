"""Read a chat channel through its skill's one-shot Reader CLI.

A chat channel is supplied by an external skill whose Reader is an executable
that answers one command per run and prints one line of JSON (the
messenger-connector contract, schema version 2):

- ``status`` -> ``{"ready", "source", "schema_version", "account_id",
  "self_user_id", "conversation_count", "error_code"?, "detail"?}``
- ``list-conversations`` -> ``[{"id", "title", "type"}]``
- ``read-recent --conversation-id ID --limit N`` -> messages oldest first

The service holds no message store, key or database of its own for such a
channel: every read is one run of the skill's Reader.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
import json
import subprocess


SCHEMA_VERSION = 2
MAX_READ_LIMIT = 500
CONVERSATION_TYPES = frozenset({"direct", "group"})
MESSAGE_KINDS = frozenset({"text", "voice", "image", "file", "quote", "system", "unknown"})

Runner = Callable[..., subprocess.CompletedProcess]


class ChannelReaderError(RuntimeError):
    """The skill Reader could not answer, or answered outside its contract."""

    def __init__(self, message: str, *, code: str = "reader_unavailable"):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ChannelAccount:
    account_id: str
    self_user_id: str
    reader_version: str


@dataclass(frozen=True)
class ChannelConversation:
    id: str
    title: str
    type: str


@dataclass(frozen=True)
class ChannelMessage:
    id: str
    conversation_id: str
    conversation_type: str
    sender_id: str
    sender_display_name: str
    timestamp: datetime
    direction: str
    kind: str
    text: str
    mentioned_user_ids: frozenset[str]


def _text(record: dict, field: str, *, allow_empty: bool = False) -> str:
    value = record.get(field)
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise ChannelReaderError(f"Reader output has an invalid {field}", code="invalid_reader_output")
    return value


def _choice(record: dict, field: str, choices: frozenset[str]) -> str:
    value = _text(record, field)
    if value not in choices:
        raise ChannelReaderError(f"Reader output has an invalid {field}", code="invalid_reader_output")
    return value


def _moment(value: str) -> datetime:
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ChannelReaderError("Reader message timestamp is not ISO 8601", code="invalid_reader_output") from exc
    if moment.tzinfo is None:
        raise ChannelReaderError("Reader message timestamp has no offset", code="invalid_reader_output")
    return moment


class SkillChannelReader:
    """One channel's skill Reader executable, run once per request."""

    def __init__(self, command: Sequence[str], *, timeout_seconds: float = 120.0,
                 runner: Runner = subprocess.run):
        if not command:
            raise ValueError("a Reader command is required")
        self._command = tuple(command)
        self._timeout = timeout_seconds
        self._run = runner

    def _call(self, *args: str):
        try:
            completed = self._run(
                [*self._command, *args], capture_output=True, text=True, timeout=self._timeout,
            )
        except FileNotFoundError as exc:
            raise ChannelReaderError(f"Reader is not installed: {self._command[0]}",
                                     code="reader_not_installed") from exc
        except subprocess.TimeoutExpired as exc:
            raise ChannelReaderError("Reader did not answer in time", code="reader_timeout") from exc
        except OSError as exc:
            raise ChannelReaderError(f"Reader could not start: {exc}") from exc
        if completed.returncode != 0:
            detail = (completed.stderr or "").strip()
            code = detail.split("(", 1)[1].split(")", 1)[0] if detail.startswith("Reader (") else "reader_error"
            raise ChannelReaderError(detail or f"Reader exited {completed.returncode}", code=code)
        try:
            return json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise ChannelReaderError("Reader printed no JSON", code="invalid_reader_output") from exc

    def account(self) -> ChannelAccount:
        """The reading account; raises when the Reader is not ready."""
        status = self._call("status")
        if not isinstance(status, dict):
            raise ChannelReaderError("Reader status is not an object", code="invalid_reader_output")
        if status.get("ready") is not True:
            raise ChannelReaderError(
                str(status.get("detail") or status.get("error_code") or "Reader is not ready"),
                code=str(status.get("error_code") or "reader_not_ready"),
            )
        if status.get("schema_version") != SCHEMA_VERSION:
            raise ChannelReaderError(
                f"Reader speaks schema {status.get('schema_version')!r}, expected {SCHEMA_VERSION}",
                code="reader_schema_mismatch",
            )
        return ChannelAccount(
            account_id=_text(status, "account_id"),
            self_user_id=_text(status, "self_user_id"),
            reader_version=str(status.get("version") or ""),
        )

    def list_conversations(self) -> list[ChannelConversation]:
        rows = self._call("list-conversations")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ChannelReaderError("Reader conversations are not a list", code="invalid_reader_output")
        return [
            ChannelConversation(_text(row, "id"), _text(row, "title"), _choice(row, "type", CONVERSATION_TYPES))
            for row in rows
        ]

    def read_recent(self, conversation_id: str, conversation_type: str, limit: int) -> list[ChannelMessage]:
        """The conversation's newest ``limit`` messages, oldest first."""
        if not 1 <= limit <= MAX_READ_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_READ_LIMIT}")
        rows = self._call("read-recent", "--conversation-id", conversation_id, "--limit", str(limit))
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ChannelReaderError("Reader messages are not a list", code="invalid_reader_output")
        messages = []
        for row in rows:
            mentions = row.get("mentioned_user_ids")
            if not isinstance(mentions, list) or any(not isinstance(item, str) for item in mentions):
                raise ChannelReaderError("Reader output has invalid mentioned_user_ids",
                                         code="invalid_reader_output")
            messages.append(ChannelMessage(
                id=_text(row, "id"),
                conversation_id=conversation_id,
                conversation_type=conversation_type,
                sender_id=_text(row, "sender_id"),
                sender_display_name=_text(row, "sender_display_name", allow_empty=True),
                timestamp=_moment(_text(row, "timestamp")),
                direction=_choice(row, "direction", frozenset({"inbound", "outbound"})),
                kind=_choice(row, "kind", MESSAGE_KINDS),
                text=_text(row, "text", allow_empty=True),
                mentioned_user_ids=frozenset(mentions),
            ))
        return messages

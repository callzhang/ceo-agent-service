"""Read WeChat through the messenger-connector skill's Reader app.

``WechatSkillReader`` is ``service.build_reader()``'s only implementation. It
answers the same calls the producer, the manual-reply and send readbacks, the
task context and the target picker make (``read_messages``, ``list_targets``,
``health``) that the retired built-in Reader app used to answer.

``list_conversations`` is separate from the picker's ``list_targets``:
``list_targets`` unions in the full address book so a never-messaged contact
stays selectable, but that makes it the wrong source for anything that needs
an actual conversation (e.g. connection verification) — the address book is
usually far bigger than the set of conversations with real history, so its
first few entries, in address-book order, are rarely ones.

The skill Reader returns a conversation's newest messages only, so a time
window is cut from the newest ``MAX_READ_LIMIT`` messages.  When that read may
not reach back to the window's start, a caller that needs the window's oldest
messages, or more messages than were found, gets ``window_truncated`` instead
of a window that only looks complete.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from app.channel_reader import MAX_READ_LIMIT, ChannelMessage, ChannelReaderError, SkillChannelReader
from app.wechat.models import WechatAccount, WechatMessage
from app.wechat.reader_ipc import ReaderIpcError, VoiceUnavailable


class _ContactDirectory:
    """Resolve a WeChat sender/mention ID to a name through the skill's contacts.

    The local backend already names most senders; this is the fallback for the
    few it leaves bare (a group member who is not in the address book, say). It
    is built lazily and cached for the life of one reader, so a read that needs
    no resolution runs no extra Reader command. A schema-2 Reader has neither
    command: those calls raise and the directory stays empty, resolving nothing.
    """

    def __init__(self, channel: SkillChannelReader):
        self._channel = channel
        self._contacts: dict[str, str] | None = None
        self._members: dict[str, dict[str, str]] = {}

    def _contact_names(self) -> dict[str, str]:
        if self._contacts is None:
            try:
                self._contacts = {c.id: c.display_name for c in self._channel.list_contacts()}
            except ChannelReaderError:
                self._contacts = {}
        return self._contacts

    def _member_names(self, conversation_id: str) -> dict[str, str]:
        if conversation_id not in self._members:
            try:
                rows = self._channel.list_members(conversation_id)
            except ChannelReaderError:
                rows = []
            self._members[conversation_id] = {
                m.id: (m.display_name or m.group_nickname) for m in rows if (m.display_name or m.group_nickname)
            }
        return self._members[conversation_id]

    def name_for(self, user_id: str, *, conversation_id: str = "", conversation_type: str = "direct") -> str:
        """The best known name for ``user_id``, or ``""`` when none is known.

        In a group the member's address-book name or in-group nickname wins;
        otherwise the address book answers.
        """
        if not user_id:
            return ""
        if conversation_type == "group" and conversation_id:
            name = self._member_names(conversation_id).get(user_id)
            if name:
                return name
        return self._contact_names().get(user_id, "")

    def names_for(self, user_ids, *, conversation_id: str = "", conversation_type: str = "direct") -> dict[str, str]:
        """Resolve each ID that has a known name; IDs with no name are omitted."""
        resolved = {}
        for user_id in user_ids:
            name = self.name_for(user_id, conversation_id=conversation_id, conversation_type=conversation_type)
            if name:
                resolved[user_id] = name
        return resolved

# The earlier Reader read naive bounds as Beijing time.
_NAIVE_BOUND_ZONE = ZoneInfo("Asia/Shanghai")
VOICE_WITHOUT_TRANSCRIPT = "[语音·未转写，Reader 未提供转写]"


def _bound(value: str) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None  # the earlier Reader also read an unparseable bound as no bound
    return moment if moment.tzinfo else moment.replace(tzinfo=_NAIVE_BOUND_ZONE)


class WechatSkillReader:
    def __init__(self, channel: SkillChannelReader):
        self._channel = channel
        self._directory = _ContactDirectory(channel)

    def _account(self):
        try:
            return self._channel.account()
        except ChannelReaderError as exc:
            raise ReaderIpcError(str(exc), code=exc.code) from exc

    def health(self) -> dict:
        account = self._account()
        return {"status": "ready", "account_id": account.account_id,
                "reader_version": account.reader_version}

    def discover_accounts(self) -> list[WechatAccount]:
        """The skill reports its account through ``sync_account_state`` instead."""
        return []

    def sync_account_state(self, store) -> None:
        """Record the skill Reader's account as the one ready WeChat account."""
        account = self._account()
        for state in store.list_wechat_read_states():
            if state["account_id"] != account.account_id and state["capability_status"] == "ready":
                store.upsert_wechat_read_state(
                    account_id=state["account_id"], account_dir=state["account_dir"],
                    db_dir=state["db_dir"], app_version=state["app_version"],
                    self_user_id=state.get("self_user_id", ""), capability_status="blocked",
                    capability_reason="replaced by the messenger-connector skill Reader account",
                )
        store.upsert_wechat_read_state(
            account_id=account.account_id, account_dir="", db_dir="",
            app_version=f"messenger-connector {account.reader_version}".strip(),
            self_user_id=account.self_user_id, capability_status="ready",
        )

    def _message(self, message: ChannelMessage, account: WechatAccount) -> WechatMessage:
        direction = message.direction
        if account.self_user_id:
            direction = "outbound" if message.sender_id == account.self_user_id else "inbound"
        text = message.text
        if message.kind == "voice" and not text.strip():
            text = VOICE_WITHOUT_TRANSCRIPT
        sender_display_name = message.sender_display_name
        if not sender_display_name.strip() and message.sender_id != account.self_user_id:
            sender_display_name = self._directory.name_for(
                message.sender_id,
                conversation_id=message.conversation_id,
                conversation_type=message.conversation_type,
            ) or sender_display_name
        return WechatMessage(
            account_id=account.account_id,
            conversation_id=message.conversation_id,
            message_id=message.id,
            sender_id=message.sender_id,
            sender_display_name=sender_display_name,
            conversation_type=message.conversation_type,
            direction=direction,
            sent_at=message.timestamp.astimezone().isoformat(timespec="seconds"),
            kind=message.kind,
            text=text,
            mentioned_user_ids=message.mentioned_user_ids,
            source_version=account.app_version,
        )

    def read_messages(
        self, account: WechatAccount, *,
        conversation_id: str = "", conversation_type: str = "direct",
        since: str = "", until: str = "", limit: int = 100, order: str = "newest",
    ) -> list[WechatMessage]:
        if order not in {"newest", "oldest"}:
            raise ValueError(f"unsupported message order: {order}")
        try:
            fetched = self._channel.read_recent(conversation_id, conversation_type, MAX_READ_LIMIT)
        except ChannelReaderError as exc:
            raise ReaderIpcError(str(exc), code=exc.code) from exc
        start, end = _bound(since), _bound(until)
        window = [
            message for message in fetched
            if (start is None or message.timestamp >= start)
            and (end is None or message.timestamp <= end)
        ]
        may_miss_older = len(fetched) == MAX_READ_LIMIT and (
            start is None or fetched[0].timestamp > start
        )
        if order == "oldest":
            if may_miss_older:
                raise ReaderIpcError(
                    f"more than {MAX_READ_LIMIT} messages since {since or 'the start'}; "
                    "the skill Reader cannot reach the oldest of them",
                    code="window_truncated",
                )
            window.sort(key=lambda message: (message.timestamp, message.id))
            at_start = [message for message in window if start is not None and message.timestamp == start]
            after = [message for message in window if start is None or message.timestamp > start]
            selected = at_start + after[:limit]
        else:
            window.sort(key=lambda message: (message.timestamp, message.id), reverse=True)
            selected = window[:limit]
            if may_miss_older and len(selected) < limit:
                raise ReaderIpcError(
                    f"the skill Reader's newest {MAX_READ_LIMIT} messages hold only "
                    f"{len(selected)} of the {limit} requested",
                    code="window_truncated",
                )
        return [self._message(message, account) for message in selected]

    def list_targets(
        self, account: WechatAccount, *,
        kind: str = "direct", query: str = "", limit: int = 50, offset: int = 0,
    ) -> list[dict]:
        """Reply targets of ``kind`` (``direct``/``group``) for the picker.

        The full address book is the source (``list_contacts``: a ``friend`` is
        a direct target, a ``group`` is a group target), so a contact with no
        recent conversation is still selectable. Conversations are unioned in so
        nothing that used to appear is lost, and a schema-2 Reader (no contacts)
        falls back to conversations alone.
        """
        del account
        contact_type = "friend" if kind == "direct" else "group"
        names: dict[str, str] = {}
        try:
            for contact in self._channel.list_contacts():
                if contact.type == contact_type:
                    names[contact.id] = contact.display_name
        except ChannelReaderError:
            pass  # schema-2 Reader, or no address book: conversations stand in
        try:
            for item in self._channel.list_conversations():
                if item.type == kind:
                    names.setdefault(item.id, item.title)
        except ChannelReaderError as exc:
            if not names:
                raise ReaderIpcError(str(exc), code=exc.code) from exc
        needle = query.casefold()
        items = [
            {"target_type": kind, "target_id": target_id, "conversation_id": target_id,
             "display_name": title}
            for target_id, title in names.items()
            if needle in title.casefold()
        ]
        items.sort(key=lambda item: item["display_name"])
        return items[offset:offset + limit]

    def list_conversations(
        self, account: WechatAccount, *, kind: str = "direct", limit: int = 50,
    ) -> list[dict]:
        """Conversations of ``kind`` that actually exist, unlike ``list_targets``.

        No address-book contacts without a conversation: a caller that needs
        an actual conversation to read from (connection verification) wants
        this, not the picker's full address book.
        """
        del account
        items = [item for item in self._channel.list_conversations() if item.type == kind]
        return [
            {"target_type": kind, "target_id": item.id, "conversation_id": item.id,
             "display_name": item.title}
            for item in items[:limit]
        ]

    def read_voice(self, account: WechatAccount, *, conversation_id: str, message_id: str) -> bytes:
        del account, conversation_id, message_id
        raise VoiceUnavailable("the messenger-connector skill Reader provides no voice audio")

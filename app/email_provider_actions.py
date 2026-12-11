"""Side-effect boundary for deterministic email provider actions."""

from __future__ import annotations

import email
import email.policy
from hashlib import sha256
import re
import ssl
import imaplib
from dataclasses import dataclass
from typing import Any, Callable, Collection, Literal, Mapping, Protocol

from app.failure_recovery import RecoveryAction, external_effect_recovery
from app.email_classifier_contracts import (
    DIRECT_ACTIONS,
    EmailAction,
    EmailProviderLocator,
)
from app.email_imap_mailbox import (
    GMAIL_IMAP_CAPABILITY,
    ImapFetchFlagsError,
    ImapMailboxCodecError,
    encode_imap_mailbox_argument,
    gmail_important_label,
    parse_imap_flag_list,
    parse_imap_fetch_flags,
)
from app.email_imap_folders import (
    ImapFolderListError,
    ParsedImapFolder,
    parse_imap_list_response,
)
from app.email_imap_transport import (
    IMAP_COMMAND_TIMEOUT_SECONDS,
    DeadlineIMAP4SSL,
)
from app.email_store import STATE_READBACK_UNRESOLVED, StoredEmailAction, StoredEmailLocator
from app.email_provider_folders import ProviderFolder


@dataclass(frozen=True)
class ProviderActionResult:
    status: Literal["done", "skipped", "failed"]
    provider_operation: str
    provider_target: str
    provider_result_id: str
    error: str = ""
    retryable: bool = True
    updated_locator: StoredEmailLocator | None = None


def unresolved_mail_state(
    action: StoredEmailAction, error: str, *, retryable: bool = False,
) -> ProviderActionResult:
    return ProviderActionResult(
        status="failed", provider_operation=STATE_READBACK_UNRESOLVED,
        provider_target=action.locator.stable_message_identity, provider_result_id="",
        error=error, retryable=retryable,
    )


@dataclass(frozen=True)
class ProviderMessageState:
    revision: str
    labels: frozenset[str]
    is_read: bool
    archived: bool
    folder: str
    trashed: bool
    important_signal_names: frozenset[str] = frozenset()
    required_important_signal_names: frozenset[str] = frozenset()
    locator: StoredEmailLocator | None = None
    gmail_important: bool | None = None

    def satisfies(
        self,
        action_type: EmailAction,
        parameters: Mapping[str, object],
        *,
        destination_folder: str | None = None,
    ) -> bool:
        if action_type is EmailAction.LABEL:
            if parameters.get("remove_gmail_important") is True:
                return self.gmail_important is False
            return set(parameters["labels"]).issubset(self.labels)
        if action_type is EmailAction.MARK_READ:
            return self.is_read
        if action_type is EmailAction.ARCHIVE:
            return (
                self.folder == destination_folder
                if destination_folder is not None
                else self.archived
            )
        if action_type is EmailAction.MOVE:
            return self.folder == (
                destination_folder or parameters["target_folder"]
            )
        if action_type is EmailAction.TRASH:
            return (
                self.folder == destination_folder
                if destination_folder is not None
                else self.trashed
            )
        if action_type is EmailAction.FLAG_IMPORTANT:
            return bool(self.required_important_signal_names) and (
                self.required_important_signal_names <= self.important_signal_names
            )
        raise ValueError(f"unsupported deterministic email action: {action_type.value}")


def _provider_operation(action_type: EmailAction) -> str:
    operations = {
        EmailAction.LABEL: "STORE LABELS",
        EmailAction.MARK_READ: "STORE \\Seen",
        EmailAction.ARCHIVE: "MOVE ARCHIVE",
        EmailAction.MOVE: "MOVE",
        EmailAction.TRASH: "move_to_trash",
        EmailAction.FLAG_IMPORTANT: "STORE IMPORTANT",
    }
    try:
        return operations[action_type]
    except KeyError as exc:
        raise ValueError(
            f"unsupported deterministic email action: {action_type.value}"
        ) from exc


def _required_important_signals(permanent_flags) -> frozenset[str]:
    required = {"\\Flagged"}
    if permanent_flags.advertised and "$important" in {
        flag.casefold() for flag in permanent_flags.flags
    }:
        required.add("$Important")
    return frozenset(required)


class DeterministicEmailProvider(Protocol):
    def required_important_signals(self, folder: str) -> frozenset[str]: ...

    def list_folders(self) -> tuple[ProviderFolder, ...]: ...

    def create_folder_exact(self, name: str) -> None: ...

    def read_state(
        self,
        locator: StoredEmailLocator,
        *,
        action_type: EmailAction,
    ) -> ProviderMessageState: ...

    def find_states(
        self,
        locator: StoredEmailLocator,
        *,
        action_type: EmailAction,
        folders: Collection[str] | None = None,
    ) -> list[ProviderMessageState]: ...

    def apply(
        self,
        locator: StoredEmailLocator,
        action_type: EmailAction,
        parameters: Mapping[str, object],
        *,
        observed_state: ProviderMessageState,
    ) -> StoredEmailLocator | None: ...


class DeterministicEmailActionExecutor:
    supported_operations = frozenset(
        _provider_operation(action) for action in DIRECT_ACTIONS
    )

    def __init__(
        self,
        provider: DeterministicEmailProvider,
        *,
        readback_provider_factory: Callable[[], DeterministicEmailProvider] | None = None,
        hand_over_session: Callable[[DeterministicEmailProvider], object] | None = None,
        discard_session: Callable[[DeterministicEmailProvider], object] | None = None,
    ):
        self.provider = provider
        self._readback_provider_factory = readback_provider_factory
        # Called with the connection an action finished on, instead of closing
        # it, so the next action on the account can write through it. That is
        # the write connection when the server's own reply was enough, and the
        # read-back connection when a read-back was needed.
        self._hand_over_session = hand_over_session
        # Called instead of closing a connection that will not be reused
        # (discarded write session before a read-back, a failed read-back
        # session, a write session that wasn't worth keeping). Defaults to
        # today's plain close; a caller pairing this with a connector's
        # checkout()/checkin() passes both this and hand_over_session so
        # every checkout is matched by exactly one checkin.
        self._discard_session = discard_session

    def _release(self, provider: DeterministicEmailProvider, *, keep: bool) -> None:
        if keep and self._hand_over_session is not None:
            self._hand_over_session(provider)
        elif not keep and self._discard_session is not None:
            self._discard_session(provider)
        else:
            _close_provider(provider)

    def required_important_signals(self, folder: str) -> frozenset[str]:
        """Read the mailbox contract, releasing the checked-out session."""
        try:
            required = self.provider.required_important_signals(folder)
        except Exception:
            self._release(self.provider, keep=False)
            raise
        self._release(self.provider, keep=True)
        return required

    def execute(self, action: StoredEmailAction) -> ProviderActionResult:
        operation = _provider_operation(action.action_type)
        if action.action_type is EmailAction.LABEL and action.parameters.get("remove_gmail_important") is True:
            operation = "REMOVE GMAIL IMPORTANT"
        readback_provider: DeterministicEmailProvider | None = None
        provider_closed = False
        keep_readback_session = False
        keep_write_session = False
        reads_uncertain_state = (
            isinstance(self.provider, ImapDeterministicProvider)
            and action.action_type not in {EmailAction.MOVE, EmailAction.TRASH}
        )
        try:
            destination = self._resolve_destination(action)
            try:
                current = self.provider.read_state(
                    action.locator,
                    action_type=action.action_type,
                )
            except ImapMessageLookupAmbiguous as exc:
                # A prior MOVE may have invalidated the persisted source UID.
                # If a global Message-ID search then finds copies in multiple
                # folders, only an exact read in the resolved destination can
                # prove that this action already took effect.
                if destination is None:
                    return self._failed(action, "READ", "provider_read_failed", exc)
                try:
                    target_matches = self.provider.find_states(
                        action.locator,
                        action_type=action.action_type,
                        folders={destination},
                    )
                except Exception as read_exc:
                    return self._failed(
                        action, "READ", "provider_read_failed", read_exc
                    )
                if len(target_matches) != 1:
                    return self._failed(action, "READ", "provider_read_failed", exc)
                current = target_matches[0]
                if not current.satisfies(
                    action.action_type,
                    action.parameters,
                    destination_folder=destination,
                ):
                    return self._failed(action, "READ", "provider_read_failed", exc)
            except ImapMessageUnavailable as exc:
                if _message_unavailable_satisfies_action(action, exc):
                    return ProviderActionResult(
                        status="done",
                        provider_operation="readback_noop",
                        provider_target=action.locator.stable_message_identity,
                        provider_result_id=_message_unavailable_revision(action),
                    )
                if _message_is_gone(exc):
                    # The message left the account, so this action can never be
                    # applied and the requested state cannot be reached. It is
                    # not a failure after a complete missing-message readback.
                    return ProviderActionResult(
                        status="skipped",
                        provider_operation="readback_missing",
                        provider_target=action.locator.stable_message_identity,
                        provider_result_id=_message_unavailable_revision(action),
                    )
                return self._failed(action, "READ", "provider_read_failed", exc)
            except Exception as exc:
                return self._failed(action, "READ", "provider_read_failed", exc)
            if current.satisfies(
                action.action_type,
                action.parameters,
                destination_folder=destination,
            ):
                return ProviderActionResult(
                    status="done",
                    provider_operation="readback_noop",
                    provider_target=action.locator.stable_message_identity,
                    provider_result_id=current.revision,
                    updated_locator=_changed_locator(action.locator, current.locator),
                )
            current_locator = current.locator or action.locator
            try:
                applied_locator = self.provider.apply(
                    current_locator,
                    action.action_type,
                    action.parameters,
                    observed_state=current,
                )
            except Exception as exc:
                if (
                    action.action_type in {EmailAction.MOVE, EmailAction.TRASH, EmailAction.ARCHIVE}
                    and isinstance(self.provider, ImapDeterministicProvider)
                    and self.provider.move_mode == "move"
                    and isinstance(exc, (ImapMoveRejected, ImapMoveOutcomeUnknown))
                ):
                    self._release(self.provider, keep=False)
                    provider_closed = True
                    if action.locator.rfc_message_id is not None and self._readback_provider_factory is not None:
                        verified = self._reconcile_interrupted_move(action, rejected=isinstance(exc, ImapMoveRejected))
                        if verified is not None:
                            return verified
                if reads_uncertain_state and isinstance(exc, (ImapStateWriteOutcomeUnknown, ImapMoveOutcomeUnknown)):
                    error_type = type(exc.__cause__ or exc).__name__
                    return unresolved_mail_state(
                        action, f"provider_apply_failed:{error_type}", retryable=True,
                    )
                return self._failed(action, operation, "provider_apply_failed", exc)
            if self._server_reply_is_enough(action, applied_locator):
                # The server accepted the command, and for a move it told us
                # where the message went. That reply is the result: reading it
                # back on a new connection would cost a login to learn nothing.
                keep_write_session = True
                return ProviderActionResult(
                    status="done",
                    provider_operation=operation,
                    provider_target=action.locator.stable_message_identity,
                    provider_result_id=_server_reply_result_id(action, applied_locator),
                    updated_locator=_changed_locator(action.locator, applied_locator),
                )
            readback_locator = applied_locator or current_locator
            try:
                if self._readback_provider_factory is not None:
                    self._release(self.provider, keep=False)
                    provider_closed = True
                    readback_provider = self._readback_provider_factory()
                verification_provider = readback_provider or self.provider
                verified = verification_provider.read_state(
                    readback_locator,
                    action_type=action.action_type,
                )
            except Exception as exc:
                if reads_uncertain_state:
                    return unresolved_mail_state(
                        action, f"provider_readback_failed:{type(exc).__name__}", retryable=True,
                    )
                return self._failed(
                    action,
                    operation,
                    "provider_readback_failed",
                    exc,
                )
            if verified.satisfies(
                action.action_type,
                action.parameters,
                destination_folder=destination,
            ):
                keep_readback_session = readback_provider is not None
                return ProviderActionResult(
                    status="done",
                    provider_operation=operation,
                    provider_target=action.locator.stable_message_identity,
                    provider_result_id=verified.revision,
                    updated_locator=_changed_locator(action.locator, verified.locator),
                )
            if reads_uncertain_state:
                return unresolved_mail_state(action, "provider_readback_mismatch")
            return ProviderActionResult(
                status="failed",
                provider_operation=operation,
                provider_target=action.locator.stable_message_identity,
                provider_result_id=verified.revision,
                error="provider_readback_mismatch",
            )
        except Exception as exc:
            return self._failed(
                action,
                "RESOLVE FOLDER",
                "provider_destination_failed",
                exc,
            )
        finally:
            if readback_provider is not None:
                self._release(readback_provider, keep=keep_readback_session)
            if not provider_closed:
                self._release(self.provider, keep=keep_write_session)

    def reconcile_interrupted_move(self, action: StoredEmailAction) -> ProviderActionResult:
        """Read a move interrupted by a prior worker without reaching dispatch."""
        try:
            result = self._move_readback_result(self.provider, action, rejected=False)
            return result or self._failed(
                action, _provider_operation(action.action_type), "provider_apply_failed",
                ImapMoveOutcomeUnknown("prior worker did not record the MOVE result"),
            )
        finally:
            self._release(self.provider, keep=False)

    def reconcile_interrupted_state(self, action: StoredEmailAction) -> ProviderActionResult:
        """Read the original message's current state without replaying an uncertain action."""
        try:
            if not isinstance(self.provider, ImapDeterministicProvider):
                return unresolved_mail_state(action, "provider_state_readback_unsupported")
            if action.locator.rfc_message_id is None:
                return unresolved_mail_state(action, "provider_state_identity_unavailable")
            if action.action_type is EmailAction.ARCHIVE:
                return self._move_readback_result(
                    self.provider, action, rejected=False, propagate_read_error=True,
                ) or unresolved_mail_state(action, "provider_archive_not_confirmed")
            state = self.provider.read_state_at(action.locator, action_type=action.action_type)
            if state is None or not state.satisfies(action.action_type, action.parameters):
                return unresolved_mail_state(action, "provider_state_not_confirmed")
            return ProviderActionResult(
                status="done", provider_operation="reconciled_state_readback",
                provider_target=action.locator.stable_message_identity,
                provider_result_id=state.revision, retryable=False,
            )
        except (OSError, imaplib.IMAP4.abort) as exc:
            return unresolved_mail_state(
                action, f"provider_state_readback_failed:{type(exc).__name__}", retryable=True,
            )
        except ImapProviderError as exc:
            return unresolved_mail_state(action, f"provider_state_readback_failed:{type(exc).__name__}")
        finally:
            self._release(self.provider, keep=False)

    def _reconcile_interrupted_move(
        self, action: StoredEmailAction, *, rejected: bool,
    ) -> ProviderActionResult | None:
        factory = self._readback_provider_factory
        assert factory is not None
        provider = None
        try:
            provider = factory()
            return self._move_readback_result(provider, action, rejected=rejected)
        except Exception:
            return None
        finally:
            if provider is not None:
                self._release(provider, keep=False)

    @staticmethod
    def _move_readback_result(
        provider: DeterministicEmailProvider, action: StoredEmailAction, *, rejected: bool,
        propagate_read_error: bool = False,
    ) -> ProviderActionResult | None:
        from app.email_action_reconcile import (
            IN_SOURCE, RECONCILED_OPERATION, RECONCILED_RESULT_PREFIX, VERIFIED, inspect_interrupted_move,
        )

        if (
            not isinstance(provider, ImapDeterministicProvider)
            or (provider.move_mode != "move" and action.action_type is not EmailAction.ARCHIVE)
            or action.locator.rfc_message_id is None
        ):
            return None
        try:
            finding = inspect_interrupted_move(provider, action)
        except Exception:
            if propagate_read_error:
                raise
            # The original failure remains authoritative if readback is incomplete.
            return None
        if finding.state is None:
            return None
        evidence = "uncertain"
        if finding.outcome == VERIFIED:
            evidence = "verified"
        elif rejected and finding.outcome == IN_SOURCE:
            evidence = "confirmed_no_effect"
        decision = external_effect_recovery(evidence)
        if decision.action is RecoveryAction.RECORD_EFFECT:
            return ProviderActionResult(
                status="done",
                provider_operation=RECONCILED_OPERATION,
                provider_target=action.locator.stable_message_identity,
                provider_result_id=RECONCILED_RESULT_PREFIX + finding.state.revision,
                updated_locator=_changed_locator(action.locator, finding.state.locator),
            )
        if decision.action is RecoveryAction.RESUME_ACTION:
            return ProviderActionResult(
                status="failed",
                provider_operation=RECONCILED_OPERATION,
                provider_target=action.locator.stable_message_identity,
                provider_result_id="reconciled-no-effect:" + finding.state.revision,
                error="provider_move_confirmed_no_effect",
                retryable=True,
            )
        return None

    @staticmethod
    def _server_reply_is_enough(
        action: StoredEmailAction, applied_locator: StoredEmailLocator | None
    ) -> bool:
        """Say whether the server's answer already settles this action.

        A change to the message's own flags is settled by the server accepting
        the STORE. A move is settled when the server also said where the message
        now is (COPYUID); without that, the new location has to be looked up.
        """

        if action.action_type is EmailAction.LABEL:
            return action.parameters.get("remove_gmail_important") is not True
        if action.action_type in {EmailAction.MARK_READ, EmailAction.FLAG_IMPORTANT}:
            return True
        return applied_locator is not None

    def _resolve_destination(self, action: StoredEmailAction) -> str | None:
        if action.action_type not in {
            EmailAction.ARCHIVE,
            EmailAction.MOVE,
            EmailAction.TRASH,
        }:
            return None
        resolver = getattr(self.provider, "resolve_destination", None)
        if not callable(resolver):
            return None
        return str(resolver(action.locator, action.action_type, action.parameters))

    @staticmethod
    def _failed(
        action: StoredEmailAction,
        operation: str,
        prefix: str,
        exc: Exception,
    ) -> ProviderActionResult:
        error_type = type(exc).__name__
        if isinstance(exc, (ImapMoveRejected, ImapMoveOutcomeUnknown)):
            operation = "move_readback_unresolved"
        if isinstance(exc, ImapMoveOutcomeUnknown) and exc.__cause__ is not None:
            error_type = type(exc.__cause__).__name__
        if isinstance(exc, ImapMessageUnavailable):
            error_type = _message_unavailable_error(exc)
        return ProviderActionResult(
            status="failed",
            provider_operation=operation,
            provider_target=action.locator.stable_message_identity,
            provider_result_id="",
            error=f"{prefix}:{error_type}",
            retryable=not isinstance(
                exc,
                (ImapPermanentProviderError, ImapMessageLookupAmbiguous, ImapMoveRejected, ImapMoveOutcomeUnknown),
            ),
        )


def _server_reply_result_id(
    action: StoredEmailAction, applied_locator: StoredEmailLocator | None
) -> str:
    """A non-empty, checkable token for a result the server itself reported."""

    if applied_locator is not None:
        return (
            f"server-reply:{applied_locator.folder}:"
            f"{applied_locator.uidvalidity}:{applied_locator.uid}"
        )
    return f"server-reply:{action.action_type.value}:{action.locator.uid}"


def _changed_locator(
    original: StoredEmailLocator,
    observed: StoredEmailLocator | None,
) -> StoredEmailLocator | None:
    if observed is None:
        return None
    coordinates = ("folder", "uidvalidity", "uid")
    if all(getattr(original, field) == getattr(observed, field) for field in coordinates):
        return None
    return observed


def _message_is_gone(exc: ImapMessageUnavailable) -> bool:
    """A missing message is absent; an ambiguous one is a real anomaly."""

    return "missing" in str(exc).casefold()


def _message_unavailable_error(exc: ImapMessageUnavailable) -> str:
    """Preserve the provider distinction behind the local exception type."""

    reason = str(exc).strip()
    lowered = reason.casefold()
    if "ambiguous" in lowered:
        code = "imap.uid_lookup_ambiguous"
    elif "missing" in lowered:
        code = "imap.uid_lookup_missing"
    elif "uidvalidity changed" in lowered:
        code = "imap.uidvalidity_changed"
    else:
        code = "imap.message_unavailable"
    return f"{code}:{reason}" if reason else code


def _message_unavailable_satisfies_action(
    action: StoredEmailAction,
    exc: ImapMessageUnavailable,
) -> bool:
    """A gone message already satisfies trash-style cleanup."""

    return action.action_type is EmailAction.TRASH and _message_is_gone(exc)


def _message_unavailable_revision(action: StoredEmailAction) -> str:
    digest = sha256(
        f"message-unavailable\n{action.locator.stable_message_identity}".encode()
    ).hexdigest()[:32]
    return f"message-unavailable:{digest}"


def _close_provider(provider: object) -> None:
    close = getattr(provider, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


class ImapProviderError(RuntimeError):
    """A sanitized IMAP provider failure."""


class ImapPermanentProviderError(ImapProviderError):
    """An IMAP contract failure that cannot succeed unchanged on retry."""


class ImapMoveRejected(ImapProviderError):
    """The server supplied a negative terminal reply to UID MOVE."""


class ImapMoveOutcomeUnknown(ImapProviderError):
    """UID MOVE was attempted and its terminal reply could not be verified."""


class ImapStateWriteOutcomeUnknown(ImapProviderError):
    """A state-changing command was issued but its response was lost."""


class ImapMoveUnsupported(ImapPermanentProviderError):
    """The server does not advertise atomic UID MOVE."""


class ImapDestinationUnavailable(ImapPermanentProviderError):
    """A configured or special-use destination is missing or ambiguous."""


class ImapReadbackUnsupported(ImapPermanentProviderError):
    """A move cannot produce a stable locator suitable for readback."""


class ImapKeywordUnsupported(ImapPermanentProviderError):
    """A configured label is not a safe IMAP keyword atom."""


class ImapPermanentFlagsUnsupported(ImapPermanentProviderError):
    """The selected mailbox cannot persist the requested flag."""


class ImapMessageUnavailable(ImapProviderError):
    """The stable message could not be located uniquely."""


class ImapMessageLookupAmbiguous(ImapMessageUnavailable):
    """The stable message lookup matched multiple messages."""


_UID_RESPONSE = re.compile(rb"\bUID\s+(?P<uid>[1-9][0-9]*)\b")
_COPYUID_RESPONSE = re.compile(
    rb"^(?P<uidvalidity>[1-9][0-9]*)\s+"
    rb"(?P<source>\S+)\s+(?P<destination>\S+)$"
)
_PERMANENTFLAGS_RESPONSE = re.compile(rb"^\((?P<flags>[^()]*)\)$")


@dataclass(frozen=True)
class _PermanentFlagsState:
    advertised: bool
    flags: frozenset[str]


class ImapDeterministicProvider:
    """One-session IMAP implementation for recoverable deterministic actions."""

    def __init__(
        self,
        session: Any,
        *,
        account_id: str,
        capabilities: frozenset[str] | None = None,
        move_mode: Literal["move", "copy_as_move"] = "move",
    ):
        account_id = account_id.strip()
        if not account_id:
            raise ValueError("account_id must be non-empty")
        self.session = session
        self.account_id = account_id
        if move_mode not in {"move", "copy_as_move"}:
            raise ValueError("unsupported IMAP move mode")
        self.move_mode = move_mode
        self._authenticated_capabilities = capabilities
        self._mailbox_cache: tuple[ParsedImapFolder, ...] | None = None
        self._moved_locators: dict[str, StoredEmailLocator] = {}
        self._closed = False

    @classmethod
    def connect(
        cls,
        host: str,
        username: str,
        password: str,
        *,
        port: int = 993,
        timeout: float | None = 20.0,
        account_id: str,
        move_mode: Literal["move", "copy_as_move"] = "move",
    ) -> "ImapDeterministicProvider":
        session = DeadlineIMAP4SSL(
            host,
            port,
            ssl_context=ssl.create_default_context(),
            timeout=timeout,
            command_timeout=IMAP_COMMAND_TIMEOUT_SECONDS,
        )
        try:
            status, login_data = session.login(username, password)
            _require_ok(status, "IMAP login failed", login_data)
            status, data = session.capability()
            _require_ok(status, "IMAP capability refresh failed", data)
            capabilities = _capability_tokens(data)
        except Exception:
            _logout_or_shutdown(session)
            raise
        return cls(
            session,
            account_id=account_id,
            capabilities=capabilities,
            move_mode=move_mode,
        )

    def resolve_destination(
        self,
        locator: StoredEmailLocator,
        action_type: EmailAction,
        parameters: Mapping[str, object],
    ) -> str:
        self._validate_locator(locator)
        capabilities = self._capabilities()
        if "MOVE" not in capabilities and self.move_mode != "copy_as_move":
            raise ImapMoveUnsupported("IMAP UID MOVE is unavailable")
        if locator.rfc_message_id is None and "UIDPLUS" not in capabilities:
            raise ImapReadbackUnsupported("move locator readback is unavailable")
        return self.destination_folder(action_type, parameters)

    def destination_folder(
        self,
        action_type: EmailAction,
        parameters: Mapping[str, object],
    ) -> str:
        """Name the one folder an archive, move or trash lands in (LIST only)."""

        mailboxes = self._mailboxes()
        if action_type is EmailAction.MOVE:
            target = str(parameters["target_folder"]).strip()
            matches = [mailbox.name for mailbox in mailboxes if mailbox.name == target]
        else:
            special_use = (
                ("\\ARCHIVE", "\\ALL")
                if action_type is EmailAction.ARCHIVE
                else ("\\TRASH",)
            )
            matches = []
            for flag in special_use:
                matches = [
                    mailbox.name
                    for mailbox in mailboxes
                    if flag in {item.upper() for item in mailbox.flags}
                ]
                if matches:
                    break
        if len(matches) != 1:
            raise ImapDestinationUnavailable("IMAP destination is unavailable")
        return matches[0]

    def list_folders(self) -> tuple[ProviderFolder, ...]:
        return tuple(mailbox.provider_folder() for mailbox in self._mailboxes())

    def create_folder_exact(self, name: str) -> None:
        try:
            status, data = self.session.create(_imap_mailbox_argument(name))
            _require_ok(status, "IMAP folder creation failed", data)
        finally:
            self._mailbox_cache = None

    def read_state(
        self,
        locator: StoredEmailLocator,
        *,
        action_type: EmailAction,
    ) -> ProviderMessageState:
        self._validate_locator(locator)
        candidates = [self._moved_locators.get(locator.stable_message_identity), locator]
        seen: set[tuple[str, int, int]] = set()
        for candidate in candidates:
            if candidate is None:
                continue
            key = (candidate.folder, candidate.uidvalidity, candidate.uid)
            if key in seen:
                continue
            seen.add(key)
            state = self._read_exact(
                candidate,
                expected_message_id=locator.rfc_message_id,
                action_type=action_type,
            )
            if state is not None:
                return state
        if locator.rfc_message_id is None:
            raise ImapReadbackUnsupported("stable Message-ID readback is unavailable")
        matches = self.find_states(locator, action_type=action_type)
        if not matches:
            raise ImapMessageUnavailable("message lookup was missing")
        if len(matches) > 1:
            raise ImapMessageLookupAmbiguous("message lookup was ambiguous")
        return matches[0]

    def find_states(
        self,
        locator: StoredEmailLocator,
        *,
        action_type: EmailAction,
        folders: Collection[str] | None = None,
    ) -> list[ProviderMessageState]:
        """Every placement of the message with this Message-ID (read-only).

        Only EXAMINE, UID SEARCH and UID FETCH of the headers are issued.
        `folders` narrows the search to those mailbox names.
        """

        self._validate_locator(locator)
        if locator.rfc_message_id is None:
            raise ImapReadbackUnsupported("stable Message-ID readback is unavailable")
        matches: list[ProviderMessageState] = []
        for mailbox in self._mailboxes():
            if folders is not None and mailbox.name not in folders:
                continue
            _uidvalidity = self._select(mailbox.name, readonly=True)
            status, data = self.session.uid(
                "SEARCH",
                None,
                "HEADER",
                "Message-ID",
                locator.rfc_message_id,
            )
            _require_ok(status, "IMAP Message-ID search failed", data)
            for uid in _search_uids(data):
                state = self._read_exact(
                    StoredEmailLocator(
                        account_id=locator.account_id,
                        folder=mailbox.name,
                        uidvalidity=_uidvalidity,
                        uid=uid,
                        rfc_message_id=locator.rfc_message_id,
                        thread_id=locator.thread_id,
                        stable_message_identity=locator.stable_message_identity,
                    ),
                    expected_message_id=locator.rfc_message_id,
                    action_type=action_type,
                )
                if state is not None:
                    matches.append(state)
        return matches

    def read_state_at(
        self,
        locator: StoredEmailLocator,
        *,
        action_type: EmailAction,
    ) -> ProviderMessageState | None:
        """The message at exactly these coordinates, or None (read-only)."""

        self._validate_locator(locator)
        self._mailboxes()
        return self._read_exact(
            locator,
            expected_message_id=locator.rfc_message_id,
            action_type=action_type,
        )

    def apply(
        self,
        locator: StoredEmailLocator,
        action_type: EmailAction,
        parameters: Mapping[str, object],
        *,
        observed_state: ProviderMessageState,
    ) -> StoredEmailLocator | None:
        self._validate_locator(locator)
        if action_type is EmailAction.LABEL:
            if parameters.get("remove_gmail_important") is True:
                if observed_state.gmail_important is None:
                    raise ImapKeywordUnsupported("Gmail importance label is unavailable")
                uidvalidity = self._select(locator.folder, readonly=False)
                if uidvalidity != locator.uidvalidity:
                    raise ImapMessageUnavailable("message UIDVALIDITY changed before store")
                self._write_uid_store(
                    locator, "-X-GM-LABELS", r'("\\Important")',
                    failure_message="IMAP Gmail importance removal failed",
                )
                return None
            labels = tuple(str(label) for label in parameters["labels"])
            if any(not _is_imap_keyword(label) for label in labels):
                raise ImapKeywordUnsupported("label is not an IMAP keyword atom")
            self._uid_store(locator, labels, wildcard_permits=True)
            return None
        if action_type is EmailAction.MARK_READ:
            self._uid_store(locator, ("\\Seen",), wildcard_permits=False)
            return None
        if action_type is EmailAction.FLAG_IMPORTANT:
            missing_flags = (
                observed_state.required_important_signal_names
                - observed_state.important_signal_names
            )
            self._uid_store(
                locator,
                tuple(
                    flag
                    for flag in ("\\Flagged", "$Important")
                    if flag in missing_flags
                ),
                wildcard_permits=False,
                allow_absent_standard_flagged=True,
            )
            return None
        if action_type not in {
            EmailAction.ARCHIVE,
            EmailAction.MOVE,
            EmailAction.TRASH,
        }:
            raise ValueError(f"unsupported deterministic email action: {action_type.value}")
        destination = self.resolve_destination(locator, action_type, parameters)
        selected_uidvalidity = self._select(locator.folder, readonly=False)
        if selected_uidvalidity != locator.uidvalidity:
            raise ImapMessageUnavailable("message UIDVALIDITY changed before move")
        command = "MOVE" if "MOVE" in self._capabilities() else "COPY"
        destination_argument = _imap_mailbox_argument(destination)
        try:
            status, data = self.session.uid(command, str(locator.uid), destination_argument)
        except (OSError, imaplib.IMAP4.error) as exc:
            if command == "MOVE":
                raise ImapMoveOutcomeUnknown("IMAP UID MOVE response is unavailable") from exc
            if action_type is EmailAction.ARCHIVE:
                raise ImapStateWriteOutcomeUnknown("IMAP archive response is unavailable") from exc
            raise
        if command == "MOVE" and str(status).upper() in {"NO", "BAD"}:
            raise ImapMoveRejected(_imap_response_text(data) or "IMAP UID MOVE was rejected")
        try:
            _require_ok(status, f"IMAP UID {command} failed", data)
            copied = _copyuid(self.session.response("COPYUID"), source_uid=locator.uid)
        except (ImapProviderError, OSError, imaplib.IMAP4.error) as exc:
            if command == "MOVE":
                raise ImapMoveOutcomeUnknown("IMAP UID MOVE result is not confirmed") from exc
            raise
        if copied is not None:
            destination_uidvalidity, destination_uid = copied
            moved_locator = StoredEmailLocator(
                account_id=locator.account_id,
                folder=destination,
                uidvalidity=destination_uidvalidity,
                uid=destination_uid,
                rfc_message_id=locator.rfc_message_id,
                thread_id=locator.thread_id,
                stable_message_identity=locator.stable_message_identity,
            )
            self._moved_locators[locator.stable_message_identity] = moved_locator
            return moved_locator
        elif locator.rfc_message_id is None:
            raise ImapReadbackUnsupported("UID MOVE omitted stable locator readback")
        return None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        _logout_or_shutdown(self.session)

    def set_important_signal(
        self,
        locator: StoredEmailLocator,
        signal: Literal["\\Flagged", "$Important"],
        *,
        present: bool,
    ) -> frozenset[str]:
        """Set or clear one Star/Flag keyword and return the signals now on it.

        This is the owner's own click in the console, not an authorized
        ActionPlan step, so it writes exactly one keyword and reads it back.
        """

        self._validate_locator(locator)
        if signal not in ("\\Flagged", "$Important"):
            raise ValueError("unsupported important signal")
        self._uid_store(
            locator,
            (signal,),
            wildcard_permits=False,
            allow_absent_standard_flagged=True,
            remove=not present,
        )
        state = self.read_state(locator, action_type=EmailAction.MARK_READ)
        return state.important_signal_names

    def mark_read(self, locator: StoredEmailLocator) -> None:
        """Set \\Seen on one message because the owner opened it in the console.

        The owner's own action, like a Star click; the server's OK is the result.
        """

        self._validate_locator(locator)
        self._uid_store(locator, ("\\Seen",), wildcard_permits=False)

    def _uid_store(
        self,
        locator: StoredEmailLocator,
        flags: tuple[str, ...],
        *,
        wildcard_permits: bool,
        allow_absent_standard_flagged: bool = False,
        remove: bool = False,
    ) -> None:
        selected_uidvalidity = self._select(locator.folder, readonly=False)
        if selected_uidvalidity != locator.uidvalidity:
            raise ImapMessageUnavailable("message UIDVALIDITY changed before store")
        permanent_flags = self._permanent_flags()
        if permanent_flags.advertised:
            normalized = {flag.casefold() for flag in permanent_flags.flags}
        elif allow_absent_standard_flagged and all(
            flag.casefold() == "\\flagged" for flag in flags
        ):
            normalized = {"\\flagged"}
        else:
            raise ImapPermanentFlagsUnsupported(
                "IMAP PERMANENTFLAGS is unavailable"
            )
        wildcard = "\\*".casefold() in normalized
        if any(
            flag.casefold() not in normalized and not (wildcard_permits and wildcard)
            for flag in flags
        ):
            raise ImapPermanentFlagsUnsupported(
                "IMAP mailbox does not persist the requested flag"
            )
        self._write_uid_store(
            locator,
            "-FLAGS.SILENT" if remove else "+FLAGS.SILENT",
            "(" + " ".join(flags) + ")",
            failure_message="IMAP UID STORE failed",
        )

    def _write_uid_store(
        self, locator: StoredEmailLocator, mode: str, flags: str, *, failure_message: str,
    ) -> None:
        try:
            status, data = self.session.uid("STORE", str(locator.uid), mode, flags)
        except (OSError, imaplib.IMAP4.error) as exc:
            raise ImapStateWriteOutcomeUnknown(failure_message) from exc
        _require_ok(status, failure_message, data)

    def required_important_signals(self, folder: str) -> frozenset[str]:
        self._select(folder, readonly=True)
        return _required_important_signals(self._permanent_flags())

    def _permanent_flags(self) -> _PermanentFlagsState:
        response = self.session.response("PERMANENTFLAGS")
        if response is None:
            return _PermanentFlagsState(False, frozenset())
        if not isinstance(response, tuple) or len(response) != 2:
            raise ImapPermanentFlagsUnsupported("invalid IMAP PERMANENTFLAGS")
        code, values = response
        normalized_code = str(code).upper() if code is not None else None
        if values is None and code is None:
            return _PermanentFlagsState(False, frozenset())
        if (
            normalized_code in {None, "PERMANENTFLAGS"}
            and isinstance(values, (list, tuple))
            and tuple(values) == (None,)
        ):
            return _PermanentFlagsState(False, frozenset())
        if (
            normalized_code != "PERMANENTFLAGS"
            or not isinstance(values, (list, tuple))
        ):
            raise ImapPermanentFlagsUnsupported("invalid IMAP PERMANENTFLAGS")
        raw_values = tuple(value for value in values if value is not None)
        if len(raw_values) != 1:
            raise ImapPermanentFlagsUnsupported("invalid IMAP PERMANENTFLAGS")
        raw = raw_values[0]
        if not isinstance(raw, bytes):
            raise ImapPermanentFlagsUnsupported("invalid IMAP PERMANENTFLAGS")
        match = _PERMANENTFLAGS_RESPONSE.fullmatch(raw.strip())
        if match is None:
            raise ImapPermanentFlagsUnsupported("invalid IMAP PERMANENTFLAGS")
        try:
            flags = frozenset(parse_imap_flag_list(match.group("flags")))
        except ImapFetchFlagsError as exc:
            raise ImapPermanentFlagsUnsupported(
                "invalid IMAP PERMANENTFLAGS"
            ) from exc
        return _PermanentFlagsState(True, flags)

    def _read_exact(
        self,
        locator: StoredEmailLocator,
        *,
        expected_message_id: str | None,
        action_type: EmailAction,
    ) -> ProviderMessageState | None:
        try:
            uidvalidity = self._select(locator.folder, readonly=True)
        except ImapProviderError:
            return None
        if uidvalidity != locator.uidvalidity:
            return None
        status, data = self.session.uid(
            "FETCH",
            str(locator.uid),
            "(UID FLAGS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])",
        )
        _require_ok(status, "IMAP UID FETCH failed", data)
        response = _response_bytes(data)
        uid_match = _UID_RESPONSE.search(response)
        if uid_match is None or int(uid_match.group("uid")) != locator.uid:
            return None
        observed_message_id = _fetch_message_id(data)
        if expected_message_id is not None and observed_message_id != expected_message_id:
            return None
        try:
            raw_flags = parse_imap_fetch_flags(data)
        except ImapFetchFlagsError as exc:
            raise ImapProviderError("invalid IMAP FETCH FLAGS metadata") from exc
        labels = frozenset(
            flag
            for flag in raw_flags
            if not flag.startswith("\\")
        )
        normalized_raw_flags = {flag.casefold() for flag in raw_flags}
        important_signal_names = frozenset(
            canonical
            for normalized, canonical in (
                ("\\flagged", "\\Flagged"),
                ("$important", "$Important"),
            )
            if normalized in normalized_raw_flags
        )
        required_important_signal_names: set[str] = set()
        if action_type is EmailAction.FLAG_IMPORTANT:
            required_important_signal_names.update(
                _required_important_signals(self._permanent_flags())
            )
        gmail_important = None
        if action_type is EmailAction.LABEL and GMAIL_IMAP_CAPABILITY in self._capabilities():
            status, data = self.session.uid("FETCH", str(locator.uid), "(UID X-GM-LABELS)")
            _require_ok(status, "IMAP Gmail label fetch failed", data)
            gmail_important = gmail_important_label(data, locator.uid)
        mailbox_flags = self._cached_mailbox_flags(locator.folder)
        observed_locator = StoredEmailLocator(
            account_id=locator.account_id,
            folder=locator.folder,
            uidvalidity=locator.uidvalidity,
            uid=locator.uid,
            rfc_message_id=observed_message_id or locator.rfc_message_id,
            thread_id=locator.thread_id,
            stable_message_identity=locator.stable_message_identity,
        )
        revision_payload = "\x00".join(
            (
                locator.account_id,
                locator.folder,
                str(locator.uidvalidity),
                str(locator.uid),
                *sorted(raw_flags),
                *(() if gmail_important is None else (f"gmail-important:{gmail_important}",)),
            )
        )
        return ProviderMessageState(
            revision="imap:" + sha256(revision_payload.encode("utf-8")).hexdigest(),
            labels=labels,
            is_read="\\seen" in normalized_raw_flags,
            archived=bool({"\\ARCHIVE", "\\ALL"} & mailbox_flags),
            folder=locator.folder,
            trashed="\\TRASH" in mailbox_flags,
            important_signal_names=important_signal_names,
            required_important_signal_names=frozenset(
                required_important_signal_names
            ),
            locator=observed_locator,
            gmail_important=gmail_important,
        )

    def _select(self, mailbox: str, *, readonly: bool) -> int:
        status, data = self.session.select(
            _imap_mailbox_argument(mailbox),
            readonly=readonly,
        )
        _require_ok(status, "IMAP mailbox select failed", data)
        response = self.session.response("UIDVALIDITY")
        values = response[1] if isinstance(response, tuple) and len(response) > 1 else ()
        raw = next((value for value in values or () if value), None)
        try:
            uidvalidity = int(raw)
        except (TypeError, ValueError) as exc:
            raise ImapReadbackUnsupported("IMAP UIDVALIDITY is unavailable") from exc
        if uidvalidity <= 0:
            raise ImapReadbackUnsupported("IMAP UIDVALIDITY is invalid")
        return uidvalidity

    def _capabilities(self) -> frozenset[str]:
        if self._authenticated_capabilities is not None:
            return self._authenticated_capabilities
        raw = getattr(self.session, "capabilities", ())
        return frozenset(
            (item.decode("ascii") if isinstance(item, bytes) else str(item)).upper()
            for item in raw
        )

    def _mailboxes(self) -> tuple[ParsedImapFolder, ...]:
        if self._mailbox_cache is not None:
            return self._mailbox_cache
        status, data = self.session.list()
        _require_ok(status, "IMAP folder discovery failed", data)
        try:
            mailboxes = parse_imap_list_response(data)
        except ImapFolderListError as exc:
            raise ImapDestinationUnavailable("invalid IMAP folder list") from exc
        selectable = tuple(mailbox for mailbox in mailboxes if mailbox.selectable)
        names = [mailbox.name for mailbox in selectable]
        if not selectable or len(names) != len(set(names)):
            raise ImapDestinationUnavailable("IMAP folder list is ambiguous")
        self._mailbox_cache = selectable
        return selectable

    def _cached_mailbox_flags(self, folder: str) -> frozenset[str]:
        if self._mailbox_cache is None:
            return frozenset()
        for mailbox in self._mailbox_cache:
            if mailbox.name == folder:
                return frozenset(flag.upper() for flag in mailbox.flags)
        return frozenset()

    def _validate_locator(self, locator: StoredEmailLocator) -> None:
        if locator.account_id != self.account_id:
            raise ImapPermanentProviderError("IMAP account locator mismatch")


def _parse_mailbox(raw: object) -> ParsedImapFolder:
    try:
        parsed = parse_imap_list_response((raw,))
    except ImapFolderListError as exc:
        raise ImapDestinationUnavailable("malformed IMAP folder response") from exc
    if len(parsed) != 1:
        raise ImapDestinationUnavailable("malformed IMAP folder response")
    return parsed[0]


def _response_bytes(data: object) -> bytes:
    parts: list[bytes] = []
    for item in data or ():
        if isinstance(item, bytes):
            parts.append(item)
        elif isinstance(item, tuple):
            parts.extend(part for part in item if isinstance(part, bytes))
    return b" ".join(parts)


def _capability_tokens(data: object) -> frozenset[str]:
    raw = _response_bytes(data).strip()
    try:
        capabilities = frozenset(item.decode("ascii").upper() for item in raw.split())
    except UnicodeDecodeError as exc:
        raise ImapProviderError("invalid IMAP capability response") from exc
    if not capabilities:
        raise ImapProviderError("empty IMAP capability response")
    return capabilities


def _fetch_message_id(data: object) -> str | None:
    payloads = [
        item[1]
        for item in data or ()
        if isinstance(item, tuple)
        and len(item) > 1
        and isinstance(item[1], bytes)
        and item[1]
    ]
    if not payloads:
        return None
    parsed = email.message_from_bytes(b"\r\n".join(payloads), policy=email.policy.default)
    return EmailProviderLocator.normalize_rfc_message_id(
        str(parsed.get("Message-ID") or "")
    )


def _search_uids(data: object) -> tuple[int, ...]:
    response = _response_bytes(data).strip()
    if not response:
        return ()
    try:
        values = tuple(int(value) for value in response.split())
    except ValueError as exc:
        raise ImapReadbackUnsupported("invalid IMAP UID search response") from exc
    if any(value <= 0 for value in values):
        raise ImapReadbackUnsupported("invalid IMAP UID search response")
    return values


def _copyuid(response: object, *, source_uid: int) -> tuple[int, int] | None:
    if not isinstance(response, tuple) or len(response) != 2:
        raise ImapReadbackUnsupported("invalid IMAP COPYUID response")
    code, values = response
    raw_values = tuple(value for value in values or () if value is not None)
    if str(code).upper() != "COPYUID":
        raise ImapReadbackUnsupported("invalid IMAP COPYUID response")
    if not raw_values:
        return None
    if len(raw_values) != 1:
        raise ImapReadbackUnsupported("invalid IMAP COPYUID response")
    raw = raw_values[0]
    if not isinstance(raw, bytes):
        raise ImapReadbackUnsupported("invalid IMAP COPYUID response")
    # imaplib matches a response code up to the LAST "]" of the line, so a
    # server that appends its own text or code after it hands the parser
    # "84 7 19] (Success) [THROTTLED". Gmail does exactly that once it starts
    # throttling a mailbox, and every move it had already carried out was then
    # recorded as failed. The code itself ends at the first "]".
    match = _COPYUID_RESPONSE.fullmatch(raw.split(b"]", 1)[0].strip())
    if match is None:
        raise ImapReadbackUnsupported("invalid IMAP COPYUID response")
    parsed_source = _single_uid_set(match.group("source"))
    parsed_destination = _single_uid_set(match.group("destination"))
    if parsed_source != source_uid:
        raise ImapReadbackUnsupported("IMAP COPYUID source mismatch")
    return int(match.group("uidvalidity")), parsed_destination


def _single_uid_set(raw: bytes) -> int:
    """Accept only a UID set whose expansion contains exactly one positive UID."""

    if b"," in raw or b"*" in raw:
        raise ImapReadbackUnsupported("invalid IMAP COPYUID response")
    parts = raw.split(b":")
    if len(parts) not in {1, 2} or any(
        not part or not part.isascii() or not part.isdigit() for part in parts
    ):
        raise ImapReadbackUnsupported("invalid IMAP COPYUID response")
    values = tuple(int(part) for part in parts)
    if any(value <= 0 for value in values) or (
        len(values) == 2 and values[0] != values[1]
    ):
        raise ImapReadbackUnsupported("invalid IMAP COPYUID response")
    return values[0]


def _is_imap_keyword(value: str) -> bool:
    if not value or not value.isascii():
        return False
    atom_specials = frozenset("(){ %*\"\\]")
    return all("!" <= character <= "~" and character not in atom_specials for character in value)


def _imap_mailbox_argument(value: str) -> str:
    try:
        return encode_imap_mailbox_argument(value)
    except ImapMailboxCodecError as exc:
        raise ImapDestinationUnavailable("unsupported IMAP folder name") from exc


def _imap_response_text(data: object) -> str:
    """The server's own response text for a non-OK status, when present.

    imaplib always returns ``(status, data)``; on a NO/BAD status ``data``
    still carries the server's reason line, which every ``_require_ok`` call
    site used to discard by destructuring it away as ``_``.
    """
    if not isinstance(data, (list, tuple)):
        return ""
    parts: list[str] = []
    for item in data:
        if isinstance(item, bytes):
            parts.append(item.decode("utf-8", errors="replace"))
        elif isinstance(item, str):
            parts.append(item)
    return " ".join(part.strip() for part in parts if part.strip())[:200]


def _require_ok(status: object, message: str, data: object = None) -> None:
    if str(status).upper() != "OK":
        detail = _imap_response_text(data)
        raise ImapProviderError(f"{message}: {detail}" if detail else message)


def _logout_or_shutdown(session: Any) -> None:
    try:
        status, _ = session.logout()
    except Exception:
        status = ""
    if str(status).upper() not in {"BYE", "OK"}:
        shutdown = getattr(session, "shutdown", None)
        if callable(shutdown):
            try:
                shutdown()
            except Exception:
                pass

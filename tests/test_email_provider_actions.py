from __future__ import annotations

from importlib import import_module
import imaplib
import ssl
from typing import Mapping

import pytest

from app.email_classifier_contracts import EmailAction
from app.email_provider_folders import FolderRole, ProviderFolder


class StatefulFakeImapProvider:
    def __init__(
        self,
        *,
        labels: set[str] | None = None,
        is_read: bool = False,
        archived: bool = False,
        folder: str = "INBOX",
        trashed: bool = False,
        important: bool = False,
        ignore_write: bool = False,
        timeout_after_write: bool = False,
        fail_reads: set[int] | None = None,
    ) -> None:
        self.labels = set(labels or ())
        self.is_read = is_read
        self.archived = archived
        self.folder = folder
        self.trashed = trashed
        self.important = important
        self.ignore_write = ignore_write
        self.timeout_after_write = timeout_after_write
        self.fail_reads = set(fail_reads or ())
        self.read_count = 0
        self.revision = 0
        self.command_log: list[str] = []

    def read_state(
        self,
        locator: object,
        *,
        action_type: EmailAction,
    ) -> object:
        module = import_module("app.email_provider_actions")
        self.command_log.append("READ")
        self.read_count += 1
        if self.read_count in self.fail_reads:
            raise TimeoutError("provider read timed out")
        return module.ProviderMessageState(
            revision=f"revision-{self.revision}",
            labels=frozenset(self.labels),
            is_read=self.is_read,
            archived=self.archived,
            folder=self.folder,
            trashed=self.trashed,
            important_signal_names=(
                frozenset({"important"}) if self.important else frozenset()
            ),
            required_important_signal_names=frozenset({"important"}),
        )

    def apply(
        self,
        locator: object,
        action_type: EmailAction,
        parameters: object,
        *,
        observed_state: object,
    ) -> None:
        operations = {
            EmailAction.LABEL: "STORE LABELS",
            EmailAction.MARK_READ: "STORE \\Seen",
            EmailAction.ARCHIVE: "MOVE ARCHIVE",
            EmailAction.MOVE: "MOVE",
            EmailAction.TRASH: "MOVE TRASH",
            EmailAction.FLAG_IMPORTANT: "STORE IMPORTANT",
        }
        self.command_log.append(operations[action_type])
        if not self.ignore_write:
            if action_type is EmailAction.LABEL:
                self.labels.update(parameters["labels"])
            elif action_type is EmailAction.MARK_READ:
                self.is_read = True
            elif action_type is EmailAction.ARCHIVE:
                self.archived = True
                self.folder = "Archive"
            elif action_type is EmailAction.MOVE:
                self.folder = parameters["target_folder"]
            elif action_type is EmailAction.TRASH:
                self.trashed = True
                self.folder = "Trash"
            elif action_type is EmailAction.FLAG_IMPORTANT:
                self.important = True
            self.revision += 1
        if self.timeout_after_write:
            self.timeout_after_write = False
            raise TimeoutError("provider timed out after accepting the write")


def _action(
    action_type: EmailAction,
    parameters: dict[str, object],
    *,
    attempt_number: int = 1,
) -> object:
    store_module = import_module("app.email_store")
    locator = store_module.StoredEmailLocator(
        account_id="account-1",
        folder="INBOX",
        uidvalidity=42,
        uid=7,
        rfc_message_id="<message@example.com>",
        thread_id=None,
        stable_message_identity="account-1:message-id:<message@example.com>",
    )
    return store_module.StoredEmailAction(
        action_id=f"action-{action_type.value}",
        action_plan_id="plan-1",
        classification_id=1,
        account_id="account-1",
        action_type=action_type,
        parameters=parameters,
        config_version="config-v1",
        locator=locator,
        attempt_number=attempt_number,
        claim_started_at=f"2026-08-30T12:0{attempt_number}:00+00:00",
    )


def test_label_reads_before_write_and_trusts_the_servers_reply() -> None:
    module = import_module("app.email_provider_actions")
    action = _action(EmailAction.LABEL, {"labels": ("work",)})
    provider = StatefulFakeImapProvider()

    result = module.DeterministicEmailActionExecutor(provider).execute(action)

    # The server accepted the STORE: that is the result. No second read.
    assert result == module.ProviderActionResult(
        status="done",
        provider_operation="STORE LABELS",
        provider_target=action.locator.stable_message_identity,
        provider_result_id=f"server-reply:label:{action.locator.uid}",
    )
    assert provider.command_log == ["READ", "STORE LABELS"]


def test_mark_read_trusts_the_reply_and_a_move_without_a_new_location_is_read_back() -> None:
    module = import_module("app.email_provider_actions")
    cases = (
        # In place: the server's acceptance settles it.
        (EmailAction.MARK_READ, {}, "STORE \\Seen", "STORE \\Seen", False, "server-reply:mark_read:7"),
        # Moves: this fake does not say where the message went, so it is looked up.
        (EmailAction.ARCHIVE, {}, "MOVE ARCHIVE", "MOVE ARCHIVE", True, "revision-1"),
        (EmailAction.MOVE, {"target_folder": "Projects"}, "MOVE", "MOVE", True, "revision-1"),
        (EmailAction.TRASH, {}, "move_to_trash", "MOVE TRASH", True, "revision-1"),
    )

    for action_type, parameters, receipt_operation, provider_command, read_back, result_id in cases:
        provider = StatefulFakeImapProvider()
        action = _action(action_type, parameters)

        result = module.DeterministicEmailActionExecutor(provider).execute(action)

        assert result.status == "done"
        assert result.provider_operation == receipt_operation
        assert result.provider_result_id == result_id
        assert provider.command_log == (
            ["READ", provider_command, "READ"] if read_back else ["READ", provider_command]
        )


def test_already_satisfied_actions_are_readback_noops() -> None:
    module = import_module("app.email_provider_actions")
    cases = (
        (
            EmailAction.LABEL,
            {"labels": ("work",)},
            StatefulFakeImapProvider(labels={"work"}),
        ),
        (EmailAction.MARK_READ, {}, StatefulFakeImapProvider(is_read=True)),
        (EmailAction.ARCHIVE, {}, StatefulFakeImapProvider(archived=True)),
        (
            EmailAction.MOVE,
            {"target_folder": "Projects"},
            StatefulFakeImapProvider(folder="Projects"),
        ),
        (EmailAction.TRASH, {}, StatefulFakeImapProvider(trashed=True)),
    )

    for action_type, parameters, provider in cases:
        action = _action(action_type, parameters)

        result = module.DeterministicEmailActionExecutor(provider).execute(action)

        assert result == module.ProviderActionResult(
            status="done",
            provider_operation="readback_noop",
            provider_target=action.locator.stable_message_identity,
            provider_result_id="revision-0",
        )
        assert provider.command_log == ["READ"]


def test_timeout_after_write_is_reconciled_by_retry_without_duplicate_write() -> None:
    module = import_module("app.email_provider_actions")
    provider = StatefulFakeImapProvider(timeout_after_write=True)
    executor = module.DeterministicEmailActionExecutor(provider)
    first_action = _action(EmailAction.LABEL, {"labels": ("work",)})

    failed = executor.execute(first_action)
    retried = executor.execute(
        _action(
            EmailAction.LABEL,
            {"labels": ("work",)},
            attempt_number=2,
        )
    )

    assert failed.status == "failed"
    assert failed.provider_operation == "STORE LABELS"
    assert failed.provider_result_id == ""
    assert failed.error == "provider_apply_failed:TimeoutError"
    assert retried.status == "done"
    assert retried.provider_operation == "readback_noop"
    assert retried.provider_result_id == "revision-1"
    assert provider.command_log == ["READ", "STORE LABELS", "READ"]


def test_important_flag_is_idempotent_and_retry_readback_avoids_duplicate_write() -> None:
    module = import_module("app.email_provider_actions")
    provider = StatefulFakeImapProvider(timeout_after_write=True)
    executor = module.DeterministicEmailActionExecutor(provider)

    failed = executor.execute(_action(EmailAction.FLAG_IMPORTANT, {}))
    retried = executor.execute(
        _action(EmailAction.FLAG_IMPORTANT, {}, attempt_number=2)
    )

    assert failed.status == "failed"
    assert failed.provider_operation == "STORE IMPORTANT"
    assert retried.status == "done"
    assert retried.provider_operation == "readback_noop"
    assert provider.command_log == ["READ", "STORE IMPORTANT", "READ"]


def test_successful_command_with_readback_mismatch_is_failed() -> None:
    module = import_module("app.email_provider_actions")
    provider = StatefulFakeImapProvider(ignore_write=True)
    action = _action(EmailAction.MOVE, {"target_folder": "Projects"})

    result = module.DeterministicEmailActionExecutor(provider).execute(action)

    assert result == module.ProviderActionResult(
        status="failed",
        provider_operation="MOVE",
        provider_target=action.locator.stable_message_identity,
        provider_result_id="revision-0",
        error="provider_readback_mismatch",
    )


def test_initial_read_failure_returns_failed_result_without_writing() -> None:
    module = import_module("app.email_provider_actions")
    provider = StatefulFakeImapProvider(fail_reads={1})
    action = _action(EmailAction.MARK_READ, {})

    result = module.DeterministicEmailActionExecutor(provider).execute(action)

    assert result == module.ProviderActionResult(
        status="failed",
        provider_operation="READ",
        provider_target=action.locator.stable_message_identity,
        provider_result_id="",
        error="provider_read_failed:TimeoutError",
    )
    assert provider.command_log == ["READ"]


def test_missing_message_satisfies_trash_without_provider_write() -> None:
    module = import_module("app.email_provider_actions")
    action = _action(EmailAction.TRASH, {})

    class MissingMessageProvider:
        def __init__(self) -> None:
            self.command_log: list[str] = []

        def read_state(self, locator, *, action_type):
            self.command_log.append("READ")
            raise module.ImapMessageUnavailable("message lookup was missing")

        def apply(self, locator, action_type, parameters, *, observed_state):
            pytest.fail("missing trash must not issue a provider write")

    provider = MissingMessageProvider()

    result = module.DeterministicEmailActionExecutor(provider).execute(action)

    assert result.status == "done"
    assert result.provider_operation == "readback_noop"
    assert result.provider_target == action.locator.stable_message_identity
    assert result.provider_result_id.startswith("message-unavailable:")
    assert provider.command_log == ["READ"]


def test_ambiguous_message_does_not_satisfy_trash() -> None:
    module = import_module("app.email_provider_actions")
    action = _action(EmailAction.TRASH, {})

    class AmbiguousMessageProvider:
        def read_state(self, locator, *, action_type):
            raise module.ImapMessageUnavailable("message lookup was ambiguous")

        def find_states(self, locator, *, action_type, folders=None):
            return []

        def apply(self, locator, action_type, parameters, *, observed_state):
            pytest.fail("ambiguous trash must not issue a provider write")

    result = module.DeterministicEmailActionExecutor(
        AmbiguousMessageProvider()
    ).execute(action)

    assert result == module.ProviderActionResult(
        status="failed",
        provider_operation="READ",
        provider_target=action.locator.stable_message_identity,
        provider_result_id="",
        error=(
            "provider_read_failed:imap.uid_lookup_ambiguous:"
            "message lookup was ambiguous"
        ),
    )


def test_uidvalidity_change_preserves_provider_code() -> None:
    module = import_module("app.email_provider_actions")
    action = _action(EmailAction.MOVE, {"target_folder": "Projects"})

    class ChangedUidValidityProvider:
        def read_state(self, locator, *, action_type):
            return module.ProviderMessageState(
                revision="revision-0",
                labels=frozenset(),
                is_read=False,
                archived=False,
                folder="INBOX",
                trashed=False,
            )

        def resolve_destination(self, locator, action_type, parameters):
            return "Projects"

        def apply(self, locator, action_type, parameters, *, observed_state):
            raise module.ImapMessageUnavailable(
                "message UIDVALIDITY changed before move"
            )

    result = module.DeterministicEmailActionExecutor(
        ChangedUidValidityProvider()
    ).execute(action)

    assert result.error == (
        "provider_apply_failed:imap.uidvalidity_changed:"
        "message UIDVALIDITY changed before move"
    )


def test_readback_failure_is_reconciled_by_retry_without_duplicate_write() -> None:
    module = import_module("app.email_provider_actions")
    provider = StatefulFakeImapProvider(fail_reads={2})
    executor = module.DeterministicEmailActionExecutor(provider)
    # A move whose new location the server did not report is the case that is
    # still read back.
    first = _action(EmailAction.ARCHIVE, {})

    failed = executor.execute(first)
    retried = executor.execute(_action(EmailAction.ARCHIVE, {}, attempt_number=2))

    assert failed == module.ProviderActionResult(
        status="failed",
        provider_operation="MOVE ARCHIVE",
        provider_target=first.locator.stable_message_identity,
        provider_result_id="",
        error="provider_readback_failed:TimeoutError",
    )
    assert retried.status == "done"
    assert retried.provider_operation == "readback_noop"
    assert retried.provider_result_id == "revision-1"
    assert provider.command_log == ["READ", "MOVE ARCHIVE", "READ", "READ"]


def test_trash_never_uses_expunge_or_permanent_delete() -> None:
    module = import_module("app.email_provider_actions")
    provider = StatefulFakeImapProvider()
    provider_executor = module.DeterministicEmailActionExecutor(provider)

    result = provider_executor.execute(_action(EmailAction.TRASH, {}))

    assert result.status == "done"
    assert result.provider_operation == "move_to_trash"
    assert "EXPUNGE" not in provider_executor.supported_operations
    command_text = " ".join(provider.command_log).upper()
    assert "EXPUNGE" not in command_text
    assert "PERMANENT" not in command_text
    assert provider.trashed is True
    assert provider.folder == "Trash"


class FakeWritableImapSession:
    def __init__(
        self,
        *,
        capabilities: tuple[bytes, ...] = (b"IMAP4rev1", b"MOVE", b"UIDPLUS"),
        include_copyuid: bool = True,
        timeout_after_move: bool = False,
        timeout_after_store: bool = False,
        permanent_flags: set[str] | None = None,
        permanent_flags_mode: str = "valid",
        permanent_flags_raw: bytes | None = None,
        flags_attribute: str = "FLAGS",
        mailboxes: Mapping[str, tuple[set[str], int]] | None = None,
        messages: Mapping[str, Mapping[int, tuple[str | None, set[str]]]] | None = None,
    ) -> None:
        self.capabilities = capabilities
        self.include_copyuid = include_copyuid
        self.timeout_after_move = timeout_after_move
        self.timeout_after_store = timeout_after_store
        self.copyuid_response: bytes | None = None
        self.permanent_flags = set(
            {"\\Seen", "\\*"} if permanent_flags is None else permanent_flags
        )
        self.permanent_flags_mode = permanent_flags_mode
        self.permanent_flags_raw = permanent_flags_raw
        self.flags_attribute = flags_attribute
        self.mailboxes = {
            name: (set(flags), uidvalidity)
            for name, (flags, uidvalidity) in (
                mailboxes
                or {
                    "INBOX": (set(), 42),
                    "Archive": ({"\\Archive"}, 84),
                    "Projects": (set(), 126),
                    "Trash": ({"\\Trash"}, 168),
                }
            ).items()
        }
        self.messages = {
            folder: {
                uid: (message_id, set(flags))
                for uid, (message_id, flags) in folder_messages.items()
            }
            for folder, folder_messages in (
                messages
                or {"INBOX": {7: ("<message@example.com>", set())}}
            ).items()
        }
        self.selected = ""
        self.calls: list[tuple[object, ...]] = []
        self.logged_out = False
        self.shutdown_called = False

    def list(self, reference_name: str = "", pattern: str = "*"):
        self.calls.append(("list", reference_name, pattern))
        data = []
        for name, (flags, _uidvalidity) in self.mailboxes.items():
            flag_text = " ".join(sorted(flags | {"\\HasNoChildren"}))
            data.append(f'({flag_text}) "/" "{name}"'.encode("ascii"))
        return "OK", data

    def create(self, mailbox: str):
        self.calls.append(("create", mailbox))
        return "OK", [b"created"]

    def select(self, mailbox: str, readonly: bool = False):
        self.calls.append(("select", mailbox, readonly))
        mailbox = self._mailbox_name(mailbox)
        if mailbox not in self.mailboxes:
            return "NO", [b"missing"]
        self.selected = mailbox
        return "OK", [str(len(self.messages.get(mailbox, {}))).encode("ascii")]

    def response(self, code: str):
        self.calls.append(("response", code))
        if code == "UIDVALIDITY":
            return code, [str(self.mailboxes[self.selected][1]).encode("ascii")]
        if code == "COPYUID":
            return code, [self.copyuid_response]
        if code == "PERMANENTFLAGS":
            if self.permanent_flags_raw is not None:
                return code, [self.permanent_flags_raw]
            if self.permanent_flags_mode == "absent":
                return None
            if self.permanent_flags_mode == "absent_tuple":
                return None, [None]
            if self.permanent_flags_mode == "absent_imaplib":
                return code, [None]
            if self.permanent_flags_mode == "malformed":
                return code, [b"\\Flagged $Important"]
            if self.permanent_flags_mode == "malformed_parenthesis":
                return code, [b"(\\Flagged ()"]
            if self.permanent_flags_mode == "multiple":
                return code, [b"(\\Flagged)", b"($Important)"]
            flags = " ".join(sorted(self.permanent_flags))
            return code, [f"({flags})".encode("ascii")]
        return code, [None]

    def uid(self, command: str, *args: object):
        self.calls.append(("uid", command, *args))
        if command == "FETCH":
            uid = int(args[0])
            message = self.messages.get(self.selected, {}).get(uid)
            if message is None:
                return "OK", [None]
            message_id, flags = message
            flag_text = " ".join(sorted(flags))
            header = (
                b""
                if message_id is None
                else f"Message-ID: {message_id}\r\n\r\n".encode("ascii")
            )
            prefix = (
                f"1 (UID {uid} {self.flags_attribute} ({flag_text}) "
                f"BODY[HEADER.FIELDS (MESSAGE-ID)] {{{len(header)}}}"
            ).encode("ascii")
            return "OK", [(prefix, header), b")"]
        if command == "SEARCH":
            requested = str(args[-1])
            matches = [
                str(uid).encode("ascii")
                for uid, (message_id, _flags) in self.messages.get(
                    self.selected, {}
                ).items()
                if message_id == requested
            ]
            return "OK", [b" ".join(matches)]
        if command == "STORE":
            uid = int(args[0])
            message_id, flags = self.messages[self.selected][uid]
            encoded_flags = str(args[2]).removeprefix("(").removesuffix(")")
            if str(args[1]).startswith("-FLAGS"):
                flags.difference_update(encoded_flags.split())
            else:
                flags.update(encoded_flags.split())
            self.messages[self.selected][uid] = (message_id, flags)
            if self.timeout_after_store:
                self.timeout_after_store = False
                raise TimeoutError("provider timed out after accepting UID STORE")
            return "OK", [b"stored"]
        if command == "MOVE":
            uid = int(args[0])
            destination = self._mailbox_name(str(args[1]))
            message = self.messages[self.selected].pop(uid)
            destination_uid = max(self.messages.get(destination, {18: (None, set())})) + 1
            self.messages.setdefault(destination, {})[destination_uid] = message
            destination_uidvalidity = self.mailboxes[destination][1]
            self.selected = destination
            self.copyuid_response = (
                f"{destination_uidvalidity} {uid} {destination_uid}".encode("ascii")
                if self.include_copyuid
                else None
            )
            if self.timeout_after_move:
                self.timeout_after_move = False
                raise TimeoutError("provider timed out after accepting UID MOVE")
            return "OK", [None]
        if command == "COPY":
            uid = int(args[0])
            destination = self._mailbox_name(str(args[1]))
            message = self.messages[self.selected].pop(uid)
            destination_uid = max(self.messages.get(destination, {18: (None, set())})) + 1
            self.messages.setdefault(destination, {})[destination_uid] = message
            destination_uidvalidity = self.mailboxes[destination][1]
            self.selected = destination
            self.copyuid_response = (
                f"{destination_uidvalidity} {uid} {destination_uid}".encode("ascii")
                if self.include_copyuid
                else None
            )
            return "OK", [None]
        raise AssertionError(f"unexpected UID command: {command}")

    def logout(self):
        self.calls.append(("logout",))
        self.logged_out = True
        return "BYE", [b"logout"]

    def shutdown(self):
        self.calls.append(("shutdown",))
        self.shutdown_called = True

    @staticmethod
    def _mailbox_name(value: str) -> str:
        if value.startswith('"') and value.endswith('"'):
            return value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        return value


def test_production_imap_refreshes_capabilities_after_login(monkeypatch) -> None:
    module = import_module("app.email_provider_actions")

    class LoginCapabilitySession:
        capabilities = (b"IMAP4rev1",)

        def __init__(self) -> None:
            self.calls: list[tuple[object, ...]] = []

        def login(self, username: str, password: str):
            self.calls.append(("login", username, password))
            return "OK", [b"logged in"]

        def capability(self):
            self.calls.append(("capability",))
            return "OK", [b"IMAP4rev1 MOVE UIDPLUS"]

        def list(self, reference_name: str = "", pattern: str = "*"):
            self.calls.append(("list", reference_name, pattern))
            return "OK", [
                b'(\\HasNoChildren) "/" "INBOX"',
                b'(\\Archive \\HasNoChildren) "/" "Archive"',
            ]

        def logout(self):
            self.calls.append(("logout",))
            return "BYE", [b"logout"]

    session = LoginCapabilitySession()
    monkeypatch.setattr(module, "DeadlineIMAP4SSL", lambda *_args, **_kwargs: session)

    provider = module.ImapDeterministicProvider.connect(
        "imap.example.com",
        "person@example.com",
        "imap-secret",
        account_id="account-1",
    )
    destination = provider.resolve_destination(
        _action(EmailAction.ARCHIVE, {}).locator,
        EmailAction.ARCHIVE,
        {},
    )
    provider.close()

    assert destination == "Archive"
    assert session.calls[:2] == [
        ("login", "person@example.com", "imap-secret"),
        ("capability",),
    ]


def test_production_imap_connect_verifies_certificate_and_hostname(monkeypatch) -> None:
    module = import_module("app.email_provider_actions")
    captured: dict[str, object] = {}

    class Session:
        def login(self, _username: str, _password: str):
            return "OK", [b"logged in"]

        def capability(self):
            return "OK", [b"IMAP4rev1 MOVE UIDPLUS"]

        def logout(self):
            return "BYE", [b"logout"]

    def connect(host, port, *, ssl_context, timeout, command_timeout):
        captured.update(
            host=host,
            port=port,
            ssl_context=ssl_context,
            timeout=timeout,
            command_timeout=command_timeout,
        )
        return Session()

    monkeypatch.setattr(module, "DeadlineIMAP4SSL", connect)

    provider = module.ImapDeterministicProvider.connect(
        "imap.example.com",
        "person@example.com",
        "imap-secret",
        account_id="account-1",
    )
    provider.close()

    context = captured["ssl_context"]
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert captured["command_timeout"] == 90.0


def test_deterministic_provider_uses_shared_imap_command_deadline(monkeypatch) -> None:
    module = import_module("app.email_provider_actions")
    captured: dict[str, object] = {}

    class Session:
        def __init__(self, host, port, *, ssl_context, timeout, command_timeout):
            captured.update(
                host=host,
                port=port,
                ssl_context=ssl_context,
                timeout=timeout,
                command_timeout=command_timeout,
            )

        def login(self, _username: str, _password: str):
            return "OK", [b"logged in"]

        def capability(self):
            return "OK", [b"IMAP4rev1 MOVE UIDPLUS"]

        def logout(self):
            return "BYE", [b"logout"]

    monkeypatch.setattr(module, "DeadlineIMAP4SSL", Session, raising=False)
    monkeypatch.setattr(
        imaplib,
        "IMAP4_SSL",
        lambda *_args, **_kwargs: pytest.fail(
            "deterministic provider bypassed the shared IMAP deadline"
        ),
    )

    provider = module.ImapDeterministicProvider.connect(
        "imap.example.com",
        "person@example.com",
        "imap-secret",
        account_id="account-1",
        timeout=90.0,
    )
    provider.close()

    assert captured["timeout"] == 90.0
    assert captured["command_timeout"] == 90.0


@pytest.mark.parametrize(
    ("action_type", "parameters", "expected_flags"),
    (
        (EmailAction.LABEL, {"labels": ("work", "priority")}, {"work", "priority"}),
        (EmailAction.MARK_READ, {}, {"\\Seen"}),
    ),
)
def test_production_imap_store_actions_use_uid_store_and_logout(
    action_type: EmailAction,
    parameters: dict[str, object],
    expected_flags: set[str],
) -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession()
    provider = module.ImapDeterministicProvider(session, account_id="account-1")

    result = module.DeterministicEmailActionExecutor(provider).execute(
        _action(action_type, parameters)
    )

    assert result.status == "done"
    assert expected_flags.issubset(session.messages["INBOX"][7][1])
    assert [call[1] for call in session.calls if call[0] == "uid"].count("STORE") == 1
    assert session.logged_out is True
    assert session.calls[-1] == ("logout",)


@pytest.mark.parametrize(
    ("action_type", "parameters", "message_flags"),
    (
        (EmailAction.LABEL, {"labels": ("work",)}, {"work"}),
        (EmailAction.MARK_READ, {}, {"\\Seen"}),
    ),
)
def test_production_imap_satisfied_store_action_ignores_malformed_permanentflags(
    action_type: EmailAction,
    parameters: dict[str, object],
    message_flags: set[str],
) -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(
        permanent_flags_mode="malformed",
        messages={"INBOX": {7: ("<message@example.com>", message_flags)}},
    )

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(action_type, parameters))

    assert result.status == "done"
    assert result.provider_operation == "readback_noop"
    assert ("response", "PERMANENTFLAGS") not in session.calls
    assert not any(call[:2] == ("uid", "STORE") for call in session.calls)


@pytest.mark.parametrize(
    ("action_type", "parameters"),
    (
        (EmailAction.LABEL, {"labels": ("work",)}),
        (EmailAction.MARK_READ, {}),
    ),
)
def test_production_imap_store_timeout_reconciles_without_revalidating_permanentflags(
    action_type: EmailAction,
    parameters: dict[str, object],
) -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(timeout_after_store=True)

    first = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(action_type, parameters))
    session.permanent_flags_mode = "malformed"
    retry = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(action_type, parameters, attempt_number=2))

    assert first.status == "failed"
    assert first.error == "provider_apply_failed:TimeoutError"
    assert retry.status == "done"
    assert retry.provider_operation == "readback_noop"
    assert [call[1] for call in session.calls if call[0] == "uid"].count("STORE") == 1
    assert session.calls.count(("response", "PERMANENTFLAGS")) == 1


@pytest.mark.parametrize(
    ("action_type", "parameters"),
    (
        (EmailAction.LABEL, {"labels": ("work",)}),
        (EmailAction.MARK_READ, {}),
    ),
)
def test_production_imap_unsatisfied_store_action_rejects_malformed_permanentflags(
    action_type: EmailAction,
    parameters: dict[str, object],
) -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(permanent_flags_mode="malformed")

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(action_type, parameters))

    assert result.status == "failed"
    assert result.error == "provider_apply_failed:ImapPermanentFlagsUnsupported"
    assert result.retryable is False
    assert ("response", "PERMANENTFLAGS") in session.calls
    assert not any(call[:2] == ("uid", "STORE") for call in session.calls)


@pytest.mark.parametrize(
    ("action_type", "parameters", "permanent_flags"),
    (
        (EmailAction.MARK_READ, {}, {"\\Answered", "\\*"}),
        (EmailAction.LABEL, {"labels": ("work",)}, {"\\Seen", "priority"}),
    ),
)
def test_production_imap_store_fails_before_write_when_flag_is_not_permanent(
    action_type: EmailAction,
    parameters: dict[str, object],
    permanent_flags: set[str],
) -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(permanent_flags=permanent_flags)

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(action_type, parameters))

    assert result.status == "failed"
    assert result.error == "provider_apply_failed:ImapPermanentFlagsUnsupported"
    assert result.retryable is False
    assert ("response", "PERMANENTFLAGS") in session.calls
    assert not any(call[:2] == ("uid", "STORE") for call in session.calls)


@pytest.mark.parametrize("important_label", [r"\Important", r'"\\Important"'])
def test_gmail_label_removal_is_read_back_without_clearing_star_or_read_state(important_label) -> None:
    module = import_module("app.email_provider_actions")

    class GmailSession(FakeWritableImapSession):
        important = True

        def uid(self, command, *args):
            if command == "FETCH" and args[1] == "(UID X-GM-LABELS)":
                labels = [r"\Inbox", '"Priority (custom)"']
                if self.important:
                    labels.append(important_label)
                return "OK", [f"1 (X-GM-LABELS ({' '.join(labels)}) UID 7)".encode()]
            if command == "STORE" and args[1] == "-X-GM-LABELS":
                assert args == ("7", "-X-GM-LABELS", r'("\\Important")')
                self.important = False
                return "OK", [b"stored"]
            return super().uid(command, *args)

    session = GmailSession(
        capabilities=(b"IMAP4rev1", b"MOVE", b"X-GM-EXT-1"),
        messages={"INBOX": {7: ("<message@example.com>", {"\\Flagged"})}},
    )
    provider = module.ImapDeterministicProvider(session, account_id="account-1")
    result = module.DeterministicEmailActionExecutor(provider).execute(
        _action(EmailAction.LABEL, {"remove_gmail_important": True})
    )
    assert result.status == "done"
    assert not session.important
    assert session.messages["INBOX"][7][1] == {"\\Flagged"}


def test_production_imap_label_accepts_explicit_permanent_keyword() -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(permanent_flags={"\\Seen", "work"})

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.LABEL, {"labels": ("work",)}))

    assert result.status == "done"
    assert "work" in session.messages["INBOX"][7][1]


@pytest.mark.parametrize(
    ("permanent_flags", "expected_flags"),
    (
        ({"\\Seen", "\\Flagged"}, {"\\Flagged"}),
        ({"\\Seen", "\\Flagged", "$Important"}, {"\\Flagged", "$Important"}),
        ({"\\Seen", "\\Flagged", "\\*"}, {"\\Flagged"}),
    ),
)
def test_production_imap_important_applies_flagged_and_only_advertised_keyword(
    permanent_flags: set[str],
    expected_flags: set[str],
) -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(permanent_flags=permanent_flags)

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.FLAG_IMPORTANT, {}))

    assert result.status == "done"
    assert session.messages["INBOX"][7][1] == expected_flags
    assert [call[1] for call in session.calls if call[0] == "uid"].count("STORE") == 1


def test_owner_toggle_sets_and_clears_exactly_one_keyword_and_reads_it_back() -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(
        permanent_flags={"\\Seen", "\\Flagged", "$Important"},
        messages={"INBOX": {7: ("<message@example.com>", {"\\Seen"})}},
    )
    provider = module.ImapDeterministicProvider(session, account_id="account-1")
    locator = _action(EmailAction.FLAG_IMPORTANT, {}).locator

    starred = provider.set_important_signal(locator, "\\Flagged", present=True)
    both = provider.set_important_signal(locator, "$Important", present=True)
    cleared = provider.set_important_signal(locator, "\\Flagged", present=False)

    assert starred == {"\\Flagged"}
    assert both == {"\\Flagged", "$Important"}
    assert cleared == {"$Important"}
    assert session.messages["INBOX"][7][1] == {"\\Seen", "$Important"}
    stores = [call[2:] for call in session.calls if call[:2] == ("uid", "STORE")]
    assert stores == [
        ("7", "+FLAGS.SILENT", "(\\Flagged)"),
        ("7", "+FLAGS.SILENT", "($Important)"),
        ("7", "-FLAGS.SILENT", "(\\Flagged)"),
    ]


def test_opening_in_the_console_stores_seen_once_and_reads_nothing_back() -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(
        permanent_flags={"\\Seen", "\\Flagged"},
        messages={"INBOX": {7: ("<message@example.com>", set())}},
    )
    provider = module.ImapDeterministicProvider(session, account_id="account-1")

    provider.mark_read(_action(EmailAction.MARK_READ, {}).locator)

    assert session.messages["INBOX"][7][1] == {"\\Seen"}
    calls = [call[2:] for call in session.calls if call[:2] == ("uid", "STORE")]
    assert calls == [("7", "+FLAGS.SILENT", "(\\Seen)")]
    assert not [call for call in session.calls if call[:2] == ("uid", "FETCH")]


def test_production_imap_important_keyword_alone_adds_required_flagged() -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(
        permanent_flags={"\\Flagged", "$Important"},
        messages={"INBOX": {7: ("<message@example.com>", {"$Important"})}},
    )

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.FLAG_IMPORTANT, {}))

    assert result.status == "done"
    assert result.provider_operation == "STORE IMPORTANT"
    assert session.messages["INBOX"][7][1] == {"\\Flagged", "$Important"}
    stores = [call for call in session.calls if call[:2] == ("uid", "STORE")]
    assert stores == [("uid", "STORE", "7", "+FLAGS.SILENT", "(\\Flagged)")]


def test_production_imap_flagged_adds_explicitly_permitted_important_keyword() -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(
        permanent_flags={"\\Flagged", "$Important"},
        messages={"INBOX": {7: ("<message@example.com>", {"\\Flagged"})}},
    )

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.FLAG_IMPORTANT, {}))

    assert result.status == "done"
    assert result.provider_operation == "STORE IMPORTANT"
    stores = [call for call in session.calls if call[:2] == ("uid", "STORE")]
    assert stores == [("uid", "STORE", "7", "+FLAGS.SILENT", "($Important)")]


def test_production_imap_flagged_is_noop_without_explicit_important_permission() -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(
        permanent_flags={"\\Flagged", "\\*"},
        messages={"INBOX": {7: ("<message@example.com>", {"\\Flagged"})}},
    )

    provider = module.ImapDeterministicProvider(session, account_id="account-1")
    state = provider.read_state(
        _action(EmailAction.FLAG_IMPORTANT, {}).locator,
        action_type=EmailAction.FLAG_IMPORTANT,
    )
    assert getattr(state, "important_signal_names", frozenset()) == frozenset(
        {"\\Flagged"}
    )
    assert getattr(state, "required_important_signal_names", frozenset()) == frozenset(
        {"\\Flagged"}
    )

    result = module.DeterministicEmailActionExecutor(provider).execute(
        _action(EmailAction.FLAG_IMPORTANT, {})
    )

    assert result.status == "done"
    assert result.provider_operation == "readback_noop"
    assert not any(call[:2] == ("uid", "STORE") for call in session.calls)


@pytest.mark.parametrize("flags_attribute", ("flags", "FlAgS"))
def test_production_imap_readback_parses_flags_case_insensitively(
    flags_attribute: str,
) -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(
        permanent_flags={"\\Flagged", "$Important"},
        flags_attribute=flags_attribute,
        messages={
            "INBOX": {7: ("<message@example.com>", {"\\fLaGgEd", "$iMpOrTaNt"})}
        },
    )

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.FLAG_IMPORTANT, {}))

    assert result.status == "done"
    assert result.provider_operation == "readback_noop"
    assert not any(call[:2] == ("uid", "STORE") for call in session.calls)


@pytest.mark.parametrize(
    "permanent_flags_mode",
    ("absent", "absent_tuple", "absent_imaplib"),
)
def test_production_imap_absent_permanentflags_allows_only_standard_flagged(
    permanent_flags_mode: str,
) -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(permanent_flags_mode=permanent_flags_mode)

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.FLAG_IMPORTANT, {}))

    assert result.status == "done"
    assert session.messages["INBOX"][7][1] == {"\\Flagged"}


def test_production_imap_explicit_permanentflags_without_flagged_is_permanent_failure():
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(permanent_flags={"\\Seen", "$Important"})

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.FLAG_IMPORTANT, {}))

    assert result.status == "failed"
    assert result.error == "provider_apply_failed:ImapPermanentFlagsUnsupported"
    assert result.retryable is False
    assert not any(call[:2] == ("uid", "STORE") for call in session.calls)


@pytest.mark.parametrize(
    "permanent_flags_mode",
    ("malformed", "malformed_parenthesis", "multiple"),
)
def test_production_imap_invalid_permanentflags_is_readback_contract_failure(
    permanent_flags_mode: str,
) -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(permanent_flags_mode=permanent_flags_mode)

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.FLAG_IMPORTANT, {}))

    assert result.status == "failed"
    assert result.error == "provider_read_failed:ImapPermanentFlagsUnsupported"
    assert result.retryable is False
    assert not any(call[:2] == ("uid", "STORE") for call in session.calls)


@pytest.mark.parametrize("action_type, target", [(EmailAction.MOVE, "Projects"), (EmailAction.TRASH, "Trash")])
@pytest.mark.parametrize("evidence", ["verified", "not_found", "duplicate_target", "reallocated_source"])
def test_imap_reconciles_lost_move_response_using_exact_read_only_evidence(action_type, target, evidence):
    module = import_module("app.email_provider_actions")
    writer = FakeWritableImapSession(timeout_after_move=True)
    readers = []

    def connect_readback():
        if evidence == "not_found":
            writer.messages[target].clear()
        elif evidence == "duplicate_target":
            writer.messages[target][23] = ("<message@example.com>", set())
        elif evidence == "reallocated_source":
            writer.messages["INBOX"][9] = ("<message@example.com>", set())
        reader = FakeWritableImapSession(mailboxes=writer.mailboxes, messages=writer.messages)
        readers.append(reader)
        return module.ImapDeterministicProvider(reader, account_id="account-1")

    executor = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(writer, account_id="account-1"),
        readback_provider_factory=connect_readback,
    )
    parameters = {"target_folder": target} if action_type is EmailAction.MOVE else {}
    result = executor.execute(_action(action_type, parameters))

    assert sum(call[:2] == ("uid", "MOVE") for call in writer.calls) == 1
    reader, = readers
    assert all(call[1] in ("SEARCH", "FETCH") for call in reader.calls if call[0] == "uid")
    assert all(call[2] is True for call in reader.calls if call[0] == "select")
    if evidence == "verified":
        assert result.status == "done"
        assert result.provider_operation == "reconciled_readback"
        assert result.updated_locator.folder == target
    else:
        assert result.status == "failed"
        assert result.error == "provider_apply_failed:TimeoutError"
        assert result.retryable is False


@pytest.mark.parametrize("target_copy", [False, True])
def test_rejected_move_automatically_retries_only_after_exact_no_effect_readback(target_copy):
    module = import_module("app.email_provider_actions")

    class RejectMove(FakeWritableImapSession):
        def uid(self, command, *args):
            if command == "MOVE":
                self.calls.append(("uid", command, *args))
                return "NO", [b"temporary refusal"]
            return super().uid(command, *args)

    original = RejectMove()
    if target_copy:
        original.messages["Projects"] = {8: ("<message@example.com>", set())}
    reader = FakeWritableImapSession(messages=original.messages)
    executor = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(original, account_id="account-1"),
        readback_provider_factory=lambda: module.ImapDeterministicProvider(reader, account_id="account-1"),
    )
    result = executor.execute(_action(EmailAction.MOVE, {"target_folder": "Projects"}))
    assert sum(call[:2] == ("uid", "MOVE") for call in original.calls) == 1
    assert result.status == "failed"
    assert result.retryable is not target_copy
    if target_copy:
        assert not result.provider_result_id
    else:
        assert result.error == "provider_move_confirmed_no_effect"
        assert result.provider_result_id.startswith("reconciled-no-effect:")


@pytest.mark.parametrize(
    ("action_type", "parameters", "destination", "uidvalidity", "operation"),
    (
        (EmailAction.MOVE, {"target_folder": "Projects"}, "Projects", 126, "MOVE"),
        (EmailAction.ARCHIVE, {}, "Archive", 84, "MOVE ARCHIVE"),
        (EmailAction.TRASH, {}, "Trash", 168, "move_to_trash"),
    ),
)
def test_production_imap_move_actions_ignore_malformed_permanentflags(
    action_type: EmailAction,
    parameters: dict[str, object],
    destination: str,
    uidvalidity: int,
    operation: str,
) -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(permanent_flags_mode="malformed")

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(action_type, parameters))

    assert result.status == "done"
    assert result.provider_operation == operation
    assert result.updated_locator is not None
    assert result.updated_locator.folder == destination
    assert result.updated_locator.uidvalidity == uidvalidity
    assert result.updated_locator.uid == 19
    assert [call[1] for call in session.calls if call[0] == "uid"].count("MOVE") == 1
    assert ("response", "PERMANENTFLAGS") not in session.calls


def test_production_imap_flag_action_still_fails_closed_on_malformed_permanentflags():
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(permanent_flags_mode="malformed")

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.FLAG_IMPORTANT, {}))

    assert result.status == "failed"
    assert result.error == "provider_read_failed:ImapPermanentFlagsUnsupported"
    assert result.retryable is False
    assert not any(call[:2] == ("uid", "MOVE") for call in session.calls)


@pytest.mark.parametrize(
    ("raw_permanent_flags", "expected_message_flags"),
    (
        (b"(\\Flagged)", {"\\Flagged"}),
        (b"(\\Flagged $Important)", {"\\Flagged", "$Important"}),
        (b"(\\Flagged \\* project-label)", {"\\Flagged"}),
        (b"(\\Flagged keyword.with+symbols)", {"\\Flagged"}),
    ),
)
def test_production_imap_accepts_legal_permanent_flag_atoms(
    raw_permanent_flags: bytes,
    expected_message_flags: set[str],
) -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(permanent_flags_raw=raw_permanent_flags)

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.FLAG_IMPORTANT, {}))

    assert result.status == "done"
    assert session.messages["INBOX"][7][1] == expected_message_flags


@pytest.mark.parametrize(
    "raw_permanent_flags",
    (
        b'(\\Flagged "quoted")',
        b"(\\Flagged\t$Important)",
        b"(\\Flagged  $Important)",
        b"( \\Flagged)",
        b"(\\Flagged )",
        b"(\\Flagged bad%flag)",
        b"(\\Flagged bad{flag)",
        b"(\\Flagged bad]flag)",
        b"(\\Flagged \\)",
        b"(\\Flagged \\Bad\\Name)",
        b"(\\Flagged *)",
        b"(\\Flagged \xff)",
    ),
)
def test_production_imap_rejects_illegal_permanent_flag_atoms(
    raw_permanent_flags: bytes,
) -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(permanent_flags_raw=raw_permanent_flags)

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.FLAG_IMPORTANT, {}))

    assert result.status == "failed"
    assert result.error == "provider_read_failed:ImapPermanentFlagsUnsupported"
    assert result.retryable is False
    assert not any(call[:2] == ("uid", "STORE") for call in session.calls)


def test_production_imap_absent_permanentflags_timeout_retries_by_readback() -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(
        permanent_flags_mode="absent",
        timeout_after_store=True,
    )

    first = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.FLAG_IMPORTANT, {}))
    retry = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.FLAG_IMPORTANT, {}, attempt_number=2))

    assert first.status == "failed"
    assert first.error == "provider_apply_failed:TimeoutError"
    assert retry.status == "done"
    assert retry.provider_operation == "readback_noop"
    assert [call[1] for call in session.calls if call[0] == "uid"].count("STORE") == 1


def test_production_imap_store_is_settled_by_the_server_reply_without_a_second_login() -> None:
    module = import_module("app.email_provider_actions")
    write_session = FakeWritableImapSession()
    opened = []

    def fresh_provider():
        opened.append(True)
        raise AssertionError("an in-place change must not open a read-back connection")

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(write_session, account_id="account-1"),
        readback_provider_factory=fresh_provider,
    ).execute(_action(EmailAction.LABEL, {"labels": ("work",)}))

    assert result.status == "done"
    assert opened == []
    assert "work" in write_session.messages["INBOX"][7][1]
    assert write_session.logged_out is True


def test_a_move_the_server_did_not_locate_is_read_back_on_a_new_connection() -> None:
    module = import_module("app.email_provider_actions")
    write_session = FakeWritableImapSession(include_copyuid=False)
    readback_sessions = []

    def fresh_provider():
        assert write_session.logged_out is True
        session = FakeWritableImapSession(messages=write_session.messages)
        readback_sessions.append(session)
        return module.ImapDeterministicProvider(session, account_id="account-1")

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(write_session, account_id="account-1"),
        readback_provider_factory=fresh_provider,
    ).execute(_action(EmailAction.ARCHIVE, {}))

    assert result.status == "done"
    assert len(readback_sessions) == 1
    assert readback_sessions[0].logged_out is True


@pytest.mark.parametrize(
    ("action_type", "parameters", "destination"),
    (
        (EmailAction.ARCHIVE, {}, "Archive"),
        (EmailAction.MOVE, {"target_folder": "Projects"}, "Projects"),
        (EmailAction.TRASH, {}, "Trash"),
    ),
)
def test_production_imap_destination_actions_use_uid_move_and_return_new_locator(
    action_type: EmailAction,
    parameters: dict[str, object],
    destination: str,
) -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession()
    provider = module.ImapDeterministicProvider(session, account_id="account-1")
    action = _action(action_type, parameters)

    result = module.DeterministicEmailActionExecutor(provider).execute(action)

    assert result.status == "done"
    assert result.updated_locator is not None
    assert result.updated_locator.folder == destination
    assert result.updated_locator.uidvalidity == session.mailboxes[destination][1]
    assert result.updated_locator.uid == 19
    assert ("uid", "MOVE", "7", destination) in session.calls
    command_text = " ".join(str(call) for call in session.calls).upper()
    assert "EXPUNGE" not in command_text
    assert "\\DELETED" not in command_text
    assert "'COPY'" not in command_text
    assert session.logged_out is True


def test_production_imap_explicit_copy_as_move_mode_uses_uid_copy_without_delete() -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(
        capabilities=(b"IMAP4rev1", b"UIDPLUS"),
    )
    provider = module.ImapDeterministicProvider(
        session,
        account_id="account-1",
        move_mode="copy_as_move",
    )

    result = module.DeterministicEmailActionExecutor(provider).execute(
        _action(EmailAction.MOVE, {"target_folder": "Projects"})
    )

    assert result.status == "done"
    assert result.updated_locator is not None
    assert result.updated_locator.folder == "Projects"
    assert ("uid", "COPY", "7", "Projects") in session.calls
    command_text = " ".join(str(call) for call in session.calls).upper()
    assert "'MOVE'" not in command_text
    assert "EXPUNGE" not in command_text
    assert "\\DELETED" not in command_text


@pytest.mark.parametrize(
    ("capabilities", "mailboxes", "expected_error"),
    (
        (
            (b"IMAP4rev1", b"UIDPLUS"),
            None,
            "provider_destination_failed:ImapMoveUnsupported",
        ),
        (
            (b"IMAP4rev1", b"MOVE", b"UIDPLUS"),
            {"INBOX": (set(), 42)},
            "provider_destination_failed:ImapDestinationUnavailable",
        ),
    ),
)
def test_production_imap_move_fails_closed_before_write_when_destination_is_unsafe(
    capabilities: tuple[bytes, ...],
    mailboxes: Mapping[str, tuple[set[str], int]] | None,
    expected_error: str,
) -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(
        capabilities=capabilities,
        mailboxes=mailboxes,
    )
    provider = module.ImapDeterministicProvider(session, account_id="account-1")

    result = module.DeterministicEmailActionExecutor(provider).execute(
        _action(EmailAction.TRASH, {})
    )

    assert result.status == "failed"
    assert result.error == expected_error
    assert result.retryable is False
    assert not any(call[:2] == ("uid", "MOVE") for call in session.calls)
    assert session.logged_out is True


def test_production_imap_move_without_copyuid_or_message_id_fails_before_write() -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(
        capabilities=(b"IMAP4rev1", b"MOVE"),
        include_copyuid=False,
        messages={"INBOX": {7: (None, set())}},
    )
    action = _action(EmailAction.ARCHIVE, {})
    action = type(action)(
        **{
            **action.__dict__,
            "locator": type(action.locator)(
                **{
                    **action.locator.__dict__,
                    "rfc_message_id": None,
                    "stable_message_identity": "account-1:imap:INBOX:42:7",
                }
            ),
        }
    )

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(action)

    assert result.status == "failed"
    assert result.error == "provider_destination_failed:ImapReadbackUnsupported"
    assert result.retryable is False
    assert not any(call[:2] == ("uid", "MOVE") for call in session.calls)


def test_production_imap_move_without_message_id_uses_uidplus_copyuid_response() -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(messages={"INBOX": {7: (None, set())}})
    readback_sessions = []

    def fresh_provider():
        readback_session = FakeWritableImapSession(messages=session.messages)
        readback_sessions.append(readback_session)
        return module.ImapDeterministicProvider(
            readback_session,
            account_id="account-1",
        )

    action = _action(EmailAction.ARCHIVE, {})
    action = type(action)(
        **{
            **action.__dict__,
            "locator": type(action.locator)(
                **{
                    **action.locator.__dict__,
                    "rfc_message_id": None,
                    "stable_message_identity": "account-1:imap:INBOX:42:7",
                }
            ),
        }
    )

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1"),
        readback_provider_factory=fresh_provider,
    ).execute(action)

    assert result.status == "done"
    assert result.updated_locator is not None
    assert result.updated_locator.folder == "Archive"
    assert result.updated_locator.uidvalidity == 84
    assert result.updated_locator.uid == 19
    assert ("response", "COPYUID") in session.calls
    assert session.logged_out is True
    # The server said where the message went, so there is nothing to read back.
    assert readback_sessions == []


def test_production_imap_move_accepts_singleton_uid_ranges_in_copyuid() -> None:
    module = import_module("app.email_provider_actions")

    class SingletonRangeCopyuidSession(FakeWritableImapSession):
        def response(self, code: str):
            if code == "COPYUID":
                return "COPYUID", [b"84 7:7 19:19"]
            return super().response(code)

    session = SingletonRangeCopyuidSession(messages={"INBOX": {7: (None, set())}})
    action = _action(EmailAction.ARCHIVE, {})
    action = type(action)(
        **{
            **action.__dict__,
            "locator": type(action.locator)(
                **{
                    **action.locator.__dict__,
                    "rfc_message_id": None,
                    "stable_message_identity": "account-1:imap:INBOX:42:7",
                }
            ),
        }
    )
    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1"),
        readback_provider_factory=lambda: module.ImapDeterministicProvider(
            FakeWritableImapSession(messages=session.messages),
            account_id="account-1",
        ),
    ).execute(action)

    assert result.status == "done"
    assert result.updated_locator is not None
    assert result.updated_locator.uidvalidity == 84
    assert result.updated_locator.uid == 19


@pytest.mark.parametrize(
    ("copyuid_code", "copyuid_value"),
    (
        ("OK", b"84 7 19"),
        ("COPYUID", b"84 8 19"),
        ("COPYUID", b"0 7 19"),
        ("COPYUID", b"84 7 0"),
        ("COPYUID", b"84 7 19 extra"),
    ),
)
def test_production_imap_move_rejects_invalid_copyuid_without_message_id_fallback(
    copyuid_code: str,
    copyuid_value: bytes,
) -> None:
    module = import_module("app.email_provider_actions")

    class InvalidCopyuidSession(FakeWritableImapSession):
        def response(self, code: str):
            response = super().response(code)
            if code == "COPYUID":
                return copyuid_code, [copyuid_value]
            return response

    session = InvalidCopyuidSession()

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.MOVE, {"target_folder": "Projects"}))

    assert result.status == "failed"
    assert result.error == "provider_apply_failed:ImapReadbackUnsupported"
    assert result.retryable is False
    assert not any(call[:2] == ("uid", "SEARCH") for call in session.calls)


def test_production_imap_move_accepts_copyuid_followed_by_the_servers_own_text() -> None:
    """Gmail: ``OK [COPYUID 84 7 19] (Success) [THROTTLED]`` reaches the
    parser as ``84 7 19] (Success) [THROTTLED`` (imaplib keeps everything up
    to the last bracket). The move had already happened."""

    module = import_module("app.email_provider_actions")

    class ThrottledGmailSession(FakeWritableImapSession):
        def response(self, code: str):
            response = super().response(code)
            if code == "COPYUID":
                return "COPYUID", [b"84 7 19] (Success) [THROTTLED"]
            return response

    session = ThrottledGmailSession()

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.MOVE, {"target_folder": "Projects"}))

    assert result.status == "done", result.error


def test_production_imap_move_uses_message_id_readback_when_copyuid_is_absent() -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(
        capabilities=(b"IMAP4rev1", b"MOVE"),
        include_copyuid=False,
    )

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.MOVE, {"target_folder": "Projects"}))

    assert result.status == "done"
    assert result.updated_locator is not None
    assert result.updated_locator.folder == "Projects"
    assert result.updated_locator.uid == 19
    assert any(call[:2] == ("uid", "SEARCH") for call in session.calls)


def test_production_imap_move_timeout_retries_by_message_id_without_second_move() -> None:
    module = import_module("app.email_provider_actions")
    first_session = FakeWritableImapSession(timeout_after_move=True)
    action = _action(EmailAction.MOVE, {"target_folder": "Projects"})

    failed = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(first_session, account_id="account-1")
    ).execute(action)
    retry_session = FakeWritableImapSession(messages=first_session.messages)
    recovered = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(retry_session, account_id="account-1")
    ).execute(action)

    assert failed.status == "failed"
    assert failed.error == "provider_apply_failed:TimeoutError"
    assert recovered.status == "done"
    assert recovered.provider_operation == "readback_noop"
    assert recovered.updated_locator is not None
    assert recovered.updated_locator.folder == "Projects"
    all_calls = first_session.calls + retry_session.calls
    assert [call[1] for call in all_calls if call[0] == "uid"].count("MOVE") == 1
    assert any(call[:2] == ("uid", "SEARCH") for call in retry_session.calls)
    assert first_session.logged_out is True
    assert retry_session.logged_out is True


def test_production_imap_ambiguous_message_id_reads_only_move_destination() -> None:
    module = import_module("app.email_provider_actions")
    message_id = "<message@example.com>"
    session = FakeWritableImapSession(
        mailboxes={
            "INBOX": (set(), 42),
            "Projects": (set(), 84),
            "Archive": (set(), 126),
        },
        messages={
            "INBOX": {8: ("<other@example.com>", set())},
            "Projects": {19: (message_id, set())},
            "Archive": {55: (message_id, set())},
        },
    )

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.MOVE, {"target_folder": "Projects"}))

    assert result.status == "done"
    assert result.provider_operation == "readback_noop"
    assert result.updated_locator is not None
    assert result.updated_locator.folder == "Projects"
    assert not any(call[:2] == ("uid", "MOVE") for call in session.calls)
    assert not any(call[:2] == ("uid", "COPY") for call in session.calls)


def test_production_imap_quotes_discovered_special_use_folder_for_uid_move() -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(
        mailboxes={
            "INBOX": (set(), 42),
            "All Mail": ({"\\All"}, 84),
        }
    )

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.ARCHIVE, {}))

    assert result.status == "done"
    assert result.updated_locator is not None
    assert result.updated_locator.folder == "All Mail"
    assert ("uid", "MOVE", "7", '"All Mail"') in session.calls


def test_production_imap_lists_folders_and_creates_exact_modified_utf7_name() -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(
        mailboxes={"INBOX": ({"\\Inbox"}, 42), "&U,BTFw-": (set(), 84)}
    )
    provider = module.ImapDeterministicProvider(session, account_id="account-1")

    assert provider.list_folders() == (
        ProviderFolder("INBOX", "INBOX", FolderRole.INBOX),
        ProviderFolder("台北", "台北", FolderRole.UNBOUND),
    )

    provider.create_folder_exact("项目")

    assert ("create", "&mHl27g-") in session.calls


def test_provider_action_folder_inventory_parses_literal_and_whitespace_names() -> None:
    module = import_module("app.email_provider_actions")

    class LiteralListSession(FakeWritableImapSession):
        def list(self, reference_name: str = "", pattern: str = "*"):
            self.calls.append(("list", reference_name, pattern))
            return "OK", [
                (b'(\\Trash \\Sent) "/" {9}', b" Deleted "),
                b" (STATUS (MESSAGES 0))",
                b'() "/" " Folder "',
            ]

    provider = module.ImapDeterministicProvider(
        LiteralListSession(), account_id="account-1"
    )

    assert provider.list_folders() == (
        ProviderFolder(" Deleted ", " Deleted ", FolderRole.TRASH),
        ProviderFolder(" Folder ", " Folder ", FolderRole.UNBOUND),
    )


@pytest.mark.parametrize(
    ("folder", "wire_name"),
    (
        ("R&D", "R&-D"),
        ("台北", "&U,BTFw-"),
        ("台北 Mail", '"&U,BTFw- Mail"'),
        ("📬", "&2D3c7A-"),
    ),
)
def test_production_imap_decodes_list_and_encodes_unicode_move_mailbox(
    folder: str,
    wire_name: str,
) -> None:
    module = import_module("app.email_provider_actions")
    unquoted_wire_name = wire_name.removeprefix('"').removesuffix('"')
    session = FakeWritableImapSession(
        mailboxes={
            "INBOX": (set(), 42),
            unquoted_wire_name: (set(), 84),
        }
    )

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.MOVE, {"target_folder": folder}))

    assert result.status == "done"
    assert result.updated_locator is not None
    assert result.updated_locator.folder == folder
    assert ("uid", "MOVE", "7", wire_name) in session.calls


@pytest.mark.parametrize(
    "wire_name",
    (
        "&U,BTFw",
        "&A-",
        "&2AA-",
    ),
)
def test_production_imap_rejects_malformed_modified_utf7_list_mailbox(
    wire_name: str,
) -> None:
    module = import_module("app.email_provider_actions")

    with pytest.raises(module.ImapDestinationUnavailable):
        module._parse_mailbox(f'() "/" "{wire_name}"'.encode("ascii"))


@pytest.mark.parametrize(
    "response",
    (
        b'() "/" bad]name',
        b'() "/" "bad' + bytes((0x5C,)) + b'x"',
    ),
)
def test_production_imap_rejects_malformed_list_mailbox_token(
    response: bytes,
) -> None:
    module = import_module("app.email_provider_actions")

    with pytest.raises(module.ImapDestinationUnavailable):
        module._parse_mailbox(response)


@pytest.mark.parametrize("folder", ("bad\nfolder", "bad\x00folder", "\ud800"))
def test_production_imap_rejects_unsafe_mailbox_before_select(folder: str) -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession()
    provider = module.ImapDeterministicProvider(session, account_id="account-1")

    with pytest.raises(module.ImapDestinationUnavailable):
        provider._select(folder, readonly=True)

    assert not any(call[0] == "select" for call in session.calls)


@pytest.mark.parametrize(
    "provider_message_id",
    (
        "<LocalPart@EXAMPLE.COM>",
        "\r\n\t<LocalPart@Example.COM> \t",
    ),
)
def test_production_imap_read_uses_locator_message_id_canonicalization(
    provider_message_id: str,
) -> None:
    module = import_module("app.email_provider_actions")
    store_module = import_module("app.email_store")
    session = FakeWritableImapSession(
        messages={"INBOX": {7: (provider_message_id, set())}}
    )
    locator = store_module.StoredEmailLocator(
        account_id="account-1",
        folder="INBOX",
        uidvalidity=42,
        uid=7,
        rfc_message_id="<LocalPart@example.com>",
        thread_id=None,
        stable_message_identity="account-1:message-id:<LocalPart@example.com>",
    )

    state = module.ImapDeterministicProvider(
        session,
        account_id="account-1",
    ).read_state(locator, action_type=EmailAction.MOVE)

    assert state.locator is not None
    assert state.locator.rfc_message_id == "<LocalPart@example.com>"


def test_production_imap_rejects_non_atom_keyword_without_store() -> None:
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession()

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.LABEL, {"labels": ("unsafe label",)}))

    assert result.status == "failed"
    assert result.error == "provider_apply_failed:ImapKeywordUnsupported"
    assert result.retryable is False
    assert not any(call[:2] == ("uid", "STORE") for call in session.calls)


@pytest.mark.parametrize(
    ("action_type", "parameters"),
    (
        (EmailAction.MOVE, {"target_folder": "Projects"}),
        (EmailAction.LABEL, {"labels": ("work",)}),
        (EmailAction.ARCHIVE, {}),
    ),
)
def test_a_gone_message_skips_an_action_it_can_never_satisfy(
    action_type: EmailAction,
    parameters: dict[str, object],
) -> None:
    """The message left the account, so no provider call can apply the action."""
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(messages={"INBOX": {}, "Projects": {}})

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(action_type, parameters))

    assert result.status == "skipped"
    assert result.provider_operation == "readback_missing"
    assert result.provider_result_id.startswith("message-unavailable:")
    assert result.error == ""
    assert not any(call[:2] == ("uid", "STORE") for call in session.calls)
    assert not any(call[:2] == ("uid", "COPY") for call in session.calls)


def test_a_gone_message_still_completes_a_trash_action() -> None:
    """Trash wants the message gone, and it already is."""
    module = import_module("app.email_provider_actions")
    session = FakeWritableImapSession(messages={"INBOX": {}})

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(session, account_id="account-1")
    ).execute(_action(EmailAction.TRASH, {}))

    assert result.status == "done"
    assert result.provider_operation == "readback_noop"
    assert result.provider_result_id.startswith("message-unavailable:")


def test_the_write_connection_is_handed_on_when_the_servers_reply_settles_the_action() -> None:
    """An action costs no login of its own: the connection it used is reused."""

    module = import_module("app.email_provider_actions")
    write_session = FakeWritableImapSession()
    handed_over = []

    def no_readback():
        raise AssertionError("the server's reply was enough")

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(write_session, account_id="account-1"),
        readback_provider_factory=no_readback,
        hand_over_session=handed_over.append,
    ).execute(_action(EmailAction.ARCHIVE, {}))

    assert result.status == "done"
    assert len(handed_over) == 1
    assert handed_over[0].session is write_session
    assert write_session.logged_out is False


def test_a_verifying_connection_is_handed_on_when_a_read_back_was_needed() -> None:
    module = import_module("app.email_provider_actions")
    write_session = FakeWritableImapSession(include_copyuid=False)
    readback_sessions = []
    handed_over = []

    def fresh_provider():
        # Opened after the write, so it sees what the write did.
        session = FakeWritableImapSession(messages=write_session.messages)
        readback_sessions.append(session)
        return module.ImapDeterministicProvider(session, account_id="account-1")

    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(write_session, account_id="account-1"),
        readback_provider_factory=fresh_provider,
        hand_over_session=handed_over.append,
    ).execute(_action(EmailAction.ARCHIVE, {}))

    assert result.status == "done"
    assert write_session.logged_out is True
    # The connection that verified is a different one, and it is still open.
    assert len(handed_over) == 1
    assert handed_over[0].session is readback_sessions[0]
    assert readback_sessions[0].logged_out is False


def test_a_connection_that_did_not_verify_is_closed_not_handed_on() -> None:
    module = import_module("app.email_provider_actions")
    write_session = FakeWritableImapSession(include_copyuid=False)
    readback_session = FakeWritableImapSession()
    handed_over = []

    # This read-back does not see the write, so verification fails.
    result = module.DeterministicEmailActionExecutor(
        module.ImapDeterministicProvider(write_session, account_id="account-1"),
        readback_provider_factory=lambda: module.ImapDeterministicProvider(
            readback_session, account_id="account-1"
        ),
        hand_over_session=handed_over.append,
    ).execute(_action(EmailAction.ARCHIVE, {}))

    assert result.error == "provider_readback_mismatch"
    assert handed_over == []
    assert readback_session.logged_out is True


def test_require_ok_keeps_the_servers_own_reason() -> None:
    # Derek 2026-09-28 "所有底层错误码都要带着到 agent 的报错里面": every
    # `_require_ok` call site used to destructure the server's response text
    # away as `_`, so a NO/BAD status raised only a fixed message like
    # "IMAP UID STORE failed" with no server-provided reason.
    module = import_module("app.email_provider_actions")

    with pytest.raises(module.ImapProviderError) as excinfo:
        module._require_ok(
            "NO", "IMAP UID STORE failed", [b"[ALREADYEXISTS] flag not permitted"]
        )

    assert str(excinfo.value) == (
        "IMAP UID STORE failed: [ALREADYEXISTS] flag not permitted"
    )


def test_require_ok_without_a_server_reason_keeps_the_plain_message() -> None:
    module = import_module("app.email_provider_actions")

    with pytest.raises(module.ImapProviderError) as excinfo:
        module._require_ok("NO", "IMAP UID STORE failed", None)

    assert str(excinfo.value) == "IMAP UID STORE failed"


def test_require_ok_passes_on_an_ok_status() -> None:
    module = import_module("app.email_provider_actions")

    module._require_ok("OK", "IMAP UID STORE failed", [b"anything"])

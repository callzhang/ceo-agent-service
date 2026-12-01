import errno
import imaplib
import json
import socket
import ssl
import sqlite3
from hashlib import sha256
from types import SimpleNamespace

import pytest

from app.agent_cron.commands import (
    SERVICE_COMMAND_OPTIONS,
    ServiceCommandConsumerContext,
    ServiceCommandRegistry,
)
from tests.scheduled_command_results import unknown_service_result
from app.email_classifier_agent import EmailClassifierAgent
from app.email_classifier_scan import EmailScanResult
from app.email_classifier_runtime import OnlineClassificationResult, RuntimeSnapshot
from app.email_embedding_classifier import EmbeddingModelPrediction
from app.email_imap_readonly import ImapReadonlyAdapter, ImapUidBatch
from app.email_provider_folders import FolderRole, ProviderFolder
from app.email_scheduled_command import (
    EmailMessageCheckOnceCommand,
    build_email_discovery_dependencies,
)
from app.email_task_adapter import EmailClassificationTaskAdapter
from app.managed_skills import (
    REPOSITORY_IMPORT_SOURCE,
    ManagedSkillRevision,
    RuntimeSkillSnapshot,
)


def test_email_scheduled_command_loads_one_model_runtime_and_closes_it() -> None:
    events: list[object] = []
    runtime = SimpleNamespace(close=lambda: events.append("close-model"))
    bootstrap = SimpleNamespace(
        load_enabled_accounts=lambda: ({"account_id": "account-1"},),
        load_active_model=lambda: events.append("load-model") or runtime,
        scan_account=lambda account, active_model: (
            events.append(("scan", account["account_id"], active_model))
            or EmailScanResult(1, 1, 0, 0)
        ),
        record_health=lambda scope, payload: events.append((scope, payload)),
        build_dependencies=lambda *_args: (_ for _ in ()).throw(
            AssertionError("Cron discovery must not build worker dependencies")
        ),
    )

    summary = EmailMessageCheckOnceCommand(
        SimpleNamespace(), dependency_builder=lambda _settings: bootstrap
    )()

    assert summary.summary == "email-message-check-once accounts=1 discovered=1 failures=0"
    assert summary.producer_counts == (("discovered", 1), ("failures", 0))
    assert summary.complete
    assert events[0] == "load-model"
    assert ("scan", "account-1", runtime) in events
    assert events[-1] == "close-model"


def test_email_scheduled_command_without_accounts_is_an_idempotent_noop() -> None:
    bootstrap = SimpleNamespace(
        load_enabled_accounts=lambda: (),
        load_active_model=lambda: (_ for _ in ()).throw(
            AssertionError("an empty account set must not load a model")
        ),
    )

    summary = EmailMessageCheckOnceCommand(
        SimpleNamespace(), dependency_builder=lambda _settings: bootstrap
    )()

    assert summary.summary == "email-message-check-once accounts=0 discovered=0 failures=0"
    assert summary.producer_counts == (("discovered", 0), ("failures", 0))
    assert summary.complete


@pytest.mark.parametrize("error", [
    socket.gaierror("temporary DNS failure"),
    ssl.SSLEOFError("unexpected EOF while reading"),
])
def test_email_discovery_retries_transient_transport_with_capped_backoff(error: Exception) -> None:
    attempts = []
    delays = []

    def scan_account(_account, _model):
        attempts.append(1)
        if len(attempts) < 3:
            raise error
        return {"persisted_count": 1}

    bootstrap = SimpleNamespace(
        load_enabled_accounts=lambda: ({"account_id": "account-1"},),
        load_active_model=lambda: object(),
        scan_account=scan_account,
        record_health=lambda *_args: None,
    )

    summary = EmailMessageCheckOnceCommand(
        SimpleNamespace(),
        dependency_builder=lambda _settings: bootstrap,
        sleep=delays.append,
    )()

    assert summary.summary == "email-message-check-once accounts=1 discovered=1 failures=0"
    assert summary.producer_counts == (("discovered", 1), ("failures", 0))
    assert len(attempts) == 3
    assert delays == [1.0, 2.0]


@pytest.mark.parametrize(
    ("error", "retry_count", "transient"),
    (
        (socket.gaierror("temporary DNS failure"), 3, True),
        (TimeoutError("provider timed out"), 3, True),
        (ssl.SSLEOFError("unexpected EOF while reading"), 3, True),
        (OSError(errno.ENETDOWN, "network down"), 3, True),
        (OSError(errno.ENETUNREACH, "network unreachable"), 3, True),
        (OSError(errno.EHOSTDOWN, "host down"), 3, True),
        (OSError(errno.EHOSTUNREACH, "host unreachable"), 3, True),
        (OSError(errno.ETIMEDOUT, "timed out"), 3, True),
        (PermissionError(errno.EACCES, "permission denied"), 1, False),
        (ssl.SSLError("unsupported protocol"), 1, False),
        (ssl.SSLCertVerificationError("certificate verify failed"), 1, False),
        (ConnectionError("IMAP login failed: invalid credentials"), 1, False),
        (ConnectionError("email IMAP credential is unavailable"), 1, False),
        (ValueError("invalid local scan state"), 1, False),
    ),
)
def test_email_discovery_only_external_transient_errors_use_retry_path(
    error: Exception, retry_count: int, transient: bool
) -> None:
    attempts = []
    delays = []
    bootstrap = SimpleNamespace(
        load_enabled_accounts=lambda: ({"account_id": "account-1"},),
        load_active_model=lambda: object(),
        scan_account=lambda *_args: (
            attempts.append(1) or (_ for _ in ()).throw(error)
        ),
        record_health=lambda *_args: None,
    )

    with pytest.raises(TimeoutError if transient else RuntimeError, match="email discovery failed"):
        EmailMessageCheckOnceCommand(
            SimpleNamespace(),
            dependency_builder=lambda _settings: bootstrap,
            sleep=delays.append,
        )()

    assert len(attempts) == retry_count
    assert delays == ([1.0, 2.0] if transient else [])


@pytest.mark.parametrize(
    ("login_error", "recovers"),
    [
        (imaplib.IMAP4.abort("server closed the connection during LOGIN"), True),
        (TimeoutError("IMAP LOGIN timed out"), True),
        (imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials"), False),
    ],
)
def test_scheduled_email_discovery_retries_interrupted_imap_login(
    monkeypatch, login_error, recovers
) -> None:
    sessions = []
    delays = []

    class Session:
        def __init__(self, *_args, **_kwargs):
            self.closed = False
            sessions.append(self)

        def login(self, _username, _password):
            if len(sessions) == 1:
                raise login_error
            return "OK", []

        def logout(self):
            self.closed = True

    def scan_account(account, _model):
        source = ImapReadonlyAdapter.connect(
            "imap.example.test", "user", "password", account_id=account["account_id"],
        )
        source.logout()
        return {"persisted_count": 1}

    monkeypatch.setattr("app.email_imap_readonly._DeadlineIMAP4SSL", Session)
    bootstrap = SimpleNamespace(
        load_enabled_accounts=lambda: ({"account_id": "account-1"},),
        load_active_model=lambda: object(),
        scan_account=scan_account,
        record_health=lambda *_args: None,
    )
    command = EmailMessageCheckOnceCommand(
        SimpleNamespace(), dependency_builder=lambda _: bootstrap, sleep=delays.append,
    )
    if recovers:
        assert command().producer_counts == (("discovered", 1), ("failures", 0))
        assert len(sessions) == 2
        assert delays == [1.0]
    else:
        with pytest.raises(RuntimeError, match="email discovery failed"):
            command()
        assert len(sessions) == 1
        assert delays == []
    assert all(session.closed for session in sessions)


def test_email_discovery_mixed_external_and_internal_failures_remain_internal() -> None:
    attempts = []
    delays = []

    def scan_account(account, _model):
        attempts.append(account["account_id"])
        if account["account_id"] == "network":
            raise socket.gaierror("temporary DNS failure")
        raise ValueError("invalid local scan state")

    bootstrap = SimpleNamespace(
        load_enabled_accounts=lambda: (
            {"account_id": "network"},
            {"account_id": "internal"},
        ),
        load_active_model=lambda: object(),
        scan_account=scan_account,
        record_health=lambda *_args: None,
    )

    with pytest.raises(RuntimeError, match="2 account operation") as raised:
        EmailMessageCheckOnceCommand(
            SimpleNamespace(),
            dependency_builder=lambda _settings: bootstrap,
            sleep=delays.append,
        )()

    assert not isinstance(raised.value, TimeoutError)
    assert attempts == ["network", "network", "network", "internal"]
    assert delays == [1.0, 2.0]


def test_email_discovery_failure_report_keeps_safe_details_for_each_failed_account() -> None:
    def scan_account(account, _model):
        if account["account_id"] == "available":
            return {"persisted_count": 1}
        if account["account_id"] == "offline":
            raise TimeoutError("private provider response")
        raise ValueError("secret local input")

    health = []
    bootstrap = SimpleNamespace(
        load_enabled_accounts=lambda: tuple(
            {"account_id": account} for account in ("available", "offline", "invalid")
        ),
        load_active_model=lambda: object(),
        scan_account=scan_account,
        record_health=lambda scope, payload: health.append((scope, payload)),
    )
    command = EmailMessageCheckOnceCommand(
        SimpleNamespace(), dependency_builder=lambda _: bootstrap, sleep=lambda _: None,
    )

    with pytest.raises(RuntimeError) as raised:
        command()

    assert str(raised.value) == (
        "email discovery failed for 2 account operation(s): "
        "offline=connection_unavailable/TimeoutError, "
        "invalid=provider_runtime_error/ValueError"
    )
    assert dict(health)["account:available"]["persisted_count"] == 1


def test_scheduled_loader_widens_only_the_history_embedding_deadline(
    tmp_path, monkeypatch
) -> None:
    captured = {}
    runtime = SimpleNamespace()

    def build_runtime(_registry, **kwargs):
        captured.update(kwargs)
        return runtime

    monkeypatch.setattr(
        "app.email_scheduled_command.PromotedEmailClassifierRuntime",
        build_runtime,
    )
    bootstrap = build_email_discovery_dependencies(
        SimpleNamespace(db_path=tmp_path / "history-timeout.sqlite3"),
        source_factory=lambda _account: pytest.fail("source must not be opened"),
    )

    assert bootstrap.load_active_model() is runtime
    assert captured["embedding_remote_timeout_seconds"] == 120.0


def test_runtime_email_discovery_uses_schema_only_store_validation(
    tmp_path, monkeypatch
):
    from app.email_store import EmailStore

    validations = []

    def track_email_store(path, **kwargs):
        validations.append(kwargs.get("validate_rows", True))
        return EmailStore(path, **kwargs)

    monkeypatch.setattr("app.email_scheduled_command.EmailStore", track_email_store)

    build_email_discovery_dependencies(
        SimpleNamespace(db_path=tmp_path / "runtime-email.sqlite3"),
        source_factory=lambda _account: pytest.fail("source must not be opened"),
    )

    assert validations == [False]


def test_email_scheduled_command_reports_dependency_construction_failure() -> None:
    def fail(_settings):
        raise RuntimeError("discovery bootstrap unavailable")

    with pytest.raises(RuntimeError, match="discovery bootstrap unavailable"):
        EmailMessageCheckOnceCommand(
            SimpleNamespace(), dependency_builder=fail
        )()


def test_email_cron_registry_chain_enqueues_then_uses_exact_scheduled_prompt_and_skill(
    tmp_path, monkeypatch
) -> None:
    message = {
        "messageId": "<cron-email@example.com>",
        "accountId": "account-1",
        "folder": "INBOX",
        "uidValidity": 42,
        "uid": 7,
        "providerUnread": True,
        "from": {"email": "sender@example.com"},
        "subject": "Cron classifier queue",
        "textBody": "Please classify this new work email.",
        "date": "2026-09-15T12:00:00+00:00",
    }

    class Source:
        account_id = "account-1"

        def list_folders(self):
            return (ProviderFolder("inbox-id", "INBOX", FolderRole.INBOX),)

        def fetch_uid_batch(self, mailbox, **kwargs):
            return ImapUidBatch(
                account_id=self.account_id,
                folder=mailbox,
                uidvalidity=42,
                previous_uidvalidity=kwargs["cursor_uidvalidity"],
                messages=(message,),
            )

        def logout(self):
            return None

    settings = SimpleNamespace(db_path=tmp_path / "email-cron.sqlite3")
    bootstrap = build_email_discovery_dependencies(
        settings, source_factory=lambda _account: Source()
    )
    bootstrap.email_store.create_account(
        {
            "account_id": "account-1",
            "display_name": "Work",
            "email_address": "derek@example.com",
            "imap_host": "imap.example.com",
            "imap_port": 993,
            "imap_tls": True,
            "imap_username": "derek@example.com",
            "imap_secret_reference": "keychain://cron-imap",
            "smtp_host": "smtp.example.com",
            "smtp_port": 465,
            "smtp_tls": True,
            "smtp_username": "derek@example.com",
            "smtp_secret_reference": "keychain://cron-smtp",
            "enabled": True,
            "scan_folders": ["INBOX"],
            "scan_interval_seconds": 86400,
        }
    )
    monkeypatch.setattr(
        bootstrap.email_store,
        "list_category_configs",
        lambda: [
            {
                "category_key": "work",
                "enabled": True,
                "core_description": "Business work.",
                "include": ["delivery"],
                "exclude": ["promotion"],
                "config_version": "config-v1",
            },
            {
                "category_key": "junk",
                "enabled": True,
                "core_description": "Unwanted mail.",
                "include": ["promotion"],
                "exclude": ["delivery"],
                "config_version": "config-v1",
            },
        ],
    )
    monkeypatch.setattr(
        bootstrap.email_store, "list_account_folder_bindings", lambda: []
    )
    context = ServiceCommandConsumerContext(
        scheduled_task_id=10,
        scheduled_task_run_id=101,
        prompt="自定义分类要求：使用 $ceo-email-classifier 判断真实新邮件。",
        skill_names=("ceo-email-classifier",),
        skill_protocol=(
            "## Managed Skill: ceo-email-classifier\n"
            "revision_id: 39\nsha256: selected\n\n"
            "# EXACT CRON EMAIL SKILL\nClassify only; never act."
        ),
    )
    implementations = {
        option.name: (lambda: unknown_service_result("unused"))
        for option in SERVICE_COMMAND_OPTIONS
    }
    implementations["email-message-check-once"] = EmailMessageCheckOnceCommand(
        settings, dependency_builder=lambda _settings: bootstrap
    )

    summary = ServiceCommandRegistry(implementations).run(
        "email-message-check-once", consumer_context=context
    )

    assert summary == "email-message-check-once accounts=1 discovered=1 failures=0"
    adapter = EmailClassificationTaskAdapter(bootstrap.email_store)
    task = adapter.claim_next(owner="test-classifier")
    assert task is not None
    assert json.loads(task.input_json)["scheduled_consumer"][
        "scheduled_task_run_id"
    ] == 101

    process_skill = (
        "---\nname: ceo-email-classifier\n"
        "description: Process fallback\n"
        "metadata:\n  managed_by: ceo-agent-service\n---\n\n"
        "# UNRELATED PROCESS SKILL MUST NOT LOAD\n"
    )
    revision = ManagedSkillRevision(
        id=41,
        skill_id=17,
        revision_number=5,
        content=process_skill,
        sha256=sha256(process_skill.encode("utf-8")).hexdigest(),
        parent_revision_id=40,
        source=REPOSITORY_IMPORT_SOURCE,
        created_at="2026-09-15T00:00:00+00:00",
    )
    prompts: list[str] = []
    backend = SimpleNamespace(
        classify=lambda **kwargs: (
            prompts.append(kwargs["prompt"])
            or json.dumps(
                {
                    "category": "work",
                    "important": False,
                    "certainty": "certain",
                    "confidence": 0.9,
                    "reason": "Work request.",
                    "unsubscribe_candidate_index": None,
                    "unsubscribe_url": None,
                }
            )
        )
    )
    EmailClassifierAgent(
        backend,
        runtime_skill_snapshot=RuntimeSkillSnapshot(
            config_id=9, revisions=(revision,)
        ),
    ).classify(task, current_message=message, unsubscribe_candidates=())

    [prompt] = prompts
    assert "自定义分类要求" in prompt
    assert "EXACT CRON EMAIL SKILL" in prompt
    assert "UNRELATED PROCESS SKILL MUST NOT LOAD" not in prompt


def test_discovery_source_close_failure_does_not_replace_scan_failure(
    tmp_path, monkeypatch
) -> None:
    class Source:
        def list_folders(self):
            raise RuntimeError("primary scan failure")

        def logout(self):
            raise RuntimeError("secondary close failure")

    bootstrap = build_email_discovery_dependencies(
        SimpleNamespace(db_path=tmp_path / "close.sqlite3"),
        source_factory=lambda _account: Source(),
    )
    monkeypatch.setattr(
        bootstrap.email_store,
        "list_category_configs",
        lambda: [
            {
                "category_key": "work",
                "enabled": True,
                "core_description": "Work.",
                "include": [],
                "exclude": [],
                "config_version": "config-v1",
            }
        ],
    )
    monkeypatch.setattr(
        bootstrap.email_store, "list_account_folder_bindings", lambda: []
    )

    with pytest.raises(RuntimeError, match="primary scan failure"):
        bootstrap.scan_account(
            {"account_id": "account-1", "scan_folders": ["INBOX"]},
            SimpleNamespace(mode="agent_primary"),
        )


def test_discovery_uses_model_window_exclusively_after_model_promotion(
    tmp_path, monkeypatch
) -> None:
    calls = []

    class Source:
        account_id = "account-1"

        def list_folders(self):
            return (ProviderFolder("inbox-id", "INBOX", FolderRole.INBOX),)

        def logout(self):
            return None

    monkeypatch.setattr(
        "app.email_scheduled_command.scan_agent_classification_batch",
        lambda *_args, **kwargs: (
            calls.append(("agent", kwargs["lookback_days"], kwargs["include_read"]))
            or EmailScanResult(0, 0, 0, 0)
        ),
    )
    monkeypatch.setattr(
        "app.email_scheduled_command.scan_model_classification_batch",
        lambda *_args, **kwargs: (
            calls.append(("model", kwargs["lookback_days"]))
            or EmailScanResult(0, 0, 0, 0)
        ),
    )
    bootstrap = build_email_discovery_dependencies(
        SimpleNamespace(db_path=tmp_path / "dual-window.sqlite3"),
        source_factory=lambda _account: Source(),
    )
    monkeypatch.setattr(
        bootstrap.email_store,
        "list_category_configs",
        lambda: [
            {
                "category_key": "work",
                "enabled": True,
                "core_description": "Work.",
                "include": [],
                "exclude": [],
                "config_version": "config-v1",
            }
        ],
    )
    monkeypatch.setattr(
        bootstrap.email_store, "list_account_folder_bindings", lambda: []
    )

    bootstrap.scan_account(
        {
            "account_id": "account-1",
            "scan_folders": ["INBOX"],
            "agent_lookback_days": 30,
            "model_lookback_days": 365,
            "scan_read_state": "unread",
        },
        SimpleNamespace(mode="model_primary"),
    )

    assert calls == [("model", 365)]

    calls.clear()
    bootstrap.scan_account(
        {
            "account_id": "account-1",
            "scan_folders": ["INBOX"],
            "agent_lookback_days": 30,
            "model_lookback_days": 365,
            "scan_read_state": "unread",
        },
        SimpleNamespace(mode="agent_primary"),
    )

    assert calls == [("agent", 30, False)]


@pytest.mark.parametrize("unread", (True, False))
def test_scheduled_model_rejection_goes_to_the_agent_only_when_the_agent_would_take_it(
    tmp_path, monkeypatch, unread
) -> None:
    message = {
        "messageId": "<scheduled-history-review@example.com>",
        "accountId": "account-1",
        "folder": "INBOX",
        "uidValidity": 42,
        "uid": 7,
        "providerUnread": unread,
        "from": {"email": "sender@example.com"},
        "subject": "Historical contract",
        "textBody": "Please review the old contract.",
        "date": "2025-10-01T12:00:00+00:00",
    }

    class Source:
        account_id = "account-1"

        def list_folders(self):
            return (ProviderFolder("inbox-id", "INBOX", FolderRole.INBOX),)

        def fetch_uid_batch(self, mailbox, **kwargs):
            return ImapUidBatch(
                account_id=self.account_id,
                folder=mailbox,
                uidvalidity=42,
                previous_uidvalidity=kwargs["cursor_uidvalidity"],
                messages=(message,),
            )

        def logout(self):
            return None

    bootstrap = build_email_discovery_dependencies(
        SimpleNamespace(db_path=tmp_path / "scheduled-model-review.sqlite3"),
        source_factory=lambda _account: Source(),
    )
    monkeypatch.setattr(
        bootstrap.email_store,
        "list_category_configs",
        lambda: [
            {
                "category_key": "work",
                "enabled": True,
                "core_description": "Work.",
                "include": [],
                "exclude": [],
                "config_version": "config-v1",
            },
            {
                "category_key": "junk",
                "enabled": True,
                "core_description": "Junk.",
                "include": [],
                "exclude": [],
                "config_version": "config-v1",
            },
        ],
    )
    monkeypatch.setattr(
        bootstrap.email_store, "list_account_folder_bindings", lambda: []
    )
    prediction = EmbeddingModelPrediction(
        category="work",
        category_probability=0.62,
        category_probabilities={"work": 0.62, "junk": 0.38},
        category_accepted=False,
        important=False,
        important_probability=0.1,
        head_ms=1.0,
    )
    runtime = SimpleNamespace(
        snapshot=lambda: RuntimeSnapshot.model_primary(
            predictor=lambda _value: OnlineClassificationResult(
                source="model",
                value=None,
                fallback_reason="model_rejected",
                review_value=prediction,
            ),
            model_id="email-embedding-mlp-ready",
            input_schema_version="email-folder-model-input-v4",
            compatibility={"embedding_revision": "r1"},
        )
    )

    bootstrap.scan_account(
        {
            "account_id": "account-1",
            "scan_folders": ["INBOX"],
            "agent_lookback_days": 30,
            "model_lookback_days": 365,
            "scan_read_state": "unread",
        },
        runtime,
    )

    stored = bootstrap.email_store.get_classification_by_stable_identity(
        "account-1:message-id:<scheduled-history-review@example.com>"
    )
    with sqlite3.connect(tmp_path / "scheduled-model-review.sqlite3") as db:
        tasks = db.execute(
            "select count(*) from tasks where kind='email_classification'"
        ).fetchone()[0]
    if unread:
        # The model would not decide it, so the Agent gets it. Nothing waits
        # for the owner yet: only an Agent that is itself unsure asks for a label.
        assert stored is None
        assert tasks == 1
    else:
        # This account's Agent skips read mail, so a queued task would end as
        # "skipped" with no classification and the message would vanish. It
        # waits for the owner instead.
        assert stored is not None
        assert stored["status"] == "pending_feedback"
        assert stored["classification_source"] == "model"
        assert stored["action_plan"] is None
        assert tasks == 0


def _account_outcome_scan(error_code: str, attempts: list[int]):
    from app.email_classifier_scan import (
        EmailAccountScanResult,
        EmailAccountsScanResult,
    )

    def scan_account(_account, _model):
        attempts.append(1)
        return EmailAccountsScanResult(
            (EmailAccountScanResult(account_id="account-1", error_code=error_code),)
        )

    return scan_account


@pytest.mark.parametrize(
    ("error_code", "retry_count", "transient"),
    (("connection_unavailable", 3, True), ("connection_failed", 1, False)),
)
def test_email_discovery_retries_reported_account_connection_outage(
    error_code: str, retry_count: int, transient: bool
) -> None:
    attempts: list[int] = []
    delays: list[float] = []
    bootstrap = SimpleNamespace(
        load_enabled_accounts=lambda: ({"account_id": "account-1"},),
        load_active_model=lambda: object(),
        scan_account=_account_outcome_scan(error_code, attempts),
        record_health=lambda *_args: None,
    )

    with pytest.raises(
        TimeoutError if transient else RuntimeError, match="email discovery failed"
    ) as raised:
        EmailMessageCheckOnceCommand(
            SimpleNamespace(),
            dependency_builder=lambda _settings: bootstrap,
            sleep=delays.append,
        )()

    assert f"account-1={error_code}" in str(raised.value)
    assert len(attempts) == retry_count
    assert delays == ([1.0, 2.0] if transient else [])

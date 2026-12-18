"""Single-pass Email discovery command owned by Agent Cron."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from app.agent_cron.commands import ServiceCommandResult
from app.email_classifier_scan import (
    CONNECTION_UNAVAILABLE,
    is_transient_connection_error,
    advance_scan_progress,
    AgentScanContext,
    scan_agent_classification_batch,
    scan_model_classification_batch,
)
from app.email_classifier_runtime import (
    EmailClassifierRuntimeMode,
    PromotedEmailClassifierRuntime,
)
from app.email_model_registry import EmailModelRegistry
from app.email_provider_folders import FolderRole
from app.email_store import EmailStore
from app.email_task_producer import (
    EmailActionTaskProducer,
    EmailClassificationTaskProducer,
)
from app.email_worker import (
    _account_id,
    _build_email_source_factory,
    _close_email_source,
    _email_worker_health_recorder,
    persist_model_pending_feedback,
    persist_model_primary_classification,
    run_email_discovery_once,
)
from app.external_retry import retry_delay_seconds
from app.store import AutoReplyStore


HISTORY_EMBEDDING_TIMEOUT_SECONDS = 120.0
DISCOVERY_NETWORK_MAX_ATTEMPTS = 3
# One account's retries within a trigger share this budget.  A failing attempt can itself last
# minutes (each IMAP command may wait its full 90 s), so counting attempts alone
# let one flaky trigger hold the per-minute schedule for 27 minutes; the next
# trigger is the retry, so stop retrying here once the budget is spent.
DISCOVERY_RETRY_BUDGET_SECONDS = 180.0


class TransientEmailDiscoveryError(TimeoutError):
    """All failed account scans ended in a retryable provider outage."""


@dataclass(frozen=True)
class EmailDiscoveryBootstrap:
    """Only the resources needed to discover and enqueue new Email work."""

    email_store: EmailStore
    load_enabled_accounts: Callable[[], Sequence[Mapping[str, object]]]
    load_active_model: Callable[[], object]
    scan_account: Callable[[Mapping[str, object], object], object]
    record_health: Callable[[str, Mapping[str, object]], object]


def build_email_discovery_dependencies(
    settings: object,
    *,
    source_factory: Callable[[Mapping[str, object]], object] | None = None,
) -> EmailDiscoveryBootstrap:
    """Build discovery without Agent runtimes, consumers, delivery, or training."""

    email_store = EmailStore(Path(settings.db_path), validate_rows=False)
    task_store = AutoReplyStore(Path(settings.db_path))
    classification_task_producer = EmailClassificationTaskProducer(email_store)
    action_task_producer = EmailActionTaskProducer(task_store, email_store)
    model_registry = EmailModelRegistry(
        Path(settings.db_path).parent / "email-models"
    )
    if source_factory is None:
        source_factory = _build_email_source_factory(settings)
    record_health = _email_worker_health_recorder(task_store)

    def load_enabled_accounts() -> tuple[Mapping[str, object], ...]:
        return tuple(
            account for account in email_store.list_accounts() if account["enabled"]
        )

    def load_active_model() -> PromotedEmailClassifierRuntime:
        return PromotedEmailClassifierRuntime(
            model_registry,
            observability_store=email_store,
            embedding_remote_timeout_seconds=HISTORY_EMBEDDING_TIMEOUT_SECONDS,
        )

    def scan_account(
        account: Mapping[str, object], current_model: object
    ) -> object:
        configs = tuple(
            item for item in email_store.list_category_configs() if item["enabled"]
        )
        bindings = tuple(
            item
            for item in email_store.list_account_folder_bindings()
            if item["account_id"] == str(account["account_id"])
            and item["binding_status"] == "active"
        )
        context = AgentScanContext(
            allowed_category_keys=tuple(item["category_key"] for item in configs),
            category_descriptions={
                item["category_key"]: {
                    "core": item["core_description"],
                    "include": item["include"],
                    "exclude": item["exclude"],
                }
                for item in configs
            },
            folder_targets={
                item["category_key"]: item["provider_folder_name"]
                for item in bindings
                if item["category_key"] != "junk"
            },
            config_version="|".join(
                sorted({str(item["config_version"]) for item in configs})
            ),
        )
        source = source_factory(account)
        active_error: BaseException | None = None
        try:
            snapshot_reader = getattr(current_model, "snapshot", None)
            runtime_snapshot = (
                snapshot_reader() if callable(snapshot_reader) else current_model
            )
            model_is_primary = EmailClassifierRuntimeMode(runtime_snapshot.mode) is (
                EmailClassifierRuntimeMode.MODEL_PRIMARY
            )
            inventory = tuple(source.list_folders())
            results = []
            for folder_name in account["scan_folders"]:
                matches = tuple(
                    folder for folder in inventory if folder.display_name == folder_name
                )
                if len(matches) != 1:
                    continue
                folder = matches[0]
                is_bound = any(
                    binding["provider_folder_id"] == folder.provider_folder_id
                    and binding["category_key"] != "junk"
                    for binding in bindings
                )
                role = FolderRole.CATEGORY if is_bound else folder.role
                if not model_is_primary:
                    results.append(
                        scan_agent_classification_batch(
                            source,
                            email_store,
                            classification_task_producer,
                            context,
                            mailbox=folder_name,
                            folder_role=role,
                            configured_unclassified_source=(
                                role is FolderRole.UNBOUND and not is_bound
                            ),
                            lookback_days=int(
                                account.get("agent_lookback_days") or 30
                            ),
                            include_read=account.get("scan_read_state") == "all",
                            online_runtime=None,
                            accept_model=None,
                        )
                    )
                    continue
                results.append(
                    scan_model_classification_batch(
                        source,
                        email_store,
                        context,
                        mailbox=folder_name,
                        folder_role=role,
                        configured_unclassified_source=(
                            role is FolderRole.UNBOUND and not is_bound
                        ),
                        lookback_days=int(account.get("model_lookback_days") or 365),
                        online_runtime=runtime_snapshot,
                        agent_task_adapter=classification_task_producer.adapter,
                        record_progress=lambda batch_size, remaining, _key=(
                            f"email_model_scan_progress:{account['account_id']}:{folder_name}"
                        ): _record_model_scan_progress(
                            task_store, _key, batch_size, remaining
                        ),
                        accept_model=(
                            lambda message, prediction, entries, model_text, model_id: (
                                persist_model_primary_classification(
                                    email_store,
                                    action_task_producer,
                                    message=message,
                                    prediction=prediction,
                                    context=context,
                                    model_id=model_id,
                                    model_text=model_text,
                                    unsubscribe_entries=entries,
                                    preserve_read=(
                                        message.get("providerUnread") is False
                                    ),
                                )
                            )
                        ),
                        include_read=account.get("scan_read_state") == "all",
                        request_feedback=(
                            lambda message, prediction, _entries, model_text, model_id: (
                                persist_model_pending_feedback(
                                    email_store,
                                    message=message,
                                    prediction=prediction,
                                    context=context,
                                    model_id=model_id,
                                    model_text=model_text,
                                )
                            )
                        ),
                        enqueue_agent=lambda message, entries: (
                            classification_task_producer.produce(
                                message,
                                allowed_category_keys=context.allowed_category_keys,
                                category_descriptions=context.category_descriptions,
                                folder_targets=context.folder_targets,
                                config_version=context.config_version,
                                unsubscribe_candidates=entries,
                            )
                        ),
                    )
                )
            return tuple(results)
        except BaseException as exc:
            active_error = exc
            raise
        finally:
            try:
                _close_email_source(source)
            except BaseException:
                if active_error is None:
                    raise

    return EmailDiscoveryBootstrap(
        email_store=email_store,
        load_enabled_accounts=load_enabled_accounts,
        load_active_model=load_active_model,
        scan_account=scan_account,
        record_health=record_health,
    )


def _record_model_scan_progress(
    task_store: object, key: str, batch_size: int, remaining: int
) -> None:
    """Keep how far the model's sweep of one folder has got, for the console."""

    previous = None
    try:
        raw = task_store.get_service_state(key)
        loaded = json.loads(raw) if raw else None
        previous = loaded if isinstance(loaded, dict) else None
    except (TypeError, ValueError):
        previous = None
    state = advance_scan_progress(
        previous,
        batch_size=batch_size,
        remaining_after=remaining,
        at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    task_store.set_service_state(
        key, json.dumps(state, sort_keys=True, separators=(",", ":"))
    )


@dataclass(frozen=True)
class EmailMessageCheckOnceCommand:
    settings: object
    dependency_builder: Callable[
        [object], EmailDiscoveryBootstrap
    ] = build_email_discovery_dependencies
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic

    def __call__(self) -> ServiceCommandResult:
        """Read each enabled account once and leave all consumers asynchronous."""

        bootstrap = self.dependency_builder(self.settings)
        accounts = tuple(bootstrap.load_enabled_accounts())
        if not accounts:
            return ServiceCommandResult(
                "email-message-check-once accounts=0 discovered=0 failures=0",
                (("discovered", 0), ("failures", 0)), True,
            )
        active_model = bootstrap.load_active_model()
        account_errors: dict[str, Exception] = {}
        failure_details: list[str] = []

        def scan_with_backoff(account: Mapping[str, object], model: object) -> object:
            retry_deadline = self.monotonic() + DISCOVERY_RETRY_BUDGET_SECONDS
            for attempt in range(DISCOVERY_NETWORK_MAX_ATTEMPTS):
                try:
                    result = bootstrap.scan_account(account, model)
                    if any(
                        getattr(outcome, "error_code", "") == CONNECTION_UNAVAILABLE
                        for outcome in getattr(result, "accounts", ())
                    ):
                        # The scan reports a provider outage as an outcome rather
                        # than raising it; give it the same bounded backoff.
                        raise ConnectionError("email provider connection unavailable")
                    return result
                except Exception as exc:
                    if (
                        not is_transient_connection_error(exc)
                        or attempt == DISCOVERY_NETWORK_MAX_ATTEMPTS - 1
                        or self.monotonic() >= retry_deadline
                    ):
                        account_errors[_account_id(account)] = exc
                        raise
                    self.sleep(retry_delay_seconds(1.0, attempt))
            raise AssertionError("unreachable email discovery retry loop exit")

        def record_health(scope: str, payload: Mapping[str, object]) -> object:
            prefix = "account:"
            if scope.startswith(prefix) and payload.get("status") == "failed":
                account_id = scope.removeprefix(prefix)
                account_label = (
                    account_id
                    if re.fullmatch(r"[A-Za-z0-9_-]{1,160}", account_id)
                    else "unknown"
                )
                error = account_errors.get(account_id)
                error_code = (
                    CONNECTION_UNAVAILABLE
                    if error is not None and is_transient_connection_error(error)
                    else payload["error_code"]
                )
                error_type = payload.get("error_type")
                detail = f"{account_label}={error_code}"
                if error_type:
                    detail += f"/{error_type}"
                failure_details.append(detail)
            return bootstrap.record_health(scope, payload)

        try:
            metrics = run_email_discovery_once(
                accounts,
                active_model,
                scan_account=scan_with_backoff,
                record_health=record_health,
            )
        finally:
            close_model = getattr(active_model, "close", None)
            if callable(close_model):
                close_model()
        if metrics["failures"]:
            message = (
                "email discovery failed for "
                f"{metrics['failures']} account operation(s): {', '.join(failure_details)}"
            )
            if len(account_errors) == metrics["failures"] and all(
                is_transient_connection_error(exc) for exc in account_errors.values()
            ):
                raise TransientEmailDiscoveryError(message) from next(iter(account_errors.values()))
            raise RuntimeError(message)
        summary = (
            "email-message-check-once "
            f"accounts={metrics['accounts']} "
            f"discovered={metrics['discovered']} "
            f"failures={metrics['failures']}"
        )
        return ServiceCommandResult(
            summary,
            (("discovered", metrics["discovered"]), ("failures", metrics["failures"])),
            True,
        )
